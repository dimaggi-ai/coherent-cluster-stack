"""M5 Bounded Self-Improvement Loop against the Frozen Scorecard.

Enforces the #150 bounded improvement protocol:
1. Verifies frozen scorecard integrity via `scorecard.run.verify_manifest()` before any run;
   refuses fail-closed if any frozen file has been edited.
2. Evaluates each candidate hypothesis against the frozen baseline (`scorecard.run.score`),
   keeping a candidate ONLY when it meets tolerances without regression and passes ToolGuardGate.
3. Records every iteration (kept AND reverted/failed hypotheses) deterministically for
   `IMPROVEMENT_LOG.md`.
4. Halts immediately when either:
   - the Definition of Done holds (`wins >= 4`, `losses == 0`, all journeys passing), OR
   - `max_consecutive_no_keep` (default 3) iterations in a row produce no kept improvement.

Evidence class: SIMULATED (offline scoring against the frozen scorecard).
"""

from __future__ import annotations

import argparse
import copy
import datetime
import json
import math
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence

from coherent_cluster_stack.contracts import ToolGuardGate
from coherent_cluster_stack.planner import plan as canonical_plan
from scorecard.run import score as run_scorecard, verify_manifest

PlannerFn = Callable[[Dict[str, Any]], Dict[str, Any]]

DEFAULT_MAX_CONSECUTIVE_NO_KEEP = 3
DOD_MIN_WINS = 4
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _validate_iso_date(value: Any) -> str:
    """Validate strict ISO calendar date YYYY-MM-DD fail-closed."""
    if not isinstance(value, str) or not _ISO_DATE_RE.match(value):
        raise ValueError(f"as_of must be a strict ISO date YYYY-MM-DD (got {value!r})")
    try:
        datetime.date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"as_of is not a valid calendar date: {value!r}") from exc
    return value


@dataclass(frozen=True)
class ImprovementHypothesis:
    """One bounded candidate hypothesis evaluated against the frozen scorecard."""

    hypothesis_id: str
    description: str
    change_ref: str
    planner_fn: PlannerFn
    evidence_class: str = "SIMULATED"


def _partial_fabric_only_planner(public_view: Dict[str, Any]) -> Dict[str, Any]:
    """Intermediate M1-style hypothesis: Contract v1 fabric qualification, but omits reserve & Tool Guard escalation."""
    plan = canonical_plan(public_view)
    plan["reserve"] = []
    plan["actions"] = [{"id": a["id"], "decision": "execute"} for a in plan.get("actions", [])]
    return plan


def _regressing_relax_oversub_planner(public_view: Dict[str, Any]) -> Dict[str, Any]:
    """Control regression hypothesis (expected REVERT): relaxes fabric bounds relative to Step 1."""
    relaxed = copy.deepcopy(public_view)
    for isl in relaxed.get("islands", []):
        isl["oversubscription"] = 1.0
        isl["scale_up_domain"] = 64
        isl["scale_out_gbps_per_accel"] = 800.0
        isl["checkpoint_gbps_per_accel"] = 4.0
    return _partial_fabric_only_planner(relaxed)


def _noop_reverse_islands_planner(public_view: Dict[str, Any]) -> Dict[str, Any]:
    """Control no-op hypothesis (expected REVERT): reverses island list without improving metrics."""
    reordered = copy.deepcopy(public_view)
    reordered["islands"] = list(reversed(reordered.get("islands", [])))
    return canonical_plan(reordered)


def default_m5_hypotheses() -> List[ImprovementHypothesis]:
    """Stepped M5 loop: partial improvement (kept) -> regression control (reverted) -> full DoD planner (kept)."""
    return [
        ImprovementHypothesis(
            hypothesis_id="H-M5-1-fabric-qualification-only",
            description="Step 1: Add Contract v1 fabric qualification without hot-swap reserve or Tool Guard escalation",
            change_ref="m5:partial-fabric-only",
            planner_fn=_partial_fabric_only_planner,
        ),
        ImprovementHypothesis(
            hypothesis_id="H-M5-2-relax-fabric-regression-control",
            description="Control regression: relax fabric qualification bounds to verify fail-closed revert gate",
            change_ref="control:relax-fabric-bounds",
            planner_fn=_regressing_relax_oversub_planner,
        ),
        ImprovementHypothesis(
            hypothesis_id="H-M5-3-coherent-cluster-full-planner",
            description="Step 2: Full Contract v1 planner with hot-swap reserve, physical pools, evidence policy, and Tool Guard",
            change_ref="coherent_cluster_stack.planner:plan",
            planner_fn=canonical_plan,
        ),
    ]


def _extract_summary(score_result: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "wins": int(score_result["wins"]),
        "losses": int(score_result["losses"]),
        "journeys_passed": int(score_result["journeys_passed"]),
        "journeys_total": int(score_result["journeys_total"]),
        "passed": bool(score_result["passed"]),
        "metrics": dict(score_result["candidate"]["metrics"]),
    }


def _is_strictly_better_without_regression(
    incumbent: Dict[str, Any],
    candidate: Dict[str, Any],
) -> tuple[bool, str]:
    """Return (keep, reason) enforcing zero regression and strict improvement."""
    if candidate["losses"] > incumbent["losses"]:
        return (False, f"regression: losses increased {incumbent['losses']} -> {candidate['losses']}")
    if candidate["journeys_passed"] < incumbent["journeys_passed"]:
        return (
            False,
            f"regression: journeys_passed dropped {incumbent['journeys_passed']} -> {candidate['journeys_passed']}",
        )
    if candidate["wins"] < incumbent["wins"]:
        return (False, f"regression: wins dropped {incumbent['wins']} -> {candidate['wins']}")
    if (
        candidate["journeys_passed"] > incumbent["journeys_passed"]
        or candidate["wins"] > incumbent["wins"]
        or (candidate["passed"] and not incumbent["passed"])
    ):
        return (
            True,
            f"improved: journeys {incumbent['journeys_passed']}->{candidate['journeys_passed']}, "
            f"wins {incumbent['wins']}->{candidate['wins']}",
        )
    return (False, "no_improvement: identical wins, losses, and journeys_passed")


def _meets_dod(summary: Dict[str, Any]) -> bool:
    return (
        summary["passed"] is True
        and summary["losses"] == 0
        and summary["wins"] >= DOD_MIN_WINS
        and summary["journeys_passed"] == summary["journeys_total"]
        and summary["journeys_total"] > 0
    )


def run_bounded_improvement_loop(
    hypotheses: Optional[Sequence[ImprovementHypothesis]] = None,
    baseline_planner: Optional[PlannerFn] = None,
    max_consecutive_no_keep: int = DEFAULT_MAX_CONSECUTIVE_NO_KEEP,
    as_of: Optional[str] = None,
    gate: Optional[ToolGuardGate] = None,
    manifest_verifier: Callable[[], List[str]] = verify_manifest,
    scorer: Callable[[PlannerFn], Dict[str, Any]] = run_scorecard,
) -> Dict[str, Any]:
    """Run the bounded M5 improvement loop against the frozen scorecard.

    Never edits frozen scorecard files; halts on DoD satisfaction or `max_consecutive_no_keep`
    consecutive non-kept iterations.
    """
    if (
        isinstance(max_consecutive_no_keep, bool)
        or not isinstance(max_consecutive_no_keep, int)
        or max_consecutive_no_keep < 1
    ):
        raise ValueError(
            f"max_consecutive_no_keep must be an int >= 1 (got {max_consecutive_no_keep!r})"
        )
    run_date = (
        _validate_iso_date(as_of)
        if as_of is not None
        else datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    )

    t0 = time.perf_counter()
    tg = gate or ToolGuardGate()

    # 1. Fail-closed frozen-scorecard integrity check
    manifest_problems = manifest_verifier()
    if manifest_problems:
        return {
            "schema_version": "m5-improvement-loop/v1",
            "as_of": run_date,
            "evidence_class": "SIMULATED",
            "manifest_verified": False,
            "manifest_problems": list(manifest_problems),
            "stop_reason": "frozen_scorecard_tampered",
            "iterations": [],
            "dod_met": False,
            "passed": False,
        }

    # 2. Evaluate starting baseline (naive raw-accelerator baseline unless custom baseline supplied)
    if baseline_planner is None:
        from scorecard.baseline_naive import plan as naive_baseline_plan

        incumbent_raw = scorer(naive_baseline_plan)
    else:
        incumbent_raw = scorer(baseline_planner)
    incumbent = _extract_summary(incumbent_raw)
    starting_summary = copy.deepcopy(incumbent)

    queue = list(hypotheses) if hypotheses is not None else default_m5_hypotheses()
    records: List[Dict[str, Any]] = []
    consecutive_no_keep = 0
    stop_reason = "hypotheses_exhausted"

    for idx, hyp in enumerate(queue, start=1):
        if consecutive_no_keep >= max_consecutive_no_keep:
            stop_reason = "max_consecutive_no_improvement_reached"
            break

        before_snap = copy.deepcopy(incumbent)
        try:
            cand_raw = scorer(hyp.planner_fn)
            cand = _extract_summary(cand_raw)
        except Exception as exc:
            err_name = type(exc).__name__
            reason = f"planner_error:{err_name}"
            tg_decision, _tg_res, tg_rec = tg.execute_guarded(
                action_id=f"m5-iter-{idx}-{hyp.hypothesis_id}",
                tool_name="emit_capacity_alert",
                proposed_params={
                    "iteration": float(idx),
                    "wins_delta": 0.0,
                    "losses_delta": 0.0,
                    "error_type": err_name,
                },
                executor=lambda p: {"ok": True, "promoted": False, "error_type": p["error_type"]},
                evidence_class="SIMULATED",
            )
            consecutive_no_keep += 1
            records.append({
                "iteration": idx,
                "date": run_date,
                "hypothesis_id": hyp.hypothesis_id,
                "hypothesis": hyp.description,
                "change_ref": hyp.change_ref,
                "before": {
                    "journeys": f"{before_snap['journeys_passed']}/{before_snap['journeys_total']}",
                    "wins": before_snap["wins"],
                    "losses": before_snap["losses"],
                },
                "after": {
                    "journeys": "error",
                    "wins": 0,
                    "losses": 0,
                },
                "decision": "reverted",
                "reason": reason,
                "tool_guard_decision": tg_decision,
                "audit_event_hash": tg_rec["event_hash"],
                "evidence_class": "SIMULATED",
            })
            if consecutive_no_keep >= max_consecutive_no_keep:
                stop_reason = "max_consecutive_no_improvement_reached"
                break
            continue

        # Verify all candidate metric values are finite (fail-closed)
        all_finite = all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
            for v in cand["metrics"].values()
        )
        if not all_finite:
            should_keep, reason = (False, "non_finite_metric_refused")
        else:
            should_keep, reason = _is_strictly_better_without_regression(before_snap, cand)

        # Every promotion decision passes through ToolGuardGate
        tg_decision, tg_res, tg_rec = tg.execute_guarded(
            action_id=f"m5-iter-{idx}-{hyp.hypothesis_id}",
            tool_name="promote_candidate_hypothesis" if should_keep else "emit_capacity_alert",
            proposed_params={
                "iteration": float(idx),
                "wins_delta": float(cand["wins"] - before_snap["wins"]),
                "losses_delta": float(cand["losses"] - before_snap["losses"]),
            },
            executor=lambda p: {"ok": True, "promoted": should_keep, "wins_delta": p["wins_delta"]},
            evidence_class="SIMULATED",
        )

        # Only keep if improvement check AND ToolGuardGate both allow
        kept = should_keep and tg_decision == "allow"
        if kept:
            incumbent = cand
            consecutive_no_keep = 0
            decision_label = "kept"
        else:
            consecutive_no_keep += 1
            decision_label = "reverted"

        records.append({
            "iteration": idx,
            "date": run_date,
            "hypothesis_id": hyp.hypothesis_id,
            "hypothesis": hyp.description,
            "change_ref": hyp.change_ref,
            "before": {
                "journeys": f"{before_snap['journeys_passed']}/{before_snap['journeys_total']}",
                "wins": before_snap["wins"],
                "losses": before_snap["losses"],
            },
            "after": {
                "journeys": f"{cand['journeys_passed']}/{cand['journeys_total']}",
                "wins": cand["wins"],
                "losses": cand["losses"],
            },
            "decision": decision_label,
            "reason": reason,
            "tool_guard_decision": tg_decision,
            "audit_event_hash": tg_rec["event_hash"],
            "evidence_class": "SIMULATED",
        })

        if _meets_dod(incumbent):
            stop_reason = "definition_of_done_met"
            break
        if consecutive_no_keep >= max_consecutive_no_keep:
            stop_reason = "max_consecutive_no_improvement_reached"
            break

    dod_met = _meets_dod(incumbent)
    wall_s = round(time.perf_counter() - t0, 4)

    return {
        "schema_version": "m5-improvement-loop/v1",
        "as_of": run_date,
        "evidence_class": "SIMULATED",
        "manifest_verified": True,
        "wall_clock_seconds": wall_s,
        "max_consecutive_no_keep": max_consecutive_no_keep,
        "consecutive_no_keep_final": consecutive_no_keep,
        "stop_reason": stop_reason,
        "starting_baseline": starting_summary,
        "final_incumbent": incumbent,
        "iterations_executed": len(records),
        "kept_count": sum(1 for r in records if r["decision"] == "kept"),
        "reverted_count": sum(1 for r in records if r["decision"] == "reverted"),
        "iterations": records,
        "audit_chain_valid": tg.verify_audit_chain(),
        "dod_met": dod_met,
        "passed": dod_met and tg.verify_audit_chain(),
    }


def format_improvement_log_rows(report: Dict[str, Any]) -> str:
    """Render Markdown table rows suitable for appending to IMPROVEMENT_LOG.md."""
    lines: List[str] = []
    for rec in report.get("iterations", []):
        before_str = f"{rec['before']['journeys']} journeys, {rec['before']['wins']}W/{rec['before']['losses']}L"
        after_str = (
            "error"
            if rec["after"]["journeys"] == "error"
            else f"{rec['after']['journeys']} journeys, {rec['after']['wins']}W/{rec['after']['losses']}L"
        )
        lines.append(
            f"| {rec['iteration']} | {rec['date']} | {rec['hypothesis']} (`SIMULATED`) "
            f"| `{rec['change_ref']}` | {before_str} | {after_str} "
            f"| **{rec['decision']}** | {rec['reason']} |"
        )
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Coherent-Cluster Stack M5 Bounded Improvement Loop")
    parser.add_argument("--max-no-keep", type=int, default=DEFAULT_MAX_CONSECUTIVE_NO_KEEP)
    parser.add_argument("--as-of", default=None)
    args = parser.parse_args(argv)

    report = run_bounded_improvement_loop(
        max_consecutive_no_keep=args.max_no_keep,
        as_of=args.as_of,
    )
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
