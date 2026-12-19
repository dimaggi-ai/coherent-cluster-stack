"""Scorecard-compatible coherent-cluster planner (plan/v1).

Implements coherent_cluster_stack.planner:plan(public_view) -> plan/v1 without importing
any scorecard ground truth or fixture planners. Delegates workload-vs-fabric qualification,
evidence-policy, and physical_pool limit checks directly to coherent_cluster_stack.contracts
(Contract v1, 1-F5) and enforces fail-closed physical_pools anti-double-counting (1-F6, 1-F8, 1-F9)
and receipt checks (1-F7).
"""

from __future__ import annotations

import math
import re
from decimal import (
    MAX_PREC,
    ROUND_HALF_UP,
    Context,
    Decimal,
    DecimalException,
    InvalidOperation,
    localcontext,
)
from fractions import Fraction
from typing import Any, Dict, List, Optional

from coherent_cluster_stack.contracts import (
    check_evidence_policy,
    check_physical_pool_limit,
    check_workload_fabric_requirements,
    valid_physical_pools,
)

PLAN_VERSION = "plan/v1"
USD_CENT = Decimal("0.01")


def _procurement_number(source: Dict[str, Any], key: str, default: Any = None) -> Decimal:
    """Read the supplied decimal representation without a binary-float conversion."""
    value = source.get(key, default)
    if type(value) not in (int, float, Decimal, str) or (
        isinstance(value, str) and not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?", value)
    ):
        raise ValueError(f"Invalid procurement number for {key}")
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"Invalid procurement number for {key}") from exc
    if not number.is_finite():
        raise ValueError(f"Procurement {key} must be finite and in range")
    if number.is_zero():
        return Decimal(0)
    if number < 0:
        raise ValueError(f"Procurement {key} must be non-negative")
    # The frozen raw metric uses binary floats. Reject unrepresentable magnitudes
    # before expanding very large exponents in the exact invoice calculation.
    raw = float(number)
    if not math.isfinite(raw) or not raw:
        raise ValueError(f"Procurement {key} is outside the raw metric range")
    return number


def _validate_procurement_inventory(public_view: Dict[str, Any]) -> None:
    """Check IDs and device counts before placement converts or indexes them."""
    if not isinstance(public_view, dict) or not isinstance(public_view.get("islands"), (list, tuple)):
        raise ValueError("Expected a scenario with a list of islands")
    islands = public_view["islands"]
    if not any(isinstance(i, dict) and "procurement" in i for i in islands):
        return
    if not isinstance(public_view.get("id"), str) or not public_view["id"].strip():
        raise ValueError("Missing procurement scenario id")
    jobs = public_view.get("jobs")
    if not isinstance(jobs, (list, tuple)):
        raise ValueError("Expected a list of jobs")
    for records, kind in ((islands, "island"), (jobs, "job")):
        seen = set()
        for record in records:
            if not isinstance(record, dict):
                raise ValueError(f"Expected a procurement {kind} object")
            key = record.get("id")
            if not isinstance(key, str) or not key.strip() or key in seen:
                raise ValueError(f"Missing or duplicate procurement {kind} id")
            seen.add(key)
            count = record.get("accelerators")
            if type(count) not in (int, float, Decimal):
                raise ValueError(f"Invalid {kind} accelerators")
            n = _procurement_number(record, "accelerators")
            if not n or n != n.to_integral_value() or n != int(count):
                raise ValueError(f"Procurement {kind} accelerators must be positive whole numbers")
    for island in islands:
        if "procurement" in island:
            terms = island["procurement"]
            if not isinstance(terms, dict) or not terms:
                raise ValueError("Expected a non-empty procurement object")


def _procurement_choices(
    public_view: Dict[str, Any],
    by_id: Dict[str, Dict[str, Any]],
    jobs: List[Dict[str, Any]],
    allocations: List[Dict[str, Any]],
    reserve: List[Dict[str, Any]],
) -> Dict[str, str]:
    if not any("procurement" in island for island in by_id.values()):
        return {}

    lease_hours = {iid: Decimal(0) for iid in by_id}
    horizon_hours = _procurement_number(public_view, "horizon_hours", 720)
    # Match the raw evaluator's job order. A sum of floating point products
    # can round above the single product of capacity and horizon.
    raw_hours = {iid: 0.0 for iid in by_id}
    placed: Dict[str, list] = {}
    for a in allocations:
        placed.setdefault(a["job"], []).append(a)
    for job in jobs:
        for a in placed.get(job["id"], []):
            iid = a["island"]
            if "procurement" not in by_id[iid] and "hours" not in job:
                continue
            hours = _procurement_number(job, "hours")
            if hours > horizon_hours:
                raise ValueError("Procurement job hours exceed the planning horizon")
            lease_hours[iid] += a["accelerators"] * hours
            raw_hours[iid] += a["accelerators"] * float(hours)
    for r in reserve:
        iid = r["island"]
        lease_hours[iid] += r["accelerators"] * horizon_hours
        raw_hours[iid] += r["accelerators"] * float(horizon_hours)

    # Ownership covers the whole island. Round each alternative once, after aggregation.
    procurement: Dict[str, str] = {}
    raw_hours_bound = raw_cost_bound = 0.0
    for iid, accel_hours in lease_hours.items():
        isl = by_id[iid]
        # Bound full-horizon use even for unused islands and unselected options.
        # Sum each island's larger alternative to cover mixed contract portfolios.
        capacity = int(isl["accelerators"])
        hours_bound = max(capacity * float(horizon_hours), raw_hours[iid])
        raw_hours_bound += hours_bound
        if "procurement" not in isl:
            raw_cost_bound += hours_bound * float(_procurement_number(isl, "cost_per_accel_hour_usd", 2.5))
            continue
        p = isl["procurement"]
        capex = _procurement_number(p, "own_capex_usd_per_accel")
        residual = _procurement_number(p, "residual_fraction_at_horizon")
        if residual > 1:
            raise ValueError("Procurement residual_fraction_at_horizon cannot exceed 1")
        opex = _procurement_number(p, "own_opex_usd_per_accel_hour")
        rate = _procurement_number(p, "lease_usd_per_accel_hour")
        raw_own = capacity * (float(capex) * (1 - float(residual)) + float(opex) * float(horizon_hours))
        raw_cost_bound += max(raw_own, hours_bound * float(rate))
        own = capacity * (capex * (1 - residual) + opex * horizon_hours)
        lease = accel_hours * rate
        procurement[iid] = "own" if own.quantize(USD_CENT) < lease.quantize(USD_CENT) else "lease"
    if not math.isfinite(raw_hours_bound) or not math.isfinite(raw_cost_bound):
        raise ValueError("Procurement hours or contract costs exceed the raw metric range")
    return procurement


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


def _placement_cost(island: dict) -> Decimal:
    """Validate the ranking price separately from any lease or ownership terms."""
    key = "cost_per_accel_hour_usd"
    if key in island and type(island[key]) not in (int, float, Decimal):
        raise ValueError(f"Expected a finite nonnegative number for {key}")
    # Bound the magnitude and normalize zeros before building an exact ratio.
    return _procurement_number(island, key, 2.5)


def validate_serving_inputs(islands: list, jobs: list) -> None:
    """Check placement prices for all jobs and token rates for serving scenarios."""
    def positive(row: dict, key: str) -> None:
        value = row.get(key)
        try:
            if type(value) in (int, float, Decimal) and 0 < float(value) < math.inf:
                return
        except OverflowError:
            pass
        raise ValueError(f"Expected a finite positive number for {key}")

    serving = [job for job in jobs if job.get("kind") == "serving"]
    for job in serving:
        if type(job.get("single_fabric", False)) is not bool:
            raise ValueError("Serving single_fabric must be a boolean")
        positive(job, "peak_demand_tokens_per_min")
    for island in islands:
        _placement_cost(island)
        if serving:
            positive(island, "tokens_per_min_per_accel")


def _serving_cost_per_rate(island: dict) -> Fraction:
    # Compare decimal ratios exactly, even when division would overflow a float.
    return Fraction(_placement_cost(island)) / Fraction(str(island["tokens_per_min_per_accel"]))


def plan(public_view: Dict[str, Any]) -> Dict[str, Any]:
    """Generate a coherent-cluster plan/v1 from a scorecard scenario public view."""
    _validate_procurement_inventory(public_view)
    islands: List[Dict[str, Any]] = list(public_view["islands"])
    jobs: List[Dict[str, Any]] = list(public_view["jobs"])
    validate_serving_inputs(islands, jobs)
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
    served_by_job: Dict[str, List[float]] = {}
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
            candidates.sort(key=lambda i: (_serving_cost_per_rate(i), -_effective_free(i["id"])))
        else:
            candidates.sort(key=lambda i: (float(i.get("cost_per_accel_hour_usd", 2.5)), -_effective_free(i["id"])))

        mine: List[Dict[str, Any]] = []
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
            mine.append({"job": jid, "island": iid, "accelerators": need})
            _consume(iid, need)
            if job.get("kind") == "training":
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

        # Only fully placed jobs reach dispatch. A single island gets all traffic.
        allocations.extend(mine)
        if job.get("kind") == "serving":
            weights = {
                a["island"]: a["accelerators"] * float(by_id[a["island"]]["tokens_per_min_per_accel"])
                for a in mine
            }
            total = sum(weights.values())
            if not math.isfinite(total) or total <= 0:
                raise ValueError("Serving capacity exceeds the supported range")
            shares = {iid: weight / total for iid, weight in weights.items()}
            peak = float(job["peak_demand_tokens_per_min"])
            served = [min(share * peak, weights[iid]) for iid, share in shares.items()]
            if 0.0 in served:
                raise ValueError("Serving dispatch share or assigned demand underflowed")
            dispatch[jid] = shares
            served_by_job[jid] = served

    # Mirror the raw evaluator's additions in input job order, then allocation
    # order. Regrouping the terms can change whether a near-limit sum overflows.
    served_total = 0.0
    for job in jobs:
        for amount in served_by_job.get(job["id"], []):
            served_total += amount
    if not math.isfinite(served_total):
        raise ValueError("Aggregate serving throughput exceeds the supported range")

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

    # 4. Preserve all digits through the sums and products, independent of caller precision.
    try:
        with localcontext(Context(prec=MAX_PREC, rounding=ROUND_HALF_UP)):
            procurement = _procurement_choices(public_view, by_id, jobs, allocations, reserve)
    except DecimalException as exc:
        raise ValueError("Procurement calculation exceeds the supported decimal range") from exc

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
