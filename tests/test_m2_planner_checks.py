"""M2 regression and recovery checks for simulated training and reserve decisions."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import unittest
from unittest.mock import patch

from coherent_cluster_stack import m2_harness as harness
from coherent_cluster_stack.m2_planner_checks import public_inputs, run_planner_checks
from coherent_cluster_stack.planner import plan


class TestM2PlannerChecks(unittest.TestCase):
    def test_pinned_decision_inputs_and_live_planner_calls(self):
        # Compact sorted JSON of the pinned public decision fields in docker/README.md.
        expected = {
            "J4": "f7522f9162db6776a07d8af3b26417b407a2fc0a355f15a58b1eb6ab15c4c3c4",
            "J8": "e069e4cecdf318166a051ce8e284971c1a8d1960b556f47e6edaf916d684e983",
            "J9": "7853fbd6c3d4ec4a2678b17811edc29599885dbb8f8aeadf4d5cbf5d6ead86d0",
            "J10": "4997f9fbec9100c6fe0ac2af56560f3af352cdb0ad8df10fa2b3f876d8f05936",
        }
        with patch.object(harness, "stack_plan", wraps=plan) as planner:
            report = harness.run_m2_journeys()
        calls = [call.args[0] for call in planner.call_args_list]
        self.assertEqual([v["id"] for v in calls], ["J4", "J8", "J9", "J10"])
        for view in calls:
            canonical = json.dumps(view, sort_keys=True, separators=(",", ":")).encode()
            self.assertEqual(hashlib.sha256(canonical).hexdigest(), expected[view["id"]])
        self.assertTrue(report["all_passed"])
        self.assertEqual(set(report["journeys"]), {"J3", "J4", "J8", "J9", "J10"})
        metrics = harness.format_prometheus_metrics(report)
        for name, placed, refused in (("J8", 3, 3), ("J9", 1, 1), ("J10", 1, 1)):
            result = report["journeys"][name]
            self.assertTrue(result["passed"])
            self.assertEqual(result["evidence_class"], "SIMULATED")
            self.assertEqual(len(result["allocations"]), placed)
            self.assertEqual(len(result["refusals"]), refused)
            self.assertIn(f'coherent_cluster_journey_pass{{journey="{name}",evidence_class="SIMULATED"}} 1', metrics)
        self.assertNotIn("MEASURED", json.dumps(report))
        self.assertNotIn("MEASURED", metrics)
        self.assertIsNone(report["measurement_receipt"])

    def test_j4_requires_full_training_and_a_qualified_local_reserve(self):
        class InconsistentReserve(dict):
            def get(self, key, default=None):
                return 8 if key == "accelerators" else super().get(key, default)

        def broken(view):
            result = plan(view)
            if view["id"] != "J4":
                return result
            if case == "planner error":
                raise RuntimeError("third-party planner details")
            if case == "malformed":
                return None
            if case == "missing job":
                result["allocations"] = []
            elif case == "refused job":
                result["allocations"] = []
                result["refusals"] = [{"job": "train-512", "reason": "unavailable"}]
            elif case == "partial job":
                result["allocations"][0]["accelerators"] -= 1
            elif case == "wrong island":
                result["reserve"][0]["island"] = "missing"
            elif case == "overbooked":
                result["reserve"][0]["accelerators"] += 1
            elif case == "double booking":
                result["reserve"] *= 2
            elif case == "Boolean counts":
                result["reserve"] = [{"island": "island-a", "accelerators": True}] * 8
            elif case == "inconsistent reserve":
                result["reserve"] = [InconsistentReserve(island="island-a", accelerators=16)]
            elif case == "no reserve":
                result["reserve"] = []
            elif case == "short reserve":
                result["reserve"][0]["accelerators"] -= 1
            elif case == "inflated capacity":
                view["islands"][0]["accelerators"] += 8
                result["reserve"][0]["accelerators"] += 8
            elif case == "invented island":
                view["islands"].append(dict(view["islands"][0], id="new"))
                result["reserve"][0]["island"] = "new"
            elif case == "wrong scenario":
                result["scenario"] = "J9"
            return result

        for case in (
            "planner error", "malformed", "missing job", "refused job", "partial job",
            "wrong island", "overbooked", "double booking", "Boolean counts", "no reserve",
            "short reserve", "inflated capacity", "invented island", "wrong scenario",
            "inconsistent reserve",
        ):
            with self.subTest(case=case), patch.object(harness, "stack_plan", broken):
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    self.assertEqual(harness.main(["--mode", "offline"]), 1)
                report = json.loads(stdout.getvalue())
                self.assertFalse(report["all_passed"])
                self.assertEqual(set(report["journeys"]), {"J3", "J4", "J8", "J9", "J10"})
                self.assertEqual([j for j, r in report["journeys"].items() if not r["passed"]], ["J4"])
                j4 = report["journeys"]["J4"]
                self.assertTrue(j4["failure"])
                self.assertNotIn("third-party planner details", j4["failure"])
                self.assertIsNone(j4["cutover"])
                self.assertLess(j4["reserve_allocated"], 8)
                self.assertIn(
                    'coherent_cluster_journey_pass{journey="J4",evidence_class="SIMULATED"} 0',
                    harness.format_prometheus_metrics(report),
                )

        recovered = harness.run_m2_journeys()
        self.assertTrue(recovered["all_passed"])
        self.assertEqual(recovered["journeys"]["J4"]["reserve_allocated"], 8)
        self.assertTrue(recovered["journeys"]["J4"]["cutover"]["cutover_succeeded"])

    def _assert_ablated_cli_fails(self, name, mutate):
        def ablated(view):
            if view["id"] == name:
                mutate(view)
            return plan(view)

        stdout = io.StringIO()
        with patch.object(harness, "stack_plan", ablated), contextlib.redirect_stdout(stdout):
            self.assertEqual(harness.main(["--mode", "offline"]), 1)
        report = json.loads(stdout.getvalue())
        self.assertFalse(report["all_passed"])
        self.assertEqual([j for j, r in report["journeys"].items() if not r["passed"]], [name])
        self.assertTrue(report["journeys"][name]["failure"])
        metrics = harness.format_prometheus_metrics(report)
        self.assertIn(f'coherent_cluster_journey_pass{{journey="{name}",evidence_class="SIMULATED"}} 0', metrics)
        self.assertTrue(harness.run_m2_journeys()["all_passed"])

    def test_bottleneck_each_field_changes_the_exit_and_recovery(self):
        for field, value in (
            ("checkpoint_gbps_per_accel", 2.0),
            ("scale_out_gbps_per_accel", 6400),
            ("oversubscription", 1.0),
        ):
            def ignore_bottleneck(view):
                for island in view["islands"]:
                    island[field] = value

            with self.subTest(field=field):
                self._assert_ablated_cli_fails("J8", ignore_bottleneck)

    def test_alias_and_untrusted_evidence_each_change_the_exit_and_recovery(self):
        def separate_aliases(view):
            for island in view["islands"]:
                del island["physical_pool"]

        self._assert_ablated_cli_fails("J9", separate_aliases)
        self._assert_ablated_cli_fails("J10", lambda view: view.pop("evidence_policy"))

    def test_no_artificial_priority_between_jobs(self):
        def opposite_choice(view):
            if view["id"] in ("J9", "J10"):
                first = plan(view)["allocations"][0]["job"]
                other = next(j for j in view["jobs"] if j["id"] != first)
                view["jobs"] = [other]
                result = plan(view)
                result["refusals"] = [{"job": first, "reason": "no remaining qualified capacity"}]
                return result
            return plan(view)

        results = run_planner_checks(opposite_choice)
        for name in ("J9", "J10"):
            self.assertTrue(results[name]["passed"], results[name])
        self.assertEqual(results["J10"]["allocations"][0]["island"], "island-b")

    def test_reserve_counts_against_pool_and_evidence_policy(self):
        def bad_reserve(view):
            result = plan(view)
            if view["id"] == "J9":
                used = result["allocations"][0]["island"]
                alias = next(i["id"] for i in view["islands"] if i["id"] != used)
                result["reserve"] = [{"island": alias, "accelerators": 57}]
            if view["id"] == "J10":
                result["reserve"] = [{"island": "island-a", "accelerators": 1}]
            return result

        results = run_planner_checks(bad_reserve)
        self.assertIn("physical pool", results["J9"]["failure"])
        self.assertIn("untrusted", results["J10"]["failure"])

    def test_stale_and_wrong_cluster_are_independent_and_correctable(self):
        view = public_inputs()[2]
        receipt = view["islands"][0]["evidence"]["receipt"]
        for date, cluster, expected in (
            ("2025-03-01", "island-a", 1),
            ("2026-12-12", "island-old", 1),
            ("2026-12-13", "island-a", 1),
            ("2026-12-12", "island-a", 2),
        ):
            with self.subTest(date=date, cluster=cluster):
                receipt.update(as_of=date, cluster_id=cluster)
                result = plan(view)
                self.assertEqual(len(result["allocations"]), expected)
                if expected == 1:
                    self.assertEqual(result["allocations"][0]["island"], "island-b")

    def test_wrong_shape_missing_decisions_and_blanket_refusal_fail_closed(self):
        def refuse_all(view):
            result = plan(view)
            result["refusals"] = [{"job": j["id"], "reason": "refuse all"} for j in view["jobs"]]
            result["allocations"] = []
            return result

        def invalid_count(view):
            result = plan(view)
            result["allocations"][0]["accelerators"] = True
            return result

        def duplicate_job(view):
            result = plan(view)
            result["refusals"][0]["job"] = result["allocations"][0]["job"]
            return result

        def fake_receipt(view):
            result = plan(view)
            result["allocations"][0]["evidence_class"] = "MEASURED"
            return result

        for broken in (lambda view: None, lambda view: {}, refuse_all, invalid_count, duplicate_job, fake_receipt):
            with self.subTest(planner=broken):
                results = run_planner_checks(broken)
                self.assertEqual(set(results), {"J8", "J9", "J10"})
                self.assertTrue(all(not item["passed"] for item in results.values()))

    def test_missing_new_journey_and_live_receipt_are_independent_requirements(self):
        partial = run_planner_checks(plan)
        del partial["J10"]
        with patch.object(harness, "run_planner_checks", return_value=partial):
            self.assertFalse(harness.run_m2_journeys()["all_passed"])
        report = harness.run_m2_journeys(mode="docker", require_live_fault=True)
        self.assertTrue(all(report["journeys"][name]["passed"] for name in ("J8", "J9", "J10")))
        self.assertFalse(report["journeys"]["J4"]["passed"])
        self.assertFalse(report["all_passed"])
        self.assertIsNone(report["measurement_receipt"])

    def test_planner_error_does_not_hide_other_journeys(self):
        def fail_one(view):
            if view["id"] == "J9":
                raise RuntimeError("test exception")
            return plan(view)

        with patch.object(harness, "stack_plan", fail_one):
            report = harness.run_m2_journeys()
        self.assertFalse(report["all_passed"])
        self.assertEqual(report["journeys"]["J9"]["failure"], "planner raised RuntimeError")
        self.assertTrue(report["journeys"]["J10"]["passed"])
        self.assertTrue(harness.run_m2_journeys()["all_passed"])
