"""SIMULATED serving variants of the frozen J6 scenario, changed only in memory."""

import io
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from unittest.mock import patch

from coherent_cluster_stack import planner
from coherent_cluster_stack.cli import main
from coherent_cluster_stack.procurement import evaluate_json
from scorecard import evaluator, run

J6 = next(s for s in run.load_scenarios() if s["id"] == "J6")
RATE = "tokens_per_min_per_accel"
PEAK = "peak_demand_tokens_per_min"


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
