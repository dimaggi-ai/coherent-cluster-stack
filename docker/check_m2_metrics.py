"""Capture a live scrape on loopback, then verify it against the exited runner's JSON."""

from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import re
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


def utc(timestamp, as_of=...) -> datetime:
    require(isinstance(timestamp, str) and re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z", timestamp), "expected UTC timestamp")
    stamp = datetime.fromisoformat(timestamp[:-1] + "+00:00")
    if as_of is not ...:
        require(stamp.date().isoformat() == as_of, "receipt date disagrees with UTC observation")
    return stamp


def check_j4(report: dict) -> float:
    receipt = report["measurement_receipt"]
    clocks = report["clocks"]
    run_id = report["run_id"]
    duration = clocks["emulated_time_seconds"]
    require(report["measurement_receipt_status"] == "verified"
            and receipt["schema_version"] == "measurement-receipt/v1"
            and receipt["source"] == "frr-fabric (quay.io/frrouting/frr:10.7.1 iproute2 link-down fault injection)"
            and receipt["cluster_id"] == "island-a"
            and receipt["fault_action"] == "ip link set fab0 down -> hot-swap fab1 up"
            and receipt["run_id"] == run_id and isinstance(run_id, str) and run_id.strip()
            and re.fullmatch("[0-9a-f]{64}", receipt["challenge"])
            and hashlib.sha256(receipt["challenge"].encode()).hexdigest() == report["challenge_sha256"],
            "missing or mismatched J4 receipt identity")
    require(report["journeys"]["J4"]["fault_injection_observed"] is True
            and receipt["evidence_class"] == clocks["emulated_time_evidence_class"] == MEASURED
            and receipt["measurement_scope"] == clocks["emulated_time_scope"]
            == "observed_link_flap_command_duration_only", "missing or mislabeled J4 observation")
    phases = ("before", "fault", "recovered")
    require([receipt[f"observed_state_{p}"] for p in phases] == ["UP", "DOWN", "UP"]
            and [receipt[f"observed_route_{p}"] for p in phases] == ["present:fab0", "absent", "present:fab1"],
            "invalid J4 link or route transition")
    observed = utc(receipt["observed_at_utc"], receipt["as_of"])
    start, end = receipt["observed_start_ns"], receipt["observed_end_ns"]
    require(receipt["measurement_clock"] == "time.monotonic_ns"
            and type(start) is type(end) is int and 0 <= start < end < 2**63
            and positive(duration) and positive(receipt["observed_duration_seconds"])
            and (end - start) / 1e9 == receipt["observed_duration_seconds"] == duration
            and duration <= (observed - utc(report["run_started_at_utc"])).total_seconds() + 1e-6,
            "inconsistent J4 clock readings")
    return observed.timestamp()


def check_probes(receipts: list, tokens: int, rate: float, identities: set) -> list:
    times = []
    lower = upper = 0.0
    for r in receipts:
        require(isinstance(r, dict), "missing CPU receipt")
        run = r.get("run_id")
        ms = r.get("observed_latency_ms")
        require(r.get("schema_version") == "measurement-receipt/v1"
                and r.get("source") == "cpu-tiny-decode-v1 (Python perf_counter token loop)"
                and r.get("cluster_id") == "local-cpu-emulated"
                and isinstance(run, str) and re.fullmatch("[0-9a-f]{32}", run) and run not in identities
                and type(r.get("observed_tokens")) is int and r["observed_tokens"] == tokens
                and positive(ms) and ms >= 0.001, "invalid or repeated J5 CPU receipt")
        identities.add(run)
        times.append(utc(r["observed_at"], r["as_of"]).timestamp())
        # The CPU backend rounds latency to 0.001 ms and rates to 0.01 TPM.
        lower += tokens * 60000 / (ms + 0.0005)
        upper += tokens * 60000 / (ms - 0.0005)
    require(positive(rate) and lower / len(times) - 0.01 <= rate <= upper / len(times) + 0.01,
            "J5 throughput outside receipt rounding bounds")
    return times


def direct(text: str, metric: str, expected: list) -> None:
    actual = [line for line in text.splitlines() if line.startswith((metric + "{", metric + " "))]
    require(sorted(actual) == sorted(expected), f"direct exporter does not match {metric}")


def check_j5(snapshot: dict, expected: dict) -> tuple:
    j5, completion = snapshot["j5"], snapshot["completion"]
    cpu = j5["live_cpu_serving"]
    telemetry = completion["telemetry"]
    rate = cpu["measured_tokens_per_minute"]
    denied = len(j5["dispatch"]["refused_islands"])
    require(j5["passed"] is True and cpu["backend"] == completion["model"] == "cpu-tiny-decode-v1"
            and cpu["evidence_class"] == telemetry["evidence_class"] == MEASURED
            and denied > 0 and j5["dispatch"]["evidence_class"] == "SIMULATED"
            and type(cpu["probes"]) is int and cpu["probes"] == len(cpu["receipts"]) == 4
            and positive(cpu["probe_tokens_per_minute"]) and cpu["probe_tokens_per_minute"] == rate
            and type(completion["usage"]["completion_tokens"]) is int and completion["usage"]["completion_tokens"] == 12, "J5 dispatch or CPU probe failed")
    observed = utc(j5["observed_at"], j5["observed_as_of"]).timestamp()
    identities = set()
    probes = check_probes(cpu["receipts"], 24, rate, identities)
    done, = check_probes([telemetry["receipt"]], 12, telemetry["tokens_per_minute"], identities)
    require(probes == sorted(probes) and probes[-1] <= observed <= done and observed - probes[0] <= 30
            and cpu["observed_as_of"] == cpu["receipts"][-1]["as_of"]
            and telemetry["as_of"] == telemetry["receipt"]["as_of"], "inconsistent J5 observation dates")
    direct(snapshot["serving"], TPM, [f'{TPM}{{backend="cpu-tiny-decode-v1",evidence_class="{MEASURED}"}} {rate}'])
    direct(snapshot["serving"], REFUSED, [f'{REFUSED}{{journey="J5",evidence_class="SIMULATED"}} {denied}'])
    expected[TPM, None] = (MEASURED, rate)
    expected[REFUSED, "J5"] = ("SIMULATED", denied)
    return observed, done


def verify(snapshot: dict, report: dict, m3: bool) -> None:
    require(report["mode"] == "docker" and report["all_passed"] is True
            and report["evidence_class"] == "SIMULATED", "M2 runner did not pass")
    journeys = report["journeys"]
    require(set(journeys) == JOURNEYS and all(
        row["passed"] is True and row["evidence_class"] == "SIMULATED" for row in journeys.values()
    ), "unexpected M2 journey results")

    observed = check_j4(report)
    clocks = report["clocks"]
    run_id = report["run_id"]
    duration = clocks["emulated_time_seconds"]
    require(clocks["simulator_time_evidence_class"] == "SIMULATED"
            and clocks["simulator_time_seconds"] == 1800, "invalid simulated J4 clock")
    direct(snapshot["exporter"], PASS, [
        f'{PASS}{{journey="{j}",evidence_class="SIMULATED"}} 1' for j in JOURNEYS])
    direct(snapshot["exporter"], SIM, [
        f'{SIM}{{journey="J4",evidence_class="SIMULATED"}} {clocks["simulator_time_seconds"]}'])
    direct(snapshot["exporter"], OBS, [
        f'{OBS}{{journey="J4",evidence_class="{MEASURED}",run_id="{run_id}"}} {duration}'])

    expected = {(PASS, journey): ("SIMULATED", 1) for journey in JOURNEYS}
    expected[SIM, "J4"] = ("SIMULATED", 1800)
    expected[OBS, "J4"] = (MEASURED, duration)
    # Each target serves for 25 seconds. J5 can start before M2. Its completion
    # request is sent after the range query, so it bounds both scrape times.
    bounds = {"m2-docker": (observed, observed + 26)}
    if m3:
        bounds["m3-serving"] = check_j5(snapshot, expected)
        bounds["m2-docker"] = (observed, bounds["m3-serving"][1])

    scrapes = {}
    for row in snapshot["rows"]:
        labels = row["metric"]
        metric = labels["__name__"]
        key = (metric, labels.get("journey"))
        require(key in expected, f"duplicate or unexpected series {key}")
        evidence, value = expected.pop(key)
        timestamp, reading = row["values"][-1]
        require(labels["evidence_class"] == evidence and isinstance(reading, str)
                and float(reading) == value, f"bad {key} sample")
        harness = "m3-serving" if metric in (TPM, REFUSED) else "m2-docker"
        start, end = bounds[harness]
        require(labels["harness"] == harness and positive(timestamp)
                and start - 0.001 <= timestamp <= min(end, start + 26) + 0.001,
                f"stale or mistimed {key} sample")
        target = (labels["job"], labels["instance"], timestamp)
        require(scrapes.setdefault(harness, target) == target, f"mixed {harness} scrapes")
        if metric == OBS:
            require(labels["run_id"] == run_id, "stale J4 run")
        if metric == TPM:
            require(labels["backend"] == "cpu-tiny-decode-v1", "unexpected J5 backend")
    require(not expected, f"missing series {list(expected)}")
    if m3:
        difference = abs(scrapes["m2-docker"][2] - scrapes["m3-serving"][2])
        require(difference <= 10.001, "targets outside the same ten-second scrape window")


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
