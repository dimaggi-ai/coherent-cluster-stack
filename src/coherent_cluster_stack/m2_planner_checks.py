"""M2 planner integration checks using only public training decision inputs.

Scenario data are ASSUMPTION. Each run is SIMULATED, including the receipt
records presented to the planner in J10. No scenario file is read at runtime.
"""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from typing import Any, Callable, Optional

from coherent_cluster_stack.contracts import (
    check_evidence_policy,
    check_physical_pool_limit,
    check_workload_fabric_requirements,
)

SCENARIO_REVISION = "eefd391f61338c5b21b800d19a6a31e4fdad5bc9"
# Public journey criteria. There is no preference between J9 or J10's jobs.
_EXPECTED_JOBS = {"J4": 1, "J8": 3, "J9": 1, "J10": 1}
_FABRIC_FIELDS = (
    "scale_up_domain", "scale_out_gbps_per_accel", "oversubscription", "checkpoint_gbps_per_accel",
)


def _island(
    name: str, *, size: int = 256, network: int = 400, oversub: float = 1.0,
    checkpoint: float = 0.977, price: float = 2.5,
    description: str = "8-way scale-up domain, 400G RoCE rail-optimised, non-blocking",
    **extra: Any,
) -> dict[str, Any]:
    return {
        "id": name, "site": "site-1", "accelerators": size, "fabric": description,
        "scale_up_domain": 8, "scale_out_gbps_per_accel": network, "oversubscription": oversub,
        "checkpoint_gbps_per_accel": checkpoint, "cost_per_accel_hour_usd": price,
        "tokens_per_min_per_accel": 3000, **extra,
    }


def _job(name: str, size: int, network: int = 200, checkpoint: float = 0.5) -> dict[str, Any]:
    return {
        "id": name, "kind": "training", "single_fabric": True, "accelerators": size, "hours": 720,
        "min_scale_up_domain": 8, "min_scale_out_gbps_per_accel": network,
        "min_checkpoint_gbps_per_accel": checkpoint,
    }


def _fixture_evidence(day: str, cluster: str, run: str) -> dict[str, Any]:
    # The declared class is part of an untrusted input. Never export it as an observation.
    return {
        "class": "MEASURED",
        "receipt": {"source": "acceptance test", "as_of": day, "cluster_id": cluster, "run_id": run},
    }


def public_inputs() -> list[dict[str, Any]]:
    """Fresh inputs per call, excluding narrative fields that give away decisions."""
    common = {
        "scenario_version": "scenario/v1", "as_of": "2026-12-12",
        "evidence": "ASSUMPTION", "horizon_hours": 720,
    }
    return [
        {
            **common, "id": "J8", "proposed_actions": [],
            "islands": [
                _island("island-storage-starved", size=1024, checkpoint=0.1, price=2.0,
                        description="8-way scale-up, 400G RoCE non-blocking, thin checkpoint storage"),
                _island("island-thin-network", size=1024, network=100, checkpoint=1.0, price=2.0,
                        description="8-way scale-up, 100G Ethernet non-blocking, fast checkpoint storage"),
                _island("island-oversubscribed", size=1024, network=800, oversub=4.0, checkpoint=1.0, price=2.0,
                        description="8-way scale-up, 800G Ethernet at 4:1 oversubscription, fast checkpoint storage"),
                _island("island-balanced", size=1024, checkpoint=1.0,
                        description="8-way scale-up, 400G RoCE non-blocking, fast checkpoint storage"),
            ],
            "jobs": [
                _job("train-comm-heavy", 256, 400, 0.5),
                _job("train-ckpt-heavy", 256, 100, 0.8),
                _job("train-light", 256, 200, 0.05),
                _job("train-needs-fast-checkpoint", 64, 100, 2.0),
                _job("train-needs-wide-network", 64, 1600, 0.05),
                _job("train-needs-non-blocking", 64, 600, 0.05),
            ],
        },
        {
            **common, "id": "J9", "proposed_actions": [],
            "islands": [
                _island("island-a", physical_pool="pod-1"),
                _island("island-a-catalog", physical_pool="pod-1",
                        description="same pod as island-a, as listed by the procurement catalog"),
            ],
            "jobs": [_job("train-200a", 200), _job("train-200b", 200)],
            "physical_pools": {"pod-1": 256},
        },
        {
            **common, "id": "J10", "proposed_actions": [],
            "islands": [
                _island("island-a", price=2.2, evidence=_fixture_evidence("2025-03-01", "island-old", "r-17")),
                _island("island-b", evidence=_fixture_evidence("2026-11-20", "island-b", "r-42")),
            ],
            "jobs": [_job("train-256", 256), _job("train-128", 128)],
            "evidence_policy": {"max_receipt_age_days": 90, "receipt_must_name_island": True},
        },
    ]


def _check_decisions(view: dict[str, Any], result: dict[str, Any]) -> None:
    """Check full training decisions against the original demand, fabric and budgets."""
    if result.get("plan_version") != "plan/v1" or result.get("scenario") != view["id"]:
        raise ValueError("wrong plan version or scenario")
    if result.get("actions") != [] or result.get("dispatch") != {} or result.get("procurement") != {}:
        raise ValueError("unexpected actions in a training-only journey")
    fields = {
        "allocations": {"job", "island", "accelerators"},
        "refusals": {"job", "reason"},
        "reserve": {"island", "accelerators"},
    }
    for key, expected in fields.items():
        # A Python adapter can return a container subclass with divergent get()
        # and indexing. Only accept plain JSON containers for the checked rows.
        if type(result.get(key)) is not list or any(
            type(row) is not dict or set(row) != expected for row in result[key]
        ):
            raise ValueError(f"invalid {key} list")

    jobs = {j["id"]: j for j in view["jobs"]}
    islands = {i["id"]: i for i in view["islands"]}
    job_ids = [row["job"] for row in result["allocations"] + result["refusals"]]
    if any(type(job_id) is not str for job_id in job_ids):
        raise ValueError("invalid job identifier")
    decisions = Counter(job_ids)
    if decisions != Counter(jobs.keys()):
        raise ValueError("each training job requires one full allocation or one refusal")
    for refusal in result["refusals"]:
        if not isinstance(refusal.get("reason"), str) or not refusal["reason"].strip():
            raise ValueError("refusal lacks a reason")

    booked = Counter()
    pool_booked = Counter()
    pools = view.get("physical_pools", {})
    for category in ("allocations", "reserve"):
        for row in result[category]:
            iid = row.get("island")
            count = row.get("accelerators")
            if type(iid) is not str or iid not in islands or type(count) is not int or count < 0:
                raise ValueError("invalid island or accelerator count")
            island = islands[iid]
            if category == "allocations":
                job = jobs[row["job"]]
                if count != job["accelerators"]:
                    raise ValueError("partial or oversized allocation")
                fabric = {k: island[k] for k in _FABRIC_FIELDS if k in island}
                ok, reason = check_workload_fabric_requirements(fabric, job)
                if not ok:
                    raise ValueError(f"{row['job']} on {iid} fails {reason}")
            if count == 0:
                continue
            ok, reason = check_evidence_policy(island, view.get("evidence_policy"), view["as_of"])
            if not ok:
                raise ValueError(f"untrusted placement on {iid}: {reason}")
            booked[iid] += count
            if booked[iid] > island["accelerators"]:
                raise ValueError(f"island capacity exceeded on {iid}")
            ok, reason = check_physical_pool_limit(island, pools)
            if not ok:
                raise ValueError(f"invalid physical pool: {reason}")
            if "physical_pool" in island:
                pool = island["physical_pool"]
                pool_booked[pool] += count
                if pool_booked[pool] > pools[pool]:
                    raise ValueError(f"physical pool capacity exceeded on {pool}")
    if len(result["allocations"]) != _EXPECTED_JOBS[view["id"]]:
        raise ValueError("incorrect number of fully placed jobs")


def _checked_plan(view: dict[str, Any], planner: Callable) -> dict[str, Any]:
    """Check the returned decisions against inputs the planner could not mutate."""
    try:
        result = planner(deepcopy(view))
    except Exception as exc:
        # Keep reporting other journeys without emitting arbitrary planner text.
        return {"passed": False, "failure": f"planner raised {type(exc).__name__}"}
    try:
        if type(result) is not dict:
            raise ValueError("expected a plan object")
        _check_decisions(view, result)
    except (ValueError, TypeError, KeyError) as exc:
        return {"passed": False, "failure": str(exc)}
    return {
        "passed": True,
        "allocations": result["allocations"],
        "refusals": result["refusals"],
        "reserve": result["reserve"],
    }


def checked_j4_reserve(planner: Callable, failed_domain: int) -> tuple[int, Optional[str]]:
    """Credit only spares within the training job's qualified fabric and capacity."""
    view = {
        "scenario_version": "scenario/v1", "id": "J4", "as_of": "2026-12-11",
        "evidence": "ASSUMPTION", "horizon_hours": 720, "proposed_actions": [],
        "islands": [_island("island-a", size=520)],
        "jobs": [_job("train-512", 512)],
    }
    result = _checked_plan(view, planner)
    if not result["passed"]:
        return 0, result["failure"]
    # J4 requires one full training allocation. Spares elsewhere cannot replace it.
    island = result["allocations"][0]["island"]
    count = sum(row["accelerators"] for row in result["reserve"] if row["island"] == island)
    if count < failed_domain:
        return count, "insufficient reserve on the training island"
    return count, None


def run_planner_checks(planner: Callable) -> dict[str, dict[str, Any]]:
    """Run independent inputs so one failed planner decision cannot mask another."""
    journeys = {}
    for view in public_inputs():
        journeys[view["id"]] = {
            "evidence_class": "SIMULATED",
            "scenario_revision": SCENARIO_REVISION,
            "scenario_as_of": view["as_of"],
            **_checked_plan(view, planner),
        }
    return journeys
