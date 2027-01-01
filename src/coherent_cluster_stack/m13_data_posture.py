"""M13: End-to-End Data Posture, Cryptographic Stage Lineage DAG, Evidence-Class Lattice & Dataset BOM.

Closes six concrete portfolio data-posture gaps with zero human approval friction:
  1. Content-addressed Merkle stage lineage DAG (`lineage-dag/v1`) chaining
     input_request -> fabric_profile -> workload_requirements -> stage_0..N -> decision_report.
  2. Evidence-class lattice (`ASSUMPTION < SIMULATED < EMULATED-MEASURED < MEASURED`,
     with `EXTERNAL` as cited reference facts) preventing silent mixed-evidence laundering
     and refusing self-granted `PRODUCTION_QUALIFIED`.
  3. Causal temporal monotonicity (`parent.as_of <= child.as_of <= reference_date`) and
     Kahn's topological acyclicity check across all pipeline stages.
  4. Machine-validated Dataset BOM (`bom/datasets.lock.json`) enforcing license provenance,
     storage policy, and prohibited-redistribution scanning.
  5. Component & Docker BOM drift/pin auditor (flagging floating branch refs like `main`
     or short SHAs vs 40-char immutable commits, plus staleness against an SLA).
  6. SQLite audit parity exporter + typed JSON-RPC 2.0 MCP tools & CLI (`make data-posture`).
"""

from __future__ import annotations

import copy
import datetime
import hashlib
import json
import pathlib
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

SCHEMA_LINEAGE_DAG_V1 = "lineage-dag/v1"
SCHEMA_DATASET_BOM_V1 = "dataset-bom/v1"

ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")

# Evidence lattice rank (strictly ordered; EXTERNAL is reference-only and never upgrades a model)
EVIDENCE_RANK: Dict[str, int] = {
    "ASSUMPTION": 0,
    "SIMULATED": 1,
    "EMULATED-MEASURED": 2,
    "MEASURED": 3,
}
VALID_LINEAGE_EVIDENCE_CLASSES = frozenset(set(EVIDENCE_RANK.keys()) | {"EXTERNAL"})
VALID_RELATIONS = frozenset({"feeds", "constrains", "qualifies", "governs", "audits"})
VALID_STORAGE_POLICIES = frozenset({"metadata_only", "derived_summary_only", "redistributable_fixture"})

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


class DataPostureError(ValueError):
    """Raised fail-closed when lineage, evidence lattice, or dataset BOM checks fail."""


def _parse_iso_date(value: Any, field_name: str = "as_of") -> datetime.date:
    if not isinstance(value, str) or not ISO_DATE_RE.match(value):
        raise DataPostureError(f"{field_name} must be YYYY-MM-DD (got {value!r})")
    try:
        return datetime.date.fromisoformat(value)
    except ValueError as exc:
        raise DataPostureError(f"{field_name} is not a valid calendar date: {value!r}") from exc


def canonical_sha256(payload: Any) -> str:
    """Deterministic SHA-256 digest of JSON-serializable data (fail-closed on NaN/Inf)."""
    try:
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise DataPostureError(f"Payload is not strictly JSON-serializable: {exc}") from exc
    return hashlib.sha256(raw).hexdigest()


def _validate_measurement_receipt(receipt: Any) -> None:
    if not isinstance(receipt, dict):
        raise DataPostureError("measurement_receipt must be a dict")
    for req_key in ("source", "as_of", "cluster_id", "run_id"):
        val = receipt.get(req_key)
        if not isinstance(val, str) or not val.strip():
            raise DataPostureError(f"measurement_receipt.{req_key} must be a non-empty string")
    _parse_iso_date(receipt["as_of"], "measurement_receipt.as_of")


def compute_effective_evidence_class(evidence_classes: Sequence[str]) -> str:
    """Return weakest-link evidence class across a non-empty sequence.

    EXTERNAL reference facts do not upgrade ASSUMPTION/SIMULATED artifacts; if only
    EXTERNAL facts exist, returns EXTERNAL.
    """
    if not evidence_classes:
        raise DataPostureError("Cannot compute effective evidence class of empty sequence")
    for cls in evidence_classes:
        if cls == "PRODUCTION_QUALIFIED":
            raise DataPostureError("PRODUCTION_QUALIFIED cannot be self-granted by automated validators")
        if cls not in VALID_LINEAGE_EVIDENCE_CLASSES:
            raise DataPostureError(f"Unsupported evidence_class: {cls!r}")
    ranked = [cls for cls in evidence_classes if cls in EVIDENCE_RANK]
    if not ranked:
        return "EXTERNAL"
    return min(ranked, key=lambda c: EVIDENCE_RANK[c])


def _compute_node_sha256(
    node_id: str,
    stage: str,
    artifact_type: str,
    as_of: str,
    evidence_class: str,
    payload_sha256: str,
    parent_digests: Sequence[str],
    provenance: str,
) -> str:
    return canonical_sha256(
        {
            "node_id": node_id,
            "stage": stage,
            "artifact_type": artifact_type,
            "as_of": as_of,
            "evidence_class": evidence_class,
            "payload_sha256": payload_sha256,
            "parent_digests": list(parent_digests),
            "provenance": provenance,
        }
    )


@dataclass
class LineageNode:
    """Content-addressed Merkle node in a Coherent-Cluster Stack execution DAG."""

    node_id: str
    stage: str
    artifact_type: str
    as_of: str
    evidence_class: str
    payload_sha256: str
    node_sha256: str
    parent_ids: List[str] = field(default_factory=list)
    provenance: str = ""
    measurement_receipt: Optional[Dict[str, Any]] = None
    override_reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "node_id": self.node_id,
            "stage": self.stage,
            "artifact_type": self.artifact_type,
            "as_of": self.as_of,
            "evidence_class": self.evidence_class,
            "payload_sha256": self.payload_sha256,
            "node_sha256": self.node_sha256,
            "parent_ids": list(self.parent_ids),
            "provenance": self.provenance,
            "measurement_receipt": copy.deepcopy(self.measurement_receipt),
            "override_reason": self.override_reason,
        }


@dataclass(frozen=True)
class LineageEdge:
    """Directed edge from upstream parent artifact to downstream child artifact."""

    source_node_id: str
    target_node_id: str
    relation: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source_node_id": self.source_node_id,
            "target_node_id": self.target_node_id,
            "relation": self.relation,
        }


class StageLineageDAG:
    """Merkle-chained provenance DAG with temporal, acyclicity, and evidence-lattice verification."""

    def __init__(self, dag_id: str, as_of: str) -> None:
        if not isinstance(dag_id, str) or not dag_id.strip():
            raise DataPostureError("dag_id must be a non-empty string")
        _parse_iso_date(as_of, "dag.as_of")
        self.dag_id = dag_id
        self.as_of = as_of
        self._nodes: Dict[str, LineageNode] = {}
        self._edges: List[LineageEdge] = []

    def add_node(
        self,
        *,
        node_id: str,
        stage: str,
        artifact_type: str,
        as_of: str,
        evidence_class: str,
        payload: Any,
        provenance: str,
        parent_ids: Sequence[str] = (),
        relation: str = "feeds",
        measurement_receipt: Optional[Dict[str, Any]] = None,
        override_reason: Optional[str] = None,
    ) -> LineageNode:
        if not isinstance(node_id, str) or not node_id.strip():
            raise DataPostureError("node_id must be a non-empty string")
        if node_id in self._nodes:
            raise DataPostureError(f"Duplicate lineage node_id: {node_id!r}")
        if not isinstance(stage, str) or not stage.strip():
            raise DataPostureError("stage must be a non-empty string")
        if not isinstance(artifact_type, str) or not artifact_type.strip():
            raise DataPostureError("artifact_type must be a non-empty string")
        if not isinstance(provenance, str) or not provenance.strip():
            raise DataPostureError("provenance must be a non-empty string")
        if evidence_class == "PRODUCTION_QUALIFIED":
            raise DataPostureError("PRODUCTION_QUALIFIED cannot be self-granted in lineage nodes")
        if evidence_class not in VALID_LINEAGE_EVIDENCE_CLASSES:
            raise DataPostureError(f"Invalid evidence_class: {evidence_class!r}")
        if relation not in VALID_RELATIONS:
            raise DataPostureError(f"Invalid relation: {relation!r}")
        _parse_iso_date(as_of, f"node[{node_id}].as_of")

        ordered_parents = list(parent_ids)
        parent_digests: List[str] = []
        for pid in ordered_parents:
            if pid == node_id:
                raise DataPostureError(f"Self-loop not allowed on node {node_id!r}")
            if pid not in self._nodes:
                raise DataPostureError(f"Unknown parent node_id {pid!r} for child {node_id!r}")
            parent_digests.append(self._nodes[pid].node_sha256)

        if measurement_receipt is not None:
            _validate_measurement_receipt(measurement_receipt)

        payload_hash = canonical_sha256(payload)
        node_hash = _compute_node_sha256(
            node_id=node_id,
            stage=stage,
            artifact_type=artifact_type,
            as_of=as_of,
            evidence_class=evidence_class,
            payload_sha256=payload_hash,
            parent_digests=parent_digests,
            provenance=provenance,
        )
        node = LineageNode(
            node_id=node_id,
            stage=stage,
            artifact_type=artifact_type,
            as_of=as_of,
            evidence_class=evidence_class,
            payload_sha256=payload_hash,
            node_sha256=node_hash,
            parent_ids=ordered_parents,
            provenance=provenance,
            measurement_receipt=copy.deepcopy(measurement_receipt),
            override_reason=override_reason,
        )
        self._nodes[node_id] = node
        for pid in ordered_parents:
            self._edges.append(LineageEdge(source_node_id=pid, target_node_id=node_id, relation=relation))
        return node

    def add_edge(self, source_node_id: str, target_node_id: str, relation: str = "feeds") -> LineageEdge:
        if source_node_id not in self._nodes:
            raise DataPostureError(f"Unknown source_node_id: {source_node_id!r}")
        if target_node_id not in self._nodes:
            raise DataPostureError(f"Unknown target_node_id: {target_node_id!r}")
        if source_node_id == target_node_id:
            raise DataPostureError(f"Self-loop not allowed on {source_node_id!r}")
        if relation not in VALID_RELATIONS:
            raise DataPostureError(f"Invalid relation: {relation!r}")
        edge = LineageEdge(source_node_id=source_node_id, target_node_id=target_node_id, relation=relation)
        self._edges.append(edge)
        return edge

    @property
    def nodes(self) -> List[LineageNode]:
        return list(self._nodes.values())

    @property
    def edges(self) -> List[LineageEdge]:
        return list(self._edges)

    def get_node(self, node_id: str) -> LineageNode:
        return self._nodes[node_id]

    def trace_ancestors(self, node_id: str) -> List[str]:
        """Return deterministic sorted list of all upstream ancestor node_ids."""
        if node_id not in self._nodes:
            raise DataPostureError(f"Unknown node_id: {node_id!r}")
        parents_map: Dict[str, List[str]] = {nid: [] for nid in self._nodes}
        for edge in self._edges:
            parents_map[edge.target_node_id].append(edge.source_node_id)
        visited: set[str] = set()
        stack = list(parents_map[node_id])
        while stack:
            cur = stack.pop()
            if cur not in visited:
                visited.add(cur)
                stack.extend(parents_map[cur])
        return sorted(visited)

    def trace_descendants(self, node_id: str) -> List[str]:
        """Return deterministic sorted list of all downstream descendant node_ids."""
        if node_id not in self._nodes:
            raise DataPostureError(f"Unknown node_id: {node_id!r}")
        children_map: Dict[str, List[str]] = {nid: [] for nid in self._nodes}
        for edge in self._edges:
            children_map[edge.source_node_id].append(edge.target_node_id)
        visited: set[str] = set()
        stack = list(children_map[node_id])
        while stack:
            cur = stack.pop()
            if cur not in visited:
                visited.add(cur)
                stack.extend(children_map[cur])
        return sorted(visited)

    def verify_integrity(self, reference_date: Optional[str] = None) -> Dict[str, Any]:
        """Fail-closed verification of Merkle digests, acyclicity, temporal monotonicity, and evidence lattice."""
        if not self._nodes:
            raise DataPostureError("Lineage DAG must contain at least one node")
        ref_dt = _parse_iso_date(reference_date, "reference_date") if reference_date is not None else None
        overrides: List[str] = []

        # 1. Node-level Merkle hash recomputation, date check, and evidence-class check
        for nid, node in self._nodes.items():
            if node.evidence_class == "PRODUCTION_QUALIFIED":
                raise DataPostureError(f"Node {nid!r} illegally claims PRODUCTION_QUALIFIED")
            if node.evidence_class not in VALID_LINEAGE_EVIDENCE_CLASSES:
                raise DataPostureError(f"Node {nid!r} has invalid evidence_class {node.evidence_class!r}")
            node_dt = _parse_iso_date(node.as_of, f"node[{nid}].as_of")
            if ref_dt is not None and node_dt > ref_dt:
                raise DataPostureError(
                    f"Future-date leakage: node {nid!r} as_of {node.as_of} > reference_date {reference_date}"
                )
            if not HEX64_RE.match(node.payload_sha256):
                raise DataPostureError(f"Node {nid!r} has malformed payload_sha256")

            parent_digests: List[str] = []
            for pid in node.parent_ids:
                if pid not in self._nodes:
                    raise DataPostureError(f"Node {nid!r} references missing parent {pid!r}")
                parent_digests.append(self._nodes[pid].node_sha256)

            expected_hash = _compute_node_sha256(
                node_id=node.node_id,
                stage=node.stage,
                artifact_type=node.artifact_type,
                as_of=node.as_of,
                evidence_class=node.evidence_class,
                payload_sha256=node.payload_sha256,
                parent_digests=parent_digests,
                provenance=node.provenance,
            )
            if node.node_sha256 != expected_hash:
                raise DataPostureError(
                    f"Tamper detected on node {nid!r}: expected {expected_hash}, got {node.node_sha256}"
                )

            if node.evidence_class in ("MEASURED", "EMULATED-MEASURED"):
                if node.measurement_receipt is None:
                    raise DataPostureError(
                        f"Node {nid!r} claims {node.evidence_class} without a dated measurement_receipt"
                    )
                _validate_measurement_receipt(node.measurement_receipt)

        # 2. Edge temporal monotonicity + evidence-class lattice anti-laundering check
        adj: Dict[str, List[str]] = {nid: [] for nid in self._nodes}
        in_degree: Dict[str, int] = {nid: 0 for nid in self._nodes}
        for edge in self._edges:
            if edge.source_node_id not in self._nodes or edge.target_node_id not in self._nodes:
                raise DataPostureError(f"Edge references unknown node: {edge}")
            parent = self._nodes[edge.source_node_id]
            child = self._nodes[edge.target_node_id]
            p_dt = _parse_iso_date(parent.as_of, f"parent[{parent.node_id}].as_of")
            c_dt = _parse_iso_date(child.as_of, f"child[{child.node_id}].as_of")
            if p_dt > c_dt:
                raise DataPostureError(
                    f"Temporal leakage: parent {parent.node_id!r} ({parent.as_of}) "
                    f"is newer than child {child.node_id!r} ({child.as_of})"
                )

            # Evidence lattice check: prevent silent laundering of ASSUMPTION/SIMULATED into MEASURED/EMULATED-MEASURED
            if (
                parent.evidence_class in ("ASSUMPTION", "SIMULATED")
                and child.evidence_class in ("MEASURED", "EMULATED-MEASURED")
            ):
                if child.measurement_receipt is None or not (child.override_reason and child.override_reason.strip()):
                    raise DataPostureError(
                        f"Mixed-evidence laundering blocked: {parent.node_id!r} ({parent.evidence_class}) "
                        f"feeds {child.node_id!r} ({child.evidence_class}) without receipt + override_reason"
                    )
                overrides.append(
                    f"{parent.node_id}({parent.evidence_class})->{child.node_id}({child.evidence_class}): {child.override_reason}"
                )

            adj[edge.source_node_id].append(edge.target_node_id)
            in_degree[edge.target_node_id] += 1

        # 3. Acyclicity check (Kahn's topological sort)
        queue = [nid for nid, deg in in_degree.items() if deg == 0]
        visited = 0
        while queue:
            curr = queue.pop()
            visited += 1
            for nxt in adj[curr]:
                in_degree[nxt] -= 1
                if in_degree[nxt] == 0:
                    queue.append(nxt)
        if visited != len(self._nodes):
            raise DataPostureError("Lineage DAG contains a directed cycle")

        effective_cls = compute_effective_evidence_class([n.evidence_class for n in self._nodes.values()])
        return {
            "integrity_verified": True,
            "node_count": len(self._nodes),
            "edge_count": len(self._edges),
            "effective_evidence_class": effective_cls,
            "mixed_evidence_overrides": sorted(set(overrides)),
            "root_hash": self.root_hash(),
        }

    def root_hash(self) -> str:
        ordered_nodes = [
            {
                "node_id": n.node_id,
                "stage": n.stage,
                "as_of": n.as_of,
                "evidence_class": n.evidence_class,
                "node_sha256": n.node_sha256,
            }
            for n in sorted(self._nodes.values(), key=lambda x: x.node_id)
        ]
        ordered_edges = [
            e.to_dict()
            for e in sorted(self._edges, key=lambda x: (x.source_node_id, x.target_node_id, x.relation))
        ]
        return canonical_sha256(
            {
                "schema_version": SCHEMA_LINEAGE_DAG_V1,
                "dag_id": self.dag_id,
                "as_of": self.as_of,
                "nodes": ordered_nodes,
                "edges": ordered_edges,
            }
        )

    def to_dict(self, reference_date: Optional[str] = None) -> Dict[str, Any]:
        verified = self.verify_integrity(reference_date=reference_date)
        return {
            "schema_version": SCHEMA_LINEAGE_DAG_V1,
            "dag_id": self.dag_id,
            "as_of": self.as_of,
            "root_hash": verified["root_hash"],
            "effective_evidence_class": verified["effective_evidence_class"],
            "integrity_verified": verified["integrity_verified"],
            "mixed_evidence_overrides": verified["mixed_evidence_overrides"],
            "nodes": [n.to_dict() for n in self._nodes.values()],
            "edges": [e.to_dict() for e in self._edges],
        }

    def export_sqlite_audit(self, db_path: str | pathlib.Path = ":memory:") -> Dict[str, Any]:
        """Export lineage DAG to SQLite and verify 100% SQL-vs-Python parity."""
        verified = self.verify_integrity()
        conn = sqlite3.connect(str(db_path))
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS lineage_nodes (
                    node_id TEXT PRIMARY KEY,
                    stage TEXT NOT NULL,
                    artifact_type TEXT NOT NULL,
                    as_of TEXT NOT NULL,
                    evidence_class TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    node_sha256 TEXT NOT NULL,
                    provenance TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS lineage_edges (
                    source_node_id TEXT NOT NULL,
                    target_node_id TEXT NOT NULL,
                    relation TEXT NOT NULL
                );
                CREATE VIEW IF NOT EXISTS v_temporal_violations AS
                SELECT e.source_node_id, e.target_node_id, p.as_of AS parent_as_of, c.as_of AS child_as_of
                FROM lineage_edges e
                JOIN lineage_nodes p ON p.node_id = e.source_node_id
                JOIN lineage_nodes c ON c.node_id = e.target_node_id
                WHERE p.as_of > c.as_of;
                """
            )
            conn.executemany(
                "INSERT INTO lineage_nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        n.node_id,
                        n.stage,
                        n.artifact_type,
                        n.as_of,
                        n.evidence_class,
                        n.payload_sha256,
                        n.node_sha256,
                        n.provenance,
                    )
                    for n in self._nodes.values()
                ],
            )
            conn.executemany(
                "INSERT INTO lineage_edges VALUES (?, ?, ?)",
                [(e.source_node_id, e.target_node_id, e.relation) for e in self._edges],
            )
            conn.commit()

            cur = conn.cursor()
            sql_nodes = cur.execute("SELECT COUNT(*) FROM lineage_nodes").fetchone()[0]
            sql_edges = cur.execute("SELECT COUNT(*) FROM lineage_edges").fetchone()[0]
            sql_temporal_violations = cur.execute("SELECT COUNT(*) FROM v_temporal_violations").fetchone()[0]
            parity_ok = (
                sql_nodes == verified["node_count"]
                and sql_edges == verified["edge_count"]
                and sql_temporal_violations == 0
            )
            return {
                "parity_ok": parity_ok,
                "sql_node_count": sql_nodes,
                "sql_edge_count": sql_edges,
                "sql_temporal_violations": sql_temporal_violations,
                "root_hash": verified["root_hash"],
            }
        finally:
            conn.close()


def build_pipeline_lineage_dag(
    request: Mapping[str, Any],
    report: Mapping[str, Any],
    reference_date: Optional[str] = None,
) -> StageLineageDAG:
    """Build and verify a Merkle StageLineageDAG for a run_stack_pipeline() execution."""
    journey_id = str(report.get("journey_id") or request.get("journey_id") or "unknown")
    as_of = str(report.get("as_of") or "2026-12-11")
    dag = StageLineageDAG(dag_id=f"dag-{journey_id}-{as_of}", as_of=as_of)

    # 1. Input request root node
    dag.add_node(
        node_id="input_request",
        stage="intake",
        artifact_type="journey_request",
        as_of=as_of,
        evidence_class="SIMULATED",
        payload={
            "journey_id": journey_id,
            "requested_accelerators": request.get("requested_accelerators"),
            "horizon_hours": request.get("horizon_hours"),
            "hourly_fixed_usd": request.get("hourly_fixed_usd"),
        },
        provenance=f"journey_request:{journey_id}",
    )

    # 2. Fabric profile input node (dated parameters)
    fabric_profile = request.get("fabric_profile")
    fabric_as_of = as_of
    if isinstance(fabric_profile, dict):
        # Use earliest/latest? Use min(as_of, latest param as_of) capped at report as_of for causal safety
        param_dates: List[str] = []
        for grp in ("scale_up", "scale_out"):
            sub = fabric_profile.get(grp)
            if isinstance(sub, dict):
                for item in sub.values():
                    if isinstance(item, dict) and isinstance(item.get("as_of"), str) and ISO_DATE_RE.match(item["as_of"]):
                        param_dates.append(item["as_of"])
        if param_dates:
            latest_param = max(param_dates)
            if latest_param <= as_of:
                fabric_as_of = latest_param

    dag.add_node(
        node_id="input_fabric_profile",
        stage="intake",
        artifact_type="fabric_qualification_profile",
        as_of=fabric_as_of,
        evidence_class="ASSUMPTION" if fabric_profile is None else "SIMULATED",
        payload=fabric_profile if fabric_profile is not None else {"missing": True},
        provenance=f"fabric_profile:{fabric_profile.get('fabric_id', 'none') if isinstance(fabric_profile, dict) else 'none'}",
        parent_ids=("input_request",),
        relation="constrains",
    )

    # 3. Workload requirements node
    wl_reqs = request.get("workload_requirements")
    wl_prov = request.get("workload_requirements_provenance")
    wl_ev = "ASSUMPTION"
    wl_src = "workload_requirements (unspecified source)"
    if isinstance(wl_prov, dict):
        if wl_prov.get("evidence_class") in VALID_LINEAGE_EVIDENCE_CLASSES:
            wl_ev = str(wl_prov["evidence_class"])
        if isinstance(wl_prov.get("source"), str) and wl_prov["source"].strip():
            wl_src = wl_prov["source"]

    dag.add_node(
        node_id="input_workload_requirements",
        stage="intake",
        artifact_type="workload_requirements",
        as_of=as_of,
        evidence_class=wl_ev,
        payload=wl_reqs if wl_reqs is not None else {},
        provenance=wl_src,
        parent_ids=("input_request",),
        relation="constrains",
    )

    # 4. Chain every executed stage envelope in order
    prev_stage_node_id = "input_request"
    stages = report.get("stages") or []
    for idx, env in enumerate(stages):
        stage_name = str(env.get("stage", f"stage_{idx}"))
        node_id = f"stage_{idx:02d}_{stage_name}"
        parents = [prev_stage_node_id]
        relation = "feeds"
        if stage_name == "fabric_qualification":
            parents.extend(["input_fabric_profile", "input_workload_requirements"])
            relation = "qualifies"
        dag.add_node(
            node_id=node_id,
            stage=stage_name,
            artifact_type="stage_envelope_v1",
            as_of=str(env.get("as_of") or as_of),
            evidence_class=str(env.get("evidence_class") or "SIMULATED"),
            payload={
                "status": env.get("status"),
                "refusal_reason": env.get("refusal_reason"),
                "payload": env.get("payload"),
            },
            provenance=str(env.get("provenance") or stage_name),
            parent_ids=parents,
            relation=relation,
        )
        prev_stage_node_id = node_id

    # 5. Terminal decision report node
    dag.add_node(
        node_id="output_decision_report",
        stage="decision_report",
        artifact_type="decision_report_v1",
        as_of=as_of,
        evidence_class=str(report.get("evidence_class") or "SIMULATED"),
        payload={
            "outcome": report.get("outcome"),
            "refusal_reason": report.get("refusal_reason"),
            "metrics": report.get("metrics"),
            "audit_trail_count": len(report.get("audit_trail") or []),
        },
        provenance=f"decision_report:{journey_id}",
        parent_ids=(prev_stage_node_id,),
        relation="audits",
    )

    dag.verify_integrity(reference_date=reference_date)
    return dag


def validate_dataset_bom(
    bom_path: pathlib.Path,
    repo_root: pathlib.Path,
    reference_date: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate bom/datasets.lock.json and scan repo for prohibited dataset redistributions."""
    if not bom_path.exists():
        raise DataPostureError(f"Missing dataset BOM: {bom_path}")
    doc = json.loads(bom_path.read_text(encoding="utf-8"))
    if not isinstance(doc, dict) or doc.get("schema_version") != SCHEMA_DATASET_BOM_V1:
        raise DataPostureError(f"Dataset BOM must have schema_version={SCHEMA_DATASET_BOM_V1!r}")
    bom_dt = _parse_iso_date(doc.get("as_of"), "dataset_bom.as_of")
    ref_dt = _parse_iso_date(reference_date, "reference_date") if reference_date is not None else None
    if ref_dt is not None and bom_dt > ref_dt:
        raise DataPostureError(f"Dataset BOM as_of {doc['as_of']} is in the future relative to {reference_date}")

    datasets = doc.get("datasets")
    if not isinstance(datasets, list) or not datasets:
        raise DataPostureError("Dataset BOM must declare at least one dataset entry")

    prohibited = doc.get("prohibited_redistribution_ids")
    if not isinstance(prohibited, list) or not all(isinstance(x, str) and x.strip() for x in prohibited):
        raise DataPostureError("prohibited_redistribution_ids must be a list of non-empty strings")
    prohibited_set = {x.lower() for x in prohibited}

    seen_ids: set[str] = set()
    for idx, entry in enumerate(datasets):
        if not isinstance(entry, dict):
            raise DataPostureError(f"datasets[{idx}] must be an object")
        did = entry.get("dataset_id")
        if not isinstance(did, str) or not did.strip():
            raise DataPostureError(f"datasets[{idx}].dataset_id must be a non-empty string")
        if did in seen_ids:
            raise DataPostureError(f"Duplicate dataset_id in BOM: {did!r}")
        if did.lower() in prohibited_set:
            raise DataPostureError(f"Prohibited dataset_id listed in active datasets: {did!r}")
        seen_ids.add(did)

        for req_str in ("name", "source_url", "license", "sha256_or_ref"):
            val = entry.get(req_str)
            if not isinstance(val, str) or not val.strip():
                raise DataPostureError(f"datasets[{did}].{req_str} must be a non-empty string")
        if not entry["source_url"].startswith("https://"):
            raise DataPostureError(f"datasets[{did}].source_url must start with https://")

        ds_dt = _parse_iso_date(entry.get("as_of"), f"datasets[{did}].as_of")
        if ref_dt is not None and ds_dt > ref_dt:
            raise DataPostureError(f"datasets[{did}].as_of {entry['as_of']} is in the future")

        redist = entry.get("redistribution_allowed")
        if not isinstance(redist, bool):
            raise DataPostureError(f"datasets[{did}].redistribution_allowed must be a boolean")

        policy = entry.get("local_storage_policy")
        if policy not in VALID_STORAGE_POLICIES:
            raise DataPostureError(f"datasets[{did}].local_storage_policy invalid: {policy!r}")
        if not redist and policy == "redistributable_fixture":
            raise DataPostureError(
                f"datasets[{did}] has redistribution_allowed=false but local_storage_policy='redistributable_fixture'"
            )

        ev = entry.get("evidence_class")
        if ev not in ("EXTERNAL", "SIMULATED"):
            raise DataPostureError(f"datasets[{did}].evidence_class must be EXTERNAL or SIMULATED (got {ev!r})")

    # Scan repository filenames for prohibited dataset dumps (excluding .git and bom/)
    prohibited_file_hits: List[str] = []
    for path in repo_root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(repo_root)
        if ".git" in rel.parts or (rel.parts and rel.parts[0] == "bom"):
            continue
        lower_name = path.name.lower()
        for bad_id in prohibited_set:
            if bad_id in lower_name:
                prohibited_file_hits.append(str(rel))

    if prohibited_file_hits:
        raise DataPostureError(f"Prohibited dataset files detected in repo: {prohibited_file_hits}")

    return {
        "valid": True,
        "dataset_count": len(datasets),
        "prohibited_count": len(prohibited_set),
        "prohibited_file_hits": 0,
        "as_of": doc["as_of"],
    }


def audit_component_and_docker_boms(
    repo_root: pathlib.Path,
    reference_date: str = "2027-01-01",
    max_stale_days: int = 180,
) -> Dict[str, Any]:
    """Audit bom/components.lock.json and bom/m2-docker.lock.json for floating refs and staleness."""
    if isinstance(max_stale_days, bool) or not isinstance(max_stale_days, int) or max_stale_days <= 0:
        raise DataPostureError("max_stale_days must be a positive integer")
    ref_dt = _parse_iso_date(reference_date, "reference_date")

    comp_path = repo_root / "bom" / "components.lock.json"
    comp_doc = json.loads(comp_path.read_text(encoding="utf-8"))
    comp_dt = _parse_iso_date(comp_doc.get("as_of"), "components.lock.as_of")
    comp_age_days = (ref_dt - comp_dt).days

    floating_refs: List[Dict[str, str]] = []
    pinned_40hex = 0
    public_components = comp_doc.get("public_components") or []
    for item in public_components:
        ref = str(item.get("ref", ""))
        if HEX40_RE.match(ref):
            pinned_40hex += 1
        else:
            floating_refs.append({"name": str(item.get("name", "")), "ref": ref, "stage": str(item.get("stage", ""))})

    docker_path = repo_root / "bom" / "m2-docker.lock.json"
    docker_doc = json.loads(docker_path.read_text(encoding="utf-8"))
    docker_dt = _parse_iso_date(docker_doc.get("as_of"), "m2-docker.lock.as_of")
    docker_age_days = (ref_dt - docker_dt).days
    docker_components = docker_doc.get("components") or []
    docker_pinned_40hex = sum(1 for c in docker_components if HEX40_RE.match(str(c.get("commit", ""))))

    return {
        "components_total": len(public_components),
        "components_pinned_40hex": pinned_40hex,
        "components_pin_ratio": round(pinned_40hex / max(len(public_components), 1), 4),
        "floating_refs": floating_refs,
        "components_bom_age_days": comp_age_days,
        "components_bom_stale": comp_age_days > max_stale_days,
        "docker_total": len(docker_components),
        "docker_pinned_40hex": docker_pinned_40hex,
        "docker_bom_age_days": docker_age_days,
        "docker_bom_stale": docker_age_days > max_stale_days,
    }


def audit_repo_data_posture(
    repo_root: pathlib.Path = REPO_ROOT,
    reference_date: str = "2027-01-01",
    max_stale_days: int = 180,
) -> Dict[str, Any]:
    """Run complete M13 data-posture verification across schemas, Dataset BOM, Component BOM, and J1/J2/J3 lineage."""
    from coherent_cluster_stack.pipeline import (
        build_j1_qualified_request,
        build_j2_unqualified_request,
        build_j3_multisite_request,
        run_stack_pipeline,
    )

    dataset_check = validate_dataset_bom(
        repo_root / "bom" / "datasets.lock.json",
        repo_root=repo_root,
        reference_date=reference_date,
    )
    bom_audit = audit_component_and_docker_boms(
        repo_root=repo_root,
        reference_date=reference_date,
        max_stale_days=max_stale_days,
    )

    journey_checks: Dict[str, Any] = {}
    for label, builder in (
        ("J1", build_j1_qualified_request),
        ("J2", build_j2_unqualified_request),
        ("J3", build_j3_multisite_request),
    ):
        req = builder()
        rep = run_stack_pipeline(req)
        dag = build_pipeline_lineage_dag(req, rep, reference_date=reference_date)
        verified = dag.verify_integrity(reference_date=reference_date)
        sql_parity = dag.export_sqlite_audit(":memory:")
        journey_checks[label] = {
            "outcome": rep["outcome"],
            "dag_id": dag.dag_id,
            "root_hash": verified["root_hash"],
            "node_count": verified["node_count"],
            "edge_count": verified["edge_count"],
            "effective_evidence_class": verified["effective_evidence_class"],
            "integrity_verified": verified["integrity_verified"],
            "sqlite_parity_ok": sql_parity["parity_ok"],
            "report_lineage_matches_dag": (
                isinstance(rep.get("lineage"), dict)
                and rep["lineage"].get("root_hash") == verified["root_hash"]
            ),
        }

    all_journeys_ok = all(
        j["integrity_verified"] and j["sqlite_parity_ok"] and j["report_lineage_matches_dag"]
        for j in journey_checks.values()
    )
    recommendations: List[str] = []
    if bom_audit["floating_refs"]:
        names = [r["name"] for r in bom_audit["floating_refs"]]
        recommendations.append(
            f"Pin {len(names)} floating/short component BOM refs to immutable 40-char commit SHAs: {', '.join(names)}"
        )

    return {
        "milestone": "M13",
        "schema_version": "data-posture-audit/v1",
        "reference_date": reference_date,
        "evidence_class": "SIMULATED",
        "passed": bool(dataset_check["valid"] and all_journeys_ok),
        "dataset_bom": dataset_check,
        "component_bom_audit": bom_audit,
        "lineage_journeys": journey_checks,
        "recommendations": recommendations,
    }


M13_MCP_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "audit_data_posture",
        "description": "Audit Coherent-Cluster Stack dataset BOM, component/Docker BOM pin hygiene, and Merkle lineage DAG integrity across J1/J2/J3.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "reference_date": {"type": "string", "pattern": "^\\d{4}-\\d{2}-\\d{2}$"},
                "max_stale_days": {"type": "integer", "minimum": 1},
            },
        },
    },
    {
        "name": "verify_pipeline_lineage",
        "description": "Run J1, J2, or J3 and return its verified Merkle lineage-dag/v1 artifact with root_hash and SQLite parity check.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "journey": {"type": "string", "enum": ["j1", "j2", "j3"]},
                "reference_date": {"type": "string", "pattern": "^\\d{4}-\\d{2}-\\d{2}$"},
            },
            "required": ["journey"],
        },
    },
]


def handle_m13_mcp_request(req: Dict[str, Any]) -> Dict[str, Any]:
    """Handle JSON-RPC 2.0 MCP requests for M13 data-posture and lineage verification."""
    req_id = req.get("id")
    method = req.get("method")
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": copy.deepcopy(M13_MCP_TOOLS)}}
    if method == "tools/call":
        params = req.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "audit_data_posture":
            ref_date = str(args.get("reference_date", "2027-01-01"))
            max_stale = args.get("max_stale_days", 180)
            result = audit_repo_data_posture(reference_date=ref_date, max_stale_days=max_stale)
            return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "json", "json": result}]}}
        if name == "verify_pipeline_lineage":
            from coherent_cluster_stack.pipeline import (
                build_j1_qualified_request,
                build_j2_unqualified_request,
                build_j3_multisite_request,
                run_stack_pipeline,
            )

            journey = str(args.get("journey", "j1")).lower()
            builders = {
                "j1": build_j1_qualified_request,
                "j2": build_j2_unqualified_request,
                "j3": build_j3_multisite_request,
            }
            if journey not in builders:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"Invalid journey: {journey}"}}
            ref_date = args.get("reference_date")
            j_req = builders[journey]()
            j_rep = run_stack_pipeline(j_req)
            dag = build_pipeline_lineage_dag(j_req, j_rep, reference_date=ref_date)
            payload = {
                "lineage_dag": dag.to_dict(reference_date=ref_date),
                "sqlite_parity": dag.export_sqlite_audit(":memory:"),
            }
            return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "json", "json": payload}]}}
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown tool: {name}"}}
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown method: {method}"}}


def main() -> int:
    result = audit_repo_data_posture()
    sys.stdout.write(json.dumps(result, indent=2, allow_nan=False) + "\n")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
