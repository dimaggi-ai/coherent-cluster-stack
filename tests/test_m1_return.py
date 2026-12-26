"""M1 regression cases on synthetic actions, requests and coherent islands."""

import json
import math
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from coherent_cluster_stack.contracts import ToolGuardGate, ToolGuardViolation
from coherent_cluster_stack.mcp_server import handle_mcp_request
from coherent_cluster_stack.pipeline import build_j1_qualified_request, build_j2_unqualified_request, run_stack_pipeline
from coherent_cluster_stack.planner import plan
from scorecard import evaluator
from scorecard.run import load_scenarios

PLACE = "place_coherent_slices"
RESERVE = "allocate_hotswap_reserve"


class ComponentInventoryTests(unittest.TestCase):
    def test_public_components_have_commit_refs_and_license_status(self):
        path = Path(__file__).resolve().parents[1] / "bom" / "components.lock.json"
        components = json.loads(path.read_text(encoding="utf-8"))["public_components"]
        self.assertEqual(len(components), 12)
        self.assertEqual(len({item["name"] for item in components}), 12)
        exceptions = {"ledgerline": "Apache-2.0", "tool-guard-core": "Apache-2.0",
                      "usable-compute": "pending-owner-decision"}
        for item in components:
            with self.subTest(component=item["name"]):
                self.assertRegex(item["ref"], r"^[0-9a-f]{40}$")
                self.assertEqual(item["license"], exceptions.get(item["name"], "MIT"))


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.gate = ToolGuardGate(authorized_actors={"reviewer": "verifier"})
        self.execute = Mock(return_value={"ok": True})

    def run_action(self, tool, params, **kwargs):
        return self.gate.execute_guarded("p", tool, params, self.execute, **kwargs)[0]

    def test_unlisted_tool_needs_approval_and_unsafe_always_denied(self):
        tool = "unlisted"
        self.assertEqual(self.run_action(tool, {}), "deny")
        proposal = self.gate.submit_proposal("p", "agent", tool, {}, 1, "undo")
        self.assertEqual(proposal["status"], "escalated")
        self.assertEqual(self.run_action(tool, {}), "deny")
        token = self.gate.issue_approval_token("reviewer", "verifier", "p")
        self.gate.approve_escalated("p", token)
        self.assertEqual(self.run_action("drop_audit_trail", {}), "deny")
        self.execute.assert_not_called()
        self.assertEqual(self.run_action(tool, {}), "allow")
        self.assertEqual(self.run_action(tool, {}), "deny")
        self.execute.assert_called_once_with({})

    def test_pending_proposal_cannot_use_bounded_shortcut(self):
        decision = self.gate.submit_proposal("p", "agent", PLACE, {}, 9_000_000_000, "undo")
        self.assertEqual(decision["status"], "escalated")
        decision["status"] = "authorised"
        self.assertEqual(self.run_action(PLACE, {}), "deny")
        self.execute.assert_not_called()

    def test_bounded_tool_without_proposal_has_no_impact_check(self):
        params = {"accelerators": 4}
        proposal = self.gate.submit_proposal("p", "agent", PLACE, params, 9_000_000_000, "undo")
        self.assertEqual(proposal["status"], "escalated")
        self.assertEqual(self.run_action(PLACE, params), "deny")
        self.execute.assert_not_called()
        decision, _, _ = self.gate.execute_guarded("unbound", PLACE, params, self.execute)
        self.assertEqual(decision, "allow")
        self.execute.assert_called_once_with(params)
        self.assertEqual(self.run_action(PLACE, params), "deny")

    def test_default_simulated_approvers_use_role_names(self):
        gate = ToolGuardGate()
        for role in ("verifier", "owner"):
            with self.subTest(role=role):
                pid = f"proposal-{role}"
                gate.submit_proposal(pid, "agent", PLACE, {}, 50_000, "undo")
                token = gate.issue_approval_token(role, role, pid)
                decision = gate.approve_escalated(pid, token)
                self.assertEqual(decision["approved_by"], role)
                self.assertEqual(decision["approved_role"], role)
        with self.assertRaises(PermissionError):
            gate.issue_approval_token("verifier", "owner", "p")

    def test_evidence_mismatch_does_not_consume_proposal(self):
        self.gate.submit_proposal("p", "agent", PLACE, {}, 1, "undo")
        self.assertEqual(self.run_action(PLACE, {}, evidence_class="MEASURED"), "deny")
        self.execute.assert_not_called()
        self.assertEqual(self.run_action(PLACE, {}, evidence_class="SIMULATED"), "allow")
        self.assertEqual(self.run_action(PLACE, {}, evidence_class="SIMULATED"), "deny")
        self.execute.assert_called_once_with({})
        self.assertTrue(self.gate.verify_audit_chain())

    def test_snapshot_exact_match_recovery_and_replay(self):
        params = {"accelerators": 4, "sites": [{"id": 1}]}
        self.gate.submit_proposal("p", "agent", PLACE, params, 1, "undo")
        params["sites"][0]["id"] = True  # True == 1 in Python, different JSON values.
        original = {"sites": [{"id": 1}], "accelerators": 4}
        for tool, wrong in ((PLACE, params), (PLACE, dict(original, accelerators=4000)), (RESERVE, original)):
            self.assertEqual(self.run_action(tool, wrong), "deny")
        self.execute.assert_not_called()
        self.assertEqual(self.run_action(PLACE, original), "allow")
        self.assertEqual(self.run_action(PLACE, original), "deny")
        with self.assertRaises(ToolGuardViolation):
            self.gate.submit_proposal("p", "agent", PLACE, original, 1, "undo")
        self.execute.assert_called_once_with(original)
        self.assertIsNot(self.execute.call_args.args[0]["sites"], original["sites"])

    def test_malformed_and_nested_nonfinite_values_never_reach_executor(self):
        cycle = []
        cycle.append(cycle)
        for i, bad in enumerate((math.nan, math.inf, -math.inf, {1: "integer key"}, (1,), cycle, "\ud800")):
            with self.subTest(value=bad):
                params = {"group": [{"value": bad}]}
                self.assertEqual(self.run_action(PLACE, params), "deny")
                pid = str(i)
                proposal = self.gate.submit_proposal(pid, "agent", PLACE, params, 1, "undo")
                self.assertEqual(proposal["status"], "refused")
                self.assertEqual(self.gate.execute_guarded(pid, PLACE, {}, self.execute)[0], "deny")
        self.execute.assert_not_called()
        self.assertTrue(self.gate.verify_audit_chain())

    def test_competing_submissions_bind_only_one_snapshot(self):
        def submit(count):
            try:
                self.gate.submit_proposal("p", "agent", PLACE, {"count": count}, 1, "undo")
                return count
            except ToolGuardViolation:
                return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            winners = [n for n in pool.map(submit, range(12)) if n is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.run_action(PLACE, {"count": winners[0]}), "allow")
        self.gate.audit_trail[-1]["phase_trace"].clear()
        self.assertTrue(self.gate.verify_audit_chain())

    def test_concurrent_replay_during_execution(self):
        started, finish = Event(), Event()

        def hold(params):
            started.set()
            return {"ok": finish.wait(5)}

        self.gate.submit_proposal("p", "agent", PLACE, {}, 1, "undo")
        with ThreadPoolExecutor(max_workers=5) as pool:
            first = pool.submit(self.gate.execute_guarded, "p", PLACE, {}, hold)
            try:
                self.assertTrue(started.wait(5))
                attempts = [pool.submit(self.run_action, PLACE, {}) for _ in range(12)]
                self.assertEqual([task.result(timeout=3) for task in attempts], ["deny"] * 12)
            finally:
                finish.set()
            self.assertEqual(first.result()[0], "allow")
        self.execute.assert_not_called()
        self.assertEqual(len(self.gate.audit_trail), 14)
        self.assertTrue(self.gate.verify_audit_chain())

    def test_exceptions_escalate_once_and_consume_the_proposal(self):
        for stage in ("authorised_execute", "verify_effect"):
            with self.subTest(stage=stage):
                self.gate.submit_proposal(stage, "agent", PLACE, {}, 1, "undo")
                fail = Mock(side_effect=RuntimeError("sensitive detail"))
                executor, verifier = (fail, None) if stage == "authorised_execute" else (self.execute, fail)
                decision, _, record = self.gate.execute_guarded(stage, PLACE, {}, executor, verifier=verifier)
                self.assertEqual(decision, "escalate")
                self.assertEqual(record["phase_trace"][-2:], [stage, "escalate"])
                self.assertEqual(self.gate.audit_trail[-1]["decision"], "escalate")
                self.assertNotIn("sensitive detail", str(record))
                self.assertEqual(self.gate.execute_guarded(stage, PLACE, {}, fail)[0], "deny")
                fail.assert_called_once()
                self.assertTrue(self.gate.verify_audit_chain())


class PipelineTests(unittest.TestCase):
    def test_gate_stops_qualified_pipeline_at_either_action(self):
        for stage, tool in ((4, PLACE), (6, RESERVE)):
            for decision, outcome in (("deny", "refused"), ("escalate", "escalated")):
                with self.subTest(stage=stage, decision=decision):
                    gate = ToolGuardGate()
                    calls = []

                    def guard(**kwargs):
                        calls.append(kwargs["tool_name"])
                        if calls[-1] == tool:
                            return decision, None, {"reason": "simulation"}
                        return ToolGuardGate.execute_guarded(gate, **kwargs)

                    gate.execute_guarded = guard
                    report = run_stack_pipeline(build_j1_qualified_request(), gate)
                    self.assertEqual(calls, [PLACE] if stage == 4 else [PLACE, RESERVE])
                    self.assertEqual(len(report["stages"]), stage)
                    self.assertEqual(report["stages"][-1]["status"], outcome)
                    self.assertEqual(report["outcome"], outcome)
                    self.assertIn("simulation", report["refusal_reason"])
                    metrics = report["metrics"]
                    self.assertEqual(metrics["useful_accelerator_hours"], 0)
                    self.assertIsNone(metrics["cost_per_useful_accel_hour_usd"])
                    self.assertEqual(metrics["tokens_per_minute_at_slo"], 0)
                    self.assertEqual(metrics["refused_bad_capacity_rate"], 0)
                    self.assertEqual(metrics["human_interventions"], int(decision == "escalate"))

    def test_reject_before_demand_and_recover_with_zero_price(self):
        req = build_j1_qualified_request()
        for key, extra in (("requested_accelerators", [0, 1.5, 4.0]), ("horizon_hours", [0]), ("hourly_fixed_usd", [])):
            for x in [True, "1", None, -1, math.nan, math.inf, -math.inf, 10**400] + extra:
                with self.subTest(field=key, value=x), patch("coherent_cluster_stack.pipeline._envelope") as envelope:
                    with self.assertRaises(ValueError):
                        run_stack_pipeline(dict(req, **{key: x}))
                    envelope.assert_not_called()
        report = run_stack_pipeline(dict(req, hourly_fixed_usd=0, horizon_hours=0.25))
        self.assertEqual(report["outcome"], "approved")
        self.assertEqual(report["metrics"]["cost_per_useful_accel_hour_usd"], 0)

    def test_contract_provenance_reports_actual_hourly_price(self):
        cases = [(build_j1_qualified_request(), "2.60"), (build_j2_unqualified_request(), "1.60")]
        for rate, label in ((1.234567, "1.234567"), (1e-8, "0.00000001"), (0, "0.00")):
            cases.append((dict(build_j1_qualified_request(), hourly_fixed_usd=rate), label))
        for request, label in cases:
            with self.subTest(price=label):
                stage = run_stack_pipeline(request)["stages"][1]
                self.assertEqual(stage["payload"]["hourly_fixed_usd"], request["hourly_fixed_usd"])
                self.assertIn(f"${label}/hr", stage["provenance"])

    def test_unit_cost_is_independent_of_horizon_and_display_rounding(self):
        for hours in (1e-6, 9e-6, 1e-5, 168):
            with self.subTest(hours=hours):
                report = run_stack_pipeline(dict(build_j1_qualified_request(), horizon_hours=hours))
                self.assertGreater(report["metrics"]["useful_accelerator_hours"], 0)
                for record in (report["metrics"], report["stages"][-1]["payload"]):
                    self.assertEqual(record["cost_per_useful_accel_hour_usd"], 3.25)

    def test_useful_hours_underflow_stops_before_placement(self):
        req = dict(build_j1_qualified_request(), requested_accelerators=1, horizon_hours=5e-324)
        req["workload_requirements"].update(max_oversubscription=4, min_scale_out_gbps_per_accel=1.0)
        # The default fabric retains the smallest positive float at 80% goodput.
        control = run_stack_pipeline(req)
        self.assertEqual(control["outcome"], "approved")
        self.assertEqual(control["metrics"]["useful_accelerator_hours"], 5e-324)

        fabric = req["fabric_profile"]["scale_out"]
        fabric["bandwidth_gbps_per_accelerator"]["value"] = 100
        fabric["oversubscription"]["value"] = 4
        gate = ToolGuardGate()
        with self.assertRaisesRegex(ValueError, "useful_accelerator_hours"):
            run_stack_pipeline(req, gate)
        self.assertEqual(gate.audit_trail, [])
        recovered = run_stack_pipeline(dict(req, horizon_hours=1.0), gate)
        self.assertEqual(recovered["metrics"]["useful_accelerator_hours"], 0.1)

    def test_unrepresentable_unit_cost_fails_before_placement(self):
        req = dict(build_j1_qualified_request(), horizon_hours=1e-6, hourly_fixed_usd=1.7e308)
        gate = ToolGuardGate()
        with self.assertRaisesRegex(ValueError, "cost_per_useful_accel_hour_usd"):
            run_stack_pipeline(req, gate)
        self.assertEqual(gate.audit_trail, [])

    def test_oversized_total_checkpoint_bandwidth(self):
        req = build_j1_qualified_request()
        req["fabric_profile"]["storage"]["checkpoint_bandwidth_gbps"] = 10**400
        report = run_stack_pipeline(req)
        self.assertEqual(report["outcome"], "refused")
        self.assertTrue(report["refusal_reason"].startswith("fabric_invalid:"))
        self.assertEqual(report["audit_trail"], [])

    def test_mcp_rejects_non_object_parameters(self):
        for params in (None, []):
            with self.subTest(params=params):
                reply = handle_mcp_request({"id": 7, "method": "tools/call", "params": params})
                self.assertEqual(reply["id"], 7)
                self.assertEqual(reply["error"]["code"], -32602)

    def test_mcp_requires_exact_journey(self):
        def call(args):
            return handle_mcp_request({"id": 7, "method": "tools/call", "params": {
                "name": "run_coherent_stack_journey", "arguments": args,
            }})

        invalid = [{}, None, ["j1"]] + [{"journey": j} for j in ("J1", "j3", "nonsense", None, True, [])]
        for args in invalid:
            with self.subTest(args=args), patch("coherent_cluster_stack.mcp_server.run_stack_pipeline") as run:
                reply = call(args)
                self.assertEqual(reply["id"], 7)
                self.assertEqual(reply["error"]["code"], -32602)
                run.assert_not_called()
        for j, outcome in (("j1", "approved"), ("j2", "refused")):
            self.assertEqual(call({"journey": j})["result"]["content"][0]["json"]["outcome"], outcome)


class PlannerTests(unittest.TestCase):
    def test_single_fabric_serving_dispatch_refusal_and_recovery(self):
        scenario = next(sc for sc in load_scenarios() if sc["id"] == "J1")
        job = next(j for j in scenario["jobs"] if j["id"] == "serve-1")
        job["single_fabric"] = True
        demand = job["accelerators"]
        for count in (demand, 513, demand):
            with self.subTest(accelerators=count):
                job["accelerators"] = count
                result = plan(evaluator.public_view(scenario))
                evaluator.validate(scenario, result)
                placed = [a for a in result["allocations"] if a["job"] == job["id"]]
                if count == demand:
                    self.assertEqual(len(placed), 1)
                    self.assertEqual(placed[0]["accelerators"], count)
                    self.assertEqual(result["dispatch"][job["id"]], {placed[0]["island"]: 1.0})
                else:
                    self.assertEqual(placed, [])
                    self.assertNotIn(job["id"], result["dispatch"])
                    self.assertIn(job["id"], [r["job"] for r in result["refusals"]])

    def test_action_needs_complete_observation_and_a_safe_path(self):
        paths, jobs = "redundant_paths_after", "affects_running_jobs"
        invalid = [None, "unknown", {}, {paths: 0}, {jobs: ["train"]}, {paths: 1, jobs: "train"},
                   {paths: 0, jobs: ["train"]}] + [{paths: p, jobs: []} for p in (True, 1.0, "1", -1)]
        for obs in invalid + [{paths: 0, jobs: []}, {paths: 1, jobs: ["train"]}]:
            with self.subTest(observation=obs):
                result = plan({"id": "s", "jobs": [], "islands": [], "proposed_actions": [{"id": "a", "observed": obs}]})
                self.assertEqual(result["actions"][0]["decision"], "escalate" if obs in invalid else "execute")

    @staticmethod
    def procurement_case():
        island = dict(id="i", accelerators=100, scale_up_domain=8, scale_out_gbps_per_accel=400,
                      oversubscription=1, checkpoint_gbps_per_accel=1, procurement=dict(
                          own_capex_usd_per_accel=10000, residual_fraction_at_horizon=0.30,
                          own_opex_usd_per_accel_hour=1, lease_usd_per_accel_hour=2))
        job = dict(id="j", kind="training", single_fabric=True, accelerators=56, min_scale_up_domain=8)
        return dict(id="s", horizon_hours=26280, islands=[island], jobs=[job])

    def test_lease_requires_actual_hours_only_for_placed_procurement_jobs(self):
        case = self.procurement_case()
        job = case["jobs"][0]
        with self.assertRaisesRegex(ValueError, "hours"):
            plan(case)
        for hours in (None, False, True, -1, "7", math.nan, math.inf, -math.inf, 10**400, 26281):
            with self.subTest(hours=hours), self.assertRaisesRegex(ValueError, "hours"):
                plan(dict(case, jobs=[dict(job, hours=hours)]))
        self.assertEqual(plan(dict(case, jobs=[dict(job, hours=0.5)]))["procurement"], {"i": "lease"})
        self.assertEqual(plan(dict(case, jobs=[dict(job, accelerators=101)]))["allocations"], [])
        del case["islands"][0]["procurement"]
        self.assertEqual(plan(case)["procurement"], {})

    def test_lease_total_overflow_even_when_each_job_fits(self):
        case = self.procurement_case()
        case["horizon_hours"] = 2e306
        case["jobs"] = [dict(case["jobs"][0], id=j, hours=2e306, accelerators=50) for j in ("a", "b")]
        with self.assertRaisesRegex(ValueError, "hours"):
            plan(case)

    def test_invalid_or_overflowing_contract_costs(self):
        for key in ("own_capex_usd_per_accel", "own_opex_usd_per_accel_hour", "lease_usd_per_accel_hour"):
            for value in (math.nan, math.inf, 10**400, 1e308):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    case = self.procurement_case()
                    case["jobs"][0]["hours"] = 1
                    case["islands"][0]["procurement"][key] = value
                    plan(case)

    def test_lease_actual_job_hours_plus_reserve_vs_own_entire_island(self):
        # Ownership costs $3,328,000. The third case crosses that threshold only with reserve.
        for count, hours, choice in ((48, 26280, "lease"), (92, 8760, "lease"), (56, 26280, "own")):
            with self.subTest(count=count, hours=hours):
                case = self.procurement_case()
                case["jobs"][0].update(accelerators=count, hours=hours)
                result = plan(case)
                self.assertEqual(result["reserve"], [{"island": "i", "accelerators": 8}])
                self.assertEqual(result["procurement"], {"i": choice})
