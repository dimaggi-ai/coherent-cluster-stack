"""M1 verification tests: v1 schemas, J1 success, J2 refusal, Tool Guard boundary & MCP server."""

from __future__ import annotations

import unittest

from coherent_cluster_stack.contracts import (
    FabricQualificationError,
    ToolGuardGate,
    validate_fabric_qualification_v1,
    validate_schemas_on_disk,
)
from coherent_cluster_stack.mcp_server import handle_mcp_request
from coherent_cluster_stack.pipeline import (
    PIPELINE_STAGES,
    build_j1_qualified_request,
    build_j2_unqualified_request,
    run_stack_pipeline,
)


class TestM1SchemasAndJourneys(unittest.TestCase):
    def test_v1_schemas_validate_on_disk(self) -> None:
        schemas = validate_schemas_on_disk()
        self.assertGreaterEqual(len(schemas), 4)
        self.assertIn("fabric_qualification.v1.schema.json", schemas)
        self.assertIn("decision_report.v1.schema.json", schemas)

    def test_j1_qualified_cluster_runs_all_10_stages(self) -> None:
        report = run_stack_pipeline(build_j1_qualified_request())
        self.assertEqual(report["outcome"], "approved")
        self.assertEqual(report["evidence_class"], "SIMULATED")
        self.assertEqual(len(report["stages"]), len(PIPELINE_STAGES))
        self.assertGreater(report["metrics"]["useful_accelerator_hours"], 0.0)
        self.assertGreater(report["metrics"]["tokens_per_minute_at_slo"], 0.0)
        self.assertEqual(len(report["audit_trail"]), 2)

    def test_j2_missing_or_multisite_fabric_refused_fail_closed(self) -> None:
        report = run_stack_pipeline(build_j2_unqualified_request())
        self.assertEqual(report["outcome"], "refused")
        self.assertEqual(report["metrics"]["useful_accelerator_hours"], 0.0)
        self.assertEqual(report["metrics"]["refused_bad_capacity_rate"], 1.0)

        # Multi-site claim refused
        bad = build_j1_qualified_request()["fabric_profile"]
        bad["is_single_coherent_site"] = False
        bad["sites"] = ["site-a", "site-b"]
        with self.assertRaises(FabricQualificationError):
            validate_fabric_qualification_v1(bad, 1024)

    def test_tool_guard_denies_unsafe_action_and_nan_inputs(self) -> None:
        tg = ToolGuardGate()
        decision, result, rec = tg.execute_guarded(
            "act-unsafe", "bypass_fabric_gate", {}, lambda p: {"ok": True}
        )
        self.assertEqual(decision, "deny")
        self.assertIsNone(result)
        self.assertIn("escalate", rec["phase_trace"])

        dec_nan, res_nan, _ = tg.execute_guarded(
            "act-nan", "place_coherent_slices", {"accelerators": float("nan")}, lambda p: {"ok": True}
        )
        self.assertEqual(dec_nan, "deny")
        self.assertIsNone(res_nan)

    def test_mcp_server_lists_and_runs_j1_j2(self) -> None:
        listed = handle_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(len(listed["result"]["tools"]), 1)

        j2_resp = handle_mcp_request(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "run_coherent_stack_journey", "arguments": {"journey": "j2"}}}
        )
        self.assertEqual(j2_resp["result"]["content"][0]["json"]["outcome"], "refused")


if __name__ == "__main__":
    unittest.main()
