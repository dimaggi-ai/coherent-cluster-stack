"""Contract v1 conformance tests (22-row case table), adapter tests, call-site guard, 1-F7 through 1-F10.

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
import re
import tempfile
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


_ADAPTER = "check_workload_fabric_requirements"
_VALIDATOR = "validate_fabric_qualification_v1"
_PRIMITIVE = "check_workload_requirements"


def _own_nodes(fn):
    """Ignore another scope's checker calls, including nested helpers that are never called."""
    pending = list(fn.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        yield node
        pending.extend(ast.iter_child_nodes(node))


def _gate_result(fn, nodes):
    """Discover gates by name, return keys, status or a fabric predicate's boolean result."""
    if re.search(r"(?:^|_)(qualify|qualifies|qualification|qualifier|fabric_gate|is_qualified)(?:_|$)", fn.name):
        return True
    if fn.name == _ADAPTER or fn.name.endswith("_qualified"):
        return True
    fabric_arg = any("fabric" in a.arg or a.arg == "profile" for a in
                     (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs))
    assigned = {}
    for node in nodes:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Name):
                    assigned.setdefault(target.id, []).append(node.value)
    results = [n.value for n in nodes if isinstance(n, ast.Return)]
    seen = set()
    while results:
        value = results.pop()
        if value is None or value in seen:
            continue
        seen.add(value)
        if isinstance(value, ast.Name):
            results.extend(assigned.get(value.id, ()))
        if isinstance(value, ast.IfExp):
            results.extend((value.body, value.orelse))
        if isinstance(value, ast.Tuple) and value.elts:
            results.append(value.elts[0])
        if fabric_arg and isinstance(value, ast.Constant) and isinstance(value.value, bool):
            return True
        if isinstance(value, ast.Dict):
            fields = {k.value: v for k, v in zip(value.keys, value.values) if isinstance(k, ast.Constant)}
        elif isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "dict":
            fields = {kw.arg: kw.value for kw in value.keywords}
        else:
            continue
        if fields.keys() & {"qualifies", "qualified", "qualification", "fabric_qualification", "qualified_islands_used", "qualified_options"}:
            return True
        if {"fabric_id", "domain_size", "oversubscription"} <= fields.keys():
            return True
        if getattr(fields.get("status"), "value", None) in ("QUALIFIED", "UNQUALIFIED"):
            return True
    return False


def _gate_calls(root):
    """Inventory every module, including methods and nested or async decision functions."""
    checks = {_VALIDATOR, _ADAPTER, _PRIMITIVE}
    inventory = {}
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rel = path.relative_to(root).as_posix()
        names = {name: name for name in checks} if rel == "contracts.py" else {}
        modules = set()
        for item in tree.body:
            if isinstance(item, ast.ImportFrom) and (
                item.module == "coherent_cluster_stack.contracts" or (item.level and item.module == "contracts")
            ):
                names.update({n.asname or n.name: n.name for n in item.names if n.name in checks})
            if isinstance(item, ast.ImportFrom) and item.module in ("coherent_cluster_stack", None):
                modules.update(n.asname or n.name for n in item.names if n.name == "contracts")
            if isinstance(item, ast.Import):
                modules.update(n.asname or n.name for n in item.names if n.name == "coherent_cluster_stack.contracts")
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if rel == "contracts.py" and fn.name == _PRIMITIVE:
                continue  # The contract implementation itself is the root of the call chain.
            nodes = list(_own_nodes(fn))
            if not _gate_result(fn, nodes):
                continue
            # An argument or assignment can shadow a genuine imported checker.
            local = {a.arg for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)}
            local.update(n.id for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store))
            calls = set()
            for node in nodes:
                if isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Name) and node.func.id in names and node.func.id not in local:
                        calls.add(names[node.func.id])
                    elif isinstance(node.func, ast.Attribute) and ast.unparse(node.func.value) in modules - local:
                        calls.add(node.func.attr)
            required = {_ADAPTER, _VALIDATOR}
            if rel == "contracts.py" and fn.name in (_VALIDATOR, _ADAPTER):
                required = {_PRIMITIVE} if fn.name == _ADAPTER else {_ADAPTER}
            inventory[(rel, fn.name, fn.lineno)] = bool(calls & required)
    return inventory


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
        """1-F10: every discovered decision must call the canonical checker."""
        gates = _gate_calls(SRC_ROOT)
        self.assertTrue({("contracts.py", _VALIDATOR), ("contracts.py", _ADAPTER),
                         ("planner.py", "_island_qualifies_for_job")} <= {k[:2] for k in gates})
        self.assertEqual([k for k, checked in gates.items() if not checked], [], gates)

    def test_discovery_rejects_new_bypasses_outside_known_modules(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            sub = root / "future"
            sub.mkdir()
            (sub / "routes.py").write_text(
                "from coherent_cluster_stack.contracts import validate_fabric_qualification_v1 as verify\n"
                "class Admission:\n"
                "    async def decide(self, candidate):\n"
                "        result = {'qualified': True}\n"
                "        return result\n"
                "def qualifies_for_dispatch(fabric):\n"
                "    def unused(): return verify(fabric)\n"
                "    return True\n"
                "def service(fabric): return True, None\n"
                "def lease(x): return dict(qualified_options=[x])\n"
                "def fabric_gate(x): return x.validate_fabric_qualification_v1()\n"
                "def check_qualified(x, verify): return verify(x)\n"
                "def qualify(x): return verify(x, 8, workload_requirements={})\n",
                encoding="utf-8",
            )
            gates = _gate_calls(root)
            self.assertEqual({key[1] for key, ok in gates.items() if not ok},
                             {"decide", "qualifies_for_dispatch", "service", "lease", "fabric_gate", "check_qualified"})
            self.assertEqual({key[1] for key, ok in gates.items() if ok}, {"qualify"})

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

    def _build_1f9_two_island_view(self, physical_pools_present: bool = False, physical_pools=None, single_fabric: bool = True):
        view = {
            "id": "J9-1f9-test",
            "horizon_hours": 720,
            "islands": [
                {
                    "id": "a",
                    "accelerators": 256,
                    "scale_up_domain": 8,
                    "scale_out_gbps_per_accel": 400,
                    "oversubscription": 1.0,
                    "checkpoint_gbps_per_accel": 0.977,
                    "cost_per_accel_hour_usd": 2.5,
                    "physical_pool": "pod-1",
                },
                {
                    "id": "a-dup",
                    "accelerators": 256,
                    "scale_up_domain": 8,
                    "scale_out_gbps_per_accel": 400,
                    "oversubscription": 1.0,
                    "checkpoint_gbps_per_accel": 0.977,
                    "cost_per_accel_hour_usd": 2.5,
                    "physical_pool": "pod-1",
                },
            ],
            "jobs": (
                [
                    {
                        "id": "t1",
                        "kind": "training",
                        "single_fabric": True,
                        "accelerators": 200,
                        "min_scale_up_domain": 8,
                        "min_scale_out_gbps_per_accel": 200,
                        "min_checkpoint_gbps_per_accel": 0.5,
                    },
                    {
                        "id": "t2",
                        "kind": "training",
                        "single_fabric": True,
                        "accelerators": 200,
                        "min_scale_up_domain": 8,
                        "min_scale_out_gbps_per_accel": 200,
                        "min_checkpoint_gbps_per_accel": 0.5,
                    },
                ]
                if single_fabric
                else [
                    {
                        "id": "split-400",
                        "kind": "training",
                        "single_fabric": False,
                        "accelerators": 400,
                        "min_scale_up_domain": 8,
                        "min_scale_out_gbps_per_accel": 200,
                        "min_checkpoint_gbps_per_accel": 0.5,
                    },
                ]
            ),
            "proposed_actions": [],
        }
        if physical_pools_present:
            view["physical_pools"] = physical_pools
        return view

    def test_1f9_unknown_physical_pool_absent_from_physical_pools_fails_closed(self) -> None:
        """1-F9 regression: two 256-GPU islands naming same physical_pool absent from physical_pools must allocate 0 (not 400)."""
        cases = [
            ("physical_pools key omitted", False, None),
            ("physical_pools is None", True, None),
            ("physical_pools is empty dict", True, {}),
            ("pool absent from physical_pools", True, {"other-pod": 256}),
        ]
        for label, present, pools in cases:
            for single_fabric in (True, False):
                with self.subTest(case=label, single_fabric=single_fabric):
                    view = self._build_1f9_two_island_view(
                        physical_pools_present=present,
                        physical_pools=pools,
                        single_fabric=single_fabric,
                    )
                    plan = stack_plan(view)
                    total_allocated = sum(a["accelerators"] for a in plan["allocations"])
                    self.assertEqual(total_allocated, 0, f"{label}: expected 0 allocated, got {total_allocated}")
                    self.assertEqual(plan["allocations"], [])
                    self.assertEqual(plan["reserve"], [])
                    expected_jobs = {j["id"] for j in view["jobs"]}
                    self.assertEqual({r["job"] for r in plan["refusals"]}, expected_jobs)
                    for r in plan["refusals"]:
                        self.assertIn("physical_pool", r["reason"])
                        self.assertTrue(r["reason"].startswith("fabric_invalid:"), r)

    def test_1f9_invalid_physical_pool_limits_and_names_fail_closed(self) -> None:
        """1-F9 regression: non-dict physical_pools, invalid pool limits, and invalid island physical_pool names all fail closed."""
        invalid_pool_maps = [
            ("non-dict list", ["pod-1"]),
            ("non-dict string", "pod-1"),
            ("non-dict int", 256),
            ("non-dict bool", True),
            ("limit None", {"pod-1": None}),
            ("limit zero", {"pod-1": 0}),
            ("limit negative", {"pod-1": -1}),
            ("limit negative large", {"pod-1": -256}),
            ("limit False", {"pod-1": False}),
            ("limit True", {"pod-1": True}),
            ("limit float exact", {"pod-1": 256.0}),
            ("limit float fractional", {"pod-1": 256.5}),
            ("limit NaN", {"pod-1": float("nan")}),
            ("limit +inf", {"pod-1": float("inf")}),
            ("limit -inf", {"pod-1": float("-inf")}),
            ("limit numeric string", {"pod-1": "256"}),
            ("limit empty string", {"pod-1": ""}),
            ("limit list", {"pod-1": [256]}),
            ("limit dict", {"pod-1": {"cap": 256}}),
            ("limit exceeds magnitude bound", {"pod-1": 10**18}),
            ("limit exceeds integer display guard", {"pod-1": 10**5000}),
        ]
        for label, bad_pools in invalid_pool_maps:
            with self.subTest(bad_pools=label):
                view = self._build_1f9_two_island_view(
                    physical_pools_present=True,
                    physical_pools=bad_pools,
                    single_fabric=True,
                )
                plan = stack_plan(view)
                self.assertEqual(plan["allocations"], [], f"{label}: must fail closed with 0 allocations")
                self.assertEqual(plan["reserve"], [])
                self.assertEqual({r["job"] for r in plan["refusals"]}, {"t1", "t2"})
                for r in plan["refusals"]:
                    self.assertIn("physical_pool", r["reason"])
                    self.assertTrue(r["reason"].startswith("fabric_invalid:"), r)

        # Invalid island physical_pool values (key explicitly present with null/empty/non-string)
        for bad_name in (None, "", "   ", 0, 123, False, True, ["pod-1"], {"id": "pod-1"}):
            with self.subTest(bad_island_pool_name=bad_name):
                view = self._build_1f9_two_island_view(
                    physical_pools_present=True,
                    physical_pools={"pod-1": 256},
                    single_fabric=True,
                )
                for isl in view["islands"]:
                    isl["physical_pool"] = bad_name
                plan = stack_plan(view)
                self.assertEqual(plan["allocations"], [], f"bad_name={bad_name!r}: must fail closed")
                self.assertEqual({r["job"] for r in plan["refusals"]}, {"t1", "t2"})

    def test_1f9_recovery_after_valid_limit_and_healthy_island_fallback(self) -> None:
        """1-F9 recovery: supplying valid physical_pools recovers bounded allocation; healthy islands remain usable."""
        # 1. Start broken (absent physical_pools) -> fails closed (0 allocated)
        broken = self._build_1f9_two_island_view(physical_pools_present=False, single_fabric=True)
        plan_broken = stack_plan(broken)
        self.assertEqual(plan_broken["allocations"], [])
        self.assertEqual({r["job"] for r in plan_broken["refusals"]}, {"t1", "t2"})

        # 2. Recover by supplying valid limit 256 -> allocates exactly one 200-GPU job (+8 reserve <= 256), refuses t2
        recovered = copy.deepcopy(broken)
        recovered["physical_pools"] = {"pod-1": 256}
        plan_ok = stack_plan(recovered)
        self.assertEqual(len(plan_ok["allocations"]), 1)
        self.assertEqual(plan_ok["allocations"][0]["job"], "t1")
        self.assertEqual(plan_ok["allocations"][0]["accelerators"], 200)
        total_pod_used = sum(a["accelerators"] for a in plan_ok["allocations"]) + sum(
            r["accelerators"] for r in plan_ok["reserve"]
        )
        self.assertLessEqual(total_pod_used, 256)
        self.assertEqual(len(plan_ok["reserve"]), 1)
        self.assertEqual(plan_ok["reserve"][0]["accelerators"], 8)
        self.assertEqual(len(plan_ok["refusals"]), 1)
        self.assertEqual(plan_ok["refusals"][0]["job"], "t2")
        self.assertEqual(plan_ok["refusals"][0]["reason"], "physical pool exhausted")

        # 3. Tight valid limit (204) -> allocates 200, does NOT over-commit 8-GPU reserve beyond 204
        tight = copy.deepcopy(broken)
        tight["physical_pools"] = {"pod-1": 204}
        plan_tight = stack_plan(tight)
        self.assertEqual(len(plan_tight["allocations"]), 1)
        self.assertEqual(plan_tight["allocations"][0]["accelerators"], 200)
        self.assertEqual(plan_tight["reserve"], [])
        self.assertEqual(plan_tight["refusals"][0]["reason"], "physical pool exhausted")

        # 4. Mixed-island fallback recovery: invalid/unknown pod-1 islands fail closed while healthy pod-2 island succeeds
        mixed = copy.deepcopy(broken)
        mixed["physical_pools"] = {"pod-1": -10, "pod-2": 256}
        mixed["islands"].append(
            {
                "id": "b-healthy",
                "accelerators": 256,
                "scale_up_domain": 8,
                "scale_out_gbps_per_accel": 400,
                "oversubscription": 1.0,
                "checkpoint_gbps_per_accel": 0.977,
                "cost_per_accel_hour_usd": 3.0,
                "physical_pool": "pod-2",
            }
        )
        plan_mixed = stack_plan(mixed)
        self.assertEqual(len(plan_mixed["allocations"]), 1)
        self.assertEqual(plan_mixed["allocations"][0]["island"], "b-healthy")
        self.assertEqual(plan_mixed["allocations"][0]["accelerators"], 200)
        self.assertEqual({r["job"] for r in plan_mixed["refusals"]}, {"t2"})
        # Never allocated anything on the invalid-pool islands
        self.assertTrue(all(a["island"] == "b-healthy" for a in plan_mixed["allocations"]))
        self.assertTrue(all(r["island"] == "b-healthy" for r in plan_mixed["reserve"]))


if __name__ == "__main__":
    unittest.main()
