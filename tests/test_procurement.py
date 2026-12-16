"""SIMULATED lease-vs-own decisions on in-memory variants of the frozen J6."""

import unittest
from copy import deepcopy
from decimal import Inexact, ROUND_DOWN, localcontext

from coherent_cluster_stack.planner import plan
from scorecard.evaluator import evaluate, public_view
from scorecard.run import load_scenarios


J6 = next(s for s in load_scenarios() if s["id"] == "J6")
# Each of the 256 devices costs $4,500 after resale plus $1,296 to run for 90 days.
OWN_USD = 256 * (4_500 + 1_296)


class Procurement(unittest.TestCase):
    def check_j6(self, active, hours):
        scenario = deepcopy(J6)
        scenario["jobs"][0].update(accelerators=active, hours=hours)
        result = plan(public_view(scenario))
        spare = 8 if active <= 248 else 0
        self.assertEqual(result["reserve"], [{"island": "island-p", "accelerators": 8}] if spare else [])
        lease_usd = 3 * (active * hours + spare * 2160)
        expected = "lease" if lease_usd <= OWN_USD else "own"
        self.assertEqual(result["procurement"], {"island-p": expected})
        score = evaluate(scenario, result)
        self.assertTrue(score["journey_pass"], score["checks"])
        self.assertAlmostEqual(score["cost_usd"], min(lease_usd, OWN_USD))

    def test_j6_half_and_full_horizon(self):
        for hours in (1080, 2160):
            for active in range(8, 257, 8):
                with self.subTest(active=active, hours=hours):
                    self.check_j6(active, hours)

    def test_reserve_stays_warm_for_the_full_horizon(self):
        # Eight spares stay on lease for all 2,160 hours in both cases.
        self.check_j6(224, 2130)  # Lease at $1,483,200.
        self.check_j6(224, 2131)  # Own at $1,483,776 vs $1,483,872 to lease.

    def test_mixed_jobs_bill_only_each_islands_share(self):
        scenario = deepcopy(J6)
        second = deepcopy(scenario["islands"][0])
        second["id"] = "island-q"
        second["procurement"]["lease_usd_per_accel_hour"] = 5
        scenario["islands"].append(second)
        scenario["jobs"][0]["accelerators"] = 192
        scenario["jobs"].append({
            "id": "serve", "kind": "serving", "single_fabric": False, "min_scale_up_domain": 8,
            "accelerators": 320, "hours": 1240, "peak_demand_tokens_per_min": 900_000,
        })
        result = plan(public_view(scenario))
        # Training fills 192 slots on p. Serving fills the other 64 and all 256 on q.
        self.assertEqual(result["refusals"], [])
        self.assertEqual(result["procurement"], {"island-p": "lease", "island-q": "own"})
        score = evaluate(scenario, result)
        self.assertTrue(score["journey_pass"], score["checks"])
        self.assertAlmostEqual(score["cost_usd"], 3 * (192 * 2160 + 64 * 1240) + OWN_USD)
        # Ten more hours of serving tip p over the threshold only if both jobs are billed.
        scenario["jobs"][1]["hours"] = 1250
        self.assertEqual(plan(public_view(scenario))["procurement"], {"island-p": "own", "island-q": "own"})

    def test_empty_or_refused_demand_has_zero_lease_cost(self):
        view = public_view(J6)
        # Even one phantom device leased for the horizon would make buying cheaper.
        view["islands"][0]["procurement"].update(own_capex_usd_per_accel=2, own_opex_usd_per_accel_hour=0)
        view["jobs"][0]["accelerators"] = 264
        refused = plan(view)
        self.assertEqual(len(refused["refusals"]), 1)
        self.assertEqual(refused["allocations"], [])
        self.assertEqual(refused["reserve"], [])
        self.assertEqual(refused["procurement"], {"island-p": "lease"})
        view["jobs"].clear()
        self.assertEqual(plan(view)["procurement"], {"island-p": "lease"})

    def test_equal_costs_prefer_lease(self):
        view = public_view(J6)
        view["jobs"][0].update(accelerators=256, hours=1)
        view["islands"][0]["procurement"].update(
            own_capex_usd_per_accel=6, residual_fraction_at_horizon=0.5, own_opex_usd_per_accel_hour=0,
        )
        self.assertEqual(plan(view)["procurement"], {"island-p": "lease"})

    def test_j6_residual_value_tie_and_one_cent_neighbors(self):
        view = public_view(J6)
        view["jobs"][0]["accelerators"] = 224
        terms = view["islands"][0]["procurement"]
        terms["residual_fraction_at_horizon"] = 0.84745
        # At 224 active plus 8 spare, both alternatives cost exactly $1,503,360.
        result = plan(view)
        self.assertEqual(result["reserve"], [{"island": "island-p", "accelerators": 8}])
        self.assertEqual(result["procurement"], {"island-p": "lease"})

        # Express the same ownership total as capex alone and vary it by one cent.
        terms.update(residual_fraction_at_horizon=0, own_opex_usd_per_accel_hour=0)
        for capex, expected in [(5872.4999609375, "own"), (5872.5000390625, "lease")]:
            with self.subTest(capex=capex):
                terms["own_capex_usd_per_accel"] = capex
                self.assertEqual(plan(view)["procurement"]["island-p"], expected)

    def test_half_cents_round_up_on_each_total(self):
        view = public_view(J6)
        view["jobs"][0].update(accelerators=8, hours=1)
        view["islands"][0]["accelerators"] = 8
        terms = view["islands"][0]["procurement"]
        terms.update(residual_fraction_at_horizon=0, own_opex_usd_per_accel_hour=0)
        for capex, rate, expected in [
            (0.125, 0.1256125, "lease"),  # $1.0000 and $1.0049 both round to $1.00.
            (0.125, "0.1256249999999999999999999999999999", "lease"),
            (0.1256125, 0.125625, "own"),  # $1.0049 vs $1.0050 straddle a half cent.
            (0.125625, 0.12625, "lease"),  # $1.0050 and $1.0100 both round to $1.01.
        ]:
            with self.subTest(capex=capex, rate=rate):
                terms.update(own_capex_usd_per_accel=capex, lease_usd_per_accel_hour=rate)
                self.assertEqual(plan(view)["procurement"]["island-p"], expected)

    def test_sum_fractional_jobs_before_rounding(self):
        view = public_view(J6)
        view["islands"][0]["accelerators"] = 16
        view["jobs"][0].update(accelerators=8, hours=0.1)
        view["jobs"].append({**view["jobs"][0], "id": "second", "hours": 0.3})
        view["islands"][0]["procurement"].update(
            own_capex_usd_per_accel=0.0625, residual_fraction_at_horizon=0,
            own_opex_usd_per_accel_hour=0, lease_usd_per_accel_hour=0.314375,
        )
        # $0.2515 + $0.7545 rounds to $1.01, so owning for $1.00 wins.
        self.assertEqual(plan(view)["procurement"], {"island-p": "own"})

    def test_decimal_durations_ignore_caller_precision_and_rounding(self):
        view = public_view(J6)
        view["islands"][0]["accelerators"] = 16
        view["jobs"][0].update(accelerators=8, hours="0.5")
        view["islands"][0]["procurement"].update(
            own_capex_usd_per_accel=0.0625, residual_fraction_at_horizon=0,
            own_opex_usd_per_accel_hour=0, lease_usd_per_accel_hour=0.08375,
        )
        # At one hour the reserve brings the lease total to exactly $1.005.
        with localcontext() as caller:
            caller.prec = 3
            caller.rounding = ROUND_DOWN
            caller.traps[Inexact] = True
            view["horizon_hours"] = "0.9999999999999999999999999999999999"
            self.assertEqual(plan(view)["procurement"]["island-p"], "lease")
            view["horizon_hours"] = 1
            self.assertEqual(plan(view)["procurement"]["island-p"], "own")
            view["jobs"][0]["hours"] = "0.4999999999999999999999999999999999"
            self.assertEqual(plan(view)["procurement"]["island-p"], "lease")

    def test_invalid_costs_and_durations_are_rejected(self):
        view = public_view(J6)
        terms = view["islands"][0]["procurement"]
        for target, key in [
            (terms, "own_capex_usd_per_accel"), (terms, "lease_usd_per_accel_hour"),
            (terms, "own_opex_usd_per_accel_hour"), (terms, "residual_fraction_at_horizon"),
            (view, "horizon_hours"), (view["jobs"][0], "hours"),
        ]:
            original = target[key]
            for invalid in (-1, "-0.0001", float("nan"), float("inf"), float("-inf"), "invalid", "1e-999999999"):
                with self.subTest(key=key, invalid=invalid), self.assertRaises(ValueError):
                    target[key] = invalid
                    plan(view)
            target[key] = original

    def test_full_resale_and_zero_costs_are_valid(self):
        view = public_view(J6)
        terms = view["islands"][0]["procurement"]
        terms.update(residual_fraction_at_horizon="1.000000000000000001", own_opex_usd_per_accel_hour=0)
        with self.assertRaisesRegex(ValueError, "residual"):
            plan(view)
        terms["residual_fraction_at_horizon"] = 1
        self.assertEqual(plan(view)["procurement"], {"island-p": "own"})
        terms["lease_usd_per_accel_hour"] = 0
        self.assertEqual(plan(view)["procurement"], {"island-p": "lease"})
        terms.update(own_capex_usd_per_accel=0, residual_fraction_at_horizon=0)
        view["horizon_hours"] = view["jobs"][0]["hours"] = 0
        self.assertEqual(plan(view)["procurement"], {"island-p": "lease"})

    def test_procurement_overflow_is_a_value_error_and_recovers(self):
        view = public_view(J6)
        terms = view["islands"][0]["procurement"]
        terms["own_capex_usd_per_accel"] = "1e999999"
        with self.assertRaisesRegex(ValueError, "Procurement"):
            plan(view)
        terms["own_capex_usd_per_accel"] = 30000
        self.assertEqual(plan(view)["procurement"], {"island-p": "lease"})

    def test_refused_job_does_not_enter_procurement(self):
        view = public_view(J6)
        view["jobs"][0].update(accelerators=264, hours=-1)
        result = plan(view)
        self.assertEqual(len(result["refusals"]), 1)
        self.assertEqual(result["procurement"], {"island-p": "lease"})

    def test_placement_without_procurement_does_not_require_hours(self):
        view = public_view(J6)
        del view["islands"][0]["procurement"]
        del view["jobs"][0]["hours"]
        view["horizon_hours"] = "unused"
        result = plan(view)
        self.assertEqual(result["procurement"], {})
        self.assertEqual(result["allocations"][0]["accelerators"], 128)
