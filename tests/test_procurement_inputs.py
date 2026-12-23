"""SIMULATED checks of the JSON input boundary and unchanged frozen evaluator."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from decimal import Decimal
from unittest.mock import patch

from coherent_cluster_stack import planner
from coherent_cluster_stack.cli import main
from coherent_cluster_stack.procurement import evaluate_json
from scorecard import evaluator, run

J6 = next(s for s in run.load_scenarios() if s["id"] == "J6")
RAW = json.dumps(J6)


class ProcurementInputs(unittest.TestCase):
    def reject_before_score(self, scenario):
        with patch.object(evaluator, "evaluate") as score:
            with self.assertRaises(ValueError):
                evaluate_json(json.dumps(scenario), evaluator=evaluator)
            score.assert_not_called()

    def test_whole_counts_and_unique_ids_before_placement(self):
        for group in ("islands", "jobs"):
            for n in (0, -1, True, 127.5, None, "128", float("nan"), float("inf")):
                with self.subTest(group=group, count=n):
                    case = deepcopy(J6)
                    case[group][0]["accelerators"] = n
                    with self.assertRaises(ValueError):
                        planner.plan(evaluator.public_view(case))
                    self.reject_before_score(case)
            case = deepcopy(J6)
            case[group].append(case[group][0])
            self.reject_before_score(case)
        case = deepcopy(J6)
        case["islands"][0]["accelerators"] = 256.0
        self.assertTrue(evaluate_json(json.dumps(case))["result"]["journey_pass"])

    def test_terms_and_explicit_expectation_are_required(self):
        for field, invalid in (("id", None), ("id", ""), ("jobs", {}), ("jobs", None), ("jobs", "")):
            with self.subTest(field=field, invalid=invalid), self.assertRaises(ValueError):
                planner.plan({**evaluator.public_view(J6), field: invalid})
        for terms in (None, {}, [], 0, {"lease_usd_per_accel_hour": -1}):
            case = deepcopy(J6)
            case["islands"][0]["procurement"] = terms
            with self.subTest(terms=terms), self.assertRaises(ValueError):
                planner.plan(evaluator.public_view(case))
            self.reject_before_score(case)
        for flag in (None, 1, "true", False):
            case = deepcopy(J6)
            case["ground_truth"]["expect"]["procurement_min_cost"] = flag
            self.reject_before_score(case)
        case = deepcopy(J6)
        del case["ground_truth"]["expect"]["procurement_min_cost"]
        self.reject_before_score(case)
        case["islands"][0]["procurement"]["lease_usd_per_accel_hour"] = -1
        self.reject_before_score(case)
        for key in ("jobs", "islands"):
            self.reject_before_score({**J6, key: []})
        case = deepcopy(J6)
        del case["islands"][0]["procurement"]
        case["islands"][0]["cost_per_accel_hour_usd"] = 1
        self.reject_before_score(case)

    def test_overflow_of_either_contract_or_combined_islands(self):
        for field in ("own_capex_usd_per_accel", "lease_usd_per_accel_hour", "own_opex_usd_per_accel_hour"):
            case = deepcopy(J6)
            case["islands"][0]["procurement"][field] = 1e308
            with self.subTest(field=field), self.assertRaises(ValueError):
                planner.plan(evaluator.public_view(case))
            self.reject_before_score(case)
        case = deepcopy(J6)
        first = case["islands"][0]
        second = {**deepcopy(first), "id": "second"}
        # Each maximum exceeds 9e307 USD. A mixed portfolio overflows even
        # though the all-lease and all-own totals would individually fit.
        first["procurement"]["lease_usd_per_accel_hour"] = 1.8e302
        second["procurement"]["own_capex_usd_per_accel"] = 2.5e306
        case["islands"].append(second)
        self.reject_before_score(case)
        del second["procurement"]
        second["cost_per_accel_hour_usd"] = 1.8e302
        self.reject_before_score(case)
        case["islands"].pop()
        self.assertTrue(evaluate_json(json.dumps(case))["result"]["journey_pass"])

    def test_overflow_of_hours_and_derived_unit_cost(self):
        case = deepcopy(J6)
        case["jobs"][0]["hours"] = 1e-308
        with self.assertRaisesRegex(ValueError, "cost_per_useful"):
            evaluate_json(json.dumps(case))
        case["horizon_hours"] = 1e308
        case["islands"][0]["procurement"].update(lease_usd_per_accel_hour=0, own_opex_usd_per_accel_hour=0)
        self.reject_before_score(case)

    def test_rounded_job_sum_can_overflow_an_unselected_lease(self):
        case = deepcopy(J6)
        case["horizon_hours"] = 0.19
        island = case["islands"][0]
        island["accelerators"] = 40
        island["procurement"]["lease_usd_per_accel_hour"] = 2.365385703766205e307
        first = case["jobs"][0]
        first.update(accelerators=16, hours=0.19)
        case["jobs"].append({**first, "id": "other", "accelerators": 24})
        self.assertGreater(16 * 0.19 + 24 * 0.19, 40 * 0.19)
        self.reject_before_score(case)

    def test_ambiguous_json_refused_before_planning(self):
        for text in ('{"k": 0, "k": 1}', "NaN", "Infinity", "-Infinity", "1e400", "1e-999",
                     "3.00031249999999999", "9007199254740993"):
            raw = RAW.replace('"lease_usd_per_accel_hour": 3.0', f'"lease_usd_per_accel_hour": {text}')
            with self.subTest(text=text), patch.object(planner, "plan") as proposed:
                with self.assertRaises(ValueError):
                    evaluate_json(raw)
                proposed.assert_not_called()
        with self.assertRaises(ValueError):
            evaluate_json(J6)

    def test_lost_digits_can_change_a_contract(self):
        view = evaluator.public_view(J6)
        view["horizon_hours"] = 1
        view["jobs"][0].update(accelerators=8, hours=1)
        terms = view["islands"][0]["procurement"]
        terms.update(own_capex_usd_per_accel=0.1875, own_opex_usd_per_accel_hour=0,
                     residual_fraction_at_horizon=0)
        terms["lease_usd_per_accel_hour"] = Decimal("3.00031249999999999")
        self.assertEqual(planner.plan(view)["procurement"]["island-p"], "lease")
        terms["lease_usd_per_accel_hour"] = 3.0003125
        self.assertEqual(planner.plan(view)["procurement"]["island-p"], "own")

    def test_only_public_fields_reach_planner_and_evaluator_has_final_verdict(self):
        case = deepcopy(J6)
        case["jobs"][0]["accelerators"] = 224
        case["islands"][0]["procurement"]["residual_fraction_at_horizon"] = 0.84745
        with patch.object(planner, "plan", wraps=planner.plan) as proposed:
            report = evaluate_json(json.dumps(case).encode(), evaluator=evaluator)
            proposed.assert_called_once_with(evaluator.public_view(case))
        self.assertEqual(report["plan"]["procurement"]["island-p"], "lease")
        self.assertEqual(report["result"], evaluator.evaluate(case, report["plan"]))
        self.assertFalse(report["result"]["journey_pass"])

    def test_hidden_terms_cannot_bypass_validation(self):
        case = deepcopy(J6)
        for key in ("procurement", "accelerators", "cost_per_accel_hour_usd"):
            case["ground_truth"]["actual_islands"] = {"island-p": {key: 0}}
            self.reject_before_score(case)
        case["ground_truth"]["actual_islands"] = {"other": {}}
        self.reject_before_score(case)

    def test_result_requires_valid_metrics_and_one_verdict_per_priced_island(self):
        raw = evaluate_json(RAW)["result"]
        for change in ({"cost_usd": -1}, {"cost_usd": float("inf")}, {"journey_pass": False},
                       {"checks": raw["checks"][1:]}, {"checks": raw["checks"] * 2}):
            with patch.object(evaluator, "evaluate", return_value={**raw, **change}), self.assertRaises(ValueError):
                evaluate_json(RAW, evaluator=evaluator)
        self.assertEqual(evaluate_json(RAW)["result"], raw)

    def test_cli_reports_refusal_without_traceback(self):
        for data, code in ((b"{", 2), (RAW.encode(), 0)):
            out, err = io.StringIO(), io.StringIO()
            with patch("sys.stdin", io.TextIOWrapper(io.BytesIO(data))), redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(main(["evaluate-j6", "-"]), code)
            if code:
                self.assertEqual(out.getvalue(), "")
                self.assertIn("refused", err.getvalue())
            else:
                self.assertEqual(json.loads(out.getvalue())["result"]["cost_usd"], 881280)
