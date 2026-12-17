"""CLI for Coherent-Cluster Stack."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from coherent_cluster_stack.contracts import validate_schemas_on_disk
from coherent_cluster_stack.pipeline import (
    build_j1_qualified_request,
    build_j2_unqualified_request,
    run_stack_pipeline,
)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="coherent-cluster-stack", description="Coherent-Cluster Stack CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("validate-schemas", help="Validate all v1 JSON schemas on disk")
    sub.add_parser("demo", help="Run M1 J1 (success) and J2 (refusal) synthetic journeys")
    procurement = sub.add_parser("evaluate-j6", help="Validate original J6 JSON and run the frozen evaluator")
    procurement.add_argument("path", help="Scenario JSON file or - for stdin")

    p_j = sub.add_parser("run-journey", help="Run a specific journey")
    p_j.add_argument("--journey", choices=["j1", "j2"], required=True)

    args = parser.parse_args(argv)
    if args.command == "evaluate-j6":
        from coherent_cluster_stack.procurement import evaluate_json

        try:
            raw = sys.stdin.buffer.read() if args.path == "-" else Path(args.path).read_bytes()
            report = evaluate_json(raw)
            print(json.dumps(report, indent=2, allow_nan=False))
        except (OSError, ValueError, ImportError) as exc:
            print(f"J6 evaluation refused: {exc}", file=sys.stderr)
            return 2
        return 0 if report["result"]["journey_pass"] else 1

    if args.command == "validate-schemas":
        schemas = validate_schemas_on_disk()
        print(json.dumps({"validated_schemas": schemas, "count": len(schemas)}, indent=2))
        return 0

    if args.command == "run-journey":
        req = build_j1_qualified_request() if args.journey == "j1" else build_j2_unqualified_request()
        report = run_stack_pipeline(req)
        print(json.dumps(report, indent=2))
        return 0

    if args.command == "demo":
        j1 = run_stack_pipeline(build_j1_qualified_request())
        j2 = run_stack_pipeline(build_j2_unqualified_request())
        summary = {
            "milestone": "M1",
            "evidence_class": "SIMULATED",
            "journeys": {
                "J1": {"outcome": j1["outcome"], "metrics": j1["metrics"]},
                "J2": {"outcome": j2["outcome"], "refusal_reason": j2.get("refusal_reason")},
            },
        }
        print(json.dumps(summary, indent=2))
        return 0 if (j1["outcome"] == "approved" and j2["outcome"] == "refused") else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
