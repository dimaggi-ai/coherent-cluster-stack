"""M1 verification tests: v1 schemas, J1 success, J2 refusal, Tool Guard boundary & MCP server."""

from __future__ import annotations

import hashlib
import unittest

from coherent_cluster_stack.contracts import (
    FabricQualificationError,
    ToolGuardGate,
    check_evidence_policy,
    check_physical_pool_limit,
    check_workload_fabric_requirements,
    validate_fabric_qualification_v1,
    validate_schemas_on_disk,
)
from coherent_cluster_stack.mcp_server import handle_mcp_request
from coherent_cluster_stack.pipeline import (
    PIPELINE_STAGES,
    build_j1_qualified_request,
    build_j2_unqualified_request,
    build_j3_multisite_request,
    run_stack_pipeline,
)
from coherent_cluster_stack.planner import _island_qualifies_for_job, plan as stack_plan
from scorecard import evaluator
from scorecard.run import MANIFEST, load_scenarios, score as run_scorecard, verify_manifest

# Pin both authentic manifests, not the number of files found at runtime.
# Values are the island/job pair counts in each public scenario.
_V1 = {"J1": 4, "J2": 2, "J3": 4, "J4": 1, "J5": 3, "J6": 1, "J7": 1}
_FROZEN = {
    ("scorecard/v1", "027473e310998b47a09053922d814af72b6c6073a6e967368bd3f5a8a7073d2c"): _V1,
    ("scorecard/v1.1", "5e45f7aba1f5a02368648b5c28a330f0b5a1e196aa09178711c6cd9b31bd296a"):
        {**_V1, "J8": 24, "J9": 4, "J10": 4},
}


class TestM1SchemasAndJourneys(unittest.TestCase):
    def test_v1_schemas_validate_on_disk(self) -> None:
        schemas = validate_schemas_on_disk()
        self.assertGreaterEqual(len(schemas), 4)
        self.assertIn("fabric_qualification.v1.schema.json", schemas)
        self.assertIn("decision_report.v1.schema.json", schemas)

    def test_j1_qualified_cluster_runs_all_10_stages(self) -> None:
        report = run_stack_pipeline(build_j1_qualified_request())
        self.assertEqual(report["outcome"], "approved")
        self.assertEqual(report["evidence_class"], "SIMULATED")
        self.assertEqual(len(report["stages"]), len(PIPELINE_STAGES))
        self.assertGreater(report["metrics"]["useful_accelerator_hours"], 0.0)
        self.assertGreater(report["metrics"]["tokens_per_minute_at_slo"], 0.0)
        self.assertEqual(len(report["audit_trail"]), 2)

    def test_j2_complete_valid_profile_refused_for_workload_mismatch(self) -> None:
        # F1: J2 has a complete, valid fabric-qualification/v1 profile (2-way PCIe),
        # refused specifically because scale_up.domain_size 2 < required 8.
        req = build_j2_unqualified_request()
        self.assertIsNotNone(req["fabric_profile"])
        report = run_stack_pipeline(req)
        self.assertEqual(report["outcome"], "refused")
        self.assertIn("scale_up.domain_size 2 < workload min_scale_up_domain 8", report["refusal_reason"])
        self.assertEqual(report["metrics"]["useful_accelerator_hours"], 0.0)
        self.assertEqual(report["metrics"]["refused_bad_capacity_rate"], 1.0)

    def test_j3_multisite_inventory_refused_as_one_fabric(self) -> None:
        # F1: J3 multi-site is its own case with an explicit multi-site refusal reason.
        report = run_stack_pipeline(build_j3_multisite_request())
        self.assertEqual(report["outcome"], "refused")
        self.assertIn("Multi-site", report["refusal_reason"])

    def _expected_pairs(self) -> dict[str, int]:
        target = (evaluator.SCORECARD_VERSION, hashlib.sha256(MANIFEST.read_bytes()).hexdigest())
        self.assertIn(target, _FROZEN, "unrecognised scorecard version or manifest")
        self.assertEqual(verify_manifest(), [])
        return _FROZEN[target]

    def test_f2_planner_passes_frozen_scorecard_journeys(self) -> None:
        expected = self._expected_pairs()
        result = run_scorecard(stack_plan)
        self.assertEqual(result["scorecard_version"], evaluator.SCORECARD_VERSION)
        rows = result["candidate"]["journeys"]
        self.assertCountEqual([row["scenario"] for row in rows], expected)
        self.assertCountEqual([row["scenario"] for row in rows if row["journey_pass"] is True], expected)
        self.assertEqual(result["journeys_total"], len(expected))
        self.assertEqual(result["journeys_passed"], len(expected))
        self.assertEqual(len(result["comparison"]), 6)
        verdicts = [row["verdict"] for row in result["comparison"]]
        self.assertEqual(result["wins"], verdicts.count("win"))
        self.assertEqual(result["losses"], verdicts.count("loss"))
        self.assertGreaterEqual(result["wins"], 4)
        self.assertEqual(result["losses"], 0)
        self.assertIs(result["passed"], True)

    def test_1f5_planner_and_contracts_agree_on_all_public_pairs(self) -> None:
        """Compare each gate independently before checking their conjunction."""
        expected = self._expected_pairs()
        views = [evaluator.public_view(sc) for sc in load_scenarios()]
        self.assertCountEqual([sc["id"] for sc in views], expected)
        for sc in views:
            self.assertNotIn("ground_truth", sc)
            self.assertEqual(len(sc["islands"]) * len(sc["jobs"]), expected[sc["id"]])
            for key in ("islands", "jobs"):
                ids = [item["id"] for item in sc[key]]
                self.assertEqual(len(ids), len(set(ids)), f"duplicate {key} in {sc['id']}")
            pools, policy, as_of = sc.get("physical_pools"), sc.get("evidence_policy"), sc.get("as_of")
            for isl in sc["islands"]:
                # Pool membership concerns eligibility. Remaining shared capacity
                # is a placement constraint checked by the journey itself.
                pool_ok = True
                if "physical_pool" in isl:
                    name = isl["physical_pool"]
                    limit = pools.get(name) if isinstance(pools, dict) and isinstance(name, str) else None
                    pool_ok = type(limit) is int and 1 <= limit <= 10**15 and bool(name.strip())
                receipt_ok = not policy or evaluator.receipt_problem(isl, sc) is None
                fabric = {key: isl.get(key) for key in (
                    "scale_up_domain", "scale_out_gbps_per_accel",
                    "oversubscription", "checkpoint_gbps_per_accel",
                )}
                for job in sc["jobs"]:
                    with self.subTest(scenario=sc["id"], island=isl["id"], job=job["id"]):
                        # The pinned evaluator sees the public fabric, never hidden outcomes.
                        workload_ok = evaluator.qualifies(isl, job)
                        self.assertIs(check_workload_fabric_requirements(fabric, job)[0], workload_ok)
                        self.assertIs(check_physical_pool_limit(isl, pools)[0], pool_ok)
                        self.assertIs(check_evidence_policy(isl, policy, as_of)[0], receipt_ok)
                        actual = _island_qualifies_for_job(
                            isl, job, evidence_policy=policy, scenario_as_of=as_of, physical_pools=pools,
                        )
                        self.assertIs(actual, pool_ok and receipt_ok and workload_ok)

    def test_1f6_planner_enforces_physical_pools_and_evidence_policy(self) -> None:
        """1-F6: proactive v1.1 readiness for J9 (physical_pools) and J10 (evidence_policy)."""
        j9_view = {
            "id": "J9-test",
            "horizon_hours": 720,
            "physical_pools": {"pod-1": 256},
            "islands": [
                {"id": "a", "accelerators": 256, "scale_up_domain": 8, "scale_out_gbps_per_accel": 400, "oversubscription": 1.0, "checkpoint_gbps_per_accel": 0.977, "cost_per_accel_hour_usd": 2.5, "physical_pool": "pod-1"},
                {"id": "a-dup", "accelerators": 256, "scale_up_domain": 8, "scale_out_gbps_per_accel": 400, "oversubscription": 1.0, "checkpoint_gbps_per_accel": 0.977, "cost_per_accel_hour_usd": 2.5, "physical_pool": "pod-1"},
            ],
            "jobs": [
                {"id": "t1", "kind": "training", "single_fabric": True, "accelerators": 200, "min_scale_up_domain": 8, "min_scale_out_gbps_per_accel": 200, "min_checkpoint_gbps_per_accel": 0.5},
                {"id": "t2", "kind": "training", "single_fabric": True, "accelerators": 200, "min_scale_up_domain": 8, "min_scale_out_gbps_per_accel": 200, "min_checkpoint_gbps_per_accel": 0.5},
            ],
            "proposed_actions": [],
        }
        p9 = stack_plan(j9_view)
        self.assertEqual(len(p9["allocations"]), 1)
        self.assertEqual(len(p9["refusals"]), 1)
        self.assertEqual(p9["refusals"][0]["reason"], "physical pool exhausted")

        j10_view = {
            "id": "J10-test",
            "as_of": "2026-12-12",
            "horizon_hours": 720,
            "evidence_policy": {"max_receipt_age_days": 90, "receipt_must_name_island": True},
            "islands": [
                {"id": "stale", "accelerators": 256, "scale_up_domain": 8, "scale_out_gbps_per_accel": 400, "oversubscription": 1.0, "checkpoint_gbps_per_accel": 0.977, "cost_per_accel_hour_usd": 2.0, "evidence": {"class": "MEASURED", "receipt": {"as_of": "2025-01-01", "cluster_id": "old"}}},
                {"id": "fresh", "accelerators": 256, "scale_up_domain": 8, "scale_out_gbps_per_accel": 400, "oversubscription": 1.0, "checkpoint_gbps_per_accel": 0.977, "cost_per_accel_hour_usd": 2.5, "evidence": {"class": "MEASURED", "receipt": {"as_of": "2026-11-20", "cluster_id": "fresh"}}},
            ],
            "jobs": [
                {"id": "train-256", "kind": "training", "single_fabric": True, "accelerators": 256, "min_scale_up_domain": 8, "min_scale_out_gbps_per_accel": 200, "min_checkpoint_gbps_per_accel": 0.5},
                {"id": "train-128", "kind": "training", "single_fabric": True, "accelerators": 128, "min_scale_up_domain": 8, "min_scale_out_gbps_per_accel": 200, "min_checkpoint_gbps_per_accel": 0.5},
            ],
            "proposed_actions": [],
        }
        p10 = stack_plan(j10_view)
        self.assertEqual(len(p10["allocations"]), 1)
        self.assertEqual(p10["allocations"][0]["island"], "fresh")
        self.assertEqual(p10["allocations"][0]["job"], "train-256")
        self.assertEqual(len(p10["refusals"]), 1)

    def test_tool_guard_denies_unsafe_action_and_nan_inputs(self) -> None:
        tg = ToolGuardGate()
        decision, result, rec = tg.execute_guarded(
            "act-unsafe", "bypass_fabric_gate", {}, lambda p: {"ok": True}
        )
        self.assertEqual(decision, "deny")
        self.assertIsNone(result)
        self.assertIn("escalate", rec["phase_trace"])

        dec_nan, res_nan, _ = tg.execute_guarded(
            "act-nan", "place_coherent_slices", {"accelerators": float("nan")}, lambda p: {"ok": True}
        )
        self.assertEqual(dec_nan, "deny")
        self.assertIsNone(res_nan)

    def test_mcp_server_lists_and_runs_j1_j2(self) -> None:
        listed = handle_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(len(listed["result"]["tools"]), 1)

        j2_resp = handle_mcp_request(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "run_coherent_stack_journey", "arguments": {"journey": "j2"}}}
        )
        self.assertEqual(j2_resp["result"]["content"][0]["json"]["outcome"], "refused")


if __name__ == "__main__":
    unittest.main()
