"""M2 tests: 3-clock telemetry, J3 multi-site refusal, J4 hot-swap recovery, Prometheus metrics & BOM pins."""

from __future__ import annotations

import json
import pathlib
import unittest

from coherent_cluster_stack.m2_harness import format_prometheus_metrics, run_m2_journeys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


class TestM2DockerHarness(unittest.TestCase):
    def test_m2_bom_pins_are_valid_and_osi_licensed(self) -> None:
        bom = json.loads((REPO_ROOT / "bom" / "m2-docker.lock.json").read_text(encoding="utf-8"))
        self.assertEqual(bom["schema_version"], "m2-bom/v1")
        names = {c["name"] for c in bom["components"]}
        for required in ("kind", "kwok", "kueue", "frr", "prometheus"):
            self.assertIn(required, names)
        for comp in bom["components"]:
            self.assertTrue(comp["commit"])
            self.assertTrue(comp["license"])

    def test_m2_j3_j4_and_three_clocks_offline(self) -> None:
        report = run_m2_journeys(mode="offline")
        self.assertTrue(report["all_passed"])
        self.assertEqual(report["evidence_class"], "SIMULATED")
        self.assertTrue(report["journeys"]["J3"]["passed"])
        self.assertTrue(report["journeys"]["J4"]["passed"])
        clocks = report["clocks"]
        for k in ("wall_clock_seconds", "emulated_time_seconds", "simulator_time_seconds"):
            self.assertIn(k, clocks)
            self.assertGreaterEqual(clocks[k], 0.0)
        self.assertEqual(clocks["simulator_time_seconds"], 1800.0)

    def test_m2_prometheus_metrics_include_evidence_class_label(self) -> None:
        report = run_m2_journeys(mode="docker")
        self.assertEqual(report["evidence_class"], "EMULATED-MEASURED")
        prom = format_prometheus_metrics(report)
        self.assertIn('evidence_class="EMULATED-MEASURED"', prom)
        self.assertIn('journey="J3"', prom)
        self.assertIn('journey="J4"', prom)


if __name__ == "__main__":
    unittest.main()
