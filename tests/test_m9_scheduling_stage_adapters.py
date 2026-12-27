"""M9 typed scheduling & contiguous placement stage adapter tests (Astra-hardened)."""

from __future__ import annotations

import copy
import json
import unittest
from unittest.mock import patch

from coherent_cluster_stack import m9_scheduling_stage_adapters as m9
from coherent_cluster_stack.contracts import ToolGuardGate
from coherent_cluster_stack.m9_scheduling_stage_adapters import (
    AS_OF_M9,
    BOM_PATH,
    build_m9_default_request,
    handle_m9_mcp_request,
    run_gang_fragmentation_stage,
    run_m9_scheduling_stages,
    run_pd_disaggregation_stage,
)
from coherent_cluster_stack.pipeline import build_j2_unqualified_request


class TestM9SchedulingStageAdapters(unittest.TestCase):
    def assert_no_economics(self, report) -> None:
        self.assertFalse(report["economics_complete"])
        pd_p, gf_p = (s["payload"] for s in report["stages"])
        self.assertTrue(pd_p["economics_unavailable_reason"])
        self.assertTrue(gf_p["economics_unavailable_reason"])
        self.assertIsNone(pd_p["cost_per_million_useful_tokens_usd"])
        self.assertIsNone(pd_p["tokens_per_minute_at_slo"])
        self.assertIsNone(gf_p["cost_per_useful_accelerator_hour_usd"])
        self.assertIsNone(gf_p["useful_accelerator_hours"])
        json.dumps(report, allow_nan=False)

    def test_m9_bom_pins_cover_all_seven_hardened_components(self) -> None:
        bom = json.loads(BOM_PATH.read_text(encoding="utf-8"))
        by_name = {c["name"]: c for c in bom["public_components"]}
        for comp in (
            "ai-cluster-chaos-fidelity",
            "compute-power-placement",
            "cooling-pue-ladder",
            "network-vs-more-gpus",
            "optical-circuit-intent",
            "scheduler-vs-more-gpus",
            "slice-packer-torus",
        ):
            self.assertEqual(len(by_name[comp]["ref"]), 40, msg=by_name[comp])

    def test_m9_unmounted_preview_withholds_economics_without_fabricating_quotes(self) -> None:
        with patch.object(m9, "_try_import_component", return_value=None):
            report = run_m9_scheduling_stages(build_m9_default_request(), as_of=AS_OF_M9)
            self.assertEqual(report["schema_version"], "m9-scheduling-stages/v1")
            self.assertEqual(report["overall_status"], "ok")
            self.assertTrue(report["audit_chain_valid"])
            self.assert_no_economics(report)
            for stage in report["stages"]:
                self.assertEqual(stage["payload"]["binding_mode"], "contract_stub_component_unmounted")
                self.assertEqual(stage["payload"]["economics_unavailable_reason"], "component_unmounted")

    def test_m9_end_to_end_live_or_preview_contract(self) -> None:
        report = run_m9_scheduling_stages(build_m9_default_request(), as_of=AS_OF_M9)
        self.assertEqual(report["overall_status"], "ok")
        self.assertEqual(report["evidence_class"], "SIMULATED")
        self.assertEqual(len(report["stages"]), 2)
        json.dumps(report, allow_nan=False)
        pd_p, gf_p = (s["payload"] for s in report["stages"])
        if pd_p["binding_mode"] == "live_component_module":
            self.assertTrue(pd_p["coherent_fabric_qualified"])
            self.assertGreater(pd_p["tokens_per_minute_at_slo"], 0.0)
            self.assertIsNotNone(pd_p["cost_per_million_useful_tokens_usd"])
        else:
            self.assertIsNone(pd_p["cost_per_million_useful_tokens_usd"])
        if gf_p["binding_mode"] == "live_component_module":
            self.assertTrue(gf_p["coherent_cluster_admitted"])
            self.assertGreater(gf_p["useful_accelerator_hours"], 0.0)
            b = gf_p["capacity_buckets"]
            self.assertEqual(
                b["installed"],
                b["placed_training"] + b["placed_backfill"] + b["topology_fragmented_stranded"] + b["warm_reserve"] + b["unavailable"],
            )
        else:
            self.assertIsNone(gf_p["useful_accelerator_hours"])

    def test_m9_refuses_multisite_mismatched_site_and_j2_workload(self) -> None:
        ms_req = build_m9_default_request()
        ms_req["fabric_profile"]["is_single_coherent_site"] = False
        ms_req["fabric_profile"]["sites"] = ["site-a", "site-b"]
        ms_report = run_m9_scheduling_stages(ms_req, as_of=AS_OF_M9)
        self.assertEqual(ms_report["overall_status"], "refused")
        self.assert_no_economics(ms_report)

        wrong_site = build_m9_default_request()
        wrong_site["site_id"] = "site-z"
        ws_report = run_m9_scheduling_stages(wrong_site, as_of=AS_OF_M9)
        self.assertEqual(ws_report["overall_status"], "refused")

        j2_req = {**build_m9_default_request(), **build_j2_unqualified_request()}
        j2_req["site_id"] = "site-1"
        j2_report = run_m9_scheduling_stages(j2_req, as_of=AS_OF_M9)
        self.assertEqual(j2_report["overall_status"], "refused")

    def test_m9_tool_guard_refuses_non_preemptible_eviction_and_masks_joint_quotes(self) -> None:
        evict = build_m9_default_request()
        evict["gang_fragmentation"]["allow_non_preemptible_eviction"] = True
        rep = run_m9_scheduling_stages(evict, gate=ToolGuardGate(), as_of=AS_OF_M9)
        self.assertEqual(rep["overall_status"], "refused")
        self.assertIn("drain_active_training", rep["stages"][1]["refusal_reason"])
        # Joint report masks actionable quotes on ALL stages when refused!
        self.assert_no_economics(rep)

        big_pnl = build_m9_default_request()
        big_pnl["gang_fragmentation"]["estimated_pnl_impact_usd"] = 95_000.0
        esc = run_m9_scheduling_stages(big_pnl, gate=ToolGuardGate(), as_of=AS_OF_M9)
        self.assertEqual(esc["overall_status"], "escalated")
        self.assertTrue(esc["stages"][1]["payload"]["tool_guard_decision"]["requires_human_approval"])
        self.assert_no_economics(esc)

    def test_m9_strict_bool_date_and_dimension_guards(self) -> None:
        bad_bool = copy.deepcopy(build_m9_default_request())
        bad_bool["pd_disaggregation"]["enable_disaggregation"] = "false"
        with self.assertRaises(ValueError):
            run_pd_disaggregation_stage(bad_bool, as_of=AS_OF_M9)

        bad_evict = copy.deepcopy(build_m9_default_request())
        bad_evict["gang_fragmentation"]["allow_non_preemptible_eviction"] = "false"
        with self.assertRaises(ValueError):
            run_gang_fragmentation_stage(bad_evict, as_of=AS_OF_M9)

        bad_dims = copy.deepcopy(build_m9_default_request())
        bad_dims["gang_fragmentation"]["torus_dims"] = [3, 3]  # 9 * 8 != 64
        with self.assertRaises(ValueError):
            run_gang_fragmentation_stage(bad_dims, as_of=AS_OF_M9)

        with self.assertRaises(ValueError):
            run_m9_scheduling_stages(build_m9_default_request(), as_of="2026-W52-7")

    def test_m9_mcp_tool_lists_and_executes(self) -> None:
        listed = handle_m9_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = [t["name"] for t in listed["result"]["tools"]]
        self.assertIn("run_m9_scheduling_stages", names)

        called = handle_m9_mcp_request({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "run_m9_scheduling_stages",
                "arguments": {
                    "as_of": AS_OF_M9,
                    "mode": "intra_site_disaggregated_pd",
                    "policy": "preemptive_elastic_backfill",
                },
            },
        })
        payload = called["result"]["content"][0]["json"]
        self.assertEqual(payload["overall_status"], "ok")
        self.assertTrue(payload["audit_chain_valid"])
        self.assertEqual(len(payload["stages"]), 2)


if __name__ == "__main__":
    unittest.main()
