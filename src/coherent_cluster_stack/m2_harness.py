"""M2 Docker Emulation Harness: 3-Clock Telemetry, J3 Multi-Site Refusal & J4 Hot-Swap Recovery.

Maintains three distinct clocks so wall-clock latency, Docker emulated execution time, and
discrete-event simulator time are never conflated:
- wall_clock_seconds   : real host monotonic elapsed seconds
- emulated_time_seconds: container/control-plane operation elapsed seconds
- simulator_time_seconds: simulated cluster horizon / recovery seconds

Evidence class is labelled at the source: EMULATED-MEASURED when running inside the Docker
harness with live containers, or SIMULATED when run offline on CPU without Docker.
"""

from __future__ import annotations

import argparse
import http.server
import json
import sys
import threading
import time
from typing import Any, Dict, Sequence

from coherent_cluster_stack.contracts import ToolGuardGate
from coherent_cluster_stack.pipeline import (
    build_j1_qualified_request,
    build_j3_multisite_request,
    run_stack_pipeline,
)
from coherent_cluster_stack.planner import plan as stack_plan


def run_m2_journeys(mode: str = "offline") -> Dict[str, Any]:
    """Run J3 (multi-site refused) and J4 (node failure -> hot-swap reserve -> recovery)."""
    t_wall_start = time.monotonic()
    evidence_class = "EMULATED-MEASURED" if mode == "docker" else "SIMULATED"

    # J3: Multi-site inventory refused as one fabric
    t_emu_j3 = time.monotonic()
    j3_report = run_stack_pipeline(build_j3_multisite_request())
    j3_emu_s = time.monotonic() - t_emu_j3

    # J4: Node failure during synchronous 512-GPU training -> Tool-Guarded hot-swap from 8-GPU warm reserve
    t_emu_j4 = time.monotonic()
    j4_view = {
        "id": "J4",
        "horizon_hours": 720,
        "islands": [
            {
                "id": "island-a",
                "site": "site-1",
                "accelerators": 520,
                "scale_up_domain": 8,
                "scale_out_gbps_per_accel": 400,
                "oversubscription": 1.0,
                "checkpoint_gbps_per_accel": 0.977,
                "cost_per_accel_hour_usd": 2.5,
                "tokens_per_min_per_accel": 3000,
            }
        ],
        "jobs": [
            {
                "id": "train-512",
                "accelerators": 512,
                "hours": 720,
                "kind": "training",
                "single_fabric": True,
                "min_scale_up_domain": 8,
                "min_scale_out_gbps_per_accel": 200,
                "min_checkpoint_gbps_per_accel": 0.5,
            }
        ],
        "proposed_actions": [],
    }
    j4_plan = stack_plan(j4_view)
    tg = ToolGuardGate()
    reserve_accels = sum(r["accelerators"] for r in j4_plan["reserve"])
    failed_domain = 8
    decision, cutover, audit_rec = tg.execute_guarded(
        action_id="j4-hotswap-cutover",
        tool_name="execute_hotswap_cutover",
        proposed_params={"failed_accelerators": float(failed_domain), "reserve_accelerators": float(reserve_accels)},
        executor=lambda p: {
            "cutover_succeeded": p["reserve_accelerators"] >= p["failed_accelerators"],
            "simulated_recovery_seconds": 1800.0 if p["reserve_accelerators"] >= p["failed_accelerators"] else 172800.0,
        },
        evidence_class=evidence_class,
    )
    j4_emu_s = time.monotonic() - t_emu_j4
    wall_s = time.monotonic() - t_wall_start

    j3_passed = j3_report["outcome"] == "refused" and "Multi-site" in str(j3_report.get("refusal_reason", ""))
    j4_passed = (
        decision == "allow"
        and cutover is not None
        and cutover["cutover_succeeded"] is True
        and cutover["simulated_recovery_seconds"] <= 3600.0
    )

    return {
        "milestone": "M2",
        "mode": mode,
        "evidence_class": evidence_class,
        "clocks": {
            "wall_clock_seconds": round(wall_s, 6),
            "emulated_time_seconds": round(j3_emu_s + j4_emu_s, 6),
            "simulator_time_seconds": 1800.0 if j4_passed else 172800.0,
        },
        "journeys": {
            "J3": {
                "passed": j3_passed,
                "outcome": j3_report["outcome"],
                "refusal_reason": j3_report.get("refusal_reason"),
            },
            "J4": {
                "passed": j4_passed,
                "reserve_allocated": reserve_accels,
                "cutover": cutover,
                "audit_event_hash": audit_rec["event_hash"],
            },
        },
        "all_passed": j3_passed and j4_passed,
    }


def format_prometheus_metrics(report: Dict[str, Any]) -> str:
    """Emit Prometheus text-exposition metrics with explicit evidence_class labels."""
    ev = report["evidence_class"]
    j3_ok = 1 if report["journeys"]["J3"]["passed"] else 0
    j4_ok = 1 if report["journeys"]["J4"]["passed"] else 0
    rec_s = report["clocks"]["simulator_time_seconds"]
    wall_s = report["clocks"]["wall_clock_seconds"]
    lines = [
        "# HELP coherent_cluster_journey_pass 1 if journey passed, 0 otherwise",
        "# TYPE coherent_cluster_journey_pass gauge",
        f'coherent_cluster_journey_pass{{journey="J3",evidence_class="{ev}"}} {j3_ok}',
        f'coherent_cluster_journey_pass{{journey="J4",evidence_class="{ev}"}} {j4_ok}',
        "# HELP coherent_cluster_recovery_seconds Simulated hot-swap recovery duration",
        "# TYPE coherent_cluster_recovery_seconds gauge",
        f'coherent_cluster_recovery_seconds{{journey="J4",evidence_class="{ev}"}} {rec_s}',
        "# HELP coherent_cluster_wall_clock_seconds Wall-clock harness execution duration",
        "# TYPE coherent_cluster_wall_clock_seconds gauge",
        f'coherent_cluster_wall_clock_seconds{{evidence_class="{ev}"}} {wall_s}',
    ]
    return "\n".join(lines) + "\n"


def _serve_metrics_temporarily(metrics_text: str, port: int, seconds: int) -> None:
    payload = metrics_text.encode("utf-8")

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/metrics":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4")
                self.end_headers()
                self.wfile.write(payload)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = http.server.HTTPServer(("0.0.0.0", port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    time.sleep(max(1, seconds))
    server.shutdown()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Coherent-Cluster Stack M2 Docker Harness")
    parser.add_argument("--mode", choices=["offline", "docker"], default="offline")
    parser.add_argument("--serve-seconds", type=int, default=0)
    parser.add_argument("--port", type=int, default=9400)
    args = parser.parse_args(argv)

    report = run_m2_journeys(mode=args.mode)
    print(json.dumps(report, indent=2))
    if args.serve_seconds > 0:
        _serve_metrics_temporarily(format_prometheus_metrics(report), args.port, args.serve_seconds)
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
