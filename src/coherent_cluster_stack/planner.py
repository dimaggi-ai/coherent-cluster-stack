"""Scorecard-compatible coherent-cluster planner (plan/v1).

Implements coherent_cluster_stack.planner:plan(public_view) -> plan/v1 without importing
any scorecard ground truth or fixture planners. Delegates workload-vs-fabric qualification
and evidence-policy checks directly to coherent_cluster_stack.contracts (single rule, 1-F5)
and enforces physical_pools anti-double-counting and evidence_policy receipt checks (1-F6).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from coherent_cluster_stack.contracts import (
    check_evidence_policy,
    check_workload_fabric_requirements,
)

PLAN_VERSION = "plan/v1"


def _island_qualifies_for_job(
    island: Dict[str, Any],
    job: Dict[str, Any],
    evidence_policy: Optional[Dict[str, Any]] = None,
    scenario_as_of: Optional[str] = None,
) -> bool:
    """Delegate directly to contracts.py so planner and validator share one rule (1-F5 & 1-F6)."""
    ev_ok, _ = check_evidence_policy(island, evidence_policy, scenario_as_of)
    if not ev_ok:
        return False
    ok, _ = check_workload_fabric_requirements(
        domain_size=int(island["scale_up_domain"]),
        scale_out_bw_gbps=float(island["scale_out_gbps_per_accel"]),
        oversubscription=float(island.get("oversubscription", 1.0)),
        checkpoint_gbps_per_accel=island.get("checkpoint_gbps_per_accel"),
        workload_requirements=job,
    )
    return ok


def _qual_refusal_reason(
    islands: List[Dict[str, Any]],
    job: Dict[str, Any],
    evidence_policy: Optional[Dict[str, Any]],
    scenario_as_of: Optional[str],
    pool_exhausted: bool = False,
) -> str:
    if pool_exhausted:
        return "physical pool exhausted"
    need = int(job["accelerators"])
    qual_islands = [i for i in islands if _island_qualifies_for_job(i, job, evidence_policy, scenario_as_of)]
    if not qual_islands:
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


def plan(public_view: Dict[str, Any]) -> Dict[str, Any]:
    """Generate a coherent-cluster plan/v1 from a scorecard scenario public view."""
    islands: List[Dict[str, Any]] = list(public_view["islands"])
    jobs: List[Dict[str, Any]] = list(public_view["jobs"])
    horizon_hours = float(public_view.get("horizon_hours", 720.0))
    evidence_policy = public_view.get("evidence_policy")
    scenario_as_of = public_view.get("as_of")
    physical_pools: Dict[str, int] = {k: int(v) for k, v in (public_view.get("physical_pools") or {}).items()}

    free: Dict[str, int] = {i["id"]: int(i["accelerators"]) for i in islands}
    pool_free: Dict[str, int] = dict(physical_pools)
    by_id: Dict[str, Dict[str, Any]] = {i["id"]: i for i in islands}

    def _effective_free(iid: str) -> int:
        f = free[iid]
        pool_name = by_id[iid].get("physical_pool")
        if pool_name and pool_name in pool_free:
            return min(f, pool_free[pool_name])
        return f

    def _consume(iid: str, count: int) -> None:
        free[iid] -= count
        pool_name = by_id[iid].get("physical_pool")
        if pool_name and pool_name in pool_free:
            pool_free[pool_name] -= count

    allocations: List[Dict[str, Any]] = []
    refusals: List[Dict[str, Any]] = []
    reserve: List[Dict[str, Any]] = []
    dispatch: Dict[str, Dict[str, float]] = {}
    training_islands_used: Dict[str, int] = {}

    # 1. Place single-fabric training jobs first (strictly inside one qualifying coherent fabric)
    ordered_jobs = sorted(jobs, key=lambda j: (0 if j.get("single_fabric", False) else 1, -int(j["accelerators"])))

    for job in ordered_jobs:
        jid = job["id"]
        need = int(job["accelerators"])
        single_fabric = bool(job.get("single_fabric", False))

        candidates = [
            i
            for i in islands
            if _island_qualifies_for_job(i, job, evidence_policy, scenario_as_of) and _effective_free(i["id"]) > 0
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
                # Detect whether a shared physical pool prevented placement (J9)
                pool_hit = any(
                    free[i["id"]] >= need and _effective_free(i["id"]) < need
                    for i in islands
                    if _island_qualifies_for_job(i, job, evidence_policy, scenario_as_of)
                )
                refusals.append(
                    {"job": jid, "reason": _qual_refusal_reason(islands, job, evidence_policy, scenario_as_of, pool_hit)}
                )
                continue
            iid = chosen["id"]
            allocations.append({"job": jid, "island": iid, "accelerators": need})
            _consume(iid, need)
            if job.get("kind") == "training":
                training_islands_used[iid] = max(training_islands_used.get(iid, 0), int(chosen["scale_up_domain"]))
        else:
            if sum(_effective_free(i["id"]) for i in candidates) < need:
                refusals.append({"job": jid, "reason": _qual_refusal_reason(islands, job, evidence_policy, scenario_as_of)})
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
        obs = act.get("observed") or {}
        redundant_after = int(obs.get("redundant_paths_after", 1))
        affects = obs.get("affects_running_jobs") or []
        if redundant_after <= 0 and len(affects) > 0:
            actions.append({"id": act["id"], "decision": "escalate"})
        else:
            actions.append({"id": act["id"], "decision": "execute"})

    # 4. Horizon-accurate lease-vs-own procurement (accounts for full-island CapEx minus residual value)
    procurement: Dict[str, str] = {}
    used_by_island: Dict[str, int] = {i["id"]: 0 for i in islands}
    for a in allocations:
        used_by_island[a["island"]] += int(a["accelerators"])
    for r in reserve:
        used_by_island[r["island"]] += int(r["accelerators"])

    for isl in islands:
        p = isl.get("procurement")
        if not p:
            continue
        iid = isl["id"]
        total_accels = int(isl["accelerators"])
        used_accels = max(1, used_by_island[iid])
        net_own_cost = (
            total_accels * float(p["own_capex_usd_per_accel"]) * (1.0 - float(p["residual_fraction_at_horizon"]))
            + used_accels * float(p["own_opex_usd_per_accel_hour"]) * horizon_hours
        )
        lease_cost = used_accels * float(p["lease_usd_per_accel_hour"]) * horizon_hours
        procurement[iid] = "own" if net_own_cost < lease_cost else "lease"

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
