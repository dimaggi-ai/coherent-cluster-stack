"""Run the frozen scorecard (scorecard/v1.1, journeys J1 to J10).

    python3 -m scorecard.run                                   # baseline only
    python3 -m scorecard.run --planner my_pkg.planner:plan     # a Python planner
    python3 -m scorecard.run --plans out/plans/                # plan JSON files named J1.json .. J10.json
    python3 -m scorecard.run --print-manifest                  # hashes for the scorecard owner

Exit codes: 0 when the candidate passes (or in baseline-only mode); 1 when the candidate does not
pass; 2 when the manifest does not match or a plan breaks the plan/v1 contract.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import sys
from pathlib import Path

from . import baseline_naive
from .evaluator import EVIDENCE_CLASS, SCORECARD_VERSION, PlanError, aggregate, compare, evaluate, public_view

HERE = Path(__file__).resolve().parent
MANIFEST = HERE / "MANIFEST.sha256"
# The J1-J7 regression snapshot lives with the tests but is pinned here, so it cannot drift silently.
SNAPSHOT = HERE.parent / "tests" / "v1_journey_snapshot.json"


def frozen_files() -> list[Path]:
    return sorted([HERE / "metrics.json", HERE / "evaluator.py", HERE / "baseline_naive.py", HERE / "run.py",
                   HERE / "__init__.py", SNAPSHOT, *(HERE / "scenarios").glob("*.json")])


def _manifest_name(p: Path) -> str:
    """Path relative to scorecard/; the snapshot outside it is named ../tests/<file>."""
    return Path(os.path.relpath(p, HERE)).as_posix()


def manifest_lines() -> list[str]:
    return [f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {_manifest_name(p)}" for p in frozen_files() if p.exists()]


def verify_manifest() -> list[str]:
    """Return a list of problems; an empty list means the scorecard is as frozen."""
    if not MANIFEST.exists():
        return ["MANIFEST.sha256 is missing"]
    pinned = {ln.split("  ", 1)[1]: ln.split("  ", 1)[0] for ln in MANIFEST.read_text().splitlines() if ln.strip()}
    actual = {ln.split("  ", 1)[1]: ln.split("  ", 1)[0] for ln in manifest_lines()}
    problems = [f"changed: {k}" for k in sorted(pinned) if k in actual and actual[k] != pinned[k]]
    problems += [f"missing: {k}" for k in sorted(set(pinned) - set(actual))]
    problems += [f"not pinned: {k}" for k in sorted(set(actual) - set(pinned))]
    return problems


def load_scenarios() -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted((HERE / "scenarios").glob("J*.json"), key=lambda p: int(p.stem[1:]))]


def _planner_from_spec(spec: str):
    mod, _, fn = spec.partition(":")
    return getattr(importlib.import_module(mod), fn or "plan")


def score(planner=None, plans_dir: Path | None = None) -> dict:
    scenarios = load_scenarios()
    spec = json.loads((HERE / "metrics.json").read_text())

    def run(plan_for) -> dict:
        results = [evaluate(s, plan_for(s)) for s in scenarios]
        return {"metrics": aggregate(results), "journeys": results}

    report = {"scorecard_version": SCORECARD_VERSION, "evidence": EVIDENCE_CLASS,
              "baseline": run(lambda s: baseline_naive.plan(public_view(s)))}
    if planner is None and plans_dir is None:
        return report
    if plans_dir is not None:
        def plan_for(s):
            return json.loads((plans_dir / f"{s['id']}.json").read_text())
    else:
        def plan_for(s):
            return planner(public_view(s))
    cand = run(plan_for)
    rows = compare(spec, report["baseline"]["metrics"], cand["metrics"])
    wins = sum(r["verdict"] == "win" for r in rows)
    losses = sum(r["verdict"] == "loss" for r in rows)
    journeys_passed = sum(j["journey_pass"] for j in cand["journeys"])
    report.update(candidate=cand, comparison=rows, wins=wins, losses=losses,
                  journeys_passed=journeys_passed, journeys_total=len(scenarios),
                  passed=wins >= spec["min_wins"] and losses == 0 and journeys_passed == len(scenarios))
    return report


def _fmt(v):
    if v is None:
        return "n/a"
    return f"{v:,.3f}" if abs(v) < 100 else f"{v:,.0f}"


def markdown(report: dict) -> str:
    out = [f"## Scorecard ({report['scorecard_version']}, evidence: {report['evidence']})", ""]
    if "candidate" not in report:
        out += ["| Metric | Baseline |", "|---|---:|"]
        out += [f"| {k} | {_fmt(v)} |" for k, v in report["baseline"]["metrics"].items()]
        out += ["", "| Journey | Baseline passes |", "|---|---|"]
        out += [f"| {j['scenario']} | {'yes' if j['journey_pass'] else 'no'} |" for j in report["baseline"]["journeys"]]
        return "\n".join(out)
    out += ["| Metric | Baseline | Candidate | Verdict |", "|---|---:|---:|---|"]
    out += [f"| {r['metric']} | {_fmt(r['baseline'])} | {_fmt(r['candidate'])} | {r['verdict']} |" for r in report["comparison"]]
    out += ["", "| Journey | Baseline | Candidate | Failed checks (candidate) |", "|---|---|---|---|"]
    for b, c in zip(report["baseline"]["journeys"], report["candidate"]["journeys"]):
        failed = "; ".join(x["check"] for x in c["checks"] if not x["pass"]) or "-"
        out.append(f"| {c['scenario']} | {'pass' if b['journey_pass'] else 'fail'} | {'pass' if c['journey_pass'] else 'fail'} | {failed} |")
    out += ["", f"**Wins {report['wins']} of 6, losses {report['losses']}, journeys {report['journeys_passed']}/{report['journeys_total']}: "
            f"{'PASS' if report['passed'] else 'NOT YET'}.**"]
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--planner", help="module:function returning a plan/v1 dict for a scenario's public view")
    g.add_argument("--plans", type=Path, help="directory of plan/v1 JSON files named <scenario id>.json")
    g.add_argument("--print-manifest", action="store_true")
    ap.add_argument("--json", type=Path, help="also write the full report as JSON")
    a = ap.parse_args(argv)
    if a.print_manifest:
        print("\n".join(manifest_lines()))
        return 0
    problems = verify_manifest()
    if problems:
        print("Scorecard is not as frozen; refusing to score:\n  " + "\n  ".join(problems), file=sys.stderr)
        return 2
    try:
        report = score(_planner_from_spec(a.planner) if a.planner else None, a.plans)
    except (PlanError, FileNotFoundError) as e:
        print(f"Plan refused: {e}", file=sys.stderr)
        return 2
    print(markdown(report))
    if a.json:
        a.json.write_text(json.dumps(report, indent=2))
    return 0 if report.get("passed", True) else 1


if __name__ == "__main__":
    sys.exit(main())
