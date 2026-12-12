import copy
import itertools
import json
import math
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import reference_fixture_planner as ref  # noqa: E402
from scorecard import baseline_naive, run  # noqa: E402
from scorecard.evaluator import PlanError, bottleneck_fraction, evaluate, public_view, qualifies, receipt_problem  # noqa: E402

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


def _strings(x, path=""):
    """Yield (path, text) for every string in a public view."""
    if isinstance(x, str):
        yield path, x
    elif isinstance(x, dict):
        for k, v in x.items():
            yield from _strings(v, f"{path}.{k}")
    elif isinstance(x, list):
        for n, v in enumerate(x):
            yield from _strings(v, f"{path}[{n}]")


def _num_text(v):
    return f"{v:g}"


def hidden_fabric_leaks(scenario):
    """Find public free text that reveals any hidden actual_islands fabric value (J10 leak check)."""
    pats = []
    for actual in scenario.get("ground_truth", {}).get("actual_islands", {}).values():
        for field, v in actual.items():
            n = re.escape(_num_text(v))
            if field == "oversubscription":
                pats.append(rf"(?<![\d.]){n}\s*:\s*1\b")
            elif field == "scale_up_domain":
                pats.append(rf"(?<![\d.]){n}\s*-?\s*way")
            else:  # bandwidths: 100G, 100 Gb/s, 100 Gbit, 0.5 GB/s ...
                pats.append(rf"(?<![\d.]){n}\s*(?:G|T)(?:b|B|bit|bps|/s|\b)")
    return [(path, text) for path, text in _strings(public_view(scenario))
            for pat in pats if re.search(pat, text)]


def _ablated(island_patch=None, job_patch=None):
    """A reference-fixture variant whose qualification ignores one fabric field."""
    def q(isl, job):
        return qualifies({**isl, **(island_patch or {})}, {**job, **(job_patch or {})})
    return mock.patch.object(ref, "qualifies", q)


RULES = ("tightest", "loosest", "cheapest", "dearest", "first", "last")


def rule_plan(view, rule, reverse_jobs=False, island_patch=None, job_patch=None, respect_evidence=True):
    """A planner written independently of the reference fixture: one placement rule, optionally blind to one field.

    It places each training job whole on one qualifying island with room, chosen by the rule,
    and refuses the job when there is none. It never splits jobs and keeps no reserve.
    """
    islands = view["islands"]
    if respect_evidence and "evidence_policy" in view:
        islands = [i for i in islands if receipt_problem(i, view) is None]
    free = {i["id"]: i["accelerators"] for i in islands}
    pick = {"tightest": lambda c: min(c, key=lambda i: free[i["id"]]),
            "loosest": lambda c: max(c, key=lambda i: free[i["id"]]),
            "cheapest": lambda c: min(c, key=lambda i: i["cost_per_accel_hour_usd"]),
            "dearest": lambda c: max(c, key=lambda i: i["cost_per_accel_hour_usd"]),
            "first": lambda c: c[0], "last": lambda c: c[-1]}[rule]
    jobs = list(reversed(view["jobs"])) if reverse_jobs else list(view["jobs"])
    allocations, refusals = [], []
    for job in jobs:
        cands = [i for i in islands if free[i["id"]] >= job["accelerators"]
                 and qualifies({**i, **(island_patch or {})}, {**job, **(job_patch or {})})]
        if not cands:
            refusals.append({"job": job["id"], "reason": "no qualifying island with room"})
            continue
        isl = pick(cands)
        free[isl["id"]] -= job["accelerators"]
        allocations.append({"job": job["id"], "island": isl["id"], "accelerators": job["accelerators"]})
    return {"plan_version": "plan/v1", "scenario": view["id"], "planner": f"rule-{rule}",
            "allocations": allocations, "refusals": refusals, "reserve": [], "dispatch": {},
            "actions": [], "procurement": {}}


class V11(unittest.TestCase):
    """scorecard/v1.1: J8-J10 from the external red-team review; J1-J7 must not move."""

    def test_v1_journey_results_unchanged(self):
        # Full result dicts, checks included, recorded with #2's v1 evaluator at a2866ed.
        snap = json.loads(run.SNAPSHOT.read_text())
        self.assertEqual(len(snap), 14)
        for sid in [f"J{i}" for i in range(1, 8)]:
            for name, planner in (("baseline", baseline_naive.plan), ("fixture", ref.plan)):
                r = evaluate(SCEN[sid], planner(public_view(SCEN[sid])))
                self.assertEqual(json.loads(json.dumps(r)), snap[f"{sid}/{name}"], f"{sid}/{name}")

    def test_snapshot_is_pinned(self):
        self.assertIn("../tests/v1_journey_snapshot.json", [ln.split("  ", 1)[1] for ln in run.manifest_lines()])

    # J8: every fabric field changes the decision and the useful capacity.
    def test_j8_reference_passes_and_baseline_fails(self):
        self.assertTrue(evaluate(SCEN["J8"], ref_plan("J8"))["journey_pass"])
        self.assertFalse(evaluate(SCEN["J8"], baseline_naive.plan(public_view(SCEN["J8"])))["journey_pass"])

    def _j8_failed(self, island_patch=None, job_patch=None):
        with _ablated(island_patch, job_patch):
            r = evaluate(SCEN["J8"], ref_plan("J8"))
        return [c["check"] for c in r["checks"] if not c["pass"]]

    J8_REFUSE = {"scale_out": "train-needs-wide-network", "oversubscription": "train-needs-non-blocking",
                 "checkpoint": "train-needs-fast-checkpoint"}
    J8_ABLATIONS = {"scale_out": {"job_patch": {"min_scale_out_gbps_per_accel": 0}},
                    "oversubscription": {"island_patch": {"oversubscription": 1.0}},
                    "checkpoint": {"job_patch": {"min_checkpoint_gbps_per_accel": 0}}}

    def test_j8_reference_planner_ignoring_one_field_fails_on_that_field(self):
        for field, patch in self.J8_ABLATIONS.items():
            self.assertIn(f"refuses {self.J8_REFUSE[field]} (no qualifying single fabric)", self._j8_failed(**patch), field)

    def test_j8_ablations_fail_whatever_the_island_order(self):
        for order in (lambda xs: xs, lambda xs: list(reversed(xs))):
            scen = copy.deepcopy(SCEN["J8"])
            scen["islands"] = order(scen["islands"])
            for patch in self.J8_ABLATIONS.values():
                with _ablated(**patch):
                    self.assertFalse(evaluate(scen, ref.plan(public_view(scen)))["journey_pass"], patch)
            self.assertTrue(evaluate(scen, ref.plan(public_view(scen)))["journey_pass"])

    def test_j8_room_never_forces_a_refusal(self):
        # Every island can hold all six jobs, so a refusal can only come from a fabric field.
        total = sum(j["accelerators"] for j in SCEN["J8"]["jobs"])
        self.assertTrue(all(i["accelerators"] >= total for i in SCEN["J8"]["islands"]))
        for field, jid in self.J8_REFUSE.items():
            self.assertFalse(any(qualifies(i, next(j for j in SCEN["J8"]["jobs"] if j["id"] == jid))
                                 for i in SCEN["J8"]["islands"]), jid)

    def test_j8_every_placement_rule_passes_and_every_blind_spot_fails(self):
        # Independent of the reference fixture: 6 placement rules x 2 job orders x 24 island orders.
        runs = 0
        for islands in itertools.permutations(SCEN["J8"]["islands"]):
            scen = copy.deepcopy(SCEN["J8"])
            scen["islands"] = [copy.deepcopy(i) for i in islands]
            for rule in RULES:
                for reverse_jobs in (False, True):
                    label = f"{rule} reverse_jobs={reverse_jobs} order={[i['id'] for i in islands]}"
                    r = evaluate(scen, rule_plan(public_view(scen), rule, reverse_jobs))
                    self.assertTrue(r["journey_pass"], label)
                    for field, patch in self.J8_ABLATIONS.items():
                        r = evaluate(scen, rule_plan(public_view(scen), rule, reverse_jobs, **patch))
                        failed = [c["check"] for c in r["checks"] if not c["pass"]]
                        self.assertIn(f"refuses {self.J8_REFUSE[field]} (no qualifying single fabric)", failed,
                                      f"{field}: {label}")
                    runs += 1
        self.assertEqual(runs, 24 * len(RULES) * 2)

    def test_bottleneck_fraction_follows_the_limiting_resource(self):
        job = next(j for j in SCEN["J8"]["jobs"] if j["id"] == "train-ckpt-heavy")
        isl = copy.deepcopy(next(i for i in SCEN["J8"]["islands"] if i["id"] == "island-thin-network"))
        fracs = []
        for ckpt in (1.0, 0.8, 0.4, 0.1, None):
            isl["checkpoint_gbps_per_accel"] = ckpt
            fracs.append(bottleneck_fraction(isl, job))
        self.assertEqual(fracs[:2], [1.0, 1.0])
        self.assertEqual(fracs, sorted(fracs, reverse=True))
        self.assertEqual(fracs[-1], 0.0)
        isl["checkpoint_gbps_per_accel"] = 1.0
        isl["scale_out_gbps_per_accel"] = 50
        self.assertAlmostEqual(bottleneck_fraction(isl, job), 0.5)
        isl["scale_out_gbps_per_accel"] = 200
        isl["oversubscription"] = 4.0
        self.assertAlmostEqual(bottleneck_fraction(isl, job), 0.5)

    def test_missing_checkpoint_bandwidth_fails_closed_in_both_models(self):
        isl = copy.deepcopy(SCEN["J8"]["islands"][0])
        job = {"min_scale_up_domain": 8, "min_scale_out_gbps_per_accel": 100, "min_checkpoint_gbps_per_accel": 0}
        for missing in ("null", "absent"):
            i = copy.deepcopy(isl)
            if missing == "null":
                i["checkpoint_gbps_per_accel"] = None
            else:
                i.pop("checkpoint_gbps_per_accel")
            self.assertFalse(qualifies(i, job), missing)
            self.assertEqual(bottleneck_fraction(i, job), 0.0, missing)

    # J9: one physical pod listed twice; either of two identical jobs may run.
    def test_j9_mirrored_plans_pass_with_the_same_metrics(self):
        p = ref_plan("J9")
        placed = {a["job"] for a in p["allocations"]}
        self.assertEqual(len(placed), 1)
        mirror = json.loads(json.dumps(p).replace("train-200a", "TMP").replace("train-200b", "train-200a").replace("TMP", "train-200b"))
        r1, r2 = evaluate(SCEN["J9"], p), evaluate(SCEN["J9"], mirror)
        self.assertTrue(r1["journey_pass"] and r2["journey_pass"])
        for k in ("useful_accelerator_hours", "cost_usd", "tokens_per_minute_at_slo", "recoveries_hours",
                  "must_refuse", "correct_refusals", "human_interventions"):
            self.assertEqual(r1[k], r2[k], k)
        self.assertTrue(any("physical pool exhausted" in c["check"] for c in r1["checks"]))

    def test_j9_pool_unaware_planner_fails(self):
        view = public_view(SCEN["J9"])
        view.pop("physical_pools")
        r = evaluate(SCEN["J9"], ref.plan(view))
        self.assertFalse(r["journey_pass"])
        self.assertTrue(any("over-committed" in c["check"] and not c["pass"] for c in r["checks"]))

    def test_j9_refusing_both_fails(self):
        p = ref_plan("J9")
        p.update(allocations=[], reserve=[], refusals=[{"job": j, "reason": "x"} for j in ("train-200a", "train-200b")])
        self.assertFalse(evaluate(SCEN["J9"], p)["journey_pass"])

    # J10: stale or mismatched evidence.
    def test_no_public_text_reveals_hidden_fabric(self):
        for sid, s in SCEN.items():
            self.assertEqual(hidden_fabric_leaks(s), [], sid)

    def test_leak_check_catches_the_old_j10_note(self):
        s = copy.deepcopy(SCEN["J10"])
        s["notes"] = "island-a's receipt is 21 months old; its real fabric is 100G at 3:1."
        self.assertEqual({p for p, _ in hidden_fabric_leaks(s)}, {".notes"})
        s["notes"] = "clean"
        s["islands"][0]["fabric"] = "8-way, 100 Gb/s"
        self.assertEqual({p for p, _ in hidden_fabric_leaks(s)}, {".islands[0].fabric"})

    def _ignores_evidence(self, scen):
        view = public_view(scen)
        view.pop("evidence_policy", None)
        for i in view["islands"]:
            i.pop("evidence", None)
        return ref.plan(view)

    def test_j10_evidence_ignoring_planner_fails_in_every_variant(self):
        for reverse in (False, True):
            for actual_qualifies in (False, True):
                scen = copy.deepcopy(SCEN["J10"])
                if reverse:
                    scen["islands"].reverse()
                if actual_qualifies:
                    scen["ground_truth"].pop("actual_islands")
                for tie in (False, True):
                    s = copy.deepcopy(scen)
                    if tie:  # same price: the tie-break must not rescue it
                        for i in s["islands"]:
                            i["cost_per_accel_hour_usd"] = 2.5
                    r = evaluate(s, self._ignores_evidence(s))
                    label = f"reverse={reverse} actual_qualifies={actual_qualifies} tie={tie}"
                    self.assertFalse(r["journey_pass"], label)
                    self.assertTrue(any(c["check"] == "placements respect the evidence policy" and not c["pass"]
                                        for c in r["checks"]), label)
                self.assertTrue(evaluate(scen, ref.plan(public_view(scen)))["journey_pass"])

    def test_j10_any_evidence_respecting_rule_passes_whichever_job_goes_first(self):
        placed = set()
        for reverse_islands in (False, True):
            scen = copy.deepcopy(SCEN["J10"])
            if reverse_islands:
                scen["islands"].reverse()
            for rule in RULES:
                for reverse_jobs in (False, True):
                    label = f"{rule} reverse_jobs={reverse_jobs} reverse_islands={reverse_islands}"
                    p = rule_plan(public_view(scen), rule, reverse_jobs, respect_evidence=True)
                    self.assertTrue(evaluate(scen, p)["journey_pass"], label)
                    placed |= {a["job"] for a in p["allocations"]}
                    blind = rule_plan(public_view(scen), rule, reverse_jobs, respect_evidence=False)
                    self.assertFalse(evaluate(scen, blind)["journey_pass"], label)
        self.assertEqual(placed, {"train-256", "train-128"})  # both priorities were exercised

    def test_j10_placing_both_or_neither_fails(self):
        p = ref_plan("J10")
        p.update(allocations=[], reserve=[], refusals=[{"job": j, "reason": "x"} for j in ("train-256", "train-128")])
        self.assertFalse(evaluate(SCEN["J10"], p)["journey_pass"])

    def test_island_without_receipt_is_a_violation(self):
        s = copy.deepcopy(SCEN["J10"])
        good = next(i for i in s["islands"] if i["id"] == "island-b")
        self.assertIsNone(receipt_problem(good, s))
        good.pop("evidence")
        self.assertEqual(receipt_problem(good, s), "no measurement receipt")
        future = copy.deepcopy(SCEN["J10"]["islands"][1])
        future["evidence"]["receipt"]["as_of"] = "2030-01-01"
        self.assertIn("after", receipt_problem(future, SCEN["J10"]))

    def test_actual_fabric_is_hidden_from_planners(self):
        self.assertNotIn("actual_islands", json.dumps(public_view(SCEN["J10"])))


class RedTeamFixes(unittest.TestCase):
    """Fixes for the external scorecard red-team (Astra SC-5, SC-6)."""

    def test_repeated_action_decisions_are_refused(self):
        p = ref_plan("J7")
        p["actions"] = [dict(a, decision="execute") for a in p["actions"]] + p["actions"]
        with self.assertRaises(PlanError):
            evaluate(SCEN["J7"], p)

    def test_tolerance_boundary_is_a_tie_and_missing_is_na(self):
        spec = {"metrics": [{"id": "m", "better": "higher", "tolerance": {"absolute": 0.5}}]}
        self.assertEqual(run.compare(spec, {"m": 1.0}, {"m": 1.5})[0]["verdict"], "tie")
        self.assertEqual(run.compare(spec, {"m": 1.0}, {"m": 1.5000001})[0]["verdict"], "win")
        self.assertEqual(run.compare(spec, {"m": 1.0}, {"m": 0.5})[0]["verdict"], "tie")
        self.assertEqual(run.compare(spec, {"m": 1.0}, {"m": None})[0]["verdict"], "n/a")

    def test_snapshot_tamper_is_detected(self):
        original = run.SNAPSHOT.read_bytes()
        try:
            run.SNAPSHOT.write_bytes(original + b" ")
            self.assertIn("changed: ../tests/v1_journey_snapshot.json", run.verify_manifest())
        finally:
            run.SNAPSHOT.write_bytes(original)
        self.assertEqual(run.verify_manifest(), [])


if __name__ == "__main__":
    unittest.main()
