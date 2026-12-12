"""M2 tests: 3-clock telemetry, 4-F1 receipt-gated EMULATED-MEASURED, 4-F2 live fault, 4-F3 Tool Guard, 4-F5 BOM."""

from __future__ import annotations

import json
import pathlib
import tempfile
import unittest

from coherent_cluster_stack.contracts import ToolGuardGate
from coherent_cluster_stack.m2_harness import format_prometheus_metrics, run_m2_journeys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


class TestM2DockerHarness(unittest.TestCase):
    def test_4f5_m2_bom_pins_are_valid_and_mark_exercise_status(self) -> None:
        bom = json.loads((REPO_ROOT / "bom" / "m2-docker.lock.json").read_text(encoding="utf-8"))
        self.assertEqual(bom["schema_version"], "m2-bom/v1")
        by_name = {c["name"]: c for c in bom["components"]}
        for required in ("kind", "kwok", "kueue", "frr", "prometheus"):
            self.assertIn(required, by_name)
        exercised = {n for n, c in by_name.items() if c.get("exercise_status") == "exercised"}
        not_exercised = {n for n, c in by_name.items() if c.get("exercise_status") == "identity-pinned, not exercised"}
        self.assertEqual(exercised, {"frr", "prometheus"})
        self.assertEqual(len(not_exercised), 8)
        for comp in bom["components"]:
            self.assertTrue(comp["commit"])
            self.assertTrue(comp["license"])

    def test_m2_j3_j4_and_three_clocks_offline(self) -> None:
        report = run_m2_journeys(mode="offline")
        self.assertTrue(report["all_passed"])
        self.assertEqual(report["evidence_class"], "SIMULATED")
        self.assertTrue(report["journeys"]["J3"]["passed"])
        self.assertTrue(report["journeys"]["J4"]["passed"])
        self.assertFalse(report["journeys"]["J4"]["fault_injection_observed"])
        clocks = report["clocks"]
        self.assertGreaterEqual(clocks["wall_clock_seconds"], 0.0)
        self.assertIsNone(clocks["emulated_time_seconds"])
        self.assertEqual(clocks["simulator_time_seconds"], 1800.0)
        self.assertEqual(clocks["simulator_time_evidence_class"], "SIMULATED")

    def test_4f1_docker_flag_alone_never_earns_emulated_measured(self) -> None:
        """4-F1 regression: --mode docker without a live verified receipt MUST stay SIMULATED."""
        report = run_m2_journeys(mode="docker")
        self.assertEqual(report["evidence_class"], "SIMULATED")
        self.assertIsNone(report["measurement_receipt"])
        self.assertIsNone(report["clocks"]["emulated_time_seconds"])
        prom = format_prometheus_metrics(report)
        self.assertNotIn('evidence_class="EMULATED-MEASURED"', prom)
        self.assertIn('coherent_cluster_simulated_recovery_seconds{journey="J4",evidence_class="SIMULATED"} 1800.0', prom)

    def test_4f1_and_4f2_verified_frr_receipt_earns_emulated_measured_and_require_live_fault(self) -> None:
        """4-F1 & 4-F2 regression: require_live_fault fails without receipt, passes with observed UP->DOWN->UP."""
        failed_report = run_m2_journeys(mode="docker", require_live_fault=True)
        self.assertFalse(failed_report["journeys"]["J4"]["passed"])
        self.assertFalse(failed_report["all_passed"])

        with tempfile.TemporaryDirectory() as tmp:
            receipt_path = pathlib.Path(tmp) / "frr_j4_fault_receipt.json"
            receipt_path.write_text(
                json.dumps({
                    "schema_version": "measurement-receipt/v1",
                    "source": "frr-fabric (quay.io/frrouting/frr:10.7.1 iproute2 link-down fault injection)",
                    "as_of": "2026-12-12",
                    "cluster_id": "island-a",
                    "run_id": "frr-j4-test-run-1",
                    "evidence_class": "EMULATED-MEASURED",
                    "observed_state_before": "UP",
                    "observed_state_fault": "DOWN",
                    "observed_state_recovered": "UP",
                    "observed_duration_seconds": 0.0421,
                }),
                encoding="utf-8",
            )
            ok_report = run_m2_journeys(
                mode="docker",
                fault_receipt_path=str(receipt_path),
                require_live_fault=True,
                reference_date="2026-12-12",
            )
            self.assertTrue(ok_report["all_passed"])
            self.assertEqual(ok_report["evidence_class"], "EMULATED-MEASURED")
            self.assertEqual(ok_report["clocks"]["emulated_time_seconds"], 0.0421)
            self.assertEqual(ok_report["clocks"]["simulator_time_evidence_class"], "SIMULATED")
            self.assertIsNotNone(ok_report["measurement_receipt"])

            prom = format_prometheus_metrics(ok_report)
            self.assertIn(
                'coherent_cluster_observed_fault_recovery_seconds{journey="J4",evidence_class="EMULATED-MEASURED",run_id="frr-j4-test-run-1"} 0.0421',
                prom,
            )
            # Simulated horizon stays SIMULATED even when live receipt exists
            self.assertIn(
                'coherent_cluster_simulated_recovery_seconds{journey="J4",evidence_class="SIMULATED"} 1800.0',
                prom,
            )

    def test_4f3_tool_guard_refuses_zero_reserve_cutover_and_escalates_failed_effect(self) -> None:
        """4-F3 regression: cutover with insufficient reserve is denied; failed effect is escalated."""
        tg = ToolGuardGate()
        decision, val, rec = tg.execute_guarded(
            action_id="review-zero-reserve",
            tool_name="execute_hotswap_cutover",
            proposed_params={"failed_accelerators": 8.0, "reserve_accelerators": 0.0},
            executor=lambda p: {"cutover_succeeded": p["reserve_accelerators"] >= p["failed_accelerators"]},
            evidence_class="SIMULATED",
        )
        self.assertEqual(decision, "deny")
        self.assertIsNone(val)
        self.assertIn("escalate", rec["phase_trace"])

        # Even if reserve >= failed, if execution fails post-check, Tool Guard MUST escalate
        dec_fail, val_fail, rec_fail = tg.execute_guarded(
            action_id="review-failed-effect",
            tool_name="execute_hotswap_cutover",
            proposed_params={"failed_accelerators": 8.0, "reserve_accelerators": 8.0},
            executor=lambda p: {"cutover_succeeded": False},
            evidence_class="SIMULATED",
        )
        self.assertEqual(dec_fail, "escalate")
        self.assertEqual(val_fail, {"cutover_succeeded": False})
        self.assertIn("escalate", rec_fail["phase_trace"])
        self.assertTrue(tg.verify_audit_chain())


if __name__ == "__main__":
    unittest.main()
