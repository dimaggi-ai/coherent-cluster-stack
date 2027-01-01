"""M13 verification tests: cryptographic Merkle lineage DAG, evidence-class lattice, Dataset BOM & MCP tools."""

from __future__ import annotations

import json
import pathlib
import tempfile
import unittest

from coherent_cluster_stack.contracts import validate_schemas_on_disk
from coherent_cluster_stack.m13_data_posture import (
    DataPostureError,
    StageLineageDAG,
    audit_component_and_docker_boms,
    audit_repo_data_posture,
    build_pipeline_lineage_dag,
    canonical_sha256,
    compute_effective_evidence_class,
    handle_m13_mcp_request,
    validate_dataset_bom,
)
from coherent_cluster_stack.pipeline import (
    build_j1_qualified_request,
    build_j2_unqualified_request,
    build_j3_multisite_request,
    run_stack_pipeline,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


class TestM13DataPosture(unittest.TestCase):
    def test_new_v1_schemas_validate_on_disk(self) -> None:
        schemas = validate_schemas_on_disk()
        self.assertIn("lineage_dag.v1.schema.json", schemas)
        self.assertIn("dataset_manifest.v1.schema.json", schemas)
        self.assertGreaterEqual(len(schemas), 6)

    def test_canonical_sha256_is_deterministic_and_rejects_nan(self) -> None:
        h1 = canonical_sha256({"b": 2, "a": 1})
        h2 = canonical_sha256({"a": 1, "b": 2})
        self.assertEqual(h1, h2)
        self.assertEqual(len(h1), 64)
        with self.assertRaises(DataPostureError):
            canonical_sha256({"bad": float("nan")})

    def test_evidence_lattice_weakest_link_and_refuses_production_qualified(self) -> None:
        self.assertEqual(compute_effective_evidence_class(["MEASURED", "SIMULATED"]), "SIMULATED")
        self.assertEqual(compute_effective_evidence_class(["MEASURED", "ASSUMPTION"]), "ASSUMPTION")
        self.assertEqual(compute_effective_evidence_class(["EXTERNAL", "SIMULATED"]), "SIMULATED")
        self.assertEqual(compute_effective_evidence_class(["EXTERNAL"]), "EXTERNAL")
        with self.assertRaises(DataPostureError):
            compute_effective_evidence_class(["PRODUCTION_QUALIFIED"])
        with self.assertRaises(DataPostureError):
            compute_effective_evidence_class([])

    def test_pipeline_j1_j2_j3_attach_verified_merkle_lineage(self) -> None:
        for builder, expected_outcome, expected_min_nodes in (
            (build_j1_qualified_request, "approved", 14),
            (build_j2_unqualified_request, "refused", 7),
            (build_j3_multisite_request, "refused", 7),
        ):
            req = builder()
            rep = run_stack_pipeline(req)
            self.assertEqual(rep["outcome"], expected_outcome)
            self.assertIn("lineage", rep)
            self.assertTrue(rep["lineage"]["integrity_verified"])
            self.assertEqual(rep["lineage"]["schema_version"], "lineage-dag/v1")
            self.assertEqual(len(rep["lineage"]["root_hash"]), 64)
            self.assertGreaterEqual(rep["lineage"]["node_count"], expected_min_nodes)

            # Re-running produces identical deterministic Merkle root_hash
            rep2 = run_stack_pipeline(req)
            self.assertEqual(rep["lineage"]["root_hash"], rep2["lineage"]["root_hash"])

            # Full DAG rebuild matches report summary and passes SQLite parity
            dag = build_pipeline_lineage_dag(req, rep, reference_date="2027-01-01")
            self.assertEqual(dag.root_hash(), rep["lineage"]["root_hash"])
            ancestors = dag.trace_ancestors("output_decision_report")
            self.assertIn("input_request", ancestors)
            self.assertIn("input_fabric_profile", ancestors)
            self.assertIn("input_workload_requirements", ancestors)
            descendants = dag.trace_descendants("input_fabric_profile")
            self.assertIn("output_decision_report", descendants)
            parity = dag.export_sqlite_audit(":memory:")
            self.assertTrue(parity["parity_ok"])
            self.assertEqual(parity["sql_temporal_violations"], 0)

    def test_tamper_detection_catches_mutated_payload_or_evidence_label(self) -> None:
        req = build_j1_qualified_request()
        rep = run_stack_pipeline(req)
        dag = build_pipeline_lineage_dag(req, rep)

        # Tamper with a node's payload digest
        dag.get_node("stage_02_fabric_qualification").payload_sha256 = "0" * 64
        with self.assertRaisesRegex(DataPostureError, "Tamper detected"):
            dag.verify_integrity()

        # Tamper with evidence_class on a fresh DAG
        dag2 = build_pipeline_lineage_dag(req, rep)
        dag2.get_node("stage_00_demand").evidence_class = "MEASURED"
        with self.assertRaisesRegex(DataPostureError, "Tamper detected"):
            dag2.verify_integrity()

    def test_temporal_leakage_and_future_date_fail_closed(self) -> None:
        dag = StageLineageDAG("dag-temporal-test", as_of="2026-12-12")
        dag.add_node(
            node_id="parent_future",
            stage="demand",
            artifact_type="forecast",
            as_of="2026-12-20",
            evidence_class="SIMULATED",
            payload={"x": 1},
            provenance="test",
        )
        dag.add_node(
            node_id="child_past",
            stage="decision_report",
            artifact_type="report",
            as_of="2026-12-10",
            evidence_class="SIMULATED",
            payload={"y": 2},
            provenance="test",
            parent_ids=("parent_future",),
        )
        with self.assertRaisesRegex(DataPostureError, "Temporal leakage"):
            dag.verify_integrity()

        # Future date relative to reference_date fails closed
        dag_ok = StageLineageDAG("dag-ref-test", as_of="2026-12-20")
        dag_ok.add_node(
            node_id="n1",
            stage="demand",
            artifact_type="forecast",
            as_of="2026-12-20",
            evidence_class="SIMULATED",
            payload={"x": 1},
            provenance="test",
        )
        with self.assertRaisesRegex(DataPostureError, "Future-date leakage"):
            dag_ok.verify_integrity(reference_date="2026-12-12")

    def test_cycle_detection_fails_closed(self) -> None:
        dag = StageLineageDAG("dag-cycle", as_of="2026-12-12")
        dag.add_node(
            node_id="a",
            stage="s1",
            artifact_type="t1",
            as_of="2026-12-12",
            evidence_class="SIMULATED",
            payload={"a": 1},
            provenance="test",
        )
        dag.add_node(
            node_id="b",
            stage="s2",
            artifact_type="t2",
            as_of="2026-12-12",
            evidence_class="SIMULATED",
            payload={"b": 2},
            provenance="test",
            parent_ids=("a",),
        )
        dag.add_edge("b", "a", relation="feeds")
        with self.assertRaisesRegex(DataPostureError, "directed cycle"):
            dag.verify_integrity()

    def test_mixed_evidence_laundering_blocked_unless_explicit_receipt_and_override(self) -> None:
        receipt = {
            "source": "synthetic-bench-probe",
            "as_of": "2026-12-12",
            "cluster_id": "fab-h200-site-a",
            "run_id": "run-001",
        }
        # 1. Silent laundering (SIMULATED -> MEASURED without override_reason) MUST fail closed
        dag_launder = StageLineageDAG("dag-launder", as_of="2026-12-12")
        dag_launder.add_node(
            node_id="upstream_sim",
            stage="demand",
            artifact_type="forecast",
            as_of="2026-12-12",
            evidence_class="SIMULATED",
            payload={"gpus": 512},
            provenance="sim",
        )
        dag_launder.add_node(
            node_id="downstream_measured",
            stage="serving",
            artifact_type="bench",
            as_of="2026-12-12",
            evidence_class="MEASURED",
            payload={"tpm": 1200000},
            provenance="probe",
            parent_ids=("upstream_sim",),
            measurement_receipt=receipt,
        )
        with self.assertRaisesRegex(DataPostureError, "Mixed-evidence laundering blocked"):
            dag_launder.verify_integrity()

        # 2. Explicit receipt + override_reason passes verification AND keeps effective class SIMULATED + flags override
        dag_explicit = StageLineageDAG("dag-explicit-override", as_of="2026-12-12")
        dag_explicit.add_node(
            node_id="upstream_sim",
            stage="demand",
            artifact_type="forecast",
            as_of="2026-12-12",
            evidence_class="SIMULATED",
            payload={"gpus": 512},
            provenance="sim",
        )
        dag_explicit.add_node(
            node_id="downstream_measured",
            stage="serving",
            artifact_type="bench",
            as_of="2026-12-12",
            evidence_class="MEASURED",
            payload={"tpm": 1200000},
            provenance="probe",
            parent_ids=("upstream_sim",),
            measurement_receipt=receipt,
            override_reason="Direct cluster telemetry measured on target fabric; demand input remains SIMULATED",
        )
        res = dag_explicit.verify_integrity()
        self.assertTrue(res["integrity_verified"])
        self.assertEqual(res["effective_evidence_class"], "SIMULATED")
        self.assertEqual(len(res["mixed_evidence_overrides"]), 1)

    def test_dataset_bom_validation_and_prohibited_file_scanner(self) -> None:
        check = validate_dataset_bom(
            REPO_ROOT / "bom" / "datasets.lock.json",
            repo_root=REPO_ROOT,
            reference_date="2027-01-01",
        )
        self.assertTrue(check["valid"])
        self.assertGreaterEqual(check["dataset_count"], 8)
        self.assertEqual(check["prohibited_file_hits"], 0)

        # Negative test: prohibited dataset file committed inside a temp repo fails closed
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = pathlib.Path(tmp)
            (tmp_root / "bom").mkdir()
            bom_copy = tmp_root / "bom" / "datasets.lock.json"
            bom_copy.write_text((REPO_ROOT / "bom" / "datasets.lock.json").read_text(encoding="utf-8"), encoding="utf-8")
            (tmp_root / "data").mkdir()
            (tmp_root / "data" / "titangpulife_sample.csv").write_text("x,y\n1,2\n", encoding="utf-8")
            with self.assertRaisesRegex(DataPostureError, "Prohibited dataset files"):
                validate_dataset_bom(bom_copy, repo_root=tmp_root, reference_date="2027-01-01")

    def test_component_bom_audit_reports_100pct_pinned_and_full_audit_passes(self) -> None:
        bom_audit = audit_component_and_docker_boms(REPO_ROOT, reference_date="2027-01-01")
        self.assertGreaterEqual(bom_audit["components_total"], 12)
        self.assertEqual(bom_audit["components_pin_ratio"], 1.0)
        self.assertEqual(bom_audit["floating_refs"], [])
        self.assertEqual(bom_audit["docker_total"], bom_audit["docker_pinned_40hex"])

        full = audit_repo_data_posture(REPO_ROOT, reference_date="2027-01-01")
        self.assertTrue(full["passed"])
        self.assertEqual(full["recommendations"], [])
        self.assertTrue(full["lineage_journeys"]["J1"]["report_lineage_matches_dag"])
        self.assertTrue(full["lineage_journeys"]["J2"]["sqlite_parity_ok"])
        self.assertTrue(full["lineage_journeys"]["J3"]["integrity_verified"])

    def test_m13_mcp_tools_list_is_deepcopy_and_calls_succeed(self) -> None:
        listed = handle_m13_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tools = listed["result"]["tools"]
        self.assertEqual(len(tools), 2)
        tools[0]["name"] = "mutated_name"
        listed_again = handle_m13_mcp_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(listed_again["result"]["tools"][0]["name"], "audit_data_posture")

        audit_resp = handle_m13_mcp_request(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "audit_data_posture", "arguments": {}}}
        )
        self.assertTrue(audit_resp["result"]["content"][0]["json"]["passed"])

        lin_resp = handle_m13_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "verify_pipeline_lineage", "arguments": {"journey": "j1"}},
            }
        )
        body = lin_resp["result"]["content"][0]["json"]
        self.assertTrue(body["lineage_dag"]["integrity_verified"])
        self.assertTrue(body["sqlite_parity"]["parity_ok"])


if __name__ == "__main__":
    unittest.main()
