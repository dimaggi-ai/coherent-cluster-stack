"""Unit, chaos, and combined 52/52 historical regression coverage tests for M11 (S48-S52)."""

from __future__ import annotations

import io
import json
import pathlib
import sys
import unittest
from contextlib import redirect_stdout

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from coherent_cluster_stack import m11_runtime_chaos_guardrails as m11  # noqa: E402
from tests import test_ci_guardrails_corpus as corpus_mod  # noqa: E402
from tools import ci_guardrails as cg  # noqa: E402


class TestM11RuntimeChaosGuardrails(unittest.TestCase):
    def test_s48_posix_flock_and_escaped_descendant_probe(self) -> None:
        res = m11.run_s48_flock_descendant_race_probe()
        self.assertTrue(res["passed"], res)
        self.assertEqual(res["evidence_class"], "EMULATED-MEASURED")
        self.assertTrue(res["competing_flock_blocked"])
        self.assertTrue(res["claim_retained_as_stop_unknown"])
        self.assertTrue(res["zero_survivors_after_cleanup"])

    def test_s49_datasheet_calibration_drift_probe(self) -> None:
        res = m11.run_s49_datasheet_calibration_drift_probe()
        self.assertTrue(res["passed"], res)
        self.assertEqual(res["evidence_class"], "SIMULATED")
        self.assertTrue(res["silent_drift_detected"])
        self.assertTrue(res["bom_pin_tamper_detected"])
        self.assertTrue(res["future_provenance_refused"])

    def test_s50_wallclock_receipt_ttl_race_probe(self) -> None:
        res = m11.run_s50_wallclock_receipt_ttl_race_probe()
        self.assertTrue(res["passed"], res)
        self.assertTrue(res["fresh_accepted"])
        self.assertIn("stale_receipt_age", str(res["late_ttl_refusal"]))
        self.assertIn("receipt_predates_run", str(res["clock_skew_refusal"]))

    def test_s51_sqlite_wal_contention_probe(self) -> None:
        res = m11.run_s51_sqlite_wal_contention_probe(num_threads=8, ops_per_thread=15)
        self.assertTrue(res["passed"], res)
        self.assertEqual(res["evidence_class"], "EMULATED-MEASURED")
        self.assertEqual(res["journal_mode"], "wal")
        self.assertEqual(res["integrity_check"], "ok")
        self.assertEqual(res["final_generation"], 120)
        self.assertEqual(res["stale_writes_rejected"], 120)
        self.assertEqual(res["uncaught_errors"], [])

    def test_s52_optical_routing_cycle_and_partition_probe(self) -> None:
        res = m11.run_s52_optical_routing_cycle_probe()
        self.assertTrue(res["passed"], res)
        self.assertTrue(res["tool_guard_escalated"])
        self.assertTrue(res["audit_chain_verified"])
        # Direct unit check for bounded max_hops refusal
        long_chain = {"n0": ["n1"], "n1": ["n2"], "n2": ["n3"], "n3": []}
        bounded = m11.plan_bounded_optical_failover(long_chain, "n0", "n3", max_hops=2)
        self.assertEqual(bounded["status"], "refused")
        self.assertIn("no_failover_path", str(bounded["reason"]))

    def test_combined_static_plus_runtime_guardrails_prevent_52_of_52_corpus_cases(self) -> None:
        """Proves M10 static guardrails (47/52) + M11 runtime/chaos guardrails (5/52) = 52/52 (100.0%)."""
        static_caught: set[str] = set()
        non_static_ids: set[str] = set()
        for case in corpus_mod.CORPUS:
            if case.expected_rule is None:
                non_static_ids.add(case.case_id)
            else:
                hits = corpus_mod._eval_case(case, case.buggy, cg.ALL_RULES)
                if any(v.rule == case.expected_rule for v in hits):
                    static_caught.add(case.case_id)

        runtime_report = m11.run_m11_runtime_chaos_suite(wal_threads=6, wal_ops_per_thread=10)
        self.assertTrue(runtime_report["all_passed"], runtime_report)
        runtime_caught = {
            probe["case_id"]
            for probe in runtime_report["probes"].values()
            if probe.get("passed") is True
        }

        self.assertEqual(len(static_caught), 47)
        self.assertEqual(runtime_caught, non_static_ids)
        self.assertEqual(len(static_caught | runtime_caught), len(corpus_mod.CORPUS))
        self.assertEqual(len(static_caught | runtime_caught), 52)

    def test_m11_mcp_tools_list_deepcopy_and_cli_strict_json(self) -> None:
        r1 = m11.handle_m11_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        orig = r1["result"]["tools"][0]["name"]
        r1["result"]["tools"][0]["name"] = "TAMPERED"
        r2 = m11.handle_m11_mcp_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(r2["result"]["tools"][0]["name"], orig)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = m11.main(["--wal-threads", "4", "--wal-ops-per-thread", "5"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed["all_passed"])
        self.assertEqual(parsed["probes_passed"], 5)

    def test_bool_inputs_refused_in_m11_probes(self) -> None:
        with self.assertRaises(ValueError):
            m11.run_s48_flock_descendant_race_probe(timeout_seconds=True)
        with self.assertRaises(ValueError):
            m11.run_s51_sqlite_wal_contention_probe(num_threads=True)
        with self.assertRaises(ValueError):
            m11.plan_bounded_optical_failover({}, "a", "b", max_hops=True)


if __name__ == "__main__":
    unittest.main()
