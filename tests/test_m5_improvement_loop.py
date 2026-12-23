"""M5 tests: bounded self-improvement loop, manifest tamper refusal, regression revert, 3-strike stop & DoD."""

from __future__ import annotations

import pathlib
import unittest
from unittest.mock import Mock, patch

from coherent_cluster_stack.contracts import ToolGuardGate
from coherent_cluster_stack.m5_improvement_loop import (
    ImprovementHypothesis,
    _noop_reverse_islands_planner,
    _partial_fabric_only_planner,
    _regressing_relax_oversub_planner,
    format_improvement_log_rows,
    run_bounded_improvement_loop,
)
from coherent_cluster_stack.planner import plan as canonical_plan
from scorecard import baseline_naive
from scorecard.run import load_scenarios, score

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _dispatch(left, *, omit_reserve=False):
    def planner(view):
        plan = canonical_plan(view)
        if omit_reserve:
            plan["reserve"] = []
        for shares in plan["dispatch"].values():
            if len(shares) == 2:
                a, b = shares
                shares[a], shares[b] = left, 1 - left
        return plan

    return planner


class TestM5ImprovementLoop(unittest.TestCase):
    def test_m5_checks_dispatch_against_last_kept_plan_and_recovers(self) -> None:
        # Each split beats the naive baseline. Only the last stays within
        # the frozen 2% throughput tolerance of the newly kept incumbent.
        report = run_bounded_improvement_loop([
            ImprovementHypothesis("fabric", "Fabric only", "ref:1", _partial_fabric_only_planner),
            ImprovementHypothesis("skew", "Lose J5 and throughput", "ref:2", _dispatch(0.80)),
            ImprovementHypothesis("slo", "Pass J5 but lose throughput", "ref:3", _dispatch(0.68)),
            ImprovementHypothesis("margin", "At tolerance", "ref:4", _dispatch(0.6675)),
        ])
        self.assertEqual([r["decision"] for r in report["iterations"]], ["kept", "reverted", "reverted", "kept"])
        first, skew, slo, margin = report["iterations"]
        self.assertIn("J5", skew["reason"])
        self.assertIn("tokens_per_minute_at_slo", slo["reason"])
        self.assertEqual(margin["before"], first["after"])
        self.assertTrue(report["passed"])

    def test_m5_rejects_cumulative_drift_from_start_or_later_best(self) -> None:
        # Both steps are ties versus their predecessor, but the total loss
        # from 1,650,000 to 1,602,000 tokens/minute exceeds tolerance.
        steps = [
            ImprovementHypothesis("first", "Fix J7", "ref:1", _dispatch(0.665, omit_reserve=True)),
            ImprovementHypothesis("drift", "Fix J4", "ref:2", _dispatch(0.68)),
            ImprovementHypothesis("recover", "At tolerance", "ref:3", _dispatch(0.6675)),
        ]
        for baseline in (_partial_fabric_only_planner, None):
            with self.subTest(baseline=baseline):
                start = [] if baseline else [
                    ImprovementHypothesis("fabric", "Fabric only", "ref:0", _partial_fabric_only_planner)
                ]
                report = run_bounded_improvement_loop(start + steps, baseline_planner=baseline)
                self.assertEqual(
                    [r["decision"] for r in report["iterations"]],
                    ["kept"] * len(start) + ["kept", "reverted", "kept"],
                )
                self.assertIn("tokens_per_minute_at_slo", report["iterations"][-2]["reason"])
                self.assertTrue(report["passed"])

    def test_m5_rejects_cumulative_cost_increase_after_a_new_low(self) -> None:
        def extra_reserve(only_first):
            def planner(view):
                plan = canonical_plan(view)
                if view["id"] == "J1":
                    plan["reserve"] = [{"island": "island-a", "accelerators": 44}]
                elif only_first:
                    plan["reserve"] = []
                return plan

            return planner

        planners = [_partial_fabric_only_planner, extra_reserve(True), extra_reserve(False), canonical_plan]
        report = run_bounded_improvement_loop([
            ImprovementHypothesis(str(i), "Reserve sizing", "ref:reserve", plan) for i, plan in enumerate(planners)
        ])
        self.assertEqual([r["decision"] for r in report["iterations"]], ["kept", "kept", "reverted", "kept"])
        self.assertIn("cost_per_useful_accelerator_hour_usd", report["iterations"][2]["reason"])
        self.assertTrue(report["passed"])

    def test_m5_guard_rejection_does_not_set_a_new_best(self) -> None:
        class VerifyAfterFirstAttempt(ToolGuardGate):
            def execute_guarded(self, **kwargs):
                return super().execute_guarded(
                    **kwargs, verifier=lambda result: kwargs["proposed_params"]["iteration"] > 1
                )

        report = run_bounded_improvement_loop(
            [
                ImprovementHypothesis("blocked", "Full throughput", "ref:1", canonical_plan),
                ImprovementHypothesis("retry", "Within incumbent tolerance", "ref:2", _dispatch(0.68)),
            ],
            baseline_planner=_dispatch(0.665, omit_reserve=True),
            gate=VerifyAfterFirstAttempt(),
        )
        blocked, retry = report["iterations"]
        self.assertEqual(blocked["decision"], "reverted")
        self.assertIn("escalate", blocked["reason"])
        self.assertEqual(retry["decision"], "kept")
        self.assertTrue(report["passed"])

    def test_m5_logs_fewer_losses_without_relaxing_promotion(self) -> None:
        def extra_intervention(view):
            plan = _partial_fabric_only_planner(view)
            for action in plan["actions"]:
                if action["id"] == "rebalance-ecmp":
                    action["decision"] = "escalate"
            return plan

        report = run_bounded_improvement_loop(
            [ImprovementHypothesis("retry", "Remove extra intervention", "ref:1", _partial_fabric_only_planner)],
            baseline_planner=extra_intervention,
        )
        record, = report["iterations"]
        self.assertEqual(record["decision"], "reverted")
        self.assertIn("losses 1->0", record["reason"])

    def test_m5_cannot_swap_passing_journeys_for_more_wins(self) -> None:
        def no_reserve(view):
            plan = canonical_plan(view)
            plan["reserve"] = []
            return plan

        def deny_actions(view):
            plan = canonical_plan(view)
            for action in plan["actions"]:
                action["decision"] = "deny"
            return plan

        report = run_bounded_improvement_loop(
            [ImprovementHypothesis("swap", "Fix J4 but lose J7", "ref:swap", deny_actions)],
            baseline_planner=no_reserve,
        )
        record, = report["iterations"]
        self.assertEqual(record["before"]["journeys"], record["after"]["journeys"])
        self.assertGreater(record["after"]["wins"], record["before"]["wins"])
        self.assertEqual(record["decision"], "reverted")
        self.assertIn("J7", record["reason"])
        self.assertEqual(report["starting_baseline"], report["final_incumbent"])

    def test_m5_does_not_consume_hypotheses_after_completion(self) -> None:
        def queue(include_full=False):
            if include_full:
                yield ImprovementHypothesis("full", "Full plan", "ref:full", canonical_plan)
            self.fail("consumed a hypothesis after completion")

        for hypotheses in ([], queue()):
            report = run_bounded_improvement_loop(hypotheses, baseline_planner=canonical_plan)
            self.assertEqual(report["stop_reason"], "definition_of_done_met")
            self.assertEqual(report["iterations"], [])
            self.assertTrue(report["passed"])

        report = run_bounded_improvement_loop(queue(include_full=True))
        self.assertEqual(report["iterations_executed"], 1)
        self.assertTrue(report["passed"])

    def test_m5_interrupted_baseline_refuses_before_queue_or_guard(self) -> None:
        def interrupted(view):
            raise RuntimeError("private fixture detail")

        full = ImprovementHypothesis("full", "Full plan", "ref:full", canonical_plan)
        for source in ({"baseline_planner": interrupted}, {"scorer": interrupted}):
            with self.subTest(source=source):
                queue = iter([full])
                gate = ToolGuardGate()
                report = run_bounded_improvement_loop(queue, gate=gate, **source)
                self.assertFalse(report["passed"])
                self.assertFalse(report["dod_met"])
                self.assertEqual(report["stop_reason"], "invalid_baseline_score")
                self.assertEqual(report["iterations"], [])
                self.assertEqual(gate.audit_trail, [])
                self.assertNotIn("private fixture detail", str(report))
                self.assertTrue(run_bounded_improvement_loop(queue, gate=gate)["passed"])

        with self.assertRaises(KeyboardInterrupt):
            run_bounded_improvement_loop(scorer=Mock(side_effect=KeyboardInterrupt))

    def test_m5_reuses_only_the_frozen_scorers_reference(self) -> None:
        with patch.object(baseline_naive, "plan", wraps=baseline_naive.plan) as planner:
            run_bounded_improvement_loop([])
            # One frozen reference and one evaluation of the naive planner as incumbent.
            self.assertEqual(planner.call_count, 2 * len(load_scenarios()))

        def custom(fn):
            result = score(fn)
            result.pop("baseline")
            return result

        self.assertTrue(run_bounded_improvement_loop(scorer=custom)["passed"])

    def test_m5_missing_evidence_is_distinct_from_a_planner_key_error(self) -> None:
        def crash(view):
            raise KeyError("private fixture detail")

        def incomplete(fn):
            result = score(fn)
            if fn is _partial_fabric_only_planner:
                del result["candidate"]
            return result

        report = run_bounded_improvement_loop([
            ImprovementHypothesis("crash", "Planner crash", "ref:1", crash),
            ImprovementHypothesis("missing", "Missing score", "ref:2", _partial_fabric_only_planner),
            ImprovementHypothesis("retry", "Recover", "ref:3", canonical_plan),
        ], scorer=incomplete)
        crashed, missing, retry = report["iterations"]
        self.assertEqual(crashed["reason"], "planner_error:KeyError")
        self.assertEqual(missing["reason"], "invalid_candidate_score")
        self.assertIn("invalid_candidate_score", format_improvement_log_rows(report))
        self.assertNotIn("private fixture detail", str(report))
        self.assertEqual(retry["decision"], "kept")
        self.assertTrue(report["passed"])

    def test_m5_rejects_incomplete_or_inconsistent_scores_and_recovers(self) -> None:
        for defect in ("missing metric", "missing ID", "duplicate journey", "unknown journey", "bad flag", "wrong count"):
            with self.subTest(defect=defect):
                bad = score(canonical_plan)
                journeys = bad["candidate"]["journeys"]
                if defect == "missing metric":
                    bad["candidate"]["metrics"].pop("tokens_per_minute_at_slo")
                elif defect == "missing ID":
                    journeys[0].pop("scenario")
                elif defect == "duplicate journey":
                    journeys[0] = journeys[1]
                elif defect == "unknown journey":
                    journeys[0]["scenario"] = "unknown"
                elif defect == "bad flag":
                    bad["passed"] = "False"
                else:
                    bad["wins"] -= 1

                baseline = run_bounded_improvement_loop([], scorer=lambda fn: bad)
                self.assertFalse(baseline["passed"])
                self.assertFalse(baseline["dod_met"])
                scores = iter([score(_partial_fabric_only_planner), bad, score(canonical_plan)])
                report = run_bounded_improvement_loop(
                    [ImprovementHypothesis(i, i, i, canonical_plan) for i in ("bad", "recovery")],
                    scorer=lambda fn: next(scores),
                )
                self.assertEqual([r["decision"] for r in report["iterations"]], ["reverted", "kept"])
                self.assertNotIn("planner_error", format_improvement_log_rows(report))
                self.assertTrue(report["passed"])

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
        def mixed_scorer(fn):
            result = score(fn)
            if fn is _noop_reverse_islands_planner:
                result["candidate"]["metrics"]["useful_accelerator_hours"] = float("nan")
            return result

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
