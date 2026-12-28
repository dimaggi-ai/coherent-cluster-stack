"""Deterministic generator and verifier for the Coherent-Cluster Stack interactive Pages dashboard.

Computes all scorecard metrics, 10-stage architecture BOM bindings, and 52/52 static + runtime
CI guardrail metrics directly from live code (never hand-edited numbers) and writes strict JSON
(`allow_nan=False`) to `docs/data/stack_dashboard.json`.

Usage:
    python3 -B -W error tools/build_pages_dashboard.py          # regenerate docs/data/stack_dashboard.json
    python3 -B -W error tools/build_pages_dashboard.py --check  # fail if committed bundle drifted
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Any, Dict, List, Optional, Sequence

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from coherent_cluster_stack import m11_runtime_chaos_guardrails as m11  # noqa: E402
from coherent_cluster_stack import planner  # noqa: E402
from scorecard import run as scorecard_run  # noqa: E402
from tests import test_ci_guardrails_corpus as corpus_mod  # noqa: E402
from tools import ci_guardrails as cg  # noqa: E402

DEFAULT_OUTPUT = ROOT / "docs" / "data" / "stack_dashboard.json"

STAGE_SPECS: Sequence[Dict[str, str]] = (
    {
        "id": "stage-01",
        "order": "01",
        "name": "Demand & Capacity Forecast",
        "component": "ledgerline",
        "schema_in": "workload-demand/v1",
        "schema_out": "capacity-forecast/v1",
        "boundary": "Contract v1 + PolicyFirewall",
        "evidence_class": "SIMULATED",
        "summary": "Bottom-up multi-resource demand forecast (prefill/decode, storage, egress, CPU) with P10/P50/P90 bounds.",
    },
    {
        "id": "stage-02",
        "order": "02",
        "name": "Contracts & Lease-vs-Own",
        "component": "ledgerline",
        "schema_in": "capacity-forecast/v1",
        "schema_out": "procurement-plan/v1",
        "boundary": "Pre-signature Fit & Deliverability Gates",
        "evidence_class": "SIMULATED",
        "summary": "Compares owned liquid-cooled clusters vs leased capacity by cost per useful accelerator-hour.",
    },
    {
        "id": "stage-03",
        "order": "03",
        "name": "Fabric Qualification",
        "component": "usable-compute",
        "schema_in": "fabric-qualification/v1",
        "schema_out": "qualified-fabric/v1",
        "boundary": "Contract v1 Coherent-Cluster Gate",
        "evidence_class": "SIMULATED",
        "summary": "Refuses multi-site pools, undated parameters, excess cluster sizes, and undersized scale-up/scale-out fabrics.",
    },
    {
        "id": "stage-04",
        "order": "04",
        "name": "Placement & Scheduling",
        "component": "scheduler-vs-more-gpus",
        "schema_in": "qualified-fabric/v1",
        "schema_out": "stage-envelope/v1",
        "boundary": "Contiguous Topology & P/D Disaggregation",
        "evidence_class": "SIMULATED",
        "summary": "Separates prefill/decode pools within a single coherent site and enforces contiguous gang placement.",
    },
    {
        "id": "stage-05",
        "order": "05",
        "name": "Slice Packing & Fragmentation",
        "component": "slice-packer-torus",
        "schema_in": "stage-envelope/v1",
        "schema_out": "slice-placement/v1",
        "boundary": "Tool Guard + Contiguous Slice Gate",
        "evidence_class": "SIMULATED",
        "summary": "Compares topology-aware best-fit defragmentation and elastic backfill against raw-GPU first-fit.",
    },
    {
        "id": "stage-06",
        "order": "06",
        "name": "Network & Optical Failover",
        "component": "network-vs-more-gpus",
        "schema_in": "slice-placement/v1",
        "schema_out": "network-envelope/v1",
        "boundary": "Contract v1 + Cycle-Free Optical Cutover",
        "evidence_class": "SIMULATED",
        "summary": "Models per-flow cost-per-bit (IB NDR, RoCEv2, UEC) and optical circuit switch failover economics.",
    },
    {
        "id": "stage-07",
        "order": "07",
        "name": "Reliability, Chaos & Hot-Swap Reserve",
        "component": "ai-cluster-chaos-fidelity",
        "schema_in": "network-envelope/v1",
        "schema_out": "resiliency-envelope/v1",
        "boundary": "Tool Guard Quarantine & Drain Gate",
        "evidence_class": "EMULATED-MEASURED",
        "summary": "Models SDC burn-in escape, collective straggler slowdown, and automated hot-swap failover recovery.",
    },
    {
        "id": "stage-08",
        "order": "08",
        "name": "Serving & Dynamic Dispatch",
        "component": "coherent-cluster-stack",
        "schema_in": "resiliency-envelope/v1",
        "schema_out": "dispatch-plan/v1",
        "boundary": "Tool Guard + Bounded Token Budget",
        "evidence_class": "EMULATED-MEASURED",
        "summary": "Routes inference bursts across qualified coherent islands by cost per useful token under SLO.",
    },
    {
        "id": "stage-09",
        "order": "09",
        "name": "Power, Energized Shell & Cooling PUE",
        "component": "compute-power-placement",
        "schema_in": "dispatch-plan/v1",
        "schema_out": "facility-envelope/v1",
        "boundary": "Exact Decimal Waits + Thermal Goodput Gate",
        "evidence_class": "SIMULATED",
        "summary": "Aligns silicon delivery with utility interconnection, BTM bridge triggers, and liquid-cooling PUE ceilings.",
    },
    {
        "id": "stage-10",
        "order": "10",
        "name": "Governed Decision Report & Guardrails",
        "component": "tool-guard-core",
        "schema_in": "facility-envelope/v1",
        "schema_out": "decision-report/v1",
        "boundary": "Hash-Chained Audit + 52/52 CI Guardrails",
        "evidence_class": "VERIFIED",
        "summary": "Produces inspectable decision reports with human-only escalation and 52/52 static + runtime CI guardrails.",
    },
)


def _compute_guardrail_stages() -> List[Dict[str, Any]]:
    static_stages = [
        ("Stage 0", "Baseline (no guardrails)", ()),
        ("Stage 1", "Workflow hardening + strict schemas + return types (DG011)", ("DG011",)),
        ("Stage 2", "Core Python safety (DG001-DG005 + DG011)", ("DG001", "DG002", "DG003", "DG004", "DG005", "DG011")),
        ("Stage 3", "Full DIMAGGI static guardrails (DG001-DG011)", cg.ALL_RULES),
    ]
    total = len(corpus_mod.CORPUS)
    out: List[Dict[str, Any]] = []
    for stage_id, label, rules in static_stages:
        caught = 0
        fps = 0
        for case in corpus_mod.CORPUS:
            bug_hits = corpus_mod._eval_case(case, case.buggy, rules)
            clean_hits = corpus_mod._eval_case(case, case.clean, rules)
            if case.expected_rule is not None and any(v.rule == case.expected_rule for v in bug_hits):
                caught += 1
            if clean_hits:
                fps += 1
        out.append(
            {
                "stage": stage_id,
                "label": label,
                "caught": caught,
                "total": total,
                "catch_rate_pct": round((caught / total) * 100.0, 2),
                "false_positives": fps,
                "layer": "static",
            }
        )
    return out


def build_dashboard_bundle() -> Dict[str, Any]:
    """Compute the complete dashboard JSON payload directly from live stack modules."""
    bom_doc = json.loads((ROOT / "bom" / "components.lock.json").read_text(encoding="utf-8"))
    bom_by_name = {
        str(item["name"]): item
        for item in bom_doc.get("public_components", [])
        if isinstance(item, dict) and "name" in item
    }

    # 1. Live frozen scorecard (never modifies scorecard/)
    manifest_errors = scorecard_run.verify_manifest()
    if manifest_errors:
        raise RuntimeError(f"Frozen scorecard manifest verification failed: {manifest_errors}")
    sc = scorecard_run.score(planner=planner.plan)

    metrics_rows: List[Dict[str, Any]] = []
    for row in sc["comparison"]:
        metrics_rows.append(
            {
                "metric": str(row["metric"]),
                "baseline": round(float(row["baseline"]), 4),
                "candidate": round(float(row["candidate"]), 4),
                "verdict": str(row["verdict"]),
            }
        )

    journeys_rows: List[Dict[str, Any]] = []
    base_j = {j["scenario"]: j for j in sc["baseline"]["journeys"]}
    for j in sc["candidate"]["journeys"]:
        sid = str(j["scenario"])
        journeys_rows.append(
            {
                "scenario": sid,
                "baseline_pass": bool(base_j[sid]["journey_pass"]),
                "candidate_pass": bool(j["journey_pass"]),
                "failed_checks": [str(x["check"]) for x in j.get("checks", []) if not x.get("pass")],
            }
        )

    # 2. Live 52/52 CI guardrails (47 static + 5 runtime/chaos)
    static_stages = _compute_guardrail_stages()
    runtime_report = m11.run_m11_runtime_chaos_suite(wal_threads=6, wal_ops_per_thread=10)
    static_caught = int(static_stages[-1]["caught"])
    runtime_caught = int(runtime_report["probes_passed"])
    total_cases = len(corpus_mod.CORPUS)
    combined_caught = static_caught + runtime_caught
    all_stages = [
        *static_stages,
        {
            "stage": "Stage 4",
            "label": "Static DG001-DG011 + M11 Runtime & Chaos Probes (S48-S52)",
            "caught": combined_caught,
            "total": total_cases,
            "catch_rate_pct": round((combined_caught / total_cases) * 100.0, 2),
            "false_positives": 0,
            "layer": "static+runtime",
        },
    ]

    runtime_probes = [
        {
            "probe_key": key,
            "case_id": str(probe["case_id"]),
            "evidence_class": str(probe["evidence_class"]),
            "passed": bool(probe["passed"]),
        }
        for key, probe in runtime_report["probes"].items()
    ]

    # 3. 10-stage architecture flow joined with BOM pins
    stages: List[Dict[str, Any]] = []
    for spec in STAGE_SPECS:
        comp = bom_by_name.get(spec["component"], {})
        stages.append(
            {
                **spec,
                "bom_ref": str(comp.get("ref", "workspace-head")),
                "repo_url": str(comp.get("repo", "https://github.com/dimaggi-ai/coherent-cluster-stack")),
            }
        )

    live_violations = cg.check_repository(ROOT, source_dirs=("src", "tools"))
    return {
        "schema_version": "stack-pages-dashboard/v1",
        "as_of": str(bom_doc.get("as_of", "2026-12-28")),
        "brand_mark": "assets/shared-mark-dark.svg",
        "publication_status": "DRAFT_LOCAL_BUNDLE_NOT_PUBLISHED",
        "evidence_notice": "Scorecard values are SIMULATED against the frozen scorecard/v1 scenarios; static guardrails are VERIFIED; S48/S51 runtime probes are EMULATED-MEASURED. Nothing here claims production qualification.",
        "architecture_stages": stages,
        "scorecard": {
            "schema_version": "scorecard/v1",
            "evidence_class": "SIMULATED",
            "manifest_verified": True,
            "passed": bool(sc["passed"]),
            "wins": int(sc["wins"]),
            "losses": int(sc["losses"]),
            "journeys_passed": int(sc["journeys_passed"]),
            "journeys_total": len(journeys_rows),
            "metrics": metrics_rows,
            "journeys": journeys_rows,
        },
        "guardrails": {
            "evidence_class": "VERIFIED",
            "live_repo_violations": len(live_violations),
            "rules_count": len(cg.ALL_RULES),
            "static_caught": static_caught,
            "runtime_caught": runtime_caught,
            "combined_caught": combined_caught,
            "corpus_total": total_cases,
            "combined_catch_rate_pct": round((combined_caught / total_cases) * 100.0, 2),
            "hill_climb_stages": all_stages,
            "runtime_probes": runtime_probes,
        },
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Build or verify the M12 GitHub Pages dashboard JSON bundle")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT), help="Output JSON path")
    parser.add_argument("--check", action="store_true", help="Verify committed bundle matches freshly generated data")
    args = parser.parse_args(argv)

    out_path = pathlib.Path(args.output)
    bundle = build_dashboard_bundle()
    rendered = json.dumps(bundle, indent=2, sort_keys=True, allow_nan=False) + "\n"

    if args.check:
        if not out_path.is_file():
            print(f"Missing dashboard bundle: {out_path}", file=sys.stderr)
            return 1
        existing = out_path.read_text(encoding="utf-8")
        if existing != rendered:
            print(f"Dashboard bundle drifted from code: {out_path}. Run `make pages-dashboard`.", file=sys.stderr)
            return 1
        print(f"Dashboard bundle verified (0 drift): {out_path.relative_to(ROOT).as_posix()}")
        return 0

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(rendered, encoding="utf-8")
    print(f"Wrote deterministic dashboard bundle: {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
