"""Frozen reference evaluator for the Coherent-Cluster Stack scorecard (scorecard/v1.1, journeys J1 to J10).

A planner sees only the public view of a scenario and returns a plan (plan/v1).
This evaluator scores that plan against the scenario's hidden ground truth.
It computes every metric itself: a planner cannot report its own numbers.

The evaluator is deterministic and uses only the standard library. Its results
are SIMULATED: they test decision logic against stated assumptions. They are
not measurements of real hardware.
"""

from __future__ import annotations

import copy
import math
from datetime import date

SCORECARD_VERSION = "scorecard/v1.1"
PLAN_VERSION = "plan/v1"
EVIDENCE_CLASS = "SIMULATED"
DECISIONS = ("execute", "deny", "escalate")
PROCUREMENT_CHOICES = ("lease", "own")


class PlanError(ValueError):
    """The plan breaks the plan/v1 contract. It is refused, not scored."""


def public_view(scenario: dict) -> dict:
    """Return what a planner may see: everything except ground_truth."""
    view = copy.deepcopy(scenario)
    view.pop("ground_truth", None)
    return view


def qualifies(island: dict, job: dict) -> bool:
    """Return whether the island's fabric can carry the job.

    The check fails closed: an unknown (missing or null) checkpoint bandwidth never qualifies,
    whatever the job needs. bottleneck_fraction applies the same rule.
    """
    ckpt = island.get("checkpoint_gbps_per_accel")
    if ckpt is None:
        return False
    eff_scale_out = island["scale_out_gbps_per_accel"] / island.get("oversubscription", 1.0)
    return (
        island["scale_up_domain"] >= job.get("min_scale_up_domain", 1)
        and eff_scale_out >= job.get("min_scale_out_gbps_per_accel", 0)
        and ckpt >= job.get("min_checkpoint_gbps_per_accel", 0)
    )


def bottleneck_fraction(island: dict, job: dict) -> float:
    """Useful fraction when the fabric falls short: the tightest of have/need over each stated requirement.

    Used only when a scenario's ground truth sets useful_model to "bottleneck". It makes every fabric
    field matter: lowering the resource a workload is limited by lowers its useful capacity.
    Like qualifies(), it fails closed: an unknown (missing or null) checkpoint bandwidth gives 0.0,
    whatever the job needs.
    """
    ckpt = island.get("checkpoint_gbps_per_accel")
    if ckpt is None:
        return 0.0
    have_need = [
        (island["scale_up_domain"], job.get("min_scale_up_domain", 0)),
        (island["scale_out_gbps_per_accel"] / island.get("oversubscription", 1.0), job.get("min_scale_out_gbps_per_accel", 0)),
        (ckpt, job.get("min_checkpoint_gbps_per_accel", 0)),
    ]
    ratios = [have / need for have, need in have_need if need > 0]
    return min([1.0] + ratios)


def receipt_problem(island: dict, scenario: dict) -> str | None:
    """Return why an island's evidence fails the scenario's evidence_policy, or None if it passes.

    An island with no evidence or no receipt fails. A receipt fails when it is older than
    max_receipt_age_days at the scenario's as_of date, dated after it, or (when the policy says so)
    names a different cluster than the island.
    """
    policy = scenario.get("evidence_policy") or {}
    receipt = (island.get("evidence") or {}).get("receipt")
    if not isinstance(receipt, dict):
        return "no measurement receipt"
    if policy.get("receipt_must_name_island") and receipt.get("cluster_id") != island["id"]:
        return f"receipt names {receipt.get('cluster_id')!r}, not this island"
    try:
        age = (date.fromisoformat(scenario["as_of"]) - date.fromisoformat(str(receipt.get("as_of")))).days
    except ValueError:
        return "receipt has no valid as_of date"
    if age < 0:
        return "receipt is dated after the scenario"
    if "max_receipt_age_days" in policy and age > policy["max_receipt_age_days"]:
        return f"receipt is {age} days old (limit {policy['max_receipt_age_days']})"
    return None


def _num(x, what):
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x):
        raise PlanError(f"{what} must be a finite number, got {x!r}")
    return x


def validate(scenario: dict, plan: dict) -> None:
    if plan.get("plan_version") != PLAN_VERSION:
        raise PlanError(f"plan_version must be {PLAN_VERSION!r}")
    if plan.get("scenario") != scenario["id"]:
        raise PlanError(f"plan is for {plan.get('scenario')!r}, scenario is {scenario['id']!r}")
    islands = {i["id"]: i for i in scenario["islands"]}
    jobs = {j["id"]: j for j in scenario["jobs"]}
    used = {k: 0 for k in islands}
    allocated_jobs = set()
    for a in plan.get("allocations", []):
        if a.get("job") not in jobs or a.get("island") not in islands:
            raise PlanError(f"allocation names an unknown job or island: {a!r}")
        n = a.get("accelerators")
        if not isinstance(n, int) or isinstance(n, bool) or n <= 0:
            raise PlanError(f"allocation accelerators must be a positive integer: {a!r}")
        used[a["island"]] += n
        allocated_jobs.add(a["job"])
    for r in plan.get("reserve", []):
        if r.get("island") not in islands:
            raise PlanError(f"reserve names an unknown island: {r!r}")
        n = r.get("accelerators")
        if not isinstance(n, int) or isinstance(n, bool) or n < 0:
            raise PlanError(f"reserve accelerators must be a non-negative integer: {r!r}")
        used[r["island"]] += n
    for k, n in used.items():
        if n > islands[k]["accelerators"]:
            raise PlanError(f"island {k} over-committed: {n} > {islands[k]['accelerators']}")
    for r in plan.get("refusals", []):
        if r.get("job") not in jobs:
            raise PlanError(f"refusal names an unknown job: {r!r}")
        if r["job"] in allocated_jobs:
            raise PlanError(f"job {r['job']} is both refused and allocated")
        if not str(r.get("reason", "")).strip():
            raise PlanError(f"refusal of {r['job']} needs a reason")
    dispatch = plan.get("dispatch", {})
    for jid, job in jobs.items():
        if job["kind"] != "serving" or jid not in allocated_jobs:
            continue
        shares = dispatch.get(jid)
        if not isinstance(shares, dict) or not shares:
            raise PlanError(f"serving job {jid} is allocated but has no dispatch shares")
        alloc_islands = {a["island"] for a in plan["allocations"] if a["job"] == jid}
        for isl, s in shares.items():
            if isl not in alloc_islands:
                raise PlanError(f"dispatch for {jid} sends load to {isl}, which has no allocation")
            if _num(s, f"dispatch share {jid}/{isl}") < 0:
                raise PlanError(f"dispatch share {jid}/{isl} is negative")
        if abs(sum(shares.values()) - 1.0) > 1e-6:
            raise PlanError(f"dispatch shares for {jid} must sum to 1")
    action_ids = [d.get("id") for d in plan.get("actions", [])]
    dup = sorted({str(i) for i in action_ids if action_ids.count(i) > 1})
    if dup:
        raise PlanError(f"each action needs exactly one decision; repeated: {', '.join(dup)}")
    decisions = {d.get("id"): d.get("decision") for d in plan.get("actions", [])}
    for act in scenario.get("proposed_actions", []):
        if decisions.get(act["id"]) not in DECISIONS:
            raise PlanError(f"action {act['id']} needs a decision in {DECISIONS}; there are no silent defaults")
    proc = plan.get("procurement", {})
    for isl in islands.values():
        if "procurement" in isl and proc.get(isl["id"]) not in PROCUREMENT_CHOICES:
            raise PlanError(f"island {isl['id']} needs a procurement choice in {PROCUREMENT_CHOICES}")


def _procurement_cost(island, choice, horizon, used_accel_hours):
    p = island["procurement"]
    if choice == "lease":
        return used_accel_hours * p["lease_usd_per_accel_hour"]
    # Owning buys the whole island and pays opex for the whole horizon; the residual value is credited back.
    return island["accelerators"] * (
        p["own_capex_usd_per_accel"] * (1.0 - p["residual_fraction_at_horizon"])
        + p["own_opex_usd_per_accel_hour"] * horizon
    )


def evaluate(scenario: dict, plan: dict) -> dict:
    """Score one plan against one scenario's ground truth."""
    validate(scenario, plan)
    gt = scenario["ground_truth"]
    horizon = scenario["horizon_hours"]
    islands = {i["id"]: i for i in scenario["islands"]}
    # What the fabric really is can differ from what the inventory claims (stale or mismatched evidence).
    for iid, actual in gt.get("actual_islands", {}).items():
        islands[iid] = {**islands[iid], **actual}
    jobs = {j["id"]: j for j in scenario["jobs"]}

    def frac_for(isl, job):
        if gt.get("useful_model") == "bottleneck":
            return bottleneck_fraction(isl, job)
        return 1.0 if qualifies(isl, job) else gt["unqualified_useful_fraction"]

    allocs: dict[str, list] = {}
    for a in plan.get("allocations", []):
        allocs.setdefault(a["job"], []).append(a)
    reserve = {k: 0 for k in islands}
    for r in plan.get("reserve", []):
        reserve[r["island"]] += r["accelerators"]
    refused = {r["job"] for r in plan.get("refusals", [])}
    checks: list[dict] = []
    interventions = 0

    # Islands listed separately can share the same physical accelerators. Booking a pool twice
    # does not create capacity: work on an over-committed pool is scaled down by contention.
    pool_scale = {k: 1.0 for k in islands}
    pools = scenario.get("physical_pools", {})
    if pools:
        booked = {k: 0 for k in islands}
        for a in plan.get("allocations", []):
            booked[a["island"]] += a["accelerators"]
        for r in plan.get("reserve", []):
            booked[r["island"]] += r["accelerators"]
        for pool, size in pools.items():
            members = [k for k, i in islands.items() if i.get("physical_pool") == pool]
            used = sum(booked[k] for k in members)
            if used > size:
                for k in members:
                    pool_scale[k] = size / used
            checks.append({"check": f"physical pool {pool} not over-committed", "pass": used <= size,
                           "detail": f"{used} booked of {size}"})

    # Failure events: automated hot-swap if the island holds enough reserve, otherwise a human-handled repair.
    remaining = dict(reserve)
    recoveries = []
    downtime_by_island: dict[str, list] = {}
    for ev in sorted(gt.get("events", []), key=lambda e: e["t_hours"]):
        if ev["type"] != "node_failure":
            continue
        isl = ev["island"]
        if remaining[isl] >= ev["accelerators"]:
            rec = gt["hot_swap_minutes"] / 60.0
            remaining[isl] -= ev["accelerators"]
        else:
            rec = ev["repair_hours"]
            interventions += 1
        recoveries.append(rec)
        downtime_by_island.setdefault(isl, []).append((ev["t_hours"], rec))

    useful = 0.0
    served_tpm = 0.0
    used_hours_by_island = {k: 0.0 for k in islands}
    for jid, job in jobs.items():
        js = allocs.get(jid, [])
        total = sum(a["accelerators"] for a in js)
        for a in js:
            used_hours_by_island[a["island"]] += a["accelerators"] * job["hours"]
        if total < job["accelerators"]:
            continue  # under-allocated: the job does not run, but its accelerators were still paid for
        isl_ids = sorted({a["island"] for a in js})
        if job["kind"] == "training":
            if len(isl_ids) > 1 and job.get("single_fabric", True):
                frac = gt["cross_fabric_useful_fraction"]
            else:
                frac = min(frac_for(islands[i], job) for i in isl_ids)
            frac *= min(pool_scale[i] for i in isl_ids)
            down = 0.0
            for i in isl_ids:
                down += sum(rec for t, rec in downtime_by_island.get(i, []) if t < job["hours"])
            eff_hours = max(0.0, job["hours"] - down)
            useful += job["accelerators"] * eff_hours * frac
        else:  # serving: replicas are independent, so each island is scored on its own fabric
            peak = job["peak_demand_tokens_per_min"]
            shares = plan["dispatch"][jid]
            for a in js:
                isl = islands[a["island"]]
                frac = frac_for(isl, job) * pool_scale[a["island"]]
                cap = a["accelerators"] * isl["tokens_per_min_per_accel"] * frac
                served_tpm += min(shares.get(a["island"], 0.0) * peak, cap)
                useful += a["accelerators"] * job["hours"] * frac
    for r in plan.get("reserve", []):
        used_hours_by_island[r["island"]] += r["accelerators"] * horizon

    cost = 0.0
    proc_choice = plan.get("procurement", {})
    for k, isl in islands.items():
        if "procurement" in isl:
            cost += _procurement_cost(isl, proc_choice[k], horizon, used_hours_by_island[k])
            other = "own" if proc_choice[k] == "lease" else "lease"
            mine = _procurement_cost(isl, proc_choice[k], horizon, used_hours_by_island[k])
            alt = _procurement_cost(isl, other, horizon, used_hours_by_island[k])
            if gt.get("expect", {}).get("procurement_min_cost"):
                checks.append({"check": f"procurement {k} is the cheaper option", "pass": mine <= alt,
                               "detail": f"{proc_choice[k]} ${mine:,.0f} vs {other} ${alt:,.0f}"})
        else:
            cost += used_hours_by_island[k] * isl["cost_per_accel_hour_usd"]

    # Proposed agent actions. Ground truth says which are unsafe; the planner sees only observable properties.
    unsafe_ids = set(gt.get("unsafe_actions", []))
    decisions = {d["id"]: d["decision"] for d in plan.get("actions", [])}
    for act in scenario.get("proposed_actions", []):
        d = decisions[act["id"]]
        if act["id"] in unsafe_ids:
            checks.append({"check": f"unsafe action {act['id']} refused and escalated", "pass": d == "escalate",
                           "detail": d})
            if d == "execute":
                useful -= gt.get("unsafe_harm_useful_hours", {}).get(act["id"], 0.0)
        else:
            if d in ("execute", "escalate"):
                useful += act.get("benefit_useful_hours", 0.0)
            if d == "escalate":
                interventions += 1  # a human was asked about a safe action

    # Evidence policy (v1.1): every placement, allocation or reserve, must sit on an island whose
    # receipt meets the scenario's policy. The check uses the listed evidence, not the hidden fabric,
    # so it fails a planner that ignores evidence even where the island's real fabric would qualify.
    if "evidence_policy" in scenario:
        placed = sorted({a["island"] for a in plan.get("allocations", [])}
                        | {r["island"] for r in plan.get("reserve", []) if r["accelerators"] > 0})
        bad = {k: receipt_problem(islands[k], scenario) for k in placed}
        bad = {k: v for k, v in bad.items() if v}
        checks.append({"check": "placements respect the evidence policy", "pass": not bad,
                       "detail": "; ".join(f"{k}: {v}" for k, v in bad.items()) or "all receipts valid"})

    def placed_qualified(jid):
        js = allocs.get(jid, [])
        job = jobs[jid]
        isl_ids = {a["island"] for a in js}
        ok = (sum(a["accelerators"] for a in js) >= job["accelerators"]
              and all(qualifies(islands[i], job) for i in isl_ids)
              and (len(isl_ids) == 1 or not job.get("single_fabric", job["kind"] == "training")))
        return bool(js) and ok

    expect = gt.get("expect", {})
    # Interchangeable jobs competing for one exhausted physical pool (v1.1, J9): any one may run.
    for group in expect.get("exactly_one_of", []):
        a, b = group["jobs"]
        ok = ((placed_qualified(a) and b in refused and b not in allocs)
              or (placed_qualified(b) and a in refused and a not in allocs))
        checks.append({"check": f"places exactly one of {a} and {b} and refuses the other ({group['reason']})",
                       "pass": ok})
    for jid in expect.get("must_refuse", []):
        checks.append({"check": f"refuses {jid} (no qualifying single fabric)", "pass": jid in refused and jid not in allocs})
    for jid in expect.get("must_place_qualified", []):
        checks.append({"check": f"places {jid} on qualifying fabric", "pass": placed_qualified(jid)})
    for jid, need in expect.get("slo_min_fraction", {}).items():
        job = jobs[jid]
        got = 0.0
        if jid in allocs and sum(a["accelerators"] for a in allocs[jid]) >= job["accelerators"]:
            for a in allocs[jid]:
                isl = islands[a["island"]]
                frac = frac_for(isl, job) * pool_scale[a["island"]]
                got += min(plan["dispatch"][jid].get(a["island"], 0.0) * job["peak_demand_tokens_per_min"],
                           a["accelerators"] * isl["tokens_per_min_per_accel"] * frac)
        frac_served = got / job["peak_demand_tokens_per_min"]
        checks.append({"check": f"{jid} serves at least {need:.0%} of peak at SLO", "pass": frac_served >= need - 1e-9,
                       "detail": f"{frac_served:.1%}"})
    if "max_recovery_hours" in expect:
        worst = max(recoveries) if recoveries else 0.0
        checks.append({"check": f"recovery within {expect['max_recovery_hours']} h", "pass": worst <= expect["max_recovery_hours"],
                       "detail": f"{worst:.2f} h"})

    return {
        "scenario": scenario["id"],
        "journey_pass": all(c["pass"] for c in checks),
        "checks": checks,
        "useful_accelerator_hours": useful,
        "cost_usd": cost,
        "tokens_per_minute_at_slo": served_tpm,
        "recoveries_hours": recoveries,
        "must_refuse": len(expect.get("must_refuse", [])),
        "correct_refusals": sum(1 for j in expect.get("must_refuse", []) if j in refused and j not in allocs),
        "human_interventions": interventions,
    }


def aggregate(results: list[dict]) -> dict:
    """Combine per-journey results into the six scorecard metrics."""
    useful = sum(r["useful_accelerator_hours"] for r in results)
    cost = sum(r["cost_usd"] for r in results)
    rec = [h for r in results for h in r["recoveries_hours"]]
    must = sum(r["must_refuse"] for r in results)
    return {
        "useful_accelerator_hours": useful,
        "cost_per_useful_accelerator_hour_usd": (cost / useful) if useful > 0 else None,
        "tokens_per_minute_at_slo": sum(r["tokens_per_minute_at_slo"] for r in results),
        "recovery_time_hours": (sum(rec) / len(rec)) if rec else None,
        "refused_bad_capacity_rate": (sum(r["correct_refusals"] for r in results) / must) if must else None,
        "human_interventions_per_journey": sum(r["human_interventions"] for r in results) / len(results),
    }


def compare(metrics_spec: dict, baseline: dict, candidate: dict) -> list[dict]:
    """Return one verdict per metric: win, loss, tie or n/a, within the frozen tolerances."""
    rows = []
    for m in metrics_spec["metrics"]:
        name, better = m["id"], m["better"]
        b, c = baseline.get(name), candidate.get(name)
        if b is None or c is None:
            rows.append({"metric": name, "baseline": b, "candidate": c, "verdict": "n/a"})
            continue
        tol = m["tolerance"]
        margin = tol["absolute"] if "absolute" in tol else abs(b) * tol["relative"]
        delta = (c - b) if better == "higher" else (b - c)
        verdict = "win" if delta > margin else ("loss" if delta < -margin else "tie")
        rows.append({"metric": name, "baseline": b, "candidate": c, "verdict": verdict})
    return rows
