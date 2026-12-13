"""Unit tests for M3 Serving and Dispatch Harness (J5 + 5-F1..5-F5 + AS-5-1..AS-5-3)."""

from __future__ import annotations

import datetime
import json
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from coherent_cluster_stack.contracts import ToolGuardGate
from coherent_cluster_stack.m3_serving_dispatch import (
    _handle_completions_post,
    CpuRealTokenBackend,
    OpenAICompatibleHttpBackend,
    ServingSample,
    _default_j5_islands,
    dispatch_serving_spike,
    render_m3_prometheus_metrics,
    serve_m3_http,
)


class TestM3ServingDispatch(unittest.TestCase):
    def test_cpu_real_token_backend_measures_positive_tpm_with_receipt(self) -> None:
        backend = CpuRealTokenBackend(hidden_dim=32, seed=7)
        sample = backend.generate("coherent cluster dispatch probe", max_tokens=16)
        self.assertEqual(sample.evidence_class, "EMULATED-MEASURED")
        self.assertIsNotNone(sample.receipt)
        self.assertEqual(sample.receipt["observed_tokens"], 16)
        self.assertEqual(sample.output_tokens, 16)
        self.assertGreater(sample.tokens_per_minute, 0.0)
        self.assertGreater(sample.ttft_ms, 0.0)
        self.assertGreater(sample.tpot_ms, 0.0)
        self.assertEqual(len(sample.generated_text.split()), 16)

    def test_j5_spike_dispatches_across_qualified_islands_and_refuses_multisite(self) -> None:
        report = dispatch_serving_spike(spike_tpm_demand=420_000.0)
        self.assertTrue(report["passed"])
        self.assertEqual(report["journey"], "J5")
        self.assertEqual(report["live_cpu_serving"]["evidence_class"], "EMULATED-MEASURED")
        self.assertEqual(len(report["live_cpu_serving"]["receipts"]), 4)
        self.assertGreater(report["live_cpu_serving"]["measured_tokens_per_minute"], 0.0)

        disp = report["dispatch"]
        self.assertEqual(disp["evidence_class"], "SIMULATED")
        self.assertEqual(disp["served_tpm"], 420_000.0)
        self.assertEqual(disp["shed_tpm"], 0.0)
        self.assertTrue(disp["slo_all_met"])
        self.assertEqual(disp["qualified_islands_used"], 2)

        refused_ids = [r["island_id"] for r in disp["refused_islands"]]
        self.assertIn("isl-unqualified-multisite-c", refused_ids)
        self.assertEqual(disp["routes"][0]["island_id"], "isl-serve-us-east-a")
        self.assertEqual(disp["routes"][1]["island_id"], "isl-serve-us-west-b")

    def test_5f1_enforces_tensor_parallel_and_max_oversubscription(self) -> None:
        """5-F1 regression: original oversub=3.0 vs max=2.0 and TP=16 on domain 8 must be refused."""
        islands = _default_j5_islands()
        islands[0]["fabric_profile"]["scale_out"]["oversubscription"]["value"] = 3.0
        report = dispatch_serving_spike(spike_tpm_demand=200_000.0, max_oversubscription=2.0, islands=islands)
        refused_map = {r["island_id"]: " ".join(r["reasons"]) for r in report["dispatch"]["refused_islands"]}
        self.assertIn("isl-serve-us-east-a", refused_map)
        self.assertIn("oversubscription_limit", refused_map["isl-serve-us-east-a"])

        # TP=16 on domain 8 refuses all 8-way islands with scale_up_domain
        report_tp16 = dispatch_serving_spike(spike_tpm_demand=200_000.0, tensor_parallel_degree=16)
        refused_tp16 = {r["island_id"]: " ".join(r["reasons"]) for r in report_tp16["dispatch"]["refused_islands"]}
        self.assertIn("scale_up_domain", refused_tp16["isl-serve-us-east-a"])
        self.assertIn("scale_up_domain", refused_tp16["isl-serve-us-west-b"])

    def test_5f2_and_as51_never_upgrade_backend_evidence_class_and_require_receipt(self) -> None:
        """5-F2 & AS-5-1 regression: SIMULATED backend sample must NOT be promoted to EMULATED-MEASURED."""
        class FixedSimulatedBackend:
            name = "fixture"

            def generate(self, prompt: str, max_tokens: int, as_of: str | None = None) -> ServingSample:
                today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
                return ServingSample("fixture", 1, 1, 8.0, 7.0, 15.0, 123.0, "fixture", "SIMULATED", today, receipt=None)

        rep = dispatch_serving_spike(backend=FixedSimulatedBackend())
        self.assertEqual(rep["live_cpu_serving"]["evidence_class"], "SIMULATED")
        self.assertEqual(rep["live_cpu_serving"]["receipts"], [])
        prom = render_m3_prometheus_metrics(rep)
        self.assertIn('coherent_stack_serving_cpu_tpm{backend="fixture",evidence_class="SIMULATED"} 123.0', prom)
        self.assertNotIn('evidence_class="EMULATED-MEASURED"', prom)

    def test_5f3_and_as52_http_backend_never_fabricates_ttft_tpot_or_usage(self) -> None:
        """5-F3 & AS-5-2 regression: missing usage block yields None counts/TPM and SIMULATED, never fabricated ratios."""
        with patch("urllib.request.urlopen") as mock_open, patch("time.perf_counter", side_effect=[0.0, 0.400]):
            mock_open.return_value.__enter__.return_value.read.return_value = b'{"choices":[{"text":"one"}]}'
            sample = OpenAICompatibleHttpBackend("http://fixture").generate("test", max_tokens=4)
            self.assertIsNone(sample.output_tokens)
            self.assertIsNone(sample.ttft_ms)
            self.assertIsNone(sample.tpot_ms)
            self.assertIsNone(sample.tokens_per_minute)
            self.assertEqual(sample.evidence_class, "SIMULATED")
            self.assertIsNone(sample.receipt)

    def test_5f5_and_as53_refuses_future_dated_fabric_and_uses_source_metric_labels(self) -> None:
        """5-F5 & AS-5-3 regression: future fabric parameter as_of=2999-01-01 refused; refused_islands is SIMULATED."""
        islands = _default_j5_islands()
        islands[0]["fabric_profile"]["scale_up"]["domain_size"]["as_of"] = "2999-01-01"
        report = dispatch_serving_spike(spike_tpm_demand=200_000.0, islands=islands, as_of="2026-12-12")
        refused_map = {r["island_id"]: " ".join(r["reasons"]) for r in report["dispatch"]["refused_islands"]}
        self.assertIn("isl-serve-us-east-a", refused_map)
        self.assertIn("future", refused_map["isl-serve-us-east-a"])

        prom = render_m3_prometheus_metrics(report)
        self.assertIn('coherent_stack_dispatch_refused_islands{journey="J5",evidence_class="SIMULATED"}', prom)

    def test_excessive_spike_sheds_overflow_instead_of_violating_slo(self) -> None:
        report = dispatch_serving_spike(spike_tpm_demand=900_000.0)
        disp = report["dispatch"]
        self.assertGreater(disp["shed_tpm"], 0.0)
        self.assertTrue(disp["slo_all_met"])
        self.assertFalse(report["passed"])

    def test_5f4_http_tool_guard_bounds_max_tokens_and_handles_bad_json(self) -> None:
        """5-F4 regression: /v1/completions enforces ToolGuard max_tokens <= 256 and returns 400 on bad JSON."""
        backend = CpuRealTokenBackend(hidden_dim=16, seed=3)
        report = dispatch_serving_spike(spike_tpm_demand=420_000.0, backend=backend)
        port = 19402
        ready = threading.Event()
        t = threading.Thread(
            target=serve_m3_http,
            kwargs={"report": report, "backend": backend, "port": port, "serve_seconds": 3, "ready_event": ready},
            daemon=True,
        )
        t.start()
        self.assertTrue(ready.wait(timeout=5.0))
        try:
            # 1. Valid request succeeds and returns observed usage + receipt
            client = OpenAICompatibleHttpBackend(f"http://127.0.0.1:{port}", model="cpu-tiny-decode-v1")
            sample = client.generate("coherent cluster test", max_tokens=12)
            self.assertEqual(sample.evidence_class, "EMULATED-MEASURED")
            self.assertEqual(sample.output_tokens, 12)
            self.assertGreater(sample.tokens_per_minute, 0.0)

            # 2. Unbounded max_tokens=999999 refused with HTTP 400 by ToolGuardGate
            req_big = Request(
                f"http://127.0.0.1:{port}/v1/completions",
                data=json.dumps({"prompt": "hi", "max_tokens": 999999}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(HTTPError) as ctx_big:
                urlopen(req_big, timeout=5)
            self.assertEqual(ctx_big.exception.code, 400)

            # 3. Malformed JSON returns HTTP 400 cleanly (no handler crash)
            req_bad = Request(
                f"http://127.0.0.1:{port}/v1/completions",
                data=b"{not valid json",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(HTTPError) as ctx_bad:
                urlopen(req_bad, timeout=5)
            self.assertEqual(ctx_bad.exception.code, 400)

            # 4. Non-finite spike_tpm_demand refused by ToolGuardGate on dispatch_serving_spike
            nan_rep = dispatch_serving_spike(spike_tpm_demand=float("nan"))
            self.assertEqual(nan_rep["tool_guard"]["decision"], "deny")
            self.assertFalse(nan_rep["passed"])
        finally:
            t.join(timeout=5)



class TestObservationTimes(unittest.TestCase):
    """5-F6. All network code here uses local mocks."""

    before = datetime.datetime(2030, 12, 31, 23, 59, 59, tzinfo=datetime.timezone.utc)
    after = before + datetime.timedelta(seconds=1)
    clock_path = "coherent_cluster_stack.m3_serving_dispatch._utc_now"
    response = {"choices": [{"text": "token"}], "usage": {"completion_tokens": 1}}

    def test_cpu_observes_each_completion_and_refuses_forged_dates(self):
        backend = CpuRealTokenBackend(hidden_dim=8)
        with patch(self.clock_path, side_effect=[self.before, self.after, self.after, self.after]):
            first = backend.generate("probe", 1)
            second = backend.generate("probe", 1)
            with self.assertRaises(ValueError):
                backend.generate("probe", 1, as_of="2030-12-31")
            recovered = backend.generate("probe", 1, as_of="2031-01-01")
        for sample, date in ((first, "2030-12-31"), (second, "2031-01-01"), (recovered, "2031-01-01")):
            self.assertEqual(sample.as_of, date)
            self.assertEqual(sample.receipt["as_of"], date)
            self.assertTrue(sample.receipt["observed_at"].startswith(date + "T"))
            self.assertTrue(sample.receipt["observed_at"].endswith("Z"))
        self.assertNotEqual(second.receipt["run_id"], recovered.receipt["run_id"])

    def test_j5_spanning_midnight_keeps_per_probe_dates_and_model_provenance(self):
        with patch(self.clock_path, side_effect=[self.before] * 2 + [self.after] * 3):
            report = dispatch_serving_spike()
        self.assertTrue(report["passed"])
        self.assertEqual(report["as_of"], "2031-01-01")
        self.assertEqual(report["observed_as_of"], "2031-01-01")
        self.assertEqual(report["observed_at"], "2031-01-01T00:00:00Z")
        live = report["live_cpu_serving"]
        self.assertEqual(live["observed_as_of"], "2031-01-01")
        self.assertEqual([r["as_of"] for r in live["receipts"]], ["2030-12-31"] * 2 + ["2031-01-01"] * 2)
        self.assertEqual(len({r["run_id"] for r in live["receipts"]}), 4)
        self.assertEqual(report["dispatch"]["model_assumptions_as_of"], "2026-12-12")
        self.assertEqual(report["dispatch"]["evidence_class"], "SIMULATED")

    def test_j5_earlier_evaluation_does_not_relabel_probes(self):
        with patch(self.clock_path, return_value=self.after):
            for bad in ("2031-01-02", "2030-02-30", True):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    dispatch_serving_spike(as_of=bad)
            report = dispatch_serving_spike(as_of="2026-12-12")
        self.assertTrue(report["passed"])
        self.assertEqual(report["as_of"], "2026-12-12")
        self.assertEqual(report["observed_as_of"], "2031-01-01")
        self.assertEqual([r["as_of"] for r in report["live_cpu_serving"]["receipts"]], ["2031-01-01"] * 4)

    def test_injected_clocks_use_utc_and_remain_fixtures(self):
        zone = datetime.timezone(datetime.timedelta(hours=3))
        times = iter([self.before.astimezone(zone), self.after.astimezone(zone)])
        backend = CpuRealTokenBackend(hidden_dim=8, clock=lambda: next(times))
        for date in ("2030-12-31", "2031-01-01"):
            sample = backend.generate("probe", 1, as_of=date)
            self.assertEqual(sample.as_of, date)
            self.assertIsNone(sample.receipt)
            self.assertEqual(sample.evidence_class, "SIMULATED")
        report = dispatch_serving_spike(clock=lambda: self.before.astimezone(zone))
        self.assertEqual(report["as_of"], "2030-12-31")
        self.assertFalse(report["passed"])
        self.assertEqual(report["live_cpu_serving"]["receipts"], [])
        self.assertEqual(report["live_cpu_serving"]["evidence_class"], "SIMULATED")
        self.assertIsNone(report["live_cpu_serving"]["measured_tokens_per_minute"])
        for bad in (self.before.replace(tzinfo=None), "2030-12-31", None):
            with self.subTest(bad=bad), self.assertRaises((TypeError, ValueError)):
                CpuRealTokenBackend(clock=lambda: bad).generate("bad", 1)

    @patch("urllib.request.urlopen")
    def test_http_observes_completion_and_rechecks_assertion_at_rollover(self, urlopen):
        client = OpenAICompatibleHttpBackend("http://fixture")
        urlopen.return_value.__enter__.return_value.read.return_value = json.dumps(self.response).encode()
        with patch(self.clock_path, return_value=self.before):
            with self.assertRaises(ValueError):
                client.generate("probe", 1, as_of="2099-01-01")
            urlopen.assert_not_called()
        with patch(self.clock_path, side_effect=[self.before, self.after]):
            with self.assertRaises(ValueError):
                client.generate("probe", 1, as_of="2030-12-31")
        with patch(self.clock_path, return_value=self.after):
            sample = client.generate("probe", 1)
        self.assertEqual(sample.as_of, "2031-01-01")
        self.assertEqual(sample.receipt["as_of"], sample.as_of)
        self.assertEqual(sample.receipt["observed_at"], "2031-01-01T00:00:00Z")
        self.assertIsNone(sample.ttft_ms)
        fixture = OpenAICompatibleHttpBackend("http://fixture", clock=lambda: self.before).generate("probe", 1)
        self.assertEqual(fixture.as_of, "2030-12-31")
        self.assertEqual(fixture.evidence_class, "SIMULATED")
        self.assertIsNone(fixture.receipt)

    @patch("urllib.request.urlopen")
    def test_http_cannot_promote_declared_simulations_or_invalid_usage(self, urlopen):
        client = OpenAICompatibleHttpBackend("http://fixture")
        for patch_body in (
            {"telemetry": {"evidence_class": "SIMULATED", "ttft_ms": 1.0}},
            {"telemetry": {"evidence_class": "EMULATED-MEASURED"}},
            {"evidence_class": "SIMULATED"},
            {"choices": []},
            {"usage": {"completion_tokens": True}},
            {"usage": {"completion_tokens": 2}},
            {"usage": {}},
        ):
            with self.subTest(body=patch_body):
                body = {**self.response, **patch_body}
                urlopen.return_value.__enter__.return_value.read.return_value = json.dumps(body).encode()
                sample = client.generate("probe", 1)
                self.assertEqual(sample.evidence_class, "SIMULATED")
                self.assertIsNone(sample.receipt)
                self.assertIsNone(sample.ttft_ms)

    @patch("urllib.request.urlopen")
    def test_http_server_receipt_must_cover_this_completion(self, urlopen):
        client = OpenAICompatibleHttpBackend("http://fixture")
        with patch(self.clock_path, return_value=self.after):
            code, body = _handle_completions_post(b'{"max_tokens":1}', CpuRealTokenBackend(), ToolGuardGate())
            self.assertEqual(code, 200)
            telemetry = body["telemetry"]
            for day, expected in (("2030-12-31", False), ("2031-01-02", False), ("2031-01-01", True)):
                telemetry["as_of"] = telemetry["receipt"]["as_of"] = day
                urlopen.return_value.__enter__.return_value.read.return_value = json.dumps(body).encode()
                sample = client.generate("probe", 1)
                self.assertEqual(sample.receipt is not None, expected)
                self.assertEqual(sample.ttft_ms is not None, expected)
                self.assertEqual(sample.tpot_ms is not None, expected)

    def test_j5_refuses_replayed_observations_from_custom_backend(self):
        sample = CpuRealTokenBackend().generate("probe", 1)

        class Replay:
            name = sample.backend_name

            def generate(self, prompt, max_tokens, as_of=None):
                return sample

        report = dispatch_serving_spike(backend=Replay())
        self.assertFalse(report["passed"])
        self.assertFalse(report["dispatch"]["backend_ready"])
        self.assertEqual(report["live_cpu_serving"]["receipts"], [])
        self.assertEqual(report["live_cpu_serving"]["evidence_class"], "SIMULATED")
        self.assertIsNone(report["live_cpu_serving"]["measured_tokens_per_minute"])
        self.assertNotIn('evidence_class="EMULATED-MEASURED"', render_m3_prometheus_metrics(report))
        gate = ToolGuardGate()
        code, response = _handle_completions_post(b"{}", Replay(), gate)
        self.assertEqual(code, 200)
        self.assertEqual(response["telemetry"]["evidence_class"], "SIMULATED")
        self.assertIsNone(response["telemetry"]["receipt"])

    def test_http_handler_refuses_client_dates_then_recovers(self):
        gate = ToolGuardGate()
        backend = CpuRealTokenBackend(hidden_dim=8)
        code, response = _handle_completions_post(b'{"as_of":"2099-01-01"}', backend, gate)
        self.assertEqual(code, 400)
        self.assertEqual(response["error"], "caller_as_of_not_allowed")
        with patch(self.clock_path, return_value=self.before):
            code, response = _handle_completions_post(b'{"max_tokens":1}', backend, gate)
        self.assertEqual(code, 200)
        self.assertEqual(response["telemetry"]["receipt"]["as_of"], "2030-12-31")


if __name__ == "__main__":
    unittest.main()
