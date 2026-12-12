"""Unit tests for M3 Serving and Dispatch Harness (J5)."""

from __future__ import annotations

import threading
import unittest
from urllib.request import Request, urlopen
import json

from coherent_cluster_stack.m3_serving_dispatch import (
    CpuRealTokenBackend,
    OpenAICompatibleHttpBackend,
    dispatch_serving_spike,
    render_m3_prometheus_metrics,
    serve_m3_http,
)


class TestM3ServingDispatch(unittest.TestCase):
    def test_cpu_real_token_backend_measures_positive_tpm(self) -> None:
        backend = CpuRealTokenBackend(hidden_dim=32, seed=7)
        sample = backend.generate("coherent cluster dispatch probe", max_tokens=16)
        self.assertEqual(sample.evidence_class, "EMULATED-MEASURED")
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
        self.assertGreater(report["live_cpu_serving"]["measured_tokens_per_minute"], 0.0)

        disp = report["dispatch"]
        self.assertEqual(disp["evidence_class"], "SIMULATED")
        self.assertEqual(disp["served_tpm"], 420_000.0)
        self.assertEqual(disp["shed_tpm"], 0.0)
        self.assertTrue(disp["slo_all_met"])
        self.assertEqual(disp["qualified_islands_used"], 2)

        refused_ids = [r["island_id"] for r in disp["refused_islands"]]
        self.assertIn("isl-unqualified-multisite-c", refused_ids)

        # Primary (lower $/Mtok) should be filled before secondary
        self.assertEqual(disp["routes"][0]["island_id"], "isl-serve-us-east-a")
        self.assertEqual(disp["routes"][1]["island_id"], "isl-serve-us-west-b")

    def test_excessive_spike_sheds_overflow_instead_of_violating_slo(self) -> None:
        report = dispatch_serving_spike(spike_tpm_demand=900_000.0)
        disp = report["dispatch"]
        self.assertGreater(disp["shed_tpm"], 0.0)
        self.assertTrue(disp["slo_all_met"])
        self.assertFalse(report["passed"])  # Unmet demand fails full-service pass check

    def test_prometheus_metrics_include_evidence_class(self) -> None:
        report = dispatch_serving_spike(spike_tpm_demand=420_000.0)
        prom = render_m3_prometheus_metrics(report)
        self.assertIn('coherent_stack_serving_cpu_tpm{backend="cpu-tiny-decode-v1",evidence_class="EMULATED-MEASURED"}', prom)
        self.assertIn('coherent_stack_dispatch_served_tpm{journey="J5",evidence_class="SIMULATED"} 420000.0', prom)
        self.assertIn('coherent_stack_dispatch_refused_islands{journey="J5",evidence_class="EMULATED-MEASURED"} 1', prom)

    def test_openai_compatible_http_roundtrip(self) -> None:
        backend = CpuRealTokenBackend(hidden_dim=16, seed=3)
        report = dispatch_serving_spike(spike_tpm_demand=420_000.0, backend=backend)
        port = 19401
        t = threading.Thread(
            target=serve_m3_http,
            kwargs={"report": report, "backend": backend, "port": port, "serve_seconds": 3},
            daemon=True,
        )
        t.start()
        try:
            client = OpenAICompatibleHttpBackend(f"http://127.0.0.1:{port}", model="cpu-tiny-decode-v1")
            sample = client.generate("coherent cluster test", max_tokens=12)
            self.assertEqual(sample.evidence_class, "EMULATED-MEASURED")
            self.assertEqual(sample.output_tokens, 12)
            self.assertGreater(sample.tokens_per_minute, 0.0)

            with urlopen(f"http://127.0.0.1:{port}/m3/j5", timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data["passed"])
        finally:
            t.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
