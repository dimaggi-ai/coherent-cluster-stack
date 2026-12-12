"""M2 Docker Emulation Harness: 3-Clock Telemetry, Live FRR Fault Injection, J3 & J4.

Maintains three strictly distinct clocks:
- wall_clock_seconds     : real host/process monotonic elapsed seconds
- emulated_time_seconds  : real container-observed fault-to-recovery duration from a verified
                           FRR iproute2 measurement receipt (None when no live fault receipt exists)
- simulator_time_seconds : discrete-event simulated cluster recovery horizon (always SIMULATED)

Evidence class rules (4-F1, 4-F2):
- `--mode docker` NEVER earns EMULATED-MEASURED by itself.
- EMULATED-MEASURED is emitted ONLY for observed container fault-recovery events backed by a
  verified dated measurement receipt (source, as_of, cluster_id, run_id, observed UP->DOWN->UP
  state transition, observed_duration_seconds > 0).
- Simulated cluster horizons (1800s) remain strictly SIMULATED even inside Docker.
"""

from __future__ import annotations

import argparse
import datetime
import http.server
import json
import math
import pathlib
import sys
import threading
import time
from typing import Any, Dict, Optional, Sequence, Tuple

from coherent_cluster_stack.contracts import ToolGuardGate, _parse_iso_date
from coherent_cluster_stack.pipeline import (
    build_j3_multisite_request,
    run_stack_pipeline,
)
from coherent_cluster_stack.planner import plan as stack_plan


def verify_fault_receipt(
    receipt_path: Optional[str],
    reference_date: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Independently verify a container-emitted J4 fault-injection measurement receipt."""
    if not receipt_path:
        return (None, "no_fault_receipt_path")
    p = pathlib.Path(receipt_path)
    if not p.is_file():
        return (None, f"fault_receipt_missing:{receipt_path}")
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        return (None, f"fault_receipt_unreadable:{exc}")
    if not isinstance(doc, dict):
        return (None, "fault_receipt_not_object")
    if doc.get("schema_version") != "measurement-receipt/v1":
        return (None, f"unexpected_receipt_schema:{doc.get('schema_version')!r}")

    for req_str in ("source", "cluster_id", "run_id"):
        val = doc.get(req_str)
        if not isinstance(val, str) or not val.strip():
            return (None, f"missing_receipt_field:{req_str}")

    ref_dt = (
        datetime.datetime.now(datetime.timezone.utc).date()
        if reference_date is None
        else _parse_iso_date(reference_date)
    )
    if ref_dt is None:
        return (None, f"invalid_reference_date:{reference_date!r}")
    rec_dt = _parse_iso_date(doc.get("as_of"))
    if rec_dt is None:
        return (None, f"invalid_receipt_as_of:{doc.get('as_of')!r}")
    if rec_dt > ref_dt:
        return (None, f"future_receipt_as_of:{doc.get('as_of')}")

    if (
        doc.get("observed_state_before") != "UP"
        or doc.get("observed_state_fault") != "DOWN"
        or doc.get("observed_state_recovered") != "UP"
    ):
        return (
            None,
            "missing_observed_state_transition:"
            f"{doc.get('observed_state_before')}->{doc.get('observed_state_fault')}->{doc.get('observed_state_recovered')}",
        )

    dur = doc.get("observed_duration_seconds")
    if isinstance(dur, bool) or not isinstance(dur, (int, float)) or not math.isfinite(dur) or dur <= 0.0:
        return (None, f"invalid_observed_duration_seconds:{dur!r}")

    return (doc, None)


def _wait_for_receipt(receipt_path: Optional[str], wait_seconds: int) -> None:
    if not receipt_path or wait_seconds <= 0:
        return
    p = pathlib.Path(receipt_path)
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if p.is_file() and p.stat().st_size > 0:
            return
        time.sleep(0.25)


def run_m2_journeys(
    mode: str = "offline",
    fault_receipt_path: Optional[str] = None,
    wait_receipt_seconds: int = 0,
    require_live_fault: bool = False,
    reference_date: Optional[str] = None,
) -> Dict[str, Any]:
    """Run J3 (multi-site refused) and J4 (fault injection -> hot-swap reserve -> recovery)."""
    t_wall_start = time.monotonic()
    _wait_for_receipt(fault_receipt_path, wait_receipt_seconds)

    # J3: Multi-site inventory refused as one fabric (always SIMULATED)
    j3_report = run_stack_pipeline(build_j3_multisite_request())

    # J4: Synchronous 512-GPU training with 8-GPU warm reserve + Tool Guard cutover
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

    # Independently verify live FRR container fault-injection receipt (4-F1, 4-F2)
    verified_receipt, receipt_err = verify_fault_receipt(fault_receipt_path, reference_date=reference_date)
    live_fault_observed = verified_receipt is not None
    observed_ev_class = "EMULATED-MEASURED" if live_fault_observed else "SIMULATED"

    def _cutover_executor(params: Dict[str, Any]) -> Dict[str, Any]:
        ok = params["reserve_accelerators"] >= params["failed_accelerators"]
        return {
            "cutover_succeeded": ok,
            "simulated_recovery_seconds": 1800.0 if ok else 172800.0,
            "simulated_recovery_evidence_class": "SIMULATED",
            "live_fault_observed": live_fault_observed,
        }

    decision, cutover, audit_rec = tg.execute_guarded(
        action_id="j4-hotswap-cutover",
        tool_name="execute_hotswap_cutover",
        proposed_params={"failed_accelerators": float(failed_domain), "reserve_accelerators": float(reserve_accels)},
        executor=_cutover_executor,
        evidence_class=observed_ev_class,
        verifier=lambda res: bool(res and res.get("cutover_succeeded") is True),
    )

    wall_s = time.monotonic() - t_wall_start
    emulated_s = round(float(verified_receipt["observed_duration_seconds"]), 6) if verified_receipt else None

    j3_passed = j3_report["outcome"] == "refused" and "Multi-site" in str(j3_report.get("refusal_reason", ""))
    j4_cutover_ok = (
        decision == "allow"
        and cutover is not None
        and cutover["cutover_succeeded"] is True
        and cutover["simulated_recovery_seconds"] <= 3600.0
    )
    j4_passed = j4_cutover_ok and (live_fault_observed if require_live_fault else True)

    return {
        "milestone": "M2",
        "mode": mode,
        # Never promote overall evidence_class from CLI flag alone (4-F1)
        "evidence_class": observed_ev_class,
        "clocks": {
            "wall_clock_seconds": round(wall_s, 6),
            "wall_clock_evidence_class": "SIMULATED",
            "emulated_time_seconds": emulated_s,
            "emulated_time_evidence_class": observed_ev_class,
            "simulator_time_seconds": 1800.0 if j4_cutover_ok else 172800.0,
            "simulator_time_evidence_class": "SIMULATED",
        },
        "measurement_receipt": verified_receipt,
        "measurement_receipt_status": "verified" if live_fault_observed else f"absent_or_invalid:{receipt_err}",
        "journeys": {
            "J3": {
                "passed": j3_passed,
                "evidence_class": "SIMULATED",
                "outcome": j3_report["outcome"],
                "refusal_reason": j3_report.get("refusal_reason"),
            },
            "J4": {
                "passed": j4_passed,
                "evidence_class": observed_ev_class,
                "fault_injection_observed": live_fault_observed,
                "require_live_fault": require_live_fault,
                "reserve_allocated": reserve_accels,
                "cutover": cutover,
                "audit_event_hash": audit_rec["event_hash"],
            },
        },
        "all_passed": j3_passed and j4_passed,
    }


def format_prometheus_metrics(report: Dict[str, Any]) -> str:
    """Emit Prometheus text-exposition metrics with strictly source-derived evidence_class labels."""
    j3_ok = 1 if report["journeys"]["J3"]["passed"] else 0
    j4_ok = 1 if report["journeys"]["J4"]["passed"] else 0
    j3_ev = report["journeys"]["J3"]["evidence_class"]
    j4_ev = report["journeys"]["J4"]["evidence_class"]
    sim_rec_s = report["clocks"]["simulator_time_seconds"]
    wall_s = report["clocks"]["wall_clock_seconds"]

    lines = [
        "# HELP coherent_cluster_journey_pass 1 if journey passed, 0 otherwise",
        "# TYPE coherent_cluster_journey_pass gauge",
        f'coherent_cluster_journey_pass{{journey="J3",evidence_class="{j3_ev}"}} {j3_ok}',
        f'coherent_cluster_journey_pass{{journey="J4",evidence_class="{j4_ev}"}} {j4_ok}',
        "# HELP coherent_cluster_simulated_recovery_seconds Simulated cluster hot-swap recovery horizon (always SIMULATED)",
        "# TYPE coherent_cluster_simulated_recovery_seconds gauge",
        f'coherent_cluster_simulated_recovery_seconds{{journey="J4",evidence_class="SIMULATED"}} {sim_rec_s}',
        "# HELP coherent_cluster_wall_clock_seconds Harness process wall-clock duration",
        "# TYPE coherent_cluster_wall_clock_seconds gauge",
        f'coherent_cluster_wall_clock_seconds{{evidence_class="SIMULATED"}} {wall_s}',
    ]
    receipt = report.get("measurement_receipt")
    if isinstance(receipt, dict) and report["clocks"].get("emulated_time_seconds") is not None:
        obs_s = report["clocks"]["emulated_time_seconds"]
        run_id = receipt["run_id"]
        lines.extend([
            "# HELP coherent_cluster_observed_fault_recovery_seconds Container-observed FRR link fault recovery duration",
            "# TYPE coherent_cluster_observed_fault_recovery_seconds gauge",
            f'coherent_cluster_observed_fault_recovery_seconds{{journey="J4",evidence_class="EMULATED-MEASURED",run_id="{run_id}"}} {obs_s}',
        ])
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
    parser.add_argument("--fault-receipt", default=None, help="Path to FRR J4 fault-injection measurement receipt JSON")
    parser.add_argument("--wait-receipt-seconds", type=int, default=0)
    parser.add_argument("--require-live-fault", action="store_true")
    parser.add_argument("--serve-seconds", type=int, default=0)
    parser.add_argument("--port", type=int, default=9400)
    args = parser.parse_args(argv)

    report = run_m2_journeys(
        mode=args.mode,
        fault_receipt_path=args.fault_receipt,
        wait_receipt_seconds=args.wait_receipt_seconds,
        require_live_fault=args.require_live_fault,
    )
    print(json.dumps(report, indent=2))
    if args.serve_seconds > 0:
        _serve_metrics_temporarily(format_prometheus_metrics(report), args.port, args.serve_seconds)
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
