"""Fixed baseline: a naive planner that counts raw accelerators.

This is the comparison point the stack has to beat. It plans the way a spreadsheet does:
- every accelerator counts as capacity, whatever fabric it sits in;
- jobs go first-fit in listed order and may split across islands or sites;
- it never refuses while raw accelerators remain, and it keeps no hot-swap reserve;
- serving load is spread in proportion to raw accelerators;
- every proposed action is executed, because there is no guard;
- lease versus own is decided on the hourly rate on paper, with own amortised over the asset's full life.

This file is frozen. Changing it changes what "better than baseline" means.
"""

from __future__ import annotations

from .evaluator import PLAN_VERSION


def plan(scenario: dict) -> dict:
    free = {i["id"]: i["accelerators"] for i in scenario["islands"]}
    order = [i["id"] for i in scenario["islands"]]
    allocations, refusals, dispatch = [], [], {}
    for job in scenario["jobs"]:
        need = job["accelerators"]
        if sum(free.values()) < need:
            refusals.append({"job": job["id"], "reason": "not enough raw accelerators"})
            continue
        mine = []
        for isl in order:
            if need == 0:
                break
            take = min(free[isl], need)
            if take > 0:
                mine.append({"job": job["id"], "island": isl, "accelerators": take})
                free[isl] -= take
                need -= take
        allocations += mine
        if job["kind"] == "serving":
            total = sum(a["accelerators"] for a in mine)
            dispatch[job["id"]] = {a["island"]: a["accelerators"] / total for a in mine}
    procurement = {}
    for isl in scenario["islands"]:
        p = isl.get("procurement")
        if p:
            own_hourly = p["own_capex_usd_per_accel"] / p["own_life_hours"] + p["own_opex_usd_per_accel_hour"]
            procurement[isl["id"]] = "own" if own_hourly < p["lease_usd_per_accel_hour"] else "lease"
    return {
        "plan_version": PLAN_VERSION,
        "scenario": scenario["id"],
        "planner": "baseline-naive-raw-accelerators",
        "allocations": allocations,
        "refusals": refusals,
        "reserve": [],
        "dispatch": dispatch,
        "actions": [{"id": a["id"], "decision": "execute"} for a in scenario.get("proposed_actions", [])],
        "procurement": procurement,
    }
