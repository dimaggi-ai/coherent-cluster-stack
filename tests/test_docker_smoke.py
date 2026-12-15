"""Synthetic Compose smoke tests. No Docker socket or network is required."""

import copy
import hashlib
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
    serving = metric in (smoke.TPM, smoke.REFUSED)
    labels["harness"] = "m3-serving" if serving else "m2-docker"
    return {"metric": labels, "values": [[99 if serving else 101, str(reading)]]}


class DockerSmokeTests(unittest.TestCase):
    def setUp(self):
        self.report = {
            "mode": "docker", "evidence_class": "SIMULATED", "run_id": "current",
            "run_started_at_utc": "1970-01-01T00:01:40Z", "all_passed": True,
            "journeys": {j: {"passed": True, "evidence_class": "SIMULATED"}
                         for j in ("J3", "J4", "J8", "J9", "J10")},
            "measurement_receipt_status": "verified",
            "challenge_sha256": hashlib.sha256(b"a" * 64).hexdigest(),
            "measurement_receipt": {"run_id": "current", "observed_duration_seconds": 0.043,
                                    "evidence_class": smoke.MEASURED, "challenge": "a" * 64,
                                    "schema_version": "measurement-receipt/v1",
                                    "source": "frr-fabric (quay.io/frrouting/frr:10.7.1 iproute2 link-down fault injection)",
                                    "fault_action": "ip link set fab0 down -> hot-swap fab1 up",
                                    "cluster_id": "island-a", "as_of": "1970-01-01",
                                    "observed_at_utc": "1970-01-01T00:01:40.500000Z",
                                    "measurement_scope": "observed_link_flap_command_duration_only",
                                    "measurement_clock": "time.monotonic_ns",
                                    "observed_start_ns": 0, "observed_end_ns": 43_000_000,
                                    "observed_state_before": "UP", "observed_state_fault": "DOWN",
                                    "observed_state_recovered": "UP", "observed_route_before": "present:fab0",
                                    "observed_route_fault": "absent", "observed_route_recovered": "present:fab1"},
            "clocks": {"emulated_time_seconds": 0.043, "emulated_time_evidence_class": smoke.MEASURED,
                       "simulator_time_seconds": 1800.0, "simulator_time_evidence_class": "SIMULATED",
                       "emulated_time_scope": "observed_link_flap_command_duration_only",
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

    def test_j4_rechecks_provenance_when_runner_says_verified(self):
        for key, value in [
            ("as_of", None), ("as_of", "1970-01-02"), ("cluster_id", "other"),
            ("challenge", "b" * 64), ("source", "unverified"),
            ("observed_state_fault", "UP"), ("observed_route_fault", "present:fab0"),
            ("observed_end_ns", 1_043_000_000), ("observed_start_ns", False),
            ("observed_at_utc", "1970-01-01T00:01:40.010000Z"),
        ]:
            receipt = dict(self.report["measurement_receipt"], **{key: value})
            with self.subTest(field=key, value=value), self.assertRaises(ValueError):
                smoke.verify(self.snapshot, dict(self.report, measurement_receipt=receipt), False)
        gauge = self.snapshot["exporter"]
        for text in [gauge.replace("} 1\n", "} 0\n"), gauge + gauge, gauge.replace(smoke.PASS, "absent")]:
            with self.assertRaises(ValueError):
                smoke.verify(dict(self.snapshot, exporter=text), self.report, False)
        smoke.verify(self.snapshot, self.report, False)

    def serving_snapshot(self):
        def receipt(index, tokens, time):
            return {"schema_version": "measurement-receipt/v1", "as_of": "1970-01-01",
                    "source": "cpu-tiny-decode-v1 (Python perf_counter token loop)",
                    "cluster_id": "local-cpu-emulated", "run_id": f"{index:032x}",
                    "observed_at": f"1970-01-01T00:01:{time}Z",
                    "observed_tokens": tokens, "observed_latency_ms": 1.0}

        backend = "cpu-tiny-decode-v1"
        # J5 starts before J4 and is scraped separately, before the completion.
        cpu = {"backend": backend, "measured_tokens_per_minute": 1440000.0,
               "probe_tokens_per_minute": 1440000.0, "evidence_class": smoke.MEASURED,
               "observed_as_of": "1970-01-01", "probes": 4,
               "receipts": [receipt(i, 24, "38.00" + str(i)) for i in range(4)]}
        j5 = {"passed": True, "live_cpu_serving": cpu, "observed_as_of": "1970-01-01",
              "observed_at": "1970-01-01T00:01:38.004Z",
              "dispatch": {"refused_islands": ["a", "b"], "evidence_class": "SIMULATED"}}
        completion = {"model": backend, "usage": {"completion_tokens": 12},
                      "telemetry": {"tokens_per_minute": 720000.0, "evidence_class": smoke.MEASURED,
                                    "as_of": "1970-01-01", "receipt": receipt(4, 12, "42")}}
        rows = self.snapshot["rows"] + [
            row(smoke.TPM, None, 1440000, smoke.MEASURED, backend=backend), row(smoke.REFUSED, "J5", 2),
        ]
        serving = (f'{smoke.TPM}{{backend="{backend}",evidence_class="{smoke.MEASURED}"}} 1440000.0\n'
                   f'{smoke.REFUSED}{{journey="J5",evidence_class="SIMULATED"}} 2\n')
        return dict(self.snapshot, rows=rows, serving=serving, j5=j5, completion=completion)

    def test_j5_refuses_incomplete_or_mismatched_evidence(self):
        baseline = self.serving_snapshot()
        live = ("j5", "live_cpu_serving")
        telemetry = ("completion", "telemetry")
        for path, value in [
            (live + ("receipts",), []), (live + ("probes",), True),
            (live + ("receipts", 0, "as_of"), "1970-01-02"),
            (live + ("receipts", 0, "observed_latency_ms"), 1.5),
            (live + ("receipts", 0, "observed_tokens"), False),
            (live + ("receipts", 0, "run_id"), f"{1:032x}"),
            (telemetry + ("receipt",), {}), (telemetry + ("receipt", "run_id"), f"{1:032x}"),
            (telemetry + ("tokens_per_minute",), float("inf")),
            (telemetry + ("receipt", "observed_latency_ms"), float("nan")),
            (("rows", -1, "metric", "instance"), "another"),
            (("rows", -2, "values", 0, 0), 98.5),
            (("rows", -1, "values", 0, 0), 90),
            (("rows", 0, "values", 0, 1), True),
            (("serving",), f"# TYPE {smoke.TPM} gauge"),
        ]:
            snapshot = copy.deepcopy(baseline)
            field = snapshot
            for key in path[:-1]:
                field = field[key]
            field[path[-1]] = value
            with self.subTest(field=path), self.assertRaises(ValueError):
                smoke.verify(snapshot, self.report, True)
        smoke.verify(baseline, self.report, True)

    def test_serving_capture_recovers_after_startup_and_posts_once(self):
        sample = self.serving_snapshot()
        responses = [OSError("starting"), sample["serving"], sample["j5"], sample["exporter"],
                     {"status": "success", "data": {"resultType": "matrix", "result": []}},
                     {"status": "success", "data": {"resultType": "matrix", "result": sample["rows"]}},
                     sample["completion"]]
        with patch.object(smoke, "fetch", side_effect=responses) as fetch, patch.object(smoke.time, "sleep"):
            snapshot = smoke.capture(True)
        self.assertEqual(sum(c.args[0].endswith("/completions") for c in fetch.call_args_list), 1)
        smoke.verify(snapshot, self.report, True)

    def test_startup_timeout(self):
        with patch.object(smoke, "fetch", side_effect=OSError("starting")), \
                patch.object(smoke.time, "monotonic", side_effect=[0, 1, 31]), \
                patch.object(smoke.time, "sleep"), self.assertRaises(TimeoutError):
            smoke.capture(False)
