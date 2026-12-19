"""SIMULATED serving variants of the frozen J6 scenario, changed only in memory."""

import io
import json
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from decimal import Decimal
from unittest.mock import patch

from coherent_cluster_stack import planner
from coherent_cluster_stack.cli import main
from coherent_cluster_stack.procurement import evaluate_json
from scorecard import evaluator, run

J6 = next(s for s in run.load_scenarios() if s["id"] == "J6")
RATE = "tokens_per_min_per_accel"
PEAK = "peak_demand_tokens_per_min"
COST = "cost_per_accel_hour_usd"


def serving(single=True):
    scenario = deepcopy(J6)
    scenario["jobs"][0].update(kind="serving", single_fabric=single, peak_demand_tokens_per_min=350_000)
    return scenario


def split():
    scenario = serving(False)
    first = scenario["islands"][0]
    first["accelerators"] = 64
    scenario["islands"].append({**first, "id": "island-q", RATE: 6000})
    return scenario


class ServingInputs(unittest.TestCase):
    def test_cli_single_fabric_refusal_then_correction(self):
        case = serving()
        for rate, code in ((True, 2), (3000, 0)):
            case["islands"][0][RATE] = rate
            stdin = io.TextIOWrapper(io.BytesIO(json.dumps(case).encode()))
            out, err = io.StringIO(), io.StringIO()
            with patch("sys.stdin", stdin), redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(main(["evaluate-j6", "-"]), code)
            if code:
                self.assertEqual(out.getvalue(), "")
                self.assertIn(RATE, err.getvalue())
                continue
            report = json.loads(out.getvalue())
            self.assertEqual(report["evidence"], "SIMULATED")
            plan = report["plan"]
            self.assertEqual(plan["allocations"], [{"job": "train-128", "island": "island-p", "accelerators": 128}])
            self.assertEqual(plan["dispatch"], {"train-128": {"island-p": 1.0}})
            self.assertEqual(plan["reserve"], [])
            self.assertEqual(report["result"], evaluator.evaluate(case, plan))
            self.assertEqual(report["result"]["tokens_per_minute_at_slo"], 350_000)
            self.assertEqual(report["result"]["cost_usd"], 128 * 2160 * 3)

    def test_only_allocated_serving_jobs_dispatch(self):
        case = split()
        job = case["jobs"][0]
        job["single_fabric"] = True
        refused = evaluate_json(json.dumps(case))
        self.assertFalse(refused["result"]["journey_pass"])
        self.assertEqual(refused["plan"]["refusals"][0]["job"], job["id"])
        self.assertEqual(refused["plan"]["allocations"], [])
        self.assertEqual(refused["plan"]["dispatch"], {})
        self.assertEqual(refused["result"]["cost_usd"], 0)

        del job["single_fabric"]
        recovered = evaluate_json(json.dumps(case))
        self.assertTrue(recovered["result"]["journey_pass"])
        self.assertEqual(recovered["plan"]["dispatch"], {"train-128": {"island-p": 1 / 3, "island-q": 2 / 3}})
        self.assertAlmostEqual(recovered["result"]["tokens_per_minute_at_slo"], 350_000)
        job["single_fabric"] = False
        self.assertEqual(evaluate_json(json.dumps(case)), recovered)

    def test_training_does_not_require_rates_or_lose_its_reserve(self):
        case = deepcopy(J6)
        del case["islands"][0][RATE]
        plan = evaluate_json(json.dumps(case))["plan"]
        self.assertEqual(plan["dispatch"], {})
        self.assertEqual(plan["reserve"], [{"island": "island-p", "accelerators": 8}])
        case["islands"][0][RATE] = 3000
        case["jobs"].append({**serving()["jobs"][0], "id": "serve", "accelerators": 64})
        mixed = evaluate_json(json.dumps(case))["plan"]
        self.assertEqual(mixed["reserve"], plan["reserve"])
        self.assertEqual(mixed["dispatch"], {"serve": {"island-p": 1.0}})

    def reject_input(self, case):
        with patch.object(planner, "plan") as propose:
            with self.assertRaises(ValueError):
                evaluate_json(json.dumps(case))
            propose.assert_not_called()
        with self.assertRaises(ValueError):
            planner.plan(evaluator.public_view(case))

    def test_invalid_rates_and_flags_refused_before_placement(self):
        for single in (True, False):
            for rows, key in (("islands", RATE), ("jobs", PEAK)):
                case = serving(single)
                del case[rows][0][key]
                self.reject_input(case)
                for invalid in (True, False, 0, -1, "1", None, {}, [], float("nan"), float("inf"), -float("inf")):
                    with self.subTest(single=single, key=key, invalid=invalid):
                        case[rows][0][key] = invalid
                        self.reject_input(case)
        for flag in (1, 0, "false", "true", None, [], {}):
            with self.subTest(flag=flag):
                self.reject_input(serving(flag))
        case = serving()
        case["islands"].append({**case["islands"][0], "id": "unused", RATE: True})
        self.reject_input(case)

    def test_derived_range_errors_refused_before_scoring(self):
        # A peak cap could hide infinite capacity. A tiny ratio or assigned
        # demand could round to zero on an island with a real allocation.
        for case, rates, peak in (
            (serving(), [1e308], 350_000),
            (split(), [1.5e306, 1.5e306], 350_000),
            (split(), [1e-300, 1e300], 350_000),
            (split(), [3000, 6000], 5e-324),
        ):
            with self.subTest(rates=rates, peak=peak), patch.object(evaluator, "evaluate") as score:
                case["jobs"][0][PEAK] = peak
                for island, rate in zip(case["islands"], rates):
                    island[RATE] = rate
                with self.assertRaises(ValueError):
                    evaluate_json(json.dumps(case), evaluator=evaluator)
                score.assert_not_called()

    def test_numeric_one_and_fractions_across_concurrent_calls(self):
        def score(rate):
            case = serving(False)
            case["islands"][0][RATE] = rate
            case["jobs"][0][PEAK] = 128.5
            return evaluate_json(json.dumps(case), evaluator=evaluator)["result"]["tokens_per_minute_at_slo"]

        with ThreadPoolExecutor(max_workers=3) as workers:
            self.assertEqual(list(workers.map(score, [1, 0.25, 1.5])), [128, 32, 128.5])

    def test_cost_per_rate_includes_fractional_and_subnormal_rates(self):
        for rates, costs, expected in (
            ((0.25, 0.9), (2.5, 2.5), 1),
            ((0.5, 0.75), (1, 1.25), 1),
            ((0.5, 0.75), (1, 2), 0),
            ((5e-324, 1e-323), (1, 1), 1),
        ):
            case = serving()
            case["jobs"][0][PEAK] = 100
            first = case["islands"][0]
            case["islands"].append({**first, "id": "island-q"})
            for i, island in enumerate(case["islands"]):
                island[RATE] = rates[i]
                island["cost_per_accel_hour_usd"] = costs[i]
            winner = case["islands"][expected]["id"]
            for reverse in (False, True):
                with self.subTest(rates=rates, costs=costs, reverse=reverse):
                    if reverse:
                        case["islands"].reverse()
                    report = evaluate_json(json.dumps(case))
                    self.assertEqual(report["plan"]["dispatch"], {"train-128": {winner: 1.0}})
                    self.assertEqual(report["result"]["tokens_per_minute_at_slo"], min(100, 128 * rates[expected]))

    def test_equal_ratios_prefer_free_capacity_then_input_order(self):
        case = serving()
        first = case["islands"][0]
        first[RATE] = 0.5  # default hourly cost of 2.5
        case["islands"].append({**first, "id": "island-q", RATE: 0.25, "cost_per_accel_hour_usd": 1.25})
        case["jobs"].append({**case["jobs"][0], "id": "serve-2"})
        for _ in range(2):
            plan = planner.plan(evaluator.public_view(case))
            self.assertEqual([a["island"] for a in plan["allocations"]], [i["id"] for i in case["islands"]])
            case["islands"].reverse()

        # This integer is float-representable, but printing it as a float
        # changes its decimal digits. Equal costs and rates must still tie.
        for i, value in enumerate((1, 1_000_000_000_000_000_128)):
            case["islands"][i].update(cost_per_accel_hour_usd=value, tokens_per_min_per_accel=value)
        self.assertEqual(evaluate_json(json.dumps(case))["plan"]["dispatch"]["train-128"], {"island-p": 1.0})

    def test_explicit_placement_cost_checked_before_any_job_runs(self):
        mixed = deepcopy(J6)
        mixed["jobs"].append({**serving()["jobs"][0], "id": "serve"})
        for case in (serving(), deepcopy(J6), mixed):
            island = case["islands"][0]
            for invalid in (True, False, "0.1", "-1", None, [], {}, -1.5, float("nan"), float("inf")):
                with self.subTest(jobs=len(case["jobs"]), kind=case["jobs"][0]["kind"], cost=invalid):
                    island[COST] = invalid
                    with patch.object(planner, "_island_qualifies_for_job") as qualify:
                        self.reject_input(case)
                        qualify.assert_not_called()
            island[COST] = 0.1
            self.assertTrue(evaluate_json(json.dumps(case))["result"]["journey_pass"])

    def test_direct_decimal_cost_preserves_digits_and_bounds_exponents(self):
        view = evaluator.public_view(serving())
        first = view["islands"][0]
        first[COST] = Decimal("1.00000000000000000001")
        view["islands"].append({**first, "id": "cheaper", COST: Decimal("1.0")})
        self.assertEqual(planner.plan(view)["dispatch"], {"train-128": {"cheaper": 1.0}})
        for price in ("1e999999999", "1e-999999999", "-1e-999999999", "Infinity", "NaN", "sNaN"):
            first[COST] = Decimal(price)
            with self.subTest(price=price), self.assertRaisesRegex(ValueError, COST):
                planner.plan(view)
        first[COST] = Decimal("0e-999999999")
        self.assertEqual(planner.plan(view)["dispatch"], {"train-128": {"island-p": 1.0}})

    def test_training_compares_exact_prices_before_free_capacity(self):
        view = evaluator.public_view(J6)
        first = view["islands"][0]
        second = {**first, "id": "island-q"}
        view["islands"].append(second)
        first["accelerators"] = 512
        first[COST] = Decimal("2.50000000000000000001")
        self.assertEqual(planner.plan(view)["allocations"][0]["island"], second["id"])  # default 2.50
        first[COST] = Decimal("1.00000000000000000001")
        second[COST] = Decimal("1.0")
        self.assertEqual(planner.plan(view)["allocations"][0]["island"], second["id"])
        first[COST] = second[COST]
        view["islands"].reverse()
        self.assertEqual(planner.plan(view)["allocations"][0]["island"], first["id"])

    def test_free_prices_tie_even_for_different_rates(self):
        case = serving()
        first = case["islands"][0]
        first[COST] = 0
        first[RATE] = 0.25
        case["islands"].append({**first, "id": "faster", RATE: 0.9})
        for _ in range(2):
            winner = case["islands"][0]["id"]
            self.assertEqual(evaluate_json(json.dumps(case))["plan"]["dispatch"], {"train-128": {winner: 1.0}})
            case["islands"].reverse()

    def test_aggregate_overflow_refused_before_scoring_and_recovery(self):
        case = serving()
        case["islands"][0][RATE] = 1e306
        case["jobs"][0][PEAK] = 1e308
        case["jobs"].append({**case["jobs"][0], "id": "serve-2"})
        with self.assertRaisesRegex(ValueError, "Aggregate serving"):
            planner.plan(evaluator.public_view(case))
        with patch.object(evaluator, "evaluate") as score:
            with self.assertRaisesRegex(ValueError, "Aggregate serving"):
                evaluate_json(json.dumps(case), evaluator=evaluator)
            score.assert_not_called()

        for rate, peak, expected in ((3000, 1e308, 768_000), (1e306, 8.98e307, 1.796e308)):
            case["islands"][0][RATE] = rate
            for job in case["jobs"]:
                job[PEAK] = peak
            report = evaluate_json(json.dumps(case))
            self.assertEqual(report["result"]["tokens_per_minute_at_slo"], expected)

    def test_near_limit_additions_follow_job_and_allocation_order(self):
        # Adding two quarter-ULP loads to the largest float separately is
        # finite. Combining them first overflows when the large load arrives.
        case = split()
        largest = sys.float_info.max
        case["islands"].append({**case["islands"][0], "id": "large", "accelerators": 128})
        for island in case["islands"]:
            island[RATE] = largest / 128
        small = case["jobs"][0]
        small[PEAK] = 2.0 ** 970
        case["jobs"].insert(0, {**small, "id": "large", "single_fabric": True, PEAK: largest})
        report = evaluate_json(json.dumps(case))
        self.assertEqual(report["result"]["tokens_per_minute_at_slo"], largest)
        case["jobs"].reverse()  # Same placement order, different evaluator order.
        with self.assertRaisesRegex(ValueError, "Aggregate serving"):
            planner.plan(evaluator.public_view(case))
