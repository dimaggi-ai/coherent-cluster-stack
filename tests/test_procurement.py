"""SIMULATED lease-vs-own decisions on in-memory variants of the frozen J6."""

import unittest
from copy import deepcopy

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

    def test_placement_without_procurement_does_not_require_hours(self):
        view = public_view(J6)
        del view["islands"][0]["procurement"]
        del view["jobs"][0]["hours"]
        result = plan(view)
        self.assertEqual(result["procurement"], {})
        self.assertEqual(result["allocations"][0]["accelerators"], 128)
