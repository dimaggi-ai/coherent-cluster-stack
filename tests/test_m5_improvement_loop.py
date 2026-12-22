"""M5 tests: bounded self-improvement loop, manifest tamper refusal, regression revert, 3-strike stop & DoD."""

from __future__ import annotations

import pathlib
import unittest

from coherent_cluster_stack.m5_improvement_loop import (
    ImprovementHypothesis,
    _noop_reverse_islands_planner,
    _partial_fabric_only_planner,
    _regressing_relax_oversub_planner,
    format_improvement_log_rows,
    run_bounded_improvement_loop,
)
from coherent_cluster_stack.planner import plan as canonical_plan

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


class TestM5ImprovementLoop(unittest.TestCase):
    def test_m5_default_loop_reverts_regression_and_reaches_dod(self) -> None:
        report = run_bounded_improvement_loop(as_of="2026-12-22")
        self.assertTrue(report["passed"])
        self.assertTrue(report["dod_met"])
        self.assertTrue(report["manifest_verified"])
        self.assertTrue(report["audit_chain_valid"])
        self.assertEqual(report["stop_reason"], "definition_of_done_met")
        self.assertEqual(report["kept_count"], 2)
        self.assertEqual(report["reverted_count"], 1)
        self.assertEqual(report["iterations"][1]["decision"], "reverted")
        self.assertIn("regression", report["iterations"][1]["reason"])
        self.assertEqual(report["final_incumbent"]["losses"], 0)
        self.assertGreaterEqual(report["final_incumbent"]["wins"], 4)
        self.assertEqual(
            report["final_incumbent"]["journeys_passed"],
            report["final_incumbent"]["journeys_total"],
        )

        md = format_improvement_log_rows(report)
        self.assertIn("**reverted**", md)
        self.assertIn("**kept**", md)

    def test_m5_refuses_tampered_frozen_scorecard_manifest(self) -> None:
        report = run_bounded_improvement_loop(
            as_of="2026-12-22",
            manifest_verifier=lambda: ["changed: scenarios/J1.json"],
        )
        self.assertFalse(report["manifest_verified"])
        self.assertFalse(report["passed"])
        self.assertFalse(report["dod_met"])
        self.assertEqual(report["stop_reason"], "frozen_scorecard_tampered")
        self.assertEqual(report["iterations"], [])

    def test_m5_stops_after_three_consecutive_non_kept_iterations(self) -> None:
        hyps = [
            ImprovementHypothesis("H-noop-1", "No-op 1", "ref:1", _partial_fabric_only_planner),
            ImprovementHypothesis("H-reg-2", "Regression 2", "ref:2", _regressing_relax_oversub_planner),
            ImprovementHypothesis("H-noop-3", "No-op 3", "ref:3", _partial_fabric_only_planner),
            ImprovementHypothesis("H-never-run-4", "Must never execute after 3 strikes", "ref:4", canonical_plan),
        ]
        report = run_bounded_improvement_loop(
            hypotheses=hyps,
            baseline_planner=_partial_fabric_only_planner,
            max_consecutive_no_keep=3,
            as_of="2026-12-22",
        )
        self.assertEqual(report["stop_reason"], "max_consecutive_no_improvement_reached")
        self.assertEqual(report["iterations_executed"], 3)
        self.assertEqual(report["kept_count"], 0)
        self.assertEqual(report["reverted_count"], 3)
        self.assertEqual(report["consecutive_no_keep_final"], 3)
        executed_ids = [r["hypothesis_id"] for r in report["iterations"]]
        self.assertNotIn("H-never-run-4", executed_ids)
        self.assertTrue(report["audit_chain_valid"])

    def test_m5_non_finite_candidate_metric_is_refused_and_reverted(self) -> None:
        def fake_nan_scorer(_fn):
            return {
                "wins": 6,
                "losses": 0,
                "journeys_passed": 7,
                "journeys_total": 7,
                "passed": True,
                "candidate": {"metrics": {"useful_accelerator_hours": float("nan")}},
            }

        calls = {"n": 0}

        def mixed_scorer(fn):
            calls["n"] += 1
            if calls["n"] == 1:
                return {
                    "wins": 0,
                    "losses": 0,
                    "journeys_passed": 0,
                    "journeys_total": 7,
                    "passed": False,
                    "candidate": {"metrics": {"useful_accelerator_hours": 100.0}},
                }
            return fake_nan_scorer(fn)

        report = run_bounded_improvement_loop(
            hypotheses=[ImprovementHypothesis("H-nan", "NaN metric", "ref:nan", _noop_reverse_islands_planner)],
            as_of="2026-12-22",
            scorer=mixed_scorer,
        )
        self.assertEqual(report["kept_count"], 0)
        self.assertEqual(report["reverted_count"], 1)
        self.assertEqual(report["iterations"][0]["reason"], "non_finite_metric_refused")

    def test_improvement_log_exists_and_retains_reverted_entries(self) -> None:
        text = (REPO_ROOT / "IMPROVEMENT_LOG.md").read_text(encoding="utf-8")
        self.assertIn("**kept**", text)
        self.assertIn("**reverted**", text)
        self.assertIn("SIMULATED", text)

    def test_m5_rejects_invalid_max_consecutive_no_keep(self) -> None:
        for bad in (0, -1, True, False, 1.5, "3"):
            with self.subTest(max_consecutive_no_keep=bad):
                with self.assertRaises(ValueError):
                    run_bounded_improvement_loop(
                        max_consecutive_no_keep=bad,  # type: ignore[arg-type]
                        as_of="2026-12-22",
                    )

    def test_m5_rejects_invalid_as_of(self) -> None:
        for bad in ("2026-02-30", "not-a-date", "", "2026-12-2", "2026-12-22T00:00:00", 20261222):
            with self.subTest(as_of=bad):
                with self.assertRaises(ValueError):
                    run_bounded_improvement_loop(as_of=bad)  # type: ignore[arg-type]

    def test_m5_crashing_candidate_planner_is_reverted_cleanly_and_loop_continues(self) -> None:
        def _runtime_error_planner(_public_view):
            raise RuntimeError("synthetic planner boom")

        def _invalid_plan_planner(_public_view):
            # Triggers PlanError inside scorecard.evaluator when contract is violated
            return {"schema_version": "broken/v0"}

        hyps = [
            ImprovementHypothesis("H-crash-runtime", "Crashing planner (RuntimeError)", "ref:crash-rt", _runtime_error_planner),
            ImprovementHypothesis("H-crash-plan", "Malformed plan (PlanError)", "ref:crash-plan", _invalid_plan_planner),
            ImprovementHypothesis("H-recover-full", "Full planner recovers after crashes", "ref:recover", canonical_plan),
        ]
        report = run_bounded_improvement_loop(
            hypotheses=hyps,
            max_consecutive_no_keep=3,
            as_of="2026-12-22",
        )
        self.assertTrue(report["passed"])
        self.assertTrue(report["dod_met"])
        self.assertTrue(report["audit_chain_valid"])
        self.assertEqual(report["stop_reason"], "definition_of_done_met")
        self.assertEqual(report["iterations_executed"], 3)
        self.assertEqual(report["reverted_count"], 2)
        self.assertEqual(report["kept_count"], 1)

        rec0, rec1, rec2 = report["iterations"]
        self.assertEqual(rec0["decision"], "reverted")
        self.assertEqual(rec0["reason"], "planner_error:RuntimeError")
        self.assertEqual(rec0["tool_guard_decision"], "allow")
        self.assertTrue(rec0["audit_event_hash"])

        self.assertEqual(rec1["decision"], "reverted")
        self.assertEqual(rec1["reason"], "planner_error:PlanError")
        self.assertEqual(rec1["tool_guard_decision"], "allow")

        self.assertEqual(rec2["decision"], "kept")
        md = format_improvement_log_rows(report)
        self.assertIn("planner_error:RuntimeError", md)
        self.assertIn("planner_error:PlanError", md)


if __name__ == "__main__":
    unittest.main()
