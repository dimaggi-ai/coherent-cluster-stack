"""M7 typed infrastructure stage adapter tests (SDC burn-in, energized-shell power, thermal goodput)."""

from __future__ import annotations

import copy
import json
import unittest

from coherent_cluster_stack.contracts import ToolGuardGate
from coherent_cluster_stack.m7_infra_stage_adapters import (
    AS_OF_M7,
    BOM_PATH,
    build_m7_default_request,
    handle_m7_mcp_request,
    run_energized_shell_stage,
    run_m7_infra_stages,
    run_sdc_burnin_stage,
    run_thermal_goodput_stage,
)
from coherent_cluster_stack.pipeline import build_j2_unqualified_request


class TestM7InfraStageAdapters(unittest.TestCase):
    def test_m7_end_to_end_qualified_coherent_cluster(self) -> None:
        report = run_m7_infra_stages(build_m7_default_request(), as_of=AS_OF_M7)
        self.assertEqual(report["schema_version"], "m7-infra-stages/v1")
        self.assertEqual(report["evidence_class"], "SIMULATED")
        self.assertEqual(report["overall_status"], "ok")
        self.assertEqual(len(report["stages"]), 3)
        self.assertGreaterEqual(report["audit_chain_length"], 1)
        # Strict JSON serialization (no NaN or Infinity)
        encoded = json.dumps(report, allow_nan=False)
        self.assertIn("stage-envelope/v1", encoded)

        # BOM pins point to full 40-hex hardened component SHAs
        bom = json.loads(BOM_PATH.read_text(encoding="utf-8"))
        by_name = {c["name"]: c for c in bom["public_components"]}
        for comp in ("ai-cluster-chaos-fidelity", "compute-power-placement", "cooling-pue-ladder"):
            self.assertEqual(len(by_name[comp]["ref"]), 40, msg=by_name[comp])

        for stage in report["stages"]:
            self.assertEqual(stage["schema_version"], "stage-envelope/v1")
            self.assertEqual(stage["status"], "ok")
            self.assertEqual(stage["evidence_class"], "SIMULATED")
            self.assertEqual(stage["as_of"], AS_OF_M7)
            self.assertIn(
                stage["payload"]["binding_mode"],
                ("live_component_module", "contract_stub_component_unmounted"),
            )

    def test_m7_refuses_multisite_and_workload_mismatch_fail_closed(self) -> None:
        # Multi-site inventory MUST be refused across ALL 3 stages before calling component math
        ms_req = build_m7_default_request()
        ms_req["fabric_profile"]["is_single_coherent_site"] = False
        ms_req["fabric_profile"]["sites"] = ["site-a", "site-b"]
        ms_report = run_m7_infra_stages(ms_req, as_of=AS_OF_M7)
        self.assertEqual(ms_report["overall_status"], "refused")
        for s in ms_report["stages"]:
            self.assertEqual(s["status"], "refused")
            self.assertEqual(s["payload"]["binding_mode"], "refused_before_component_call")
            self.assertTrue(s["refusal_reason"])

        # Workload mismatch (J2 2-way PCIe vs TP=8) MUST be refused across ALL 3 stages
        j2_req = {**build_m7_default_request(), **build_j2_unqualified_request()}
        j2_report = run_m7_infra_stages(j2_req, as_of=AS_OF_M7)
        self.assertEqual(j2_report["overall_status"], "refused")
        for s in j2_report["stages"]:
            self.assertEqual(s["status"], "refused")

    def test_m7_sdc_tool_guard_refuses_gang_breaking_drain_and_escalates_large_pnl(self) -> None:
        # Breaking min_gang triggers forbidden `drain_active_training` -> ToolGuard refuses!
        bad_gang = build_m7_default_request()
        bad_gang["sdc_chaos"]["suspect_accelerators"] = 40
        bad_gang["sdc_chaos"]["min_gang_accelerators"] = 1000  # 1024 - 40 = 984 < 1000
        res_refused = run_sdc_burnin_stage(bad_gang, gate=ToolGuardGate(), as_of=AS_OF_M7)
        self.assertEqual(res_refused["status"], "refused")
        self.assertIn("drain_active_training", res_refused["refusal_reason"])

        # Large P&L impact above autonomous limit ($25k) escalates to dimaggi-cto
        big_pnl = build_m7_default_request()
        big_pnl["sdc_chaos"]["estimated_pnl_impact_usd"] = 120_000.0
        res_esc = run_sdc_burnin_stage(big_pnl, gate=ToolGuardGate(), as_of=AS_OF_M7)
        self.assertEqual(res_esc["status"], "escalated")
        self.assertTrue(res_esc["payload"]["tool_guard_decision"]["requires_human_approval"])

    def test_m7_strict_input_guards_bool_dates_and_bounds(self) -> None:
        # String "false" for btm_enabled MUST fail closed
        req_str_bool = build_m7_default_request()
        req_str_bool["energized_shell"]["btm_enabled"] = "false"
        with self.assertRaises(ValueError):
            run_energized_shell_stage(req_str_bool, as_of=AS_OF_M7)

        # String "false" for cdu_pump_failover MUST fail closed
        req_cdu_str = build_m7_default_request()
        req_cdu_str["thermal_goodput"]["cdu_pump_failover"] = "false"
        with self.assertRaises(ValueError):
            run_thermal_goodput_stage(req_cdu_str, as_of=AS_OF_M7)

        # Non-canonical ISO week date MUST fail closed
        with self.assertRaises(ValueError):
            run_m7_infra_stages(build_m7_default_request(), as_of="2026-W52-6")

        # Subnormal/extreme rack_it_kw MUST fail closed
        req_tiny = build_m7_default_request()
        req_tiny["thermal_goodput"]["rack_it_kw"] = 1e-309
        with self.assertRaises(ValueError):
            run_thermal_goodput_stage(req_tiny, as_of=AS_OF_M7)

    def test_m7_thermal_air_no_cdu_penalty_and_hot_rack_refusal(self) -> None:
        # Air cooling has no CDU loop: cdu_pump_failover=True must NOT apply CDU penalty!
        req_air = build_m7_default_request()
        req_air["thermal_goodput"].update({
            "tier_id": "air",
            "accelerators_per_rack": 16,
            "rack_it_kw": 30.0,
            "hottest_rack_it_kw": 30.0,
            "ambient_excursion_c": 0.0,
            "cdu_pump_failover": True,
            "min_goodput_floor": 0.85,
        })
        air_res = run_thermal_goodput_stage(req_air, as_of=AS_OF_M7)
        self.assertEqual(air_res["status"], "ok")
        self.assertFalse(air_res["payload"]["cdu_failover_applied"])

        # Extreme hot rack above derated 1.35x cutoff MUST refuse
        req_hot = copy.deepcopy(build_m7_default_request())
        req_hot["thermal_goodput"]["hottest_rack_it_kw"] = 190.0
        req_hot["thermal_goodput"]["ambient_excursion_c"] = 15.0
        hot_res = run_thermal_goodput_stage(req_hot, as_of=AS_OF_M7)
        self.assertEqual(hot_res["status"], "refused")

    def test_m7_mcp_tool_lists_and_executes(self) -> None:
        listed = handle_m7_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = [t["name"] for t in listed["result"]["tools"]]
        self.assertIn("run_m7_infra_stages", names)

        called = handle_m7_mcp_request({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "run_m7_infra_stages", "arguments": {"as_of": AS_OF_M7, "tier_id": "dtc_liquid"}},
        })
        payload = called["result"]["content"][0]["json"]
        self.assertEqual(payload["overall_status"], "ok")
        self.assertTrue(payload["audit_chain_valid"])
        self.assertEqual(len(payload["stages"]), 3)


if __name__ == "__main__":
    unittest.main()
