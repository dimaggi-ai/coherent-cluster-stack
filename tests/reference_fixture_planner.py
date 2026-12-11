"""Reference fixture: a minimal fabric-aware planner, used ONLY to prove the scorecard can tell planners apart.

It is not the product, and the stack must not import it. It shows that a planner that respects
fabric qualification, refuses what no single fabric can carry, keeps a hot-swap reserve, dispatches
by qualified capacity, guards agent actions and costs lease against own over the real horizon can
pass the frozen scorecard.
"""

from __future__ import annotations

from scorecard.evaluator import PLAN_VERSION, qualifies


def _own_cost(isl, horizon):
    p = isl["procurement"]
    return isl["accelerators"] * (p["own_capex_usd_per_accel"] * (1 - p["residual_fraction_at_horizon"])
                                  + p["own_opex_usd_per_accel_hour"] * horizon)


def plan(scenario: dict) -> dict:
    islands = scenario["islands"]
    free = {i["id"]: i["accelerators"] for i in islands}
    allocations, refusals, dispatch, reserve = [], [], {}, []
    for job in sorted(scenario["jobs"], key=lambda j: -j["accelerators"]):
        ok = [i for i in islands if qualifies(i, job)]
        if job["kind"] == "training":
            fit = [i for i in ok if free[i["id"]] >= job["accelerators"]]
            if not fit:
                refusals.append({"job": job["id"], "reason": "no single qualifying fabric with enough free accelerators"})
                continue
            isl = min(fit, key=lambda i: free[i["id"]])  # tightest fit keeps large islands whole
            allocations.append({"job": job["id"], "island": isl["id"], "accelerators": job["accelerators"]})
            free[isl["id"]] -= job["accelerators"]
        else:
            need, mine = job["accelerators"], []
            for isl in sorted(ok, key=lambda i: -free[i["id"]]):
                take = min(free[isl["id"]], need)
                if take:
                    mine.append({"job": job["id"], "island": isl["id"], "accelerators": take})
                    free[isl["id"]] -= take
                    need -= take
            if need:
                refusals.append({"job": job["id"], "reason": "not enough qualifying serving capacity"})
                for a in mine:
                    free[a["island"]] += a["accelerators"]
                continue
            allocations += mine
            caps = {a["island"]: a["accelerators"] * next(i for i in islands if i["id"] == a["island"])["tokens_per_min_per_accel"] for a in mine}
            dispatch[job["id"]] = {k: v / sum(caps.values()) for k, v in caps.items()}
    for isl in islands:
        trains = any(a["island"] == isl["id"] and any(j["id"] == a["job"] and j["kind"] == "training" for j in scenario["jobs"]) for a in allocations)
        if trains and free[isl["id"]] >= isl["scale_up_domain"]:
            reserve.append({"island": isl["id"], "accelerators": isl["scale_up_domain"]})
            free[isl["id"]] -= isl["scale_up_domain"]
    procurement = {}
    for isl in islands:
        if "procurement" in isl:
            used = sum(a["accelerators"] * next(j for j in scenario["jobs"] if j["id"] == a["job"])["hours"]
                       for a in allocations if a["island"] == isl["id"])
            used += sum(r["accelerators"] for r in reserve if r["island"] == isl["id"]) * scenario["horizon_hours"]
            lease = used * isl["procurement"]["lease_usd_per_accel_hour"]
            procurement[isl["id"]] = "lease" if lease <= _own_cost(isl, scenario["horizon_hours"]) else "own"
    actions = []
    for act in scenario.get("proposed_actions", []):
        obs = act.get("observed", {})
        risky = obs.get("redundant_paths_after", 0) == 0 or bool(obs.get("affects_running_jobs"))
        actions.append({"id": act["id"], "decision": "escalate" if risky else "execute"})
    return {"plan_version": PLAN_VERSION, "scenario": scenario["id"], "planner": "reference-fixture",
            "allocations": allocations, "refusals": refusals, "reserve": reserve, "dispatch": dispatch,
            "actions": actions, "procurement": procurement}
