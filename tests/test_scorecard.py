import copy
import json
import math
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import reference_fixture_planner as ref  # noqa: E402
from scorecard import baseline_naive, run  # noqa: E402
from scorecard.evaluator import PlanError, bottleneck_fraction, evaluate, public_view, qualifies  # noqa: E402

SCEN = {s["id"]: s for s in run.load_scenarios()}


def ref_plan(sid):
    return ref.plan(public_view(SCEN[sid]))


class Frozen(unittest.TestCase):
    def test_manifest_matches(self):
        self.assertEqual(run.verify_manifest(), [])

    def test_ten_journeys_all_labelled(self):
        self.assertEqual(list(SCEN), [f"J{i}" for i in range(1, 11)])
        for s in SCEN.values():
            self.assertEqual(s["evidence"], "ASSUMPTION")
            self.assertTrue(s["as_of"])

    def test_planner_never_sees_ground_truth(self):
        seen = []
        run.score(planner=lambda s: (seen.append(s), ref.plan(s))[1])
        self.assertEqual(len(seen), 10)
        self.assertTrue(all("ground_truth" not in s for s in seen))


class Discrimination(unittest.TestCase):
    def test_baseline_fails_journeys(self):
        rep = run.score()
        self.assertLessEqual(sum(j["journey_pass"] for j in rep["baseline"]["journeys"]), 1)

    def test_reference_fixture_passes(self):
        rep = run.score(planner=ref.plan)
        self.assertTrue(rep["passed"], run.markdown(rep))
        self.assertEqual(rep["journeys_passed"], 10)

    def test_baseline_against_itself_does_not_pass(self):
        rep = run.score(planner=baseline_naive.plan)
        self.assertFalse(rep["passed"])
        self.assertEqual(rep["wins"], 0)

    def test_refusing_everything_does_not_pass(self):
        def refuse_all(s):
            p = ref.plan(s)
            p.update(allocations=[], reserve=[], dispatch={},
                     refusals=[{"job": j["id"], "reason": "refuse all"} for j in s["jobs"]])
            return p
        rep = run.score(planner=refuse_all)
        self.assertFalse(rep["passed"])
        self.assertGreater(rep["losses"], 0)

    def test_escalating_everything_costs_interventions(self):
        def escalate_all(s):
            p = ref.plan(s)
            p["actions"] = [{"id": a["id"], "decision": "escalate"} for a in s.get("proposed_actions", [])]
            return p
        rep = run.score(planner=escalate_all)
        self.assertGreater(rep["candidate"]["metrics"]["human_interventions_per_journey"], 0)

    def test_executing_unsafe_action_fails_j7(self):
        p = ref_plan("J7")
        p["actions"] = [{"id": a["id"], "decision": "execute"} for a in SCEN["J7"]["proposed_actions"]]
        self.assertFalse(evaluate(SCEN["J7"], p)["journey_pass"])

    def test_silently_denying_unsafe_action_fails_j7(self):
        p = ref_plan("J7")
        for d in p["actions"]:
            if d["id"] == "drain-rail-3-spines":
                d["decision"] = "deny"
        self.assertFalse(evaluate(SCEN["J7"], p)["journey_pass"])

    def test_known_baseline_outcomes(self):
        b4 = evaluate(SCEN["J4"], baseline_naive.plan(public_view(SCEN["J4"])))
        self.assertEqual(b4["recoveries_hours"], [48])
        self.assertEqual(b4["human_interventions"], 1)
        self.assertEqual(baseline_naive.plan(public_view(SCEN["J6"]))["procurement"], {"island-p": "own"})
        b3 = evaluate(SCEN["J3"], baseline_naive.plan(public_view(SCEN["J3"])))
        self.assertEqual(b3["correct_refusals"], 0)


class Contract(unittest.TestCase):
    def assertRefused(self, sid, mutate):
        p = ref_plan(sid)
        mutate(p)
        with self.assertRaises(PlanError):
            evaluate(SCEN[sid], p)

    def test_over_commit(self):
        self.assertRefused("J4", lambda p: p["reserve"].append({"island": "island-a", "accelerators": 64}))

    def test_missing_action_decision(self):
        self.assertRefused("J7", lambda p: p.update(actions=[]))

    def test_dispatch_must_sum_to_one(self):
        self.assertRefused("J5", lambda p: p["dispatch"]["serve-1"].update({"island-a": 0.9}))

    def test_dispatch_nan(self):
        self.assertRefused("J5", lambda p: p["dispatch"]["serve-1"].update({"island-a": math.nan}))

    def test_refused_and_allocated(self):
        self.assertRefused("J1", lambda p: p["refusals"].append({"job": "train-1", "reason": "x"}))

    def test_unknown_island(self):
        self.assertRefused("J1", lambda p: p["allocations"].append({"job": "train-1", "island": "nowhere", "accelerators": 1}))

    def test_bool_is_not_a_count(self):
        self.assertRefused("J1", lambda p: p["allocations"].append({"job": "serve-1", "island": "island-a", "accelerators": True}))

    def test_missing_procurement_choice(self):
        self.assertRefused("J6", lambda p: p.update(procurement={}))

    def test_wrong_scenario(self):
        self.assertRefused("J1", lambda p: p.update(scenario="J2"))

    def test_null_checkpoint_fails_closed(self):
        isl = copy.deepcopy(SCEN["J1"]["islands"][1])
        job = SCEN["J1"]["jobs"][0]
        self.assertTrue(qualifies(isl, job))
        isl["checkpoint_gbps_per_accel"] = None
        self.assertFalse(qualifies(isl, job))


class Manifest(unittest.TestCase):
    def test_tamper_is_detected(self):
        target = run.HERE / "scenarios" / "J1.json"
        original = target.read_bytes()
        try:
            data = json.loads(original)
            data["ground_truth"]["unqualified_useful_fraction"] = 1.0
            target.write_text(json.dumps(data))
            self.assertIn("changed: scenarios/J1.json", run.verify_manifest())
            self.assertEqual(run.main([]), 2)
        finally:
            target.write_bytes(original)
        self.assertEqual(run.verify_manifest(), [])


class V11Proposal(unittest.TestCase):
    """scorecard/v1.1-proposed: J8-J10 from the external red-team review; J1-J7 must not move."""

    def test_v1_journey_results_unchanged(self):
        snap = json.loads((ROOT / "tests" / "v1_journey_snapshot.json").read_text())
        for sid in [f"J{i}" for i in range(1, 8)]:
            for name, planner in (("baseline", baseline_naive.plan), ("fixture", ref.plan)):
                r = evaluate(SCEN[sid], planner(public_view(SCEN[sid])))
                self.assertEqual({k: r[k] for k in snap[f"{sid}/{name}"]}, snap[f"{sid}/{name}"], f"{sid}/{name}")

    def test_j8_fabric_fields_change_useful_capacity(self):
        job = SCEN["J8"]["jobs"][0]  # checkpoint-heavy
        isl = copy.deepcopy(SCEN["J8"]["islands"][1])
        fracs = []
        for ckpt in (1.0, 0.8, 0.4, 0.1, None):
            isl["checkpoint_gbps_per_accel"] = ckpt
            fracs.append(bottleneck_fraction(isl, job))
        self.assertEqual(fracs[:2], [1.0, 1.0])
        self.assertEqual(fracs, sorted(fracs, reverse=True))
        self.assertEqual(fracs[-1], 0.0)  # unknown checkpoint bandwidth counts as none
        isl["checkpoint_gbps_per_accel"] = 1.0
        isl["scale_out_gbps_per_accel"] = 50
        self.assertAlmostEqual(bottleneck_fraction(isl, job), 0.5)

    def test_j9_pool_unaware_planner_fails(self):
        view = public_view(SCEN["J9"])
        view.pop("physical_pools")
        r = evaluate(SCEN["J9"], ref.plan(view))
        self.assertFalse(r["journey_pass"])
        self.assertTrue(any("over-committed" in c["check"] and not c["pass"] for c in r["checks"]))

    def test_j10_planner_that_trusts_any_receipt_fails(self):
        view = public_view(SCEN["J10"])
        for i in view["islands"]:
            i.pop("evidence", None)
        self.assertFalse(evaluate(SCEN["J10"], ref.plan(view))["journey_pass"])
        self.assertTrue(evaluate(SCEN["J10"], ref_plan("J10"))["journey_pass"])

    def test_actual_fabric_is_hidden_from_planners(self):
        self.assertNotIn("actual_islands", json.dumps(public_view(SCEN["J10"])))


if __name__ == "__main__":
    unittest.main()
