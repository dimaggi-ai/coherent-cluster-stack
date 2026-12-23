"""Read-only J6 JSON intake and validation around the unchanged scorecard."""

from __future__ import annotations

import json
import math
from copy import deepcopy
from decimal import Decimal, InvalidOperation
from types import ModuleType
from typing import Any

from coherent_cluster_stack import planner


def _unique_object(pairs: list) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return obj


def _real(token: str) -> float:
    # The evaluator requires native JSON numbers. Accept a conversion only when
    # the planner's decimal interpretation recovers the original numeric value.
    try:
        exact = Decimal(token)
        raw = float(token)
        if math.isfinite(raw) and Decimal(str(raw)) == exact:
            return raw
    except InvalidOperation:
        pass
    raise ValueError("Nonfinite or lossy JSON number")


def _integer(token: str) -> int:
    value = int(token)
    if float(token) != value:
        raise ValueError("JSON integer loses precision in the raw scorecard")
    return value


def _amount(obj: dict, key: str) -> float:
    value = obj.get(key)
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError(f"Expected a finite nonnegative number for {key}")
    return value


def _validate_scenario(scenario: dict) -> set[str]:
    if not isinstance(scenario, dict) or scenario.get("scenario_version") != "scenario/v1":
        raise ValueError("Expected a scenario/v1 object")
    if not isinstance(scenario.get("id"), str) or not scenario["id"].strip():
        raise ValueError("Missing scenario id")
    gt = scenario.get("ground_truth")
    expect = gt.get("expect") if isinstance(gt, dict) else None
    if not isinstance(expect, dict) or expect.get("procurement_min_cost") is not True:
        raise ValueError("J6 requires an explicit procurement_min_cost check")
    islands, jobs = scenario.get("islands"), scenario.get("jobs")
    if not all(isinstance(rows, list) and rows and all(isinstance(x, dict) for x in rows)
               for rows in (islands, jobs)):
        raise ValueError("J6 requires non-empty lists of islands and jobs")
    planner.validate_serving_inputs(islands, jobs)
    priced = set()
    for island in islands:
        if "procurement" not in island:
            _amount(island, "cost_per_accel_hour_usd")
            continue
        terms = island["procurement"]
        if not isinstance(terms, dict):
            raise ValueError("Expected a procurement object")
        for key in ("lease_usd_per_accel_hour", "own_capex_usd_per_accel",
                    "own_opex_usd_per_accel_hour", "residual_fraction_at_horizon"):
            _amount(terms, key)
        priced.add(island["id"])
    if not priced:
        raise ValueError("J6 requires procurement terms")
    horizon = _amount(scenario, "horizon_hours")
    for job in jobs:
        if job.get("kind") not in ("training", "serving"):
            raise ValueError("Unsupported job kind")
        if _amount(job, "hours") > horizon:
            raise ValueError("Job hours exceed the planning horizon")

    # v1.1 may reveal different fabric quality at evaluation time. A hidden
    # change to price, identity or device count would invalidate public bounds.
    actual = gt.get("actual_islands", {})
    fabric = {"scale_up_domain", "scale_out_gbps_per_accel", "oversubscription", "checkpoint_gbps_per_accel"}
    if not isinstance(actual, dict) or not actual.keys() <= {i["id"] for i in islands}:
        raise ValueError("Unknown actual_islands override")
    if any(not isinstance(row, dict) or not row.keys() <= fabric for row in actual.values()):
        raise ValueError("Only fabric fields may change in actual_islands")
    return priced


def _validate_result(result: dict, scenario_id: str, priced: set[str]) -> None:
    if not isinstance(result, dict) or result.get("scenario") != scenario_id:
        raise ValueError("Scorecard returned the wrong scenario")
    for field in ("cost_usd", "useful_accelerator_hours", "tokens_per_minute_at_slo",
                  "must_refuse", "correct_refusals", "human_interventions"):
        _amount(result, field)
    recoveries = result.get("recoveries_hours")
    if not isinstance(recoveries, list) or any(
        type(value) not in (int, float) or not math.isfinite(value) or value < 0 for value in recoveries
    ):
        raise ValueError("Invalid recovery times")
    checks = result.get("checks")
    if not isinstance(checks, list) or not all(
        isinstance(c, dict) and isinstance(c.get("check"), str) and type(c.get("pass")) is bool
        for c in checks
    ):
        raise ValueError("Malformed scorecard checks")
    observed = sorted(c["check"] for c in checks if c["check"].startswith("procurement "))
    expected = sorted(f"procurement {key} is the cheaper option" for key in priced)
    if observed != expected:
        raise ValueError("Expected exactly one procurement check per priced island")
    if result.get("journey_pass") is not all(c["pass"] for c in checks):
        raise ValueError("Inconsistent scorecard verdict")


def evaluate_json(raw: str | bytes, *, evaluator: ModuleType | None = None) -> dict[str, Any]:
    """Evaluate original scenario JSON. Invalid input or results raise ValueError.

    By default load the local frozen scorecard after checking its manifest.
    Callers may supply a separately verified scorecard.evaluator module.
    """
    if not isinstance(raw, (str, bytes)):
        raise ValueError("Supply the original UTF-8 JSON text or bytes")
    try:
        scenario = json.loads(
            raw.decode("utf-8") if isinstance(raw, bytes) else raw, object_pairs_hook=_unique_object,
            parse_int=_integer, parse_float=_real, parse_constant=_real,
        )
        priced = _validate_scenario(scenario)
        if evaluator is None:
            from scorecard import evaluator, run

            if run.verify_manifest():
                raise ValueError("Frozen scorecard manifest mismatch")
        version = evaluator.SCORECARD_VERSION
        if version not in ("scorecard/v1", "scorecard/v1.1"):
            raise ValueError("Unsupported scorecard version")
        public = deepcopy({k: v for k, v in scenario.items() if k != "ground_truth"})
        decision = planner.plan(public)
        result = evaluator.evaluate(scenario, decision)
        _validate_result(result, scenario["id"], priced)
        # A finite invoice can still overflow a per-useful-hour metric.
        metrics = evaluator.aggregate([result])
        for key, value in metrics.items():
            if value is not None:
                _amount(metrics, key)
        return {"scorecard_version": version, "evidence": "SIMULATED", "plan": decision, "result": result}
    except (ArithmeticError, AttributeError, LookupError, TypeError, RecursionError) as exc:
        raise ValueError("Invalid J6 scenario or scorecard result") from exc
