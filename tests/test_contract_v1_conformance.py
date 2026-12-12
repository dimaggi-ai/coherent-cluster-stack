"""Contract v1 conformance tests (22-row case table), adapter tests, call-site guard, 1-F7 & 1-F8.

Contract version: 1 (fabric-qualification/v1 workload requirements).
Vectors data source: usable-compute/fabric/conformance/workload_requirements.json
Normative reference commit: usable-compute#11 @ 40940f7cf05c4790204da7628069995ea40ad269
(data file copied only; implementation written locally per contract specification).
"""

from __future__ import annotations

import ast
import copy
import json
import pathlib
import unittest

from coherent_cluster_stack.contracts import (
    CONTRACT_VERSION,
    FabricQualificationError,
    ToolGuardGate,
    adapt_workload_requirements,
    check_evidence_policy,
    check_workload_fabric_requirements,
    check_workload_requirements,
    validate_fabric_qualification_v1,
)
from coherent_cluster_stack.pipeline import build_j1_qualified_request
from coherent_cluster_stack.planner import plan as stack_plan

VECTORS_PATH = pathlib.Path(__file__).resolve().parent / "conformance" / "workload_requirements.json"
SRC_ROOT = pathlib.Path(__file__).resolve().parents[1] / "src" / "coherent_cluster_stack"


def _decode_vector_value(val):
    if val == "NaN":
        return float("nan")
    if isinstance(val, dict):
        return {k: _decode_vector_value(v) for k, v in val.items()}
    return val


class TestContractV1Conformance(unittest.TestCase):
    def test_contract_v1_all_22_conformance_rows(self) -> None:
        self.assertEqual(CONTRACT_VERSION, 1)
        doc = json.loads(VECTORS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(doc["version"], 1)
        cases = doc["cases"]
        self.assertEqual(len(cases), 22)

        for case in cases:
            cid = case["id"]
            fabric = _decode_vector_value(case["fabric"])
            reqs = _decode_vector_value(case["requirements"])
            exp_q = case["expected"]["qualifies"]
            exp_r = case["expected"]["reason_code"]
            got_q, got_r = check_workload_requirements(fabric, reqs)
            self.assertEqual(
                (got_q, got_r),
                (exp_q, exp_r),
                f"Case {cid} mismatch: got {(got_q, got_r)!r}, expected {(exp_q, exp_r)!r}",
            )

    def test_adapter_rules_and_edge_cases(self) -> None:
        base_fabric = {
            "scale_up_domain": 8,
            "scale_out_gbps_per_accel": 400,
            "oversubscription": 2.0,
            "checkpoint_gbps_per_accel": 1.0,
        }
        # tensor_parallel maps to min_scale_up_domain; larger of both wins
        adapted, err = adapt_workload_requirements({"tensor_parallel": 16, "min_scale_up_domain": 8})
        self.assertIsNone(err)
        self.assertEqual(adapted["min_scale_up_domain"], 16)
        self.assertEqual(adapted["min_scale_out_gbps_per_accel"], 0.0)
        self.assertEqual(adapted["min_checkpoint_gbps_per_accel"], 0.0)

        ok, reason = check_workload_fabric_requirements(base_fabric, {"tensor_parallel": 16})
        self.assertEqual((ok, reason), (False, "scale_up_domain"))

        # max_oversubscription passes through
        ok, reason = check_workload_fabric_requirements(base_fabric, {"max_oversubscription": 1.5})
        self.assertEqual((ok, reason), (False, "oversubscription_limit"))

        # Missing domain fills to 1 when another requirement key is stated
        adapted2, err2 = adapt_workload_requirements({"min_scale_out_gbps_per_accel": 100.0})
        self.assertIsNone(err2)
        self.assertEqual(adapted2["min_scale_up_domain"], 1)

        # Allowed non-requirement fields pass when at least one requirement key is present
        adapted3, err3 = adapt_workload_requirements({
            "id": "job-1",
            "accelerators": 64,
            "hours": 10,
            "kind": "serving",
            "single_fabric": False,
            "peak_demand_tokens_per_min": 50000,
            "min_scale_out_gbps_per_accel": 100,
        })
        self.assertIsNone(err3)
        self.assertEqual(adapted3["min_scale_out_gbps_per_accel"], 100)

        # Non-requirement fields alone (none of the 5 requirement keys) -> empty_requirements
        self.assertEqual(
            adapt_workload_requirements({"id": "job-only", "accelerators": 64}),
            (None, "empty_requirements"),
        )
        self.assertEqual(adapt_workload_requirements({}), (None, "empty_requirements"))
        self.assertEqual(adapt_workload_requirements(None), (None, "empty_requirements"))

        # Unknown key refused with unknown_key
        self.assertEqual(
            adapt_workload_requirements({"min_scale_up_domain": 8, "requires_checkpoint_storage": True}),
            (None, "unknown_key"),
        )
        # Boolean / float tensor_parallel -> bad_value
        self.assertEqual(adapt_workload_requirements({"tensor_parallel": True}), (None, "bad_value"))
        self.assertEqual(adapt_workload_requirements({"tensor_parallel": 8.0}), (None, "bad_value"))

    def test_validate_fabric_qualification_v1_mandatory_requirements_and_future_date(self) -> None:
        j1 = build_j1_qualified_request()
        self.assertIn("workload_requirements", j1)
        self.assertEqual(j1["workload_requirements_provenance"]["evidence_class"], "ASSUMPTION")

        # Null and empty requirements must be refused
        for bad_req in (None, {}):
            with self.assertRaises(FabricQualificationError) as ctx:
                validate_fabric_qualification_v1(j1["fabric_profile"], 64, workload_requirements=bad_req)
            self.assertTrue(str(ctx.exception).startswith("empty_requirements"), str(ctx.exception))

        # Future-dated provenance refused (5-F5)
        future_prof = copy.deepcopy(j1["fabric_profile"])
        future_prof["scale_up"]["domain_size"]["as_of"] = "2999-01-01"
        with self.assertRaises(FabricQualificationError) as ctx:
            validate_fabric_qualification_v1(
                future_prof,
                64,
                workload_requirements=j1["workload_requirements"],
                reference_date="2026-12-12",
            )
        self.assertIn("future", str(ctx.exception))

        # Null checkpoint stays null and refuses even min_checkpoint=0
        null_ckpt = copy.deepcopy(j1["fabric_profile"])
        null_ckpt["storage"] = {"checkpoint_bandwidth_gbps": None, "note": "No checkpoint tier attached"}
        with self.assertRaises(FabricQualificationError) as ctx:
            validate_fabric_qualification_v1(
                null_ckpt,
                64,
                workload_requirements={
                    "min_scale_up_domain": 8,
                    "min_scale_out_gbps_per_accel": 100.0,
                    "min_checkpoint_gbps_per_accel": 0.0,
                },
            )
        self.assertTrue(str(ctx.exception).startswith("checkpoint_null"), str(ctx.exception))

    def test_call_site_guard_every_fabric_gate_calls_canonical_check(self) -> None:
        """Decision step 3: every function returning a fabric-qualification result must call the check."""
        gate_functions = {
            ("contracts.py", "validate_fabric_qualification_v1"): {"check_workload_fabric_requirements"},
            ("contracts.py", "check_workload_fabric_requirements"): {"check_workload_requirements"},
            ("planner.py", "_island_qualifies_for_job"): {"check_workload_fabric_requirements"},
        }
        for (filename, func_name), expected_calls in gate_functions.items():
            tree = ast.parse((SRC_ROOT / filename).read_text(encoding="utf-8"))
            fn_node = next(
                (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == func_name),
                None,
            )
            self.assertIsNotNone(fn_node, f"Missing gate function {filename}:{func_name}")
            called = set()
            for node in ast.walk(fn_node):
                if isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Name):
                        called.add(node.func.id)
                    elif isinstance(node.func, ast.Attribute):
                        called.add(node.func.attr)
            self.assertTrue(
                expected_calls.issubset(called),
                f"{filename}:{func_name} does not call {expected_calls}; found {called}",
            )

    def test_1f7_evidence_policy_fails_closed_when_scenario_as_of_missing_or_malformed(self) -> None:
        """1-F7 regression: receipt age check must fail closed if scenario_as_of is missing or malformed."""
        isl = {"id": "isl-old", "evidence": {"receipt": {"as_of": "2001-01-01", "cluster_id": "isl-old"}}}
        policy = {"max_receipt_age_days": 30}
        for bad_date in (None, "", "not-a-date", "2026-02-30"):
            ok, reason = check_evidence_policy(isl, policy, scenario_as_of=bad_date)
            self.assertFalse(ok, f"Expected refusal for scenario_as_of={bad_date!r}")
            self.assertIn("scenario_as_of", reason or "")

    def test_1f8_splittable_job_never_double_counts_shared_pool_or_keeps_partial(self) -> None:
        """1-F8 regression (Astra Candidate B): aliased pool must not produce partial allocation."""
        j9_extra = {
            "id": "J9-extra-splittable",
            "horizon_hours": 720,
            "physical_pools": {"pod-1": 256},
            "islands": [
                {"id": "a", "accelerators": 256, "scale_up_domain": 8, "scale_out_gbps_per_accel": 400, "oversubscription": 1.0, "checkpoint_gbps_per_accel": 0.977, "cost_per_accel_hour_usd": 2.5, "physical_pool": "pod-1"},
                {"id": "a-dup", "accelerators": 256, "scale_up_domain": 8, "scale_out_gbps_per_accel": 400, "oversubscription": 1.0, "checkpoint_gbps_per_accel": 0.977, "cost_per_accel_hour_usd": 2.5, "physical_pool": "pod-1"},
            ],
            "jobs": [
                {"id": "train-200a", "kind": "training", "single_fabric": True, "accelerators": 200, "min_scale_up_domain": 8, "min_scale_out_gbps_per_accel": 200, "min_checkpoint_gbps_per_accel": 0.5},
                {"id": "train-200b", "kind": "training", "single_fabric": True, "accelerators": 200, "min_scale_up_domain": 8, "min_scale_out_gbps_per_accel": 200, "min_checkpoint_gbps_per_accel": 0.5},
                {"id": "extra", "kind": "training", "single_fabric": False, "accelerators": 100, "min_scale_up_domain": 8, "min_scale_out_gbps_per_accel": 200, "min_checkpoint_gbps_per_accel": 0.5},
            ],
            "proposed_actions": [],
        }
        plan = stack_plan(j9_extra)
        alloc_by_job = {}
        for a in plan["allocations"]:
            alloc_by_job[a["job"]] = alloc_by_job.get(a["job"], 0) + a["accelerators"]
        refused_jobs = {r["job"] for r in plan["refusals"]}

        # Invariant: every job gets either its full request or an explicit refusal (no partial!)
        for j in j9_extra["jobs"]:
            jid = j["id"]
            if jid in alloc_by_job:
                self.assertEqual(alloc_by_job[jid], j["accelerators"], f"Partial allocation for {jid}: {alloc_by_job[jid]}")
                self.assertNotIn(jid, refused_jobs)
            else:
                self.assertIn(jid, refused_jobs)

        self.assertEqual(alloc_by_job, {"train-200a": 200})
        self.assertEqual(refused_jobs, {"train-200b", "extra"})


if __name__ == "__main__":
    unittest.main()
