"""Synthetic Compose smoke tests. No Docker socket or network is required."""

import copy
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

from coherent_cluster_stack.m2_harness import format_prometheus_metrics


# Load the repository script, even if the host has the Docker SDK installed.
script = Path(__file__).resolve().parents[1] / "docker" / "check_m2_metrics.py"
spec = importlib.util.spec_from_file_location("check_m2_metrics", script)
smoke = importlib.util.module_from_spec(spec)
spec.loader.exec_module(smoke)


def row(metric, journey, reading, evidence="SIMULATED", **tags):
    labels = {"__name__": metric, "job": "test-job", "instance": "test-target",
              "evidence_class": evidence, **tags}
    if journey:
        labels["journey"] = journey
    return {"metric": labels, "values": [[101, str(reading)]]}


class DockerSmokeTests(unittest.TestCase):
    def setUp(self):
        self.report = {
            "mode": "docker", "evidence_class": "SIMULATED", "run_id": "current",
            "run_started_at_utc": "1970-01-01T00:01:40Z", "all_passed": True,
            "journeys": {j: {"passed": True, "evidence_class": "SIMULATED"}
                         for j in ("J3", "J4", "J8", "J9", "J10")},
            "measurement_receipt_status": "verified",
            "measurement_receipt": {"run_id": "current", "observed_duration_seconds": 0.043,
                                    "evidence_class": smoke.MEASURED},
            "clocks": {"emulated_time_seconds": 0.043, "emulated_time_evidence_class": smoke.MEASURED,
                       "simulator_time_seconds": 1800.0, "simulator_time_evidence_class": "SIMULATED",
                       "wall_clock_seconds": 1.0},
        }
        self.report["journeys"]["J4"]["fault_injection_observed"] = True
        self.snapshot = {
            "exporter": format_prometheus_metrics(self.report),
            "rows": [row(smoke.PASS, j, 1) for j in self.report["journeys"]] + [
                row(smoke.SIM, "J4", 1800),
                row(smoke.OBS, "J4", 0.043, smoke.MEASURED, run_id="current"),
            ],
        }

    def test_rejects_missing_duplicate_failed_stale_mislabelled_or_invalid_samples(self):
        rows = self.snapshot["rows"]
        for index, replacement in [
            (2, row(smoke.PASS, "J8", 0)),
            (0, row(smoke.PASS, "J3", 1, smoke.MEASURED)),
            (1, row(smoke.PASS, "J6", 1)),
            (-1, row(smoke.OBS, "J4", 0.043, smoke.MEASURED, run_id="old")),
            (-1, row(smoke.OBS, "J4", 0, smoke.MEASURED, run_id="current")),
            (-1, row(smoke.OBS, "J4", "NaN", smoke.MEASURED, run_id="current")),
            (-1, row(smoke.OBS, "J4", 0.042, smoke.MEASURED, run_id="current")),
            (-2, row(smoke.SIM, "J4", 172800)),
            (-2, row(smoke.SIM, "J4", 1800, smoke.MEASURED)),
            (0, row(smoke.PASS, "J3", 1, instance="other")),
            (0, dict(rows[0], values=[[100, "1"]])),
        ]:
            changed = rows.copy()
            changed[index] = replacement
            with self.subTest(replacement=replacement), self.assertRaises(ValueError):
                smoke.verify(dict(self.snapshot, rows=changed), self.report, False)
        stale = copy.deepcopy(rows)
        for item in stale:
            item["values"][0][0] = 90
        for changed in (rows[1:], rows + rows[:1], stale):
            with self.assertRaises(ValueError):
                smoke.verify(dict(self.snapshot, rows=changed), self.report, False)
        smoke.verify(self.snapshot, self.report, False)

    def test_runner_and_direct_exporter_must_agree(self):
        with self.assertRaises(ValueError):
            smoke.verify(self.snapshot, dict(self.report, all_passed=False), False)
        with self.assertRaises(ValueError):
            smoke.verify(self.snapshot, dict(self.report, run_id="different"), False)
        with self.assertRaises(ValueError):
            smoke.verify(dict(self.snapshot, exporter=self.snapshot["exporter"].replace("current", "old")),
                         self.report, False)

    def test_serving_capture_recovers_after_startup_and_posts_once(self):
        rows = self.snapshot["rows"] + [
            row(smoke.TPM, None, 100, smoke.MEASURED), row(smoke.REFUSED, "J5", 2),
        ]
        j5 = {"passed": True, "live_cpu_serving": {"measured_tokens_per_minute": 100,
                                                  "evidence_class": smoke.MEASURED},
              "dispatch": {"refused_islands": ["a", "b"], "evidence_class": "SIMULATED"}}
        completion = {"telemetry": {"tokens_per_minute": 100, "evidence_class": smoke.MEASURED,
                                    "receipt": {"run_id": "completion"}}}
        responses = [OSError("starting"), smoke.TPM, j5, self.snapshot["exporter"],
                     {"status": "success", "data": {"resultType": "matrix", "result": []}},
                     {"status": "success", "data": {"resultType": "matrix", "result": rows}}, completion]
        with patch.object(smoke, "fetch", side_effect=responses) as fetch, patch.object(smoke.time, "sleep"):
            snapshot = smoke.capture(True)
        self.assertEqual(sum(c.args[0].endswith("/completions") for c in fetch.call_args_list), 1)
        smoke.verify(snapshot, self.report, True)
        completion["telemetry"]["tokens_per_minute"] = float("inf")
        with self.assertRaises(ValueError):
            smoke.verify(snapshot, self.report, True)

    def test_startup_timeout(self):
        with patch.object(smoke, "fetch", side_effect=OSError("starting")), \
                patch.object(smoke.time, "monotonic", side_effect=[0, 1, 31]), \
                patch.object(smoke.time, "sleep"), self.assertRaises(TimeoutError):
            smoke.capture(False)
