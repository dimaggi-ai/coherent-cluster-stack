"""M7 typed infrastructure stage adapter tests (SDC burn-in, energized-shell power, thermal goodput)."""

from __future__ import annotations

import copy
import json
import math
import unittest
from decimal import localcontext
from unittest.mock import patch

from coherent_cluster_stack import m7_infra_stage_adapters as m7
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
        # Never turn an absent rollback into the string "None".
        malformed = build_m7_default_request()
        malformed["sdc_chaos"]["rollback_plan"] = None
        gate = ToolGuardGate()
        with self.assertRaises(ValueError):
            run_sdc_burnin_stage(malformed, gate=gate)
        self.assertEqual(len(gate.audit_trail), 0)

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
            "rack_it_kw": 20.0,
            "hottest_rack_it_kw": 20.0,
            "ambient_excursion_c": 0.0,
            "cdu_pump_failover": True,
            "min_goodput_floor": 0.85,
        })
        air_res = run_thermal_goodput_stage(req_air, as_of=AS_OF_M7)
        self.assertEqual(air_res["status"], "ok")
        self.assertFalse(air_res["payload"]["cdu_failover_applied"])
        self.assertAlmostEqual(air_res["payload"]["effective_pue"], 1.0775)
        req_air["thermal_goodput"].update(rack_it_kw=30, hottest_rack_it_kw=30)
        self.assertEqual(run_thermal_goodput_stage(req_air)["status"], "refused")

        # Extreme hot rack above derated 1.35x cutoff MUST refuse
        req_hot = copy.deepcopy(build_m7_default_request())
        req_hot["thermal_goodput"]["hottest_rack_it_kw"] = 190.0
        req_hot["thermal_goodput"]["ambient_excursion_c"] = 15.0
        hot_res = run_thermal_goodput_stage(req_hot, as_of=AS_OF_M7)
        self.assertEqual(hot_res["status"], "refused")

    def test_m7_thermal_rung_boundaries_and_alias(self) -> None:
        for tier, rung, ceiling, pue in (
            ("air", "contained-air", 20, 1.0775),
            ("rdhx", "rear-door-hx", 50, 1.101),
            ("rear_door_hx", "rear-door-hx", 50, 1.101),
            ("dtc_liquid", "direct-to-chip", 132, 1.0375),
            ("immersion", "immersion", 200, 1.025),
        ):
            with self.subTest(tier=tier):
                req = build_m7_default_request()
                cfg = req["thermal_goodput"]
                cfg.update(tier_id=tier, rack_it_kw=ceiling / 2, hottest_rack_it_kw=ceiling,
                           ambient_excursion_c=0, min_goodput_floor=0.9)
                res = run_thermal_goodput_stage(req)
                self.assertEqual(res["status"], "ok")
                p = res["payload"]
                self.assertEqual(p["rung_name"], rung)
                self.assertEqual(p["tier_id"], "rdhx" if tier == "rear_door_hx" else tier)
                self.assertEqual(p["hard_cutoff_rack_kw"], ceiling)
                self.assertAlmostEqual(p["effective_pue"], pue)
                self.assertEqual(p["coherent_cluster_admitted"], p["binding_mode"] == "live_component_module")
                cfg["hottest_rack_it_kw"] = math.nextafter(ceiling, math.inf)
                cfg["min_goodput_floor"] = 0.1
                refused = run_thermal_goodput_stage(req)
                self.assertEqual(refused["status"], "refused")
                self.assertFalse(refused["payload"]["coherent_cluster_admitted"])
                self.assertTrue(refused["payload"]["useful_capacity_withheld"])
                self.assertIn("thermal_envelope_exceeded", refused["refusal_reason"])

    def test_m7_heat_pump_and_exact_floor(self) -> None:
        req = build_m7_default_request()
        cfg = req["thermal_goodput"]
        cfg.update(rack_it_kw=66, hottest_rack_it_kw=66, ambient_excursion_c=60, min_goodput_floor=0.1)
        for failover, derated in ((False, 36.96), (True, 33.0)):
            cfg["cdu_pump_failover"] = failover
            refused = run_thermal_goodput_stage(req)
            self.assertEqual(refused["status"], "refused")
            self.assertAlmostEqual(refused["payload"]["hard_cutoff_rack_kw"], 1.35 * derated)
        cfg.update(rack_it_kw=100, hottest_rack_it_kw=120, ambient_excursion_c=15)
        req["fabric_profile"]["scale_out"]["oversubscription"]["value"] = 2
        ratio = run_thermal_goodput_stage(req)["payload"]["collective_goodput_ratio"]
        cfg["min_goodput_floor"] = ratio
        self.assertEqual(run_thermal_goodput_stage(req)["status"], "ok")
        cfg["min_goodput_floor"] = math.nextafter(ratio, math.inf)
        self.assertEqual(run_thermal_goodput_stage(req)["status"], "refused")
        cfg.update(accelerators_per_rack=1024)
        with self.assertRaisesRegex(ValueError, "total IT load"):
            run_thermal_goodput_stage(req)

    def test_m7_contract_preview_never_claims_component_qualification(self) -> None:
        with patch.object(m7, "_try_import", return_value=None):
            report = run_m7_infra_stages()
        self.assertEqual(report["overall_status"], "ok")
        self.assertFalse(report["all_components_mounted"])
        for stage in report["stages"]:
            self.assertEqual(stage["evidence_class"], "SIMULATED")
            self.assertEqual(stage["payload"]["capacity_basis"], "contract_preview")
            self.assertTrue(stage["payload"]["useful_capacity_withheld"])
        sdc, power, thermal = [s["payload"] for s in report["stages"]]
        self.assertIsNone(sdc["metrics"]["baseline_undetected_poisoned_hours"])
        self.assertFalse(power["coherent_fabric_qualified"])
        self.assertIsNone(power["conditional_useful_accelerators_per_mw"])
        self.assertFalse(thermal["coherent_cluster_admitted"])
        self.assertIsNone(thermal["useful_accelerators_per_facility_mw"])
        self.assertIsNone(thermal["upstream_qualification_id"])

    def test_m7_mounted_import_failure_never_downgrades_to_preview(self) -> None:
        error = ModuleNotFoundError("missing transitive dependency", name="cooling.ladder")
        with patch.object(m7.importlib, "import_module", side_effect=error):
            with self.assertRaises(ModuleNotFoundError):
                run_thermal_goodput_stage(build_m7_default_request())

    def test_m7_sdc_short_horizon_and_hourly_cost_binding(self) -> None:
        req = build_m7_default_request()
        req["requested_accelerators"] = 16384
        req["fabric_profile"]["storage"]["checkpoint_bandwidth_gbps"] = 16384
        req["sdc_chaos"]["run_hours"] = 1
        req["hourly_fixed_usd"] = 3.70
        payload = run_sdc_burnin_stage(req)["payload"]
        m = payload["metrics"]
        self.assertEqual(payload["hourly_cost_per_accelerator_usd"], 3.70)
        self.assertGreater(m["baseline_useful_accelerator_hours"], 0)
        self.assertAlmostEqual(m["baseline_cost_per_useful_hour"],
                               3.70 * 16384 / m["baseline_useful_accelerator_hours"], delta=0.0001)
        if payload["binding_mode"] == "live_component_module":
            self.assertAlmostEqual(m["baseline_undetected_poisoned_hours"], 621.51, places=2)
            self.assertEqual(m["hardened_undetected_poisoned_hours"], 10.3)
        req["hourly_fixed_usd"] = False
        with self.assertRaises(ValueError):
            run_sdc_burnin_stage(req)

    def test_m7_power_cost_workload_and_electrical_gate(self) -> None:
        req = build_m7_default_request()
        req["fabric_profile"]["scale_out"]["oversubscription"]["value"] = 2
        p = run_energized_shell_stage(req)["payload"]
        self.assertEqual(p["workload_binding"]["min_scale_out_bw_gbps"], 400)
        self.assertEqual(p["workload_binding"]["min_checkpoint_bw_gbps"], 1024)
        self.assertEqual(p["workload_binding"]["workload_id"], req["workload_id"])
        self.assertEqual(p["gate_decision"], "CONDITIONAL_BTM_BRIDGE")
        self.assertAlmostEqual(p["net_savings_with_btm_usd"], 7252510.940553848)
        if p["binding_mode"] == "live_component_module":
            self.assertNotIn("btm_energy_usd_per_mwh", p["pricing"])
            self.assertEqual(p["schedule"]["btm"]["btm_energy_usd_per_mwh"], 115)
        req["workload_id"] = "different-demand"
        self.assertNotEqual(run_energized_shell_stage(req)["payload"]["input_digest"], p["input_digest"])
        # Switchgear delays the bridge beyond the maximum remaining wait.
        req["energized_shell"].update(mv_lv_switchgear_weeks=99)
        refusal = run_energized_shell_stage(req)
        self.assertEqual(refusal["status"], "refused")
        self.assertEqual(refusal["payload"]["stranded_weeks_with_btm"], 29)
        self.assertIsNone(refusal["payload"]["conditional_useful_accelerators_per_mw"])
        req["energized_shell"].update(max_tolerable_stranded_weeks=29)
        self.assertEqual(run_energized_shell_stage(req)["status"], "ok")
        req["energized_shell"].update(max_tolerable_stranded_weeks=110, pre_delivery_obligation_usd=1e9)
        self.assertEqual(run_energized_shell_stage(req)["payload"]["gate_decision"], "PASS_GRID")

    def _power_preview(self, **schedule):
        req = build_m7_default_request()
        cfg = req["energized_shell"]
        cfg.update(lpt_transformer_weeks=30, mv_lv_switchgear_weeks=30,
                   max_tolerable_stranded_weeks=26, bridge_capex_usd_per_mw=0,
                   btm_energy_usd_per_mwh=65, annual_financing_carry_rate=0.5,
                   capex_usd_per_accelerator=104)
        cfg.update(schedule)
        with patch.object(m7, "_try_import", return_value=None):
            stage = run_energized_shell_stage(req)
        p = stage["payload"]
        self.assertEqual(p["binding_mode"], "contract_stub_component_unmounted")
        self.assertEqual(p["capacity_basis"], "contract_preview")
        self.assertTrue(p["useful_capacity_withheld"])
        self.assertFalse(p["coherent_fabric_qualified"])
        self.assertIsNone(p["conditional_useful_accelerators_per_mw"])
        self.assertNotIn("pricing", p)
        return stage

    def test_m7_power_preview_exact_grid_and_remaining_bridge_wait(self) -> None:
        grid = self._power_preview(silicon_delivery_weeks=40.4, utility_interconnection_weeks=66.4,
                                   btm_enabled=False)
        self.assertEqual(grid["status"], "ok")
        self.assertEqual(grid["payload"]["gate_decision"], "PASS_GRID")
        self.assertEqual(grid["payload"]["stranded_weeks_grid_only"], 26)

        bridge = self._power_preview(silicon_delivery_weeks=40.4, utility_interconnection_weeks=66.5,
                                     btm_deployment_weeks=66.4)
        self.assertEqual(bridge["status"], "ok")
        p = bridge["payload"]
        self.assertEqual(p["gate_decision"], "CONDITIONAL_BTM_BRIDGE")
        self.assertEqual(p["stranded_weeks_with_btm"], 26)
        self.assertEqual(p["btm_bridge_overlap_weeks"], 0.1)
        # Only the 0.1 weeks of overlap avoid carry at $1,024 per week.
        self.assertEqual(p["net_savings_with_btm_usd"], 102.4)

    def test_m7_power_preview_refuses_one_float_above_limit(self) -> None:
        ready = math.nextafter(126, math.inf)
        for bridge in (False, True):
            with self.subTest(bridge=bridge), localcontext() as context:
                context.prec = 2
                stage = self._power_preview(silicon_delivery_weeks=100, btm_enabled=bridge,
                                            utility_interconnection_weeks=180 if bridge else ready,
                                            btm_deployment_weeks=ready)
                self.assertEqual(stage["status"], "refused")
                p = stage["payload"]
                self.assertEqual(p["gate_decision"], "REFUSE_STRANDED")
                wait = "stranded_weeks_with_btm" if bridge else "stranded_weeks_grid_only"
                self.assertGreater(p[wait], 26)
                if bridge:
                    self.assertGreater(p["net_savings_with_btm_usd"], 0)

    def test_m7_power_preview_separates_standby_and_compute_costs(self) -> None:
        stage = self._power_preview(
            silicon_delivery_weeks=66.4, utility_interconnection_weeks=99.4, btm_deployment_weeks=40.4,
            it_kw_per_accelerator=1000 / 1024, network_storage_overhead_fraction=0, pue=1,
            capex_usd_per_accelerator=1040, bridge_capex_usd_per_mw=10_000,
            btm_energy_usd_per_mwh=100, grid_energy_usd_per_mwh=90,
            pre_delivery_standby_mw=0.5, pre_delivery_obligation_usd=100,
        )
        p = stage["payload"]
        self.assertEqual(p["btm_bridge_overlap_weeks"], 33)
        standby = 26 * 168 * 0.5 * 100
        premium = 33 * 168 * 1 * (100 - 90)
        self.assertEqual(p["net_savings_with_btm_usd"], 33 * 10_240 - 10_000 - premium - standby - 100)

    def test_m7_inventory_and_invisible_identifiers_fail_before_tool_guard(self) -> None:
        for key, value in (("requested_accelerators", 7), ("workload_id", "\u200b")):
            req = build_m7_default_request()
            req[key] = value
            report = run_m7_infra_stages(req)
            self.assertEqual(report["audit_chain_length"], 0)
            self.assertTrue(all(s["status"] == "refused" for s in report["stages"]))

    def test_m7_independent_minima_and_units(self) -> None:
        req = build_m7_default_request()
        req["fabric_profile"]["scale_out"]["oversubscription"]["value"] = 2.0
        result = run_thermal_goodput_stage(req)
        self.assertEqual(result["status"], "ok")
        binding = result["payload"]["workload_binding"]
        self.assertEqual(binding["site_id"], req["site_id"])
        self.assertEqual(binding["workload_id"], req["workload_id"])
        self.assertEqual(binding["effective_scale_out_bw_gbps_per_accel"], 200.0)
        self.assertEqual(binding["min_scale_out_bw_gbps_per_accel"], 200.0)
        self.assertEqual(binding["storage_checkpoint_bw_gbps"], 8192.0)
        self.assertEqual(binding["min_storage_checkpoint_bw_gbps"], 1024.0)
        for key, above in (("min_scale_out_gbps_per_accel", 200.01), ("min_checkpoint_gbps_per_accel", 8.01)):
            invalid = copy.deepcopy(req)
            invalid["workload_requirements"][key] = above
            self.assertEqual(run_thermal_goodput_stage(invalid)["status"], "refused")
        req["site_id"] = "site-b"
        self.assertEqual(run_thermal_goodput_stage(req)["status"], "refused")

    def test_m7_no_admission_with_missing_or_malformed_expectations(self) -> None:
        missing = build_m7_default_request()
        del missing["workload_requirements"]
        self.assertTrue(all(s["status"] == "refused" for s in run_m7_infra_stages(missing)["stages"]))
        for key in ("min_scale_up_domain", "min_scale_out_gbps_per_accel", "min_checkpoint_gbps_per_accel",
                    "site_id", "workload_id"):
            for invalid in (None, 0, True, " ", float("nan")):
                with self.subTest(key=key, invalid=invalid):
                    req = build_m7_default_request()
                    target = req if key in ("site_id", "workload_id") else req["workload_requirements"]
                    if invalid is None:
                        del target[key]
                    else:
                        target[key] = invalid
                    result = run_m7_infra_stages(req)
                    self.assertEqual(result["audit_chain_length"], 0)
                    for stage in result["stages"]:
                        self.assertEqual(stage["status"], "refused")
                        self.assertEqual(stage["payload"]["binding_mode"], "refused_before_component_call")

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
