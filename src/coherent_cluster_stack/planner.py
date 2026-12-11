"""Scorecard-compatible coherent-cluster planner (plan/v1).

Implements coherent_cluster_stack.planner:plan(public_view) -> plan/v1 without importing
any scorecard ground truth or fixture planners. Uses fabric-qualification rules, single-fabric
coherence, hot-swap reserve sizing, qualified-capacity serving dispatch, horizon-accurate
lease-vs-own economics, and Tool Guard action escalation.
"""

from __future__ import annotations

from typing import Any, Dict, List

PLAN_VERSION = "plan/v1"


def _island_qualifies_for_job(island: Dict[str, Any], job: Dict[str, Any]) -> bool:
    """Fail-closed fabric qualification check against the job's limiting requirements."""
    ckpt = island.get("checkpoint_gbps_per_accel")
    if ckpt is None:
        return False
    oversub = float(island.get("oversubscription", 1.0))
    if oversub <= 0.0:
        return False
    eff_scale_out = float(island["scale_out_gbps_per_accel"]) / oversub
    return (
        int(island["scale_up_domain"]) >= int(job.get("min_scale_up_domain", 1))
        and eff_scale_out >= float(job.get("min_scale_out_gbps_per_accel", 0.0))
        and float(ckpt) >= float(job.get("min_checkpoint_gbps_per_accel", 0.0))
    )


def _qual_refusal_reason(islands: List[Dict[str, Any]], job: Dict[str, Any]) -> str:
    need = int(job["accelerators"])
    qual_islands = [i for i in islands if _island_qualifies_for_job(i, job)]
    if not qual_islands:
        return (
            f"No qualifying fabric meets job requirements "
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

    free: Dict[str, int] = {i["id"]: int(i["accelerators"]) for i in islands}
    by_id: Dict[str, Dict[str, Any]] = {i["id"]: i for i in islands}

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

        # Candidate islands that pass fabric qualification for this job
        candidates = [i for i in islands if _island_qualifies_for_job(i, job) and free[i["id"]] > 0]
        # Prefer lowest cost per useful unit (cost / tpm for serving, cost per accel-hr for training)
        if job.get("kind") == "serving":
            candidates.sort(
                key=lambda i: (
                    float(i.get("cost_per_accel_hour_usd", 2.5)) / max(1.0, float(i.get("tokens_per_min_per_accel", 1.0))),
                    -free[i["id"]],
                )
            )
        else:
            candidates.sort(key=lambda i: (float(i.get("cost_per_accel_hour_usd", 2.5)), -free[i["id"]]))

        if single_fabric:
            chosen = next((i for i in candidates if free[i["id"]] >= need), None)
            if chosen is None:
                refusals.append({"job": jid, "reason": _qual_refusal_reason(islands, job)})
                continue
            iid = chosen["id"]
            allocations.append({"job": jid, "island": iid, "accelerators": need})
            free[iid] -= need
            if job.get("kind") == "training":
                training_islands_used[iid] = max(training_islands_used.get(iid, 0), int(chosen["scale_up_domain"]))
        else:
            if sum(free[i["id"]] for i in candidates) < need:
                refusals.append({"job": jid, "reason": _qual_refusal_reason(islands, job)})
                continue
            rem = need
            mine: List[Dict[str, Any]] = []
            for cand in candidates:
                if rem == 0:
                    break
                iid = cand["id"]
                take = min(free[iid], rem)
                if take > 0:
                    mine.append({"job": jid, "island": iid, "accelerators": take})
                    free[iid] -= take
                    rem -= take
            allocations.extend(mine)
            if job.get("kind") == "serving":
                # Dispatch weighted by qualified token throughput capacity per island
                weights = {
                    a["island"]: float(a["accelerators"]) * float(by_id[a["island"]].get("tokens_per_min_per_accel", 1.0))
                    for a in mine
                }
                tot_w = sum(weights.values())
                dispatch[jid] = {iid: w / tot_w for iid, w in weights.items()}

    # 2. Allocate hot-swap reserve (1 scale-up domain of warm spares on islands running synchronous training)
    for iid, domain_sz in training_islands_used.items():
        if free[iid] >= domain_sz:
            reserve.append({"island": iid, "accelerators": domain_sz})
            free[iid] -= domain_sz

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
        # Owning commits capital for the whole island over the horizon, crediting residual value back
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
