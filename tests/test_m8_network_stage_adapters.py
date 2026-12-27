"""M8 typed network & optical failover stage adapter tests."""

from __future__ import annotations

import copy
import json
import unittest
from unittest.mock import patch

from coherent_cluster_stack import m8_network_stage_adapters as m8
from coherent_cluster_stack.contracts import ToolGuardGate
from coherent_cluster_stack.m8_network_stage_adapters import (
    AS_OF_M8,
    BOM_PATH,
    build_m8_default_request,
    handle_m8_mcp_request,
    run_fabric_cost_per_bit_stage,
    run_m8_network_stages,
    run_optical_failover_stage,
)
from coherent_cluster_stack.pipeline import build_j2_unqualified_request


class TestM8NetworkStageAdapters(unittest.TestCase):
    def assert_no_economics(self, report) -> None:
        self.assertFalse(report["economics_complete"])
        fabric, optical = (s["payload"] for s in report["stages"])
        for p in (fabric, optical):
            self.assertTrue(p["economics_unavailable_reason"])
            self.assertIsNone(p["cost_per_useful_accelerator_hour_usd"])
        for key in ("effective_goodput_ratio", "useful_accelerator_hours", "useful_petabits_delivered",
                    "cost_per_useful_petabit_usd", "network_power_mw", "equivalent_extra_raw_gpus_to_match_nonblocking"):
            self.assertIsNone(fabric[key], key)
        for key in ("avoids_collective_timeout", "saved_useful_accel_hours_per_fault",
                    "annualized_goodput_gain_pp", "payback_months"):
            self.assertIsNone(optical[key], key)
        self.assertTrue(optical["payback_unavailable_reason"])
        json.dumps(report, allow_nan=False)

    def test_standalone_previews_validate_without_inventing_economics(self) -> None:
        with patch.object(m8, "_try_import_component", return_value=None):
            for spares in (0, 3, 4, 16):
                with self.subTest(spares=spares):
                    req = build_m8_default_request()
                    req["optical_failover"]["spare_radix_ports"] = spares
                    report = run_m8_network_stages(req)
                    self.assertEqual(report["overall_status"], "ok")
                    self.assertTrue(report["audit_chain_valid"])
                    self.assertEqual(report["audit_chain_length"], 1)
                    self.assert_no_economics(report)
                    for stage in report["stages"]:
                        self.assertEqual(stage["status"], "ok")
                        self.assertEqual(stage["payload"]["economics_unavailable_reason"], "component_unmounted")
                    self.assertFalse(report["stages"][0]["payload"]["coherent_fabric_qualified"])
                    self.assertFalse(report["stages"][1]["payload"]["coherent_cluster_admitted"])

    def test_preview_digests_bind_inventory_fabric_and_workload(self) -> None:
        def digests(req):
            with patch.object(m8, "_try_import_component", return_value=None):
                report = run_m8_network_stages(req)
            self.assertEqual(report["overall_status"], "ok")
            return [s["payload"]["input_digest"] for s in report["stages"]]

        req = build_m8_default_request()
        original = digests(req)
        self.assertEqual(original, digests(dict(reversed(list(req.items())))))
        changed = copy.deepcopy(req)
        changed["requested_accelerators"] *= 2
        bandwidth = copy.deepcopy(req)
        bandwidth["fabric_profile"]["scale_out"]["bandwidth_gbps_per_accelerator"]["value"] = 800
        demand = copy.deepcopy(req)
        demand["workload_requirements"]["min_checkpoint_gbps_per_accel"] = 2
        for scenario in (changed, bandwidth, demand):
            for old, new in zip(original, digests(scenario)):
                self.assertNotEqual(old, new)
        req["optical_failover"]["spare_radix_ports"] = 3
        fabric, optical = digests(req)
        self.assertEqual(fabric, original[0])
        self.assertNotEqual(optical, original[1])

    def test_admitted_component_losses_are_preserved(self) -> None:
        req = build_m8_default_request()
        req["optical_failover"]["spare_radix_ports"] = 3
        report = run_m8_network_stages(req)
        self.assertEqual(report["overall_status"], "ok")
        fabric, optical = (s["payload"] for s in report["stages"])
        if fabric["binding_mode"] == "live_component_module":
            self.assertAlmostEqual(fabric["cost_per_useful_petabit_usd"], 0.2773992104793169)
        if optical["binding_mode"] == "live_component_module":
            self.assertIsNone(optical["economics_unavailable_reason"])
            self.assertAlmostEqual(optical["saved_useful_accel_hours_per_fault"], -4.4056888888889265)
            self.assertAlmostEqual(optical["annualized_goodput_gain_pp"], -0.7806621420757165)
            self.assertEqual(optical["payback_unavailable_reason"], "non_positive_annual_savings")
            req["optical_failover"]["spare_radix_ports"] = 16
            restored = run_optical_failover_stage(req)["payload"]
            self.assertAlmostEqual(restored["payback_months"], 32.46786042572059)
            self.assertIsNone(restored["payback_unavailable_reason"])
        else:
            self.assertIsNone(optical["saved_useful_accel_hours_per_fault"])
        self.assertIsNone(optical["payback_months"])

    def test_optical_refusal_and_pending_approval_withhold_decision_metrics(self) -> None:
        for settings, status in (
            ({"switch_technology": "electrical_spine_baseline", "failed_links": 128}, "refused"),
            ({"insertion_loss_db": 5.1}, "refused"),
            ({"spare_radix_ports": 0, "failed_links": 16}, "refused"),
            ({"estimated_pnl_impact_usd": 85000}, "escalated"),
        ):
            with self.subTest(settings=settings):
                req = build_m8_default_request()
                req["optical_failover"].update(settings)
                report = run_m8_network_stages(req)
                self.assertEqual(report["overall_status"], status)
                self.assert_no_economics(report)
                optical = report["stages"][1]["payload"]
                self.assertFalse(optical["coherent_cluster_admitted"])
                self.assertFalse(optical["optical_envelope_admitted"])
                self.assertEqual(optical["economics_unavailable_reason"], f"stage_{status}")
                if status == "refused":
                    self.assertTrue(optical["refusal_reasons"])
                else:
                    self.assertTrue(optical["tool_guard_decision"]["requires_human_approval"])

    def test_cost_component_refusal_withholds_combined_quote(self) -> None:
        req = build_m8_default_request()
        req["fabric_profile"]["scale_up"]["bandwidth_gbps_per_accelerator_unidirectional"]["value"] = 100
        report = run_m8_network_stages(req)
        fabric, optical = report["stages"]
        if fabric["payload"]["binding_mode"] == "live_component_module":
            self.assertEqual(fabric["status"], "refused")
            self.assertEqual(report["overall_status"], "refused")
            self.assert_no_economics(report)
        else:
            self.assertIsNone(fabric["payload"]["cost_per_useful_petabit_usd"])
        self.assertEqual(optical["status"], "ok")

    def test_m8_end_to_end_qualified_coherent_cluster(self) -> None:
        report = run_m8_network_stages(build_m8_default_request(), as_of=AS_OF_M8)
        self.assertEqual(report["schema_version"], "m8-network-stages/v1")
        self.assertEqual(report["evidence_class"], "SIMULATED")
        self.assertEqual(report["overall_status"], "ok")
        self.assertEqual(len(report["stages"]), 2)
        self.assertEqual(
            report["economics_complete"],
            all(s["payload"]["binding_mode"] == "live_component_module" for s in report["stages"]),
        )
        self.assertTrue(report["audit_chain_valid"])
        self.assertGreaterEqual(report["audit_chain_length"], 1)
        encoded = json.dumps(report, allow_nan=False)
        self.assertIn("stage-envelope/v1", encoded)

        # BOM pins point to full 40-hex hardened Wave 2 SHAs
        bom = json.loads(BOM_PATH.read_text(encoding="utf-8"))
        by_name = {c["name"]: c for c in bom["public_components"]}
        for comp in ("network-vs-more-gpus", "optical-circuit-intent"):
            self.assertEqual(len(by_name[comp]["ref"]), 40, msg=by_name[comp])

        for stage in report["stages"]:
            self.assertEqual(stage["schema_version"], "stage-envelope/v1")
            self.assertEqual(stage["status"], "ok")
            self.assertEqual(stage["evidence_class"], "SIMULATED")
            self.assertEqual(stage["as_of"], AS_OF_M8)
            self.assertIn(
                stage["payload"]["binding_mode"],
                ("live_component_module", "contract_stub_component_unmounted"),
            )

    def test_m8_refuses_multisite_and_workload_mismatch_fail_closed(self) -> None:
        ms_req = build_m8_default_request()
        ms_req["fabric_profile"]["is_single_coherent_site"] = False
        ms_req["fabric_profile"]["sites"] = ["site-a", "site-b"]
        ms_report = run_m8_network_stages(ms_req, as_of=AS_OF_M8)
        self.assertEqual(ms_report["overall_status"], "refused")
        self.assert_no_economics(ms_report)
        self.assertEqual(ms_report["audit_chain_length"], 0)
        for s in ms_report["stages"]:
            self.assertEqual(s["status"], "refused")
            self.assertEqual(s["payload"]["binding_mode"], "refused_before_component_call")

        j2_req = {**build_m8_default_request(), **build_j2_unqualified_request()}
        j2_report = run_m8_network_stages(j2_req, as_of=AS_OF_M8)
        self.assertEqual(j2_report["overall_status"], "refused")
        for s in j2_report["stages"]:
            self.assertEqual(s["status"], "refused")

    def test_m8_optical_budget_and_tool_guard_refusal_and_escalation(self) -> None:
        # Exceeded optical link budget MUST be refused
        bad_opt = build_m8_default_request()
        bad_opt["optical_failover"]["insertion_loss_db"] = 7.0
        bad_opt["optical_failover"]["max_optical_budget_db"] = 4.5
        res_opt = run_optical_failover_stage(bad_opt, gate=ToolGuardGate(), as_of=AS_OF_M8)
        self.assertEqual(res_opt["status"], "refused")

        # Insufficient spare radix breaking min_gang triggers forbidden `drain_active_training` -> ToolGuard refuses
        bad_gang = build_m8_default_request()
        bad_gang["optical_failover"]["spare_radix_ports"] = 0
        bad_gang["optical_failover"]["failed_links"] = 16
        bad_gang["optical_failover"]["min_gang_accelerators"] = 1000
        res_gang = run_optical_failover_stage(bad_gang, gate=ToolGuardGate(), as_of=AS_OF_M8)
        self.assertEqual(res_gang["status"], "refused")
        self.assertIn("drain_active_training", res_gang["refusal_reason"])

        # Large P&L impact (> $25k) escalates cleanly to dimaggi-cto
        big_pnl = build_m8_default_request()
        big_pnl["optical_failover"]["estimated_pnl_impact_usd"] = 85_000.0
        res_esc = run_optical_failover_stage(big_pnl, gate=ToolGuardGate(), as_of=AS_OF_M8)
        self.assertEqual(res_esc["status"], "escalated")
        self.assertTrue(res_esc["payload"]["tool_guard_decision"]["requires_human_approval"])

    def test_m8_transport_pfc_inapplicable_to_infiniband_and_strict_guards(self) -> None:
        ib = build_m8_default_request()
        ib["fabric_cost_per_bit"]["fabric_transport"] = "infiniband_ndr"
        ib["fabric_cost_per_bit"]["cnp_ecn_tuned"] = False
        res_ib = run_fabric_cost_per_bit_stage(ib, as_of=AS_OF_M8)
        self.assertEqual(res_ib["status"], "ok")
        self.assertFalse(res_ib["payload"]["cnp_ecn_tuning_applicable"])

        # String "false" for strict bool flags MUST fail closed
        bad_bool = copy.deepcopy(build_m8_default_request())
        bad_bool["fabric_cost_per_bit"]["adaptive_routing_enabled"] = "false"
        with self.assertRaises(ValueError):
            run_fabric_cost_per_bit_stage(bad_bool, as_of=AS_OF_M8)

        bad_opt_bool = copy.deepcopy(build_m8_default_request())
        bad_opt_bool["optical_failover"]["pre_staged_backup_paths"] = "false"
        with self.assertRaises(ValueError):
            run_optical_failover_stage(bad_opt_bool, as_of=AS_OF_M8)

        # Non-canonical ISO week date MUST fail closed
        with self.assertRaises(ValueError):
            run_m8_network_stages(build_m8_default_request(), as_of="2026-W52-6")

    def test_m8_mcp_tool_lists_and_executes(self) -> None:
        listed = handle_m8_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = [t["name"] for t in listed["result"]["tools"]]
        self.assertIn("run_m8_network_stages", names)

        called = handle_m8_mcp_request({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "run_m8_network_stages",
                "arguments": {
                    "as_of": AS_OF_M8,
                    "fabric_transport": "ultra_ethernet_spray",
                    "switch_technology": "mems_3d_ocs",
                },
            },
        })
        payload = called["result"]["content"][0]["json"]
        self.assertEqual(payload["overall_status"], "ok")
        self.assertTrue(payload["audit_chain_valid"])
        self.assertEqual(len(payload["stages"]), 2)


if __name__ == "__main__":
    unittest.main()
