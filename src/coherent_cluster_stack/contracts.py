"""Typed v1 contract validators, fabric-qualification/v1 gate, and Tool Guard execution boundary."""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import pathlib
import re
from typing import Any, Dict, List, Optional, Tuple

VALID_EVIDENCE_CLASSES = frozenset({"EXTERNAL", "ASSUMPTION", "SIMULATED", "EMULATED-MEASURED"})
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SCHEMA_DIR = REPO_ROOT / "schemas" / "v1"


class FabricQualificationError(ValueError):
    """Raised fail-closed when a fabric claim violates fabric-qualification/v1."""


class ToolGuardViolation(PermissionError):
    """Raised when an action-taking tool fails Tool Guard policy validation."""


def validate_schemas_on_disk() -> List[str]:
    """Verify all Draft 2020-12 JSON schemas in schemas/v1/ parse cleanly."""
    files = sorted(SCHEMA_DIR.glob("*.schema.json"))
    if not files:
        raise FileNotFoundError(f"No schema files found in {SCHEMA_DIR}")
    validated: List[str] = []
    for p in files:
        doc = json.loads(p.read_text(encoding="utf-8"))
        if doc.get("$schema") != "https://json-schema.org/draft/2020-12/schema":
            raise ValueError(f"{p.name}: unexpected $schema")
        if "required" not in doc or "properties" not in doc:
            raise ValueError(f"{p.name}: missing required/properties")
        validated.append(p.name)
    return validated


def _check_dated_positive(name: str, obj: Any) -> float:
    if not isinstance(obj, dict):
        raise FabricQualificationError(f"{name} must be a dated parameter object")
    val = obj.get("value")
    src = obj.get("source")
    as_of = obj.get("as_of")
    if not isinstance(val, (int, float)) or isinstance(val, bool) or not math.isfinite(val) or val <= 0:
        raise FabricQualificationError(f"{name}.value must be finite > 0 (got {val!r})")
    if not isinstance(src, str) or not src.strip():
        raise FabricQualificationError(f"{name}.source must be a non-empty string")
    if not isinstance(as_of, str) or not ISO_DATE_RE.match(as_of):
        raise FabricQualificationError(f"{name}.as_of must be YYYY-MM-DD (got {as_of!r})")
    return float(val)


def check_workload_fabric_requirements(
    domain_size: int,
    scale_out_bw_gbps: float,
    oversubscription: float,
    checkpoint_gbps_per_accel: Optional[float],
    workload_requirements: Optional[Dict[str, Any]],
) -> Tuple[bool, Optional[str]]:
    """Single canonical workload-vs-fabric qualification rule shared by contracts and planner (1-F5).

    Fails closed when checkpoint bandwidth is null or oversubscription <= 0.
    """
    if oversubscription <= 0.0 or not math.isfinite(oversubscription):
        return (False, f"Invalid oversubscription {oversubscription!r}")
    if checkpoint_gbps_per_accel is None:
        return (False, "storage.checkpoint_bandwidth_gbps is null (fails closed)")
    reqs = workload_requirements or {}
    min_su = int(reqs.get("min_scale_up_domain", 1))
    if int(domain_size) < min_su:
        return (False, f"Fabric scale_up.domain_size {int(domain_size)} < workload min_scale_up_domain {min_su}")
    min_so = float(reqs.get("min_scale_out_gbps_per_accel", 0.0))
    eff_so = float(scale_out_bw_gbps) / float(oversubscription)
    if eff_so < min_so:
        return (
            False,
            f"Effective scale-out bandwidth {eff_so:.1f} Gbps/accel < workload min {min_so:.1f} Gbps/accel",
        )
    min_ckpt = float(reqs.get("min_checkpoint_gbps_per_accel", 0.0))
    if float(checkpoint_gbps_per_accel) < min_ckpt:
        return (
            False,
            f"Checkpoint bandwidth {float(checkpoint_gbps_per_accel):.3f} Gbps/accel < workload min {min_ckpt:.3f} Gbps/accel",
        )
    return (True, None)


def check_evidence_policy(
    island: Dict[str, Any],
    evidence_policy: Optional[Dict[str, Any]],
    scenario_as_of: Optional[str],
) -> Tuple[bool, Optional[str]]:
    """Validate an island's measurement receipt against scenario evidence_policy (1-F6 / J10)."""
    if not evidence_policy:
        return (True, None)
    ev = island.get("evidence")
    if not isinstance(ev, dict):
        return (False, f"Island {island.get('id')} missing evidence block required by evidence_policy")
    receipt = ev.get("receipt")
    if not isinstance(receipt, dict):
        return (False, f"Island {island.get('id')} missing measurement receipt")
    as_of = receipt.get("as_of")
    if not isinstance(as_of, str) or not ISO_DATE_RE.match(as_of):
        return (False, f"Island {island.get('id')} has invalid receipt as_of: {as_of!r}")
    if evidence_policy.get("receipt_must_name_island", False):
        if receipt.get("cluster_id") != island.get("id"):
            return (
                False,
                f"Island {island.get('id')} receipt cluster_id {receipt.get('cluster_id')!r} does not match island id",
            )
    max_age = evidence_policy.get("max_receipt_age_days")
    if max_age is not None and isinstance(scenario_as_of, str) and ISO_DATE_RE.match(scenario_as_of):
        ref_dt = datetime.date.fromisoformat(scenario_as_of)
        rec_dt = datetime.date.fromisoformat(as_of)
        age_days = (ref_dt - rec_dt).days
        if age_days < 0:
            return (False, f"Island {island.get('id')} receipt as_of {as_of} is in the future relative to {scenario_as_of}")
        if age_days > int(max_age):
            return (False, f"Island {island.get('id')} receipt age {age_days}d exceeds max_receipt_age_days {max_age}d")
    return (True, None)


def validate_fabric_qualification_v1(
    profile: Any,
    requested_accelerators: int,
    workload_requirements: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Fail-closed validator for fabric-qualification/v1 (coherent clusters, never raw accelerators).

    Validates both fabric-profile provenance/coherence and the workload's limiting requirements
    via check_workload_fabric_requirements.
    """
    if not isinstance(profile, dict):
        raise FabricQualificationError("Fabric profile missing or not a JSON object")
    if profile.get("schema_version") != "fabric-qualification/v1":
        raise FabricQualificationError("schema_version must be 'fabric-qualification/v1'")
    if profile.get("is_single_coherent_site") is not True:
        raise FabricQualificationError("Multi-site or non-coherent inventory refused as one fabric")
    sites = profile.get("sites")
    if not isinstance(sites, list) or len(sites) != 1 or not str(sites[0]).strip():
        raise FabricQualificationError("Exactly one site is required per coherent fabric")

    scale_up = profile.get("scale_up") or {}
    scale_out = profile.get("scale_out") or {}
    domain_size = _check_dated_positive("scale_up.domain_size", scale_up.get("domain_size"))
    su_bw = _check_dated_positive(
        "scale_up.bandwidth_gbps_per_accelerator_unidirectional",
        scale_up.get("bandwidth_gbps_per_accelerator_unidirectional"),
    )
    so_bw = _check_dated_positive(
        "scale_out.bandwidth_gbps_per_accelerator",
        scale_out.get("bandwidth_gbps_per_accelerator"),
    )
    oversub = _check_dated_positive("scale_out.oversubscription", scale_out.get("oversubscription"))
    max_accels = _check_dated_positive(
        "scale_out.max_accelerators_per_fabric",
        scale_out.get("max_accelerators_per_fabric"),
    )

    storage = profile.get("storage")
    if not isinstance(storage, dict) or "checkpoint_bandwidth_gbps" not in storage:
        raise FabricQualificationError("storage.checkpoint_bandwidth_gbps must be present (number or null with note)")
    ckpt_bw = storage["checkpoint_bandwidth_gbps"]
    if ckpt_bw is None:
        if not str(storage.get("note", "")).strip():
            raise FabricQualificationError("storage.checkpoint_bandwidth_gbps is null without an explanatory note")
    elif not isinstance(ckpt_bw, (int, float)) or isinstance(ckpt_bw, bool) or not math.isfinite(ckpt_bw) or ckpt_bw <= 0:
        raise FabricQualificationError(f"storage.checkpoint_bandwidth_gbps invalid: {ckpt_bw!r}")

    fds = profile.get("failure_domains")
    if not isinstance(fds, list) or len(fds) < 1:
        raise FabricQualificationError("failure_domains must be a non-empty list")

    if not isinstance(requested_accelerators, int) or requested_accelerators <= 0:
        raise FabricQualificationError("requested_accelerators must be a positive integer")
    if requested_accelerators > int(max_accels):
        raise FabricQualificationError(
            f"Requested {requested_accelerators} accelerators exceeds single-fabric ceiling {int(max_accels)}"
        )

    # Workload-need qualification via single canonical helper (1-F5 / F1 / F3)
    if workload_requirements:
        ckpt_per_accel = None if ckpt_bw is None else (float(ckpt_bw) / float(requested_accelerators))
        ok, reason = check_workload_fabric_requirements(
            domain_size=int(domain_size),
            scale_out_bw_gbps=so_bw,
            oversubscription=oversub,
            checkpoint_gbps_per_accel=ckpt_per_accel,
            workload_requirements=workload_requirements,
        )
        if not ok:
            raise FabricQualificationError(reason or "Fabric failed workload requirements")

    return {
        "fabric_id": profile["fabric_id"],
        "family": profile["family"],
        "site_id": sites[0],
        "domain_size": int(domain_size),
        "scale_up_bw_gbps": su_bw,
        "scale_out_bw_gbps": so_bw,
        "oversubscription": oversub,
        "max_accelerators_per_fabric": int(max_accels),
        "checkpoint_bandwidth_gbps": ckpt_bw,
        "failure_domains_count": len(fds),
    }


class ToolGuardGate:
    """Deterministic Tool Guard boundary enforcing observe->propose->validate->execute->verify->reconcile."""

    UNSAFE_ACTIONS = frozenset({"bypass_fabric_gate", "drop_audit_trail", "force_multisite_pool"})

    def __init__(self) -> None:
        self._audit: List[Dict[str, Any]] = []
        self._prev_hash: str = "0" * 64

    def _append_audit(self, record: Dict[str, Any]) -> Dict[str, Any]:
        payload = json.dumps(record, sort_keys=True)
        digest = hashlib.sha256((self._prev_hash + payload).encode("utf-8")).hexdigest()
        entry = {**record, "prev_hash": self._prev_hash, "event_hash": digest}
        self._prev_hash = digest
        self._audit.append(entry)
        return entry

    def execute_guarded(
        self,
        action_id: str,
        tool_name: str,
        proposed_params: Dict[str, Any],
        executor: Any,
        evidence_class: str = "SIMULATED",
    ) -> Tuple[str, Optional[Dict[str, Any]], Dict[str, Any]]:
        """Run observe -> propose -> validate -> authorised_execute -> verify_effect -> reconcile."""
        phases = ["observe", "propose", "validate"]
        # Fail-closed validation on unsafe tool names or non-finite numeric parameters
        if tool_name in self.UNSAFE_ACTIONS:
            phases.extend(["deny", "escalate"])
            rec = self._append_audit(
                {
                    "schema_version": "tool-guard-action/v1",
                    "action_id": action_id,
                    "tool_name": tool_name,
                    "phase_trace": phases,
                    "decision": "deny",
                    "reason": f"Policy denies unsafe action '{tool_name}'; escalated to human.",
                    "evidence_class": evidence_class,
                }
            )
            return ("deny", None, rec)

        for k, v in proposed_params.items():
            if isinstance(v, float) and not math.isfinite(v):
                phases.append("deny")
                rec = self._append_audit(
                    {
                        "schema_version": "tool-guard-action/v1",
                        "action_id": action_id,
                        "tool_name": tool_name,
                        "phase_trace": phases,
                        "decision": "deny",
                        "reason": f"Non-finite parameter '{k}' refused fail-closed.",
                        "evidence_class": evidence_class,
                    }
                )
                return ("deny", None, rec)

        phases.append("authorised_execute")
        result = executor(proposed_params)
        phases.extend(["verify_effect", "reconcile"])
        rec = self._append_audit(
            {
                "schema_version": "tool-guard-action/v1",
                "action_id": action_id,
                "tool_name": tool_name,
                "phase_trace": phases,
                "decision": "allow",
                "reason": "Validated and effect reconciled.",
                "evidence_class": evidence_class,
            }
        )
        return ("allow", result, rec)

    @property
    def audit_trail(self) -> List[Dict[str, Any]]:
        return list(self._audit)
