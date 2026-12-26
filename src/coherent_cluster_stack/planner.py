"""Scorecard-compatible coherent-cluster planner (plan/v1).

Implements coherent_cluster_stack.planner:plan(public_view) -> plan/v1 without importing
any scorecard ground truth or fixture planners. Delegates workload-vs-fabric qualification,
evidence-policy, and physical_pool limit checks directly to coherent_cluster_stack.contracts
(Contract v1, 1-F5) and enforces fail-closed physical_pools anti-double-counting (1-F6, 1-F8, 1-F9)
and receipt checks (1-F7).
"""

from __future__ import annotations

from sys import float_info
from typing import Any, Dict, List, Optional

from coherent_cluster_stack.contracts import (
    check_evidence_policy,
    check_physical_pool_limit,
    check_workload_fabric_requirements,
    valid_physical_pools,
)

PLAN_VERSION = "plan/v1"


def _island_fabric_dict(island: Dict[str, Any]) -> Dict[str, Any]:
    """Extract raw Contract v1 fabric keys from an island (no type coercion or defaults)."""
    fabric: Dict[str, Any] = {}
    for key in ("scale_up_domain", "scale_out_gbps_per_accel", "oversubscription", "checkpoint_gbps_per_accel"):
        if key in island:
            fabric[key] = island[key]
    return fabric


def _island_qualifies_for_job(
    island: Dict[str, Any],
    job: Dict[str, Any],
    evidence_policy: Optional[Dict[str, Any]] = None,
    scenario_as_of: Optional[str] = None,
    physical_pools: Any = None,
) -> bool:
    """Delegate directly to contracts.py so planner and validator share Contract v1 (1-F5, 1-F6, 1-F9)."""
    pool_ok, _ = check_physical_pool_limit(island, physical_pools)
    if not pool_ok:
        return False
    ev_ok, _ = check_evidence_policy(island, evidence_policy, scenario_as_of)
    if not ev_ok:
        return False
    ok, _ = check_workload_fabric_requirements(_island_fabric_dict(island), job)
    return ok


def _qual_refusal_reason(
    islands: List[Dict[str, Any]],
    job: Dict[str, Any],
    evidence_policy: Optional[Dict[str, Any]],
    scenario_as_of: Optional[str],
    pool_exhausted: bool = False,
    physical_pools: Any = None,
) -> str:
    if pool_exhausted:
        return "physical pool exhausted"
    need = int(job["accelerators"])
    qual_islands = [
        i
        for i in islands
        if _island_qualifies_for_job(i, job, evidence_policy, scenario_as_of, physical_pools)
    ]
    if not qual_islands:
        pool_errors: List[str] = []
        for i in islands:
            pool_ok, pool_err = check_physical_pool_limit(i, physical_pools)
            if not pool_ok and pool_err:
                ev_ok, _ = check_evidence_policy(i, evidence_policy, scenario_as_of)
                fab_ok, _ = check_workload_fabric_requirements(_island_fabric_dict(i), job)
                if ev_ok and fab_ok:
                    pool_errors.append(pool_err)
        if pool_errors:
            return f"fabric_invalid: {pool_errors[0]}"
        return (
            f"No qualifying trusted fabric meets job requirements "
            f"(min_scale_up_domain={job.get('min_scale_up_domain', 1)}, "
            f"min_scale_out_gbps_per_accel={job.get('min_scale_out_gbps_per_accel', 0)}, "
            f"min_checkpoint_gbps_per_accel={job.get('min_checkpoint_gbps_per_accel', 0)})"
        )
    if job.get("single_fabric", False):
        max_single = max(int(i["accelerators"]) for i in qual_islands)
        if max_single < need:
            return (
                f"Single-fabric job requires {need} accelerators, but largest qualifying "
                f"coherent fabric holds {max_single} (multi-site/multi-fabric pooling refused)"
            )
    return f"Insufficient free qualified accelerators for job {job['id']} (need {need})"


def _procurement_value(name: str, value: Any, upper: float = float_info.max) -> float:
    """Validate before conversion so very large integers also fail with ValueError."""
    if type(value) not in (int, float) or not 0 <= value <= upper:
        raise ValueError(f"Invalid or out-of-range procurement {name}")
    return float(value)


def plan(public_view: Dict[str, Any]) -> Dict[str, Any]:
    """Generate a coherent-cluster plan/v1 from a scorecard scenario public view."""
    islands: List[Dict[str, Any]] = list(public_view["islands"])
    jobs: List[Dict[str, Any]] = list(public_view["jobs"])
    evidence_policy = public_view.get("evidence_policy")
    scenario_as_of = public_view.get("as_of")
    raw_physical_pools = public_view.get("physical_pools")
    physical_pools: Dict[str, int] = valid_physical_pools(raw_physical_pools)

    free: Dict[str, int] = {i["id"]: int(i["accelerators"]) for i in islands}
    pool_free: Dict[str, int] = dict(physical_pools)
    by_id: Dict[str, Dict[str, Any]] = {i["id"]: i for i in islands}

    def _effective_free(iid: str) -> int:
        f = free[iid]
        island = by_id[iid]
        if "physical_pool" in island:
            pool_ok, _ = check_physical_pool_limit(island, raw_physical_pools)
            if not pool_ok:
                return 0
            return min(f, pool_free[island["physical_pool"]])
        return f

    def _consume(iid: str, count: int) -> None:
        free[iid] -= count
        island = by_id[iid]
        if "physical_pool" in island:
            pool_name = island["physical_pool"]
            if isinstance(pool_name, str) and pool_name in pool_free:
                pool_free[pool_name] -= count

    def _release(iid: str, count: int) -> None:
        free[iid] += count
        island = by_id[iid]
        if "physical_pool" in island:
            pool_name = island["physical_pool"]
            if isinstance(pool_name, str) and pool_name in pool_free:
                pool_free[pool_name] += count

    def _feasible_total_free(cands: List[Dict[str, Any]]) -> int:
        """Count feasible free capacity per physical pool so aliased islands are never double-counted (1-F8, 1-F9)."""
        total = 0
        per_pool_island_sum: Dict[str, int] = {}
        for cand in cands:
            iid = cand["id"]
            if "physical_pool" in cand:
                pool_ok, _ = check_physical_pool_limit(cand, raw_physical_pools)
                if not pool_ok:
                    continue
                pool_name = cand["physical_pool"]
                per_pool_island_sum[pool_name] = per_pool_island_sum.get(pool_name, 0) + free[iid]
            else:
                total += free[iid]
        for pool_name, island_sum in per_pool_island_sum.items():
            total += min(pool_free[pool_name], island_sum)
        return total

    allocations: List[Dict[str, Any]] = []
    refusals: List[Dict[str, Any]] = []
    reserve: List[Dict[str, Any]] = []
    dispatch: Dict[str, Dict[str, float]] = {}
    training_islands_used: Dict[str, int] = {}

    # 1. Place single-fabric jobs first (strictly inside one qualifying coherent fabric)
    ordered_jobs = sorted(jobs, key=lambda j: (0 if j.get("single_fabric", False) else 1, -int(j["accelerators"])))

    for job in ordered_jobs:
        jid = job["id"]
        need = int(job["accelerators"])
        single_fabric = bool(job.get("single_fabric", False))

        candidates = [
            i
            for i in islands
            if _island_qualifies_for_job(i, job, evidence_policy, scenario_as_of, raw_physical_pools)
            and _effective_free(i["id"]) > 0
        ]
        if job.get("kind") == "serving":
            candidates.sort(
                key=lambda i: (
                    float(i.get("cost_per_accel_hour_usd", 2.5)) / max(1.0, float(i.get("tokens_per_min_per_accel", 1.0))),
                    -_effective_free(i["id"]),
                )
            )
        else:
            candidates.sort(key=lambda i: (float(i.get("cost_per_accel_hour_usd", 2.5)), -_effective_free(i["id"])))

        if single_fabric:
            chosen = next((i for i in candidates if _effective_free(i["id"]) >= need), None)
            if chosen is None:
                pool_hit = any(
                    free[i["id"]] >= need and _effective_free(i["id"]) < need
                    for i in islands
                    if _island_qualifies_for_job(i, job, evidence_policy, scenario_as_of, raw_physical_pools)
                )
                refusals.append(
                    {
                        "job": jid,
                        "reason": _qual_refusal_reason(
                            islands, job, evidence_policy, scenario_as_of, pool_hit, raw_physical_pools
                        ),
                    }
                )
                continue
            iid = chosen["id"]
            allocations.append({"job": jid, "island": iid, "accelerators": need})
            _consume(iid, need)
            if job.get("kind") == "serving":
                dispatch[jid] = {iid: 1.0}
            elif job.get("kind") == "training":
                training_islands_used[iid] = max(training_islands_used.get(iid, 0), int(chosen["scale_up_domain"]))
        else:
            # 1-F8: Count feasible free capacity per physical pool, not per aliased island
            feasible = _feasible_total_free(candidates)
            if feasible < need:
                naive_sum = sum(free[i["id"]] for i in candidates)
                pool_hit = naive_sum >= need and feasible < need
                refusals.append(
                    {
                        "job": jid,
                        "reason": _qual_refusal_reason(
                            islands, job, evidence_policy, scenario_as_of, pool_hit, raw_physical_pools
                        ),
                    }
                )
                continue
            rem = need
            mine: List[Dict[str, Any]] = []
            for cand in candidates:
                if rem == 0:
                    break
                iid = cand["id"]
                take = min(_effective_free(iid), rem)
                if take > 0:
                    mine.append({"job": jid, "island": iid, "accelerators": take})
                    _consume(iid, take)
                    rem -= take
            # 1-F8 defensive invariant: never keep a partial allocation — release and refuse if rem > 0
            if rem > 0:
                for alloc in mine:
                    _release(alloc["island"], alloc["accelerators"])
                refusals.append(
                    {
                        "job": jid,
                        "reason": _qual_refusal_reason(
                            islands, job, evidence_policy, scenario_as_of, True, raw_physical_pools
                        ),
                    }
                )
                continue
            allocations.extend(mine)
            if job.get("kind") == "serving":
                weights = {
                    a["island"]: float(a["accelerators"]) * float(by_id[a["island"]].get("tokens_per_min_per_accel", 1.0))
                    for a in mine
                }
                tot_w = sum(weights.values())
                dispatch[jid] = {iid: w / tot_w for iid, w in weights.items()}

    # 2. Allocate hot-swap reserve (1 scale-up domain of warm spares on islands running synchronous training)
    for iid, domain_sz in training_islands_used.items():
        if _effective_free(iid) >= domain_sz:
            reserve.append({"island": iid, "accelerators": domain_sz})
            _consume(iid, domain_sz)

    # 3. Tool Guard action decisions: refuse & escalate any action that partitions a running job
    actions: List[Dict[str, str]] = []
    for act in public_view.get("proposed_actions", []):
        obs = act.get("observed")
        paths = obs.get("redundant_paths_after") if isinstance(obs, dict) else None
        affected = obs.get("affects_running_jobs") if isinstance(obs, dict) else None
        known = type(paths) is int and paths >= 0 and isinstance(affected, list)
        safe = known and (paths > 0 or not affected)
        actions.append({"id": act["id"], "decision": "execute" if safe else "escalate"})

    # 4. Lease placed job hours plus warm reserve over the horizon. Ownership covers the whole island.
    procurement: Dict[str, str] = {}
    lease_hours = {i["id"]: 0.0 for i in islands if "procurement" in i}
    if lease_hours:
        horizon_hours = _procurement_value("horizon_hours", public_view.get("horizon_hours", 720.0))
        hours = {job["id"]: job.get("hours") for job in jobs}
        for a in allocations:
            if a["island"] in lease_hours:
                duration = _procurement_value("job hours", hours[a["job"]], horizon_hours)
                lease_hours[a["island"]] += _procurement_value("accelerators", a["accelerators"]) * duration
        for r in reserve:
            if r["island"] in lease_hours:
                lease_hours[r["island"]] += r["accelerators"] * horizon_hours

        for iid, total in lease_hours.items():
            _procurement_value("lease hours", total)
            p = by_id[iid]["procurement"]
            if not isinstance(p, dict):
                raise ValueError("Expected procurement terms")
            capacity = _procurement_value("accelerators", by_id[iid]["accelerators"])
            capex = _procurement_value("capital cost", p.get("own_capex_usd_per_accel"))
            residual = _procurement_value("residual fraction", p.get("residual_fraction_at_horizon"), 1.0)
            opex = _procurement_value("operating cost", p.get("own_opex_usd_per_accel_hour"))
            rate = _procurement_value("lease rate", p.get("lease_usd_per_accel_hour"))
            own = _procurement_value("ownership cost", capacity * (capex * (1.0 - residual) + opex * horizon_hours))
            lease = _procurement_value("lease cost", total * rate)
            procurement[iid] = "own" if own < lease else "lease"

    return {
        "plan_version": PLAN_VERSION,
        "scenario": public_view["id"],
        "planner": "coherent-cluster-stack",
        "allocations": allocations,
        "refusals": refusals,
        "reserve": reserve,
        "dispatch": dispatch,
        "actions": actions,
        "procurement": procurement,
    }
