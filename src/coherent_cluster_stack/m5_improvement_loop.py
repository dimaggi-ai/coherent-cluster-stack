"""M5 Bounded Self-Improvement Loop against the Frozen Scorecard.

Enforces the #150 bounded improvement protocol:
1. Verifies frozen scorecard integrity via `scorecard.run.verify_manifest()` before any run;
   refuses fail-closed if any frozen file has been edited.
2. Scores against the frozen baseline and checks for regressions against the latest incumbent
   and each metric's best retained value before requesting promotion through ToolGuardGate.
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
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

from coherent_cluster_stack.contracts import ToolGuardGate
from coherent_cluster_stack.planner import plan as canonical_plan
from scorecard import baseline_naive
from scorecard.evaluator import compare
from scorecard.run import HERE as SCORECARD_DIR, score as run_scorecard, verify_manifest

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


def _extract_summary(score_result: dict, spec: dict, naive: dict) -> tuple[Optional[dict], str]:
    """Return a validated summary or a fixed refusal code safe for the audit log."""
    candidate = score_result.get("candidate") if isinstance(score_result, dict) else None
    if not isinstance(candidate, dict):
        return None, "invalid_candidate_score"
    metrics = candidate.get("metrics")
    if not isinstance(metrics, dict):
        return None, "incomparable_metrics"
    if not all(type(v) in (int, float) and math.isfinite(v) for v in metrics.values()):
        return None, "non_finite_metric_refused"
    if metrics.keys() != {m["id"] for m in spec["metrics"]}:
        return None, "incomparable_metrics"

    rows = candidate.get("journeys")
    expected = {row["scenario"] for row in naive["journeys"]}
    if not isinstance(rows, list) or len(rows) != len(expected):
        return None, "incomparable_journeys"
    journeys = {row["scenario"]: row["journey_pass"] for row in rows}
    if journeys.keys() != expected or any(type(passed) is not bool for passed in journeys.values()):
        return None, "incomparable_journeys"

    comparison = compare(spec, naive["metrics"], metrics)
    if any(row["verdict"] == "n/a" for row in comparison):
        return None, "incomparable_metrics"
    counts = {
        "wins": sum(row["verdict"] == "win" for row in comparison),
        "losses": sum(row["verdict"] == "loss" for row in comparison),
        "journeys_passed": sum(journeys.values()),
        "journeys_total": len(journeys),
    }
    if any(type(score_result.get(k)) is not int or score_result[k] != v for k, v in counts.items()):
        return None, "inconsistent_score_counts"
    passed = counts["wins"] >= spec["min_wins"] and counts["losses"] == 0 and all(journeys.values())
    if score_result.get("passed") is not passed:
        return None, "inconsistent_pass_flag"
    return {**counts, "passed": passed, "metrics": dict(metrics), "journeys": journeys}, ""


def _is_strictly_better_without_regression(
    incumbent: Dict[str, Any],
    candidate: Dict[str, Any],
    spec: dict,
    best_metrics: dict,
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

    # Aggregate wins against the naive planner can hide losses versus the last kept plan.
    lost = [
        sid for sid, passed in incumbent["journeys"].items()
        if passed and not candidate["journeys"][sid]
    ]
    # Ties are not transitive. Small stepwise declines can exceed the original margin.
    for label, reference in (("incumbent", incumbent["metrics"]), ("best retained values", best_metrics)):
        for row in compare(spec, reference, candidate["metrics"]):
            if row["verdict"] not in ("win", "tie"):
                lost.append(row["metric"])
        if lost:
            return (False, f"regression: {', '.join(lost)} worse than {label}")
    if (
        candidate["journeys_passed"] > incumbent["journeys_passed"]
        or candidate["wins"] > incumbent["wins"]
        or (candidate["passed"] and not incumbent["passed"])
    ):
        return (
            True,
            f"improved: journeys {incumbent['journeys_passed']}->{candidate['journeys_passed']}, "
            f"wins {incumbent['wins']}->{candidate['wins']}, losses {incumbent['losses']}->{candidate['losses']}",
        )
    if candidate["losses"] < incumbent["losses"]:
        return (False, f"no_improvement: losses {incumbent['losses']}->{candidate['losses']} alone")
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
    hypotheses: Optional[Iterable[ImprovementHypothesis]] = None,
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
    try:
        spec = json.loads((SCORECARD_DIR / "metrics.json").read_text())
        planner = baseline_naive.plan if baseline_planner is None else baseline_planner
        # Only the frozen scorer can supply its own reference.
        if scorer is run_scorecard:
            incumbent_raw = scorer(planner)
            naive = incumbent_raw["baseline"]
        else:
            naive = run_scorecard()["baseline"]
            incumbent_raw = scorer(planner)
        incumbent, _ = _extract_summary(incumbent_raw, spec, naive)
    except Exception:
        incumbent = None
    if incumbent is None:
        return {
            "schema_version": "m5-improvement-loop/v1",
            "as_of": run_date,
            "evidence_class": "SIMULATED",
            "manifest_verified": True,
            "stop_reason": "invalid_baseline_score",
            "iterations": [],
            "dod_met": False,
            "passed": False,
        }
    starting_summary = copy.deepcopy(incumbent)
    best_metrics = incumbent["metrics"].copy()

    records: List[Dict[str, Any]] = []
    consecutive_no_keep = 0
    if _meets_dod(incumbent):
        stop_reason = "definition_of_done_met"
        queue = ()
    else:
        stop_reason = "hypotheses_exhausted"
        queue = hypotheses if hypotheses is not None else default_m5_hypotheses()

    for idx, hyp in enumerate(queue, start=1):
        before_snap = copy.deepcopy(incumbent)
        try:
            cand_raw = scorer(hyp.planner_fn)
        except Exception as exc:
            cand = None
            err_name = type(exc).__name__
            reason = f"planner_error:{err_name}"
        else:
            try:
                cand, reason = _extract_summary(cand_raw, spec, naive)
            except Exception:
                cand, reason = None, "invalid_candidate_score"
            err_name = reason

        if cand is None:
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

        should_keep, reason = _is_strictly_better_without_regression(before_snap, cand, spec, best_metrics)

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
            for metric in spec["metrics"]:
                name = metric["id"]
                better = max if metric["better"] == "higher" else min
                best_metrics[name] = better(best_metrics[name], cand["metrics"][name])
            consecutive_no_keep = 0
            decision_label = "kept"
        else:
            if should_keep:
                reason = f"promotion blocked by Tool Guard ({tg_decision})"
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
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
