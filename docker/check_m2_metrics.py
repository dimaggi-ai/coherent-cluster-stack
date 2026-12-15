"""Capture a live scrape on loopback, then verify it against the exited runner's JSON."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import math
from pathlib import Path
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen


PASS = "coherent_cluster_journey_pass"
SIM = "coherent_cluster_simulated_recovery_seconds"
OBS = "coherent_cluster_observed_fault_recovery_seconds"
TPM = "coherent_stack_serving_cpu_tpm"
REFUSED = "coherent_stack_dispatch_refused_islands"
JOURNEYS = {"J3", "J4", "J8", "J9", "J10"}
MEASURED = "EMULATED-MEASURED"


def require(ok: bool, reason: str) -> None:
    if not ok:
        raise ValueError(reason)


def positive(value: float) -> bool:
    return type(value) in (float, int) and math.isfinite(value) and value > 0


def fetch(path: str, payload=None):
    data = json.dumps(payload).encode() if payload else None
    request = Request("http://127.0.0.1:" + path, data, {"Content-Type": "application/json"})
    with urlopen(request, timeout=2) as response:
        return response.read().decode() if path.endswith("/metrics") else json.load(response)


def capture(m3: bool) -> dict:
    # A range vector retains actual scrape times. Instant vectors timestamp
    # results with the query time, even when they came from an earlier scrape.
    names = [PASS, SIM, OBS] + ([TPM, REFUSED] if m3 else [])
    query = urlencode({"query": '{__name__=~"' + "|".join(names) + '"}[10s]'})
    deadline = time.monotonic() + 30
    snapshot = {}
    reason = "waiting for first scrape"
    while time.monotonic() < deadline:
        try:
            if m3 and "j5" not in snapshot:
                snapshot["serving"] = fetch("9401/metrics")
                snapshot["j5"] = fetch("9401/m3/j5")
            if "exporter" not in snapshot:
                snapshot["exporter"] = fetch("9400/metrics")
            response = fetch("9090/api/v1/query?" + query)
            require(response["status"] == "success" and response["data"]["resultType"] == "matrix",
                    "Prometheus did not return a range vector")
            rows = response["data"]["result"]
            if set(names) == {row["metric"]["__name__"] for row in rows}:
                snapshot["rows"] = rows
                break
        except OSError as exc:
            reason = str(exc)
        time.sleep(0.5)
    else:
        raise TimeoutError(f"No complete Docker scrape within 30 seconds ({reason})")
    # Never retry a completion as a side effect of polling for readiness.
    if m3:
        snapshot["completion"] = fetch("9401/v1/completions", {"prompt": "coherent cluster smoke", "max_tokens": 12})
    return snapshot


def verify(snapshot: dict, report: dict, m3: bool) -> None:
    require(report["mode"] == "docker" and report["all_passed"] is True
            and report["evidence_class"] == "SIMULATED", "M2 runner did not pass")
    journeys = report["journeys"]
    require(set(journeys) == JOURNEYS and all(
        row["passed"] is True and row["evidence_class"] == "SIMULATED" for row in journeys.values()
    ), "unexpected M2 journey results")

    run_id = report["run_id"]
    receipt = report["measurement_receipt"]
    clocks = report["clocks"]
    duration = clocks["emulated_time_seconds"]
    require(report["measurement_receipt_status"] == "verified" and receipt["run_id"] == run_id
            and isinstance(run_id, str) and run_id.strip() and receipt["evidence_class"] == MEASURED
            and clocks["emulated_time_evidence_class"] == MEASURED and positive(duration)
            and journeys["J4"]["fault_injection_observed"] is True
            and positive(receipt["observed_duration_seconds"]) and receipt["observed_duration_seconds"] == duration, "missing or inconsistent J4 observation")
    require(clocks["simulator_time_evidence_class"] == "SIMULATED"
            and clocks["simulator_time_seconds"] == 1800, "invalid simulated J4 clock")

    expected = {(PASS, journey): ("SIMULATED", 1) for journey in JOURNEYS}
    expected[SIM, "J4"] = ("SIMULATED", 1800)
    expected[OBS, "J4"] = (MEASURED, duration)
    if m3:
        j5 = snapshot["j5"]
        cpu = j5["live_cpu_serving"]
        rate = cpu["measured_tokens_per_minute"]
        denied = len(j5["dispatch"]["refused_islands"])
        require(j5["passed"] is True and positive(rate) and cpu["evidence_class"] == MEASURED
                and denied > 0 and j5["dispatch"]["evidence_class"] == "SIMULATED"
                and TPM in snapshot["serving"], "J5 dispatch or CPU probe failed")
        telemetry = snapshot["completion"]["telemetry"]
        require(positive(telemetry["tokens_per_minute"]) and telemetry["evidence_class"] == MEASURED
                and telemetry["receipt"], "completion lacks measured CPU throughput")
        expected[TPM, None] = (MEASURED, rate)
        expected[REFUSED, "J5"] = ("SIMULATED", denied)

    # Only the observed metric has a run ID. Bind the other M2 series to
    # that exact scrape of the same target, not just to the query window.
    started = datetime.fromisoformat(report["run_started_at_utc"].replace("Z", "+00:00")).timestamp()
    scrapes = set()
    for row in snapshot["rows"]:
        labels = row["metric"]
        metric = labels["__name__"]
        key = (metric, labels.get("journey"))
        require(key in expected, f"duplicate or unexpected series {key}")
        evidence, value = expected.pop(key)
        timestamp, reading = row["values"][-1]
        require(labels["evidence_class"] == evidence and float(reading) == value, f"bad {key} sample")
        if metric in (PASS, SIM, OBS):
            require(positive(timestamp) and timestamp >= started - 0.001, f"pre-run sample {key}")
            scrapes.add((labels["job"], labels["instance"], timestamp))
        if metric == OBS:
            require(labels["run_id"] == run_id, "stale J4 run")
    require(not expected and len(scrapes) == 1, f"missing {list(expected)} or mixed M2 scrapes")
    exporter = snapshot["exporter"].splitlines()
    for name, evidence, extra, seconds in (
        (OBS, MEASURED, f',run_id="{run_id}"', duration),
        (SIM, "SIMULATED", "", clocks["simulator_time_seconds"]),
    ):
        lines = [line for line in exporter if line.startswith(name + "{")]
        require(lines == [f'{name}{{journey="J4",evidence_class="{evidence}"{extra}}} {seconds}'],
                f"direct exporter does not match {name}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--capture", type=Path)
    action.add_argument("--verify", type=Path)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--m3", action="store_true")
    args = parser.parse_args()
    if args.capture:
        args.capture.write_text(json.dumps(capture(args.m3)), encoding="utf-8")
    elif args.report:
        verify(json.loads(args.verify.read_text()), json.loads(args.report.read_text()), args.m3)
        print("Verified all five M2 journeys and current J4 clocks" + (" plus J5 serving" if args.m3 else ""))
    else:
        parser.error("--verify requires --report")
