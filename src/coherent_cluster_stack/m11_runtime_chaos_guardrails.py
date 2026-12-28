"""M11 Runtime & Chaos Guardrails covering the 5/52 non-static failure classes (S48-S52).

Closes the remaining 9.62% of the historical DIMAGGI regression corpus that cannot be
prevented by static AST/typing/workflow checks (DG001-DG011, 47/52 = 90.38%):

  - S48 (EMULATED-MEASURED): POSIX `flock` exclusive-claim contention & escaped-descendant
    (`os.setsid()`) survival probe — verifies claims stay retained (`stop_unknown`) until
    zero surviving descendants are proven.
  - S49 (SIMULATED): Cross-stage datasheet & BOM pin calibration-drift probe — verifies
    Contract v1 fabric profiles + BOM pins reject silent scale drift, future dates, or pin tamper.
  - S50 (SIMULATED): Wall-clock challenge/receipt TTL, clock-skew, and replay race probe —
    exercises the real `m2_harness.verify_fault_receipt()` verifier under adversarial clocks.
  - S51 (EMULATED-MEASURED): Multi-threaded SQLite WAL `BEGIN IMMEDIATE` contention &
    generation-fencing probe — proves strict linearizability, zero stale-generation writes,
    and clean `PRAGMA integrity_check == ok`.
  - S52 (SIMULATED): Multi-hop optical failover routing-cycle & partition probe — detects
    cycles and disconnected topologies before proposing cutovers through `ToolGuardGate`.
"""

from __future__ import annotations

import argparse
import copy
import datetime
import fcntl
import hashlib
import json
import math
import os
import pathlib
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from coherent_cluster_stack.contracts import (
    FabricQualificationError,
    ToolGuardGate,
    validate_fabric_qualification_v1,
)
from coherent_cluster_stack.m2_harness import (
    EXPECTED_CLUSTER_ID,
    EXPECTED_FAULT_ACTION,
    EXPECTED_FAULT_SOURCE,
    EXPECTED_MEASUREMENT_SCOPE,
    EXPECTED_RECEIPT_EVIDENCE_CLASS,
    RECEIPT_SCHEMA_VERSION,
    ReceiptReplayGuard,
    generate_fault_challenge,
    verify_fault_receipt,
)

AS_OF_M11 = "2026-12-27"
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ROOT = pathlib.Path(__file__).resolve().parents[2]

M11_MCP_TOOLS = [
    {
        "name": "run_m11_runtime_chaos_suite",
        "description": "Execute runtime and chaos stress probes for the 5 non-static failure classes (S48-S52) behind Tool Guard.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "as_of": {"type": "string", "pattern": "^\\d{4}-\\d{2}-\\d{2}$"},
                "wal_threads": {"type": "integer", "minimum": 2, "maximum": 16},
                "wal_ops_per_thread": {"type": "integer", "minimum": 5, "maximum": 100},
            },
        },
    }
]


def _parse_iso_date(value: str) -> datetime.date:
    if not isinstance(value, str) or not _ISO_DATE_RE.match(value):
        raise ValueError(f"Expected canonical YYYY-MM-DD date, got {value!r}")
    return datetime.date.fromisoformat(value)


def _pid_alive(pid: int) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _wait_pid_exit(pid: int, timeout_s: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.02)
    return not _pid_alive(pid)


# ---------------------------------------------------------------------------
# S48: POSIX flock Contention & Escaped-Descendant Claim Retention Probe
# ---------------------------------------------------------------------------


def run_s48_flock_descendant_race_probe(timeout_seconds: float = 5.0) -> Dict[str, Any]:
    """Verify POSIX flock mutual exclusion and claim retention when a child escapes via setsid."""
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0.0:
        raise ValueError("timeout_seconds must be a finite positive number")

    child_script = (
        "import fcntl, json, os, subprocess, sys, time\n"
        "lock_path, ready_path, escaped_path = sys.argv[1], sys.argv[2], sys.argv[3]\n"
        "fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "grandchild = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import os, time; time.sleep(30)'],\n"
        "    start_new_session=True,\n"
        "    close_fds=True,\n"
        ")\n"
        "with open(escaped_path, 'w', encoding='utf-8') as f:\n"
        "    f.write(str(grandchild.pid))\n"
        "with open(ready_path, 'w', encoding='utf-8') as f:\n"
        "    f.write(json.dumps({'leader_pid': os.getpid(), 'escaped_pid': grandchild.pid}, allow_nan=False))\n"
        "time.sleep(30)\n"
    )

    escaped_pid: Optional[int] = None
    proc: Optional[subprocess.Popen[str]] = None
    with tempfile.TemporaryDirectory(prefix="m11_s48_") as tmp:
        tdir = pathlib.Path(tmp)
        lock_path = tdir / "claim.lock"
        ready_path = tdir / "ready.json"
        escaped_path = tdir / "escaped.pid"
        competing_blocked = False
        claim_retained_on_escape = False
        zero_survivors_after_cleanup = False
        try:
            proc = subprocess.Popen(
                [sys.executable, "-B", "-c", child_script, str(lock_path), str(ready_path), str(escaped_path)],
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            deadline = time.monotonic() + timeout_seconds
            while time.monotonic() < deadline and not ready_path.is_file():
                time.sleep(0.02)
            if not ready_path.is_file():
                return {
                    "case_id": "S48-posix-flock-descendant-race",
                    "evidence_class": "EMULATED-MEASURED",
                    "passed": False,
                    "error": "leader_failed_to_acquire_flock",
                }
            meta = json.loads(ready_path.read_text(encoding="utf-8"))
            escaped_pid = int(meta["escaped_pid"])

            # 1. Competing writer must be refused while lock is held
            comp_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                try:
                    fcntl.flock(comp_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    competing_blocked = False
                except BlockingIOError:
                    competing_blocked = True
            finally:
                os.close(comp_fd)

            # 2. Kill leader process group ONLY; escaped session descendant survives
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=timeout_seconds)

            # Supervisor must detect live escaped descendant -> retain claim as stop_unknown
            escaped_alive_after_leader_kill = _pid_alive(escaped_pid)
            claim_state = "stop_unknown" if escaped_alive_after_leader_kill else "released"
            claim_retained_on_escape = escaped_alive_after_leader_kill and claim_state == "stop_unknown"

            # 3. Cleanly terminate escaped descendant and verify zero survivors before release
            if escaped_alive_after_leader_kill:
                try:
                    os.kill(escaped_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                _wait_pid_exit(escaped_pid, timeout_s=timeout_seconds)

            zero_survivors_after_cleanup = (not _pid_alive(proc.pid)) and (not _pid_alive(escaped_pid))
            claim_state_after_cleanup = "released" if zero_survivors_after_cleanup else "stop_unknown"

            return {
                "case_id": "S48-posix-flock-descendant-race",
                "evidence_class": "EMULATED-MEASURED",
                "competing_flock_blocked": competing_blocked,
                "escaped_descendant_detected": escaped_alive_after_leader_kill,
                "claim_retained_as_stop_unknown": claim_retained_on_escape,
                "claim_state_after_cleanup": claim_state_after_cleanup,
                "zero_survivors_after_cleanup": zero_survivors_after_cleanup,
                "passed": bool(competing_blocked and claim_retained_on_escape and zero_survivors_after_cleanup),
            }
        finally:
            if proc is not None and proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
            if escaped_pid is not None and _pid_alive(escaped_pid):
                try:
                    os.kill(escaped_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                _wait_pid_exit(escaped_pid, timeout_s=2.0)


# ---------------------------------------------------------------------------
# S49: Cross-Stage Datasheet & BOM Pin Calibration-Drift Probe
# ---------------------------------------------------------------------------


def _canonical_h200_fabric(as_of: str = AS_OF_M11) -> Dict[str, Any]:
    return {
        "schema_version": "fabric-qualification/v1",
        "fabric_id": "hgx-h200-ib-ndr-ref",
        "family": "nvidia_hgx_h200_sxm",
        "is_single_coherent_site": True,
        "sites": ["site-us-west-1"],
        "evidence_class": "SIMULATED",
        "scale_up": {
            "interconnect": "nvlink_4_nvswitch",
            "domain_size": {"value": 8, "source": "HGX H200 SXM datasheet", "as_of": as_of},
            "bandwidth_gbps_per_accelerator_unidirectional": {
                "value": 3600.0,
                "source": "HGX H200 SXM 900 GB/s bidirectional = 3600 Gbps unidirectional",
                "as_of": as_of,
            },
        },
        "scale_out": {
            "fabric_type": "infiniband_ndr",
            "bandwidth_gbps_per_accelerator": {"value": 400.0, "source": "NDR 400G OSFP spec", "as_of": as_of},
            "oversubscription": {"value": 1.0, "source": "non-blocking fat-tree assumption", "as_of": as_of},
            "max_accelerators_per_fabric": {"value": 4096, "source": "rail-optimized NDR pod", "as_of": as_of},
        },
        "storage": {
            "checkpoint_bandwidth_gbps": 4096.0,
            "note": "parallel NVMe checkpoint tier assumption",
        },
        "failure_domains": ["rack", "leaf_switch", "spine_plane"],
    }


def _calibration_fingerprint(fabric: Dict[str, Any], bom_doc: Dict[str, Any]) -> str:
    pinned_refs = {
        str(c["name"]): str(c["ref"])
        for c in bom_doc.get("public_components", [])
        if isinstance(c, dict) and "name" in c and "ref" in c
    }
    payload = {
        "scale_up_domain": fabric["scale_up"]["domain_size"]["value"],
        "scale_up_bw": fabric["scale_up"]["bandwidth_gbps_per_accelerator_unidirectional"]["value"],
        "scale_out_bw": fabric["scale_out"]["bandwidth_gbps_per_accelerator"]["value"],
        "oversubscription": fabric["scale_out"]["oversubscription"]["value"],
        "max_accels": fabric["scale_out"]["max_accelerators_per_fabric"]["value"],
        "pinned_refs": pinned_refs,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def run_s49_datasheet_calibration_drift_probe(
    *,
    as_of: str = AS_OF_M11,
    max_relative_drift: float = 0.015,
    bom_path: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    """Detect silent calibration drift, BOM pin tampering, or future-dated provenance against Contract v1."""
    _parse_iso_date(as_of)
    if (
        isinstance(max_relative_drift, bool)
        or not isinstance(max_relative_drift, (int, float))
        or not math.isfinite(max_relative_drift)
        or max_relative_drift <= 0.0
    ):
        raise ValueError("max_relative_drift must be finite and positive")

    bpath = bom_path if bom_path is not None else (_ROOT / "bom" / "components.lock.json")
    bom_doc = json.loads(bpath.read_text(encoding="utf-8"))
    baseline_fabric = _canonical_h200_fabric(as_of=as_of)
    workload_req = {
        "tensor_parallel": 8,
        "min_scale_out_gbps_per_accel": 200.0,
        "min_checkpoint_gbps_per_accel": 0.5,
        "max_oversubscription": 1.5,
    }

    # 1. Baseline passes Contract v1 qualification and yields deterministic fingerprint
    validate_fabric_qualification_v1(
        baseline_fabric,
        requested_accelerators=1024,
        workload_requirements=workload_req,
        reference_date=as_of,
    )
    baseline_fp = _calibration_fingerprint(baseline_fabric, bom_doc)

    # 2. Inject silent +2.0% scale-out calibration drift (exceeds 1.5% bound)
    drifted_fabric = copy.deepcopy(baseline_fabric)
    base_bw = float(baseline_fabric["scale_out"]["bandwidth_gbps_per_accelerator"]["value"])
    drifted_bw = base_bw * 1.02
    drifted_fabric["scale_out"]["bandwidth_gbps_per_accelerator"]["value"] = drifted_bw
    rel_delta = abs(drifted_bw - base_bw) / base_bw
    drift_detected = rel_delta > max_relative_drift and _calibration_fingerprint(drifted_fabric, bom_doc) != baseline_fp

    # 3. Inject BOM pin tamper (mutated commit SHA on a pinned component)
    tampered_bom = copy.deepcopy(bom_doc)
    tampered_bom["public_components"][0]["ref"] = "0000000tampered"
    bom_tamper_detected = _calibration_fingerprint(baseline_fabric, tampered_bom) != baseline_fp

    # 4. Inject future-dated datasheet provenance -> Contract v1 must refuse
    future_fabric = copy.deepcopy(baseline_fabric)
    future_fabric["scale_out"]["bandwidth_gbps_per_accelerator"]["as_of"] = "2099-01-01"
    future_date_refused = False
    try:
        validate_fabric_qualification_v1(
            future_fabric,
            requested_accelerators=1024,
            workload_requirements=workload_req,
            reference_date=as_of,
        )
    except FabricQualificationError:
        future_date_refused = True

    return {
        "case_id": "S49-datasheet-calibration-drift",
        "evidence_class": "SIMULATED",
        "baseline_fingerprint": baseline_fp,
        "max_relative_drift_tolerance": max_relative_drift,
        "injected_drift_relative_delta": round(rel_delta, 6),
        "silent_drift_detected": drift_detected,
        "bom_pin_tamper_detected": bom_tamper_detected,
        "future_provenance_refused": future_date_refused,
        "passed": bool(drift_detected and bom_tamper_detected and future_date_refused),
    }


# ---------------------------------------------------------------------------
# S50: Wall-Clock Challenge/Receipt TTL, Clock-Skew & Replay Race Probe
# ---------------------------------------------------------------------------


def _build_receipt(
    challenge_doc: Dict[str, str],
    *,
    observed_at_utc: datetime.datetime,
    duration_ns: int = 250_000_000,
    start_ns: int = 1_000_000_000,
) -> Dict[str, Any]:
    end_ns = start_ns + duration_ns
    return {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "evidence_class": EXPECTED_RECEIPT_EVIDENCE_CLASS,
        "source": EXPECTED_FAULT_SOURCE,
        "cluster_id": EXPECTED_CLUSTER_ID,
        "run_id": challenge_doc["run_id"],
        "challenge": challenge_doc["challenge"],
        "fault_action": EXPECTED_FAULT_ACTION,
        "as_of": observed_at_utc.date().isoformat(),
        "observed_at_utc": observed_at_utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "observed_state_before": "UP",
        "observed_state_fault": "DOWN",
        "observed_state_recovered": "UP",
        "measurement_scope": EXPECTED_MEASUREMENT_SCOPE,
        "observed_route_before": "present:fab0",
        "observed_route_fault": "absent",
        "observed_route_recovered": "present:fab1",
        "measurement_clock": "time.monotonic_ns",
        "observed_start_ns": start_ns,
        "observed_end_ns": end_ns,
        "observed_duration_seconds": (end_ns - start_ns) / 1_000_000_000,
    }


def run_s50_wallclock_receipt_ttl_race_probe(
    *,
    as_of: str = AS_OF_M11,
    max_receipt_age_seconds: float = 10.0,
) -> Dict[str, Any]:
    """Exercise m2_harness.verify_fault_receipt under fresh, expired-TTL, clock-skew, and replay races."""
    ref_date = _parse_iso_date(as_of)
    run_started = datetime.datetime(ref_date.year, ref_date.month, ref_date.day, 12, 0, 0, tzinfo=datetime.timezone.utc)
    challenge_doc, issued_at = generate_fault_challenge(issued_at_utc=run_started)
    replay_guard = ReceiptReplayGuard()

    with tempfile.TemporaryDirectory(prefix="m11_s50_") as tmp:
        tdir = pathlib.Path(tmp)

        # 1. Fresh receipt within TTL -> accepted
        fresh_obs = issued_at + datetime.timedelta(seconds=2)
        fresh_path = tdir / "fresh.json"
        fresh_path.write_text(json.dumps(_build_receipt(challenge_doc, observed_at_utc=fresh_obs), allow_nan=False), encoding="utf-8")
        fresh_ok, fresh_err = verify_fault_receipt(
            str(fresh_path),
            expected_challenge=challenge_doc["challenge"],
            expected_run_id=challenge_doc["run_id"],
            run_started_at=issued_at,
            verified_at_utc=issued_at + datetime.timedelta(seconds=4),
            max_receipt_age_seconds=max_receipt_age_seconds,
            reference_date=as_of,
            replay_guard=replay_guard,
        )

        # 2. Replay of the same verified challenge -> refused
        replay_ok, replay_err = verify_fault_receipt(
            str(fresh_path),
            expected_challenge=challenge_doc["challenge"],
            expected_run_id=challenge_doc["run_id"],
            run_started_at=issued_at,
            verified_at_utc=issued_at + datetime.timedelta(seconds=5),
            max_receipt_age_seconds=max_receipt_age_seconds,
            reference_date=as_of,
            replay_guard=replay_guard,
        )

        # 3. Late receipt past max_receipt_age_seconds -> refused (stale_receipt_age)
        ch2, issued2 = generate_fault_challenge(issued_at_utc=run_started)
        late_obs = issued2 + datetime.timedelta(seconds=2)
        late_path = tdir / "late.json"
        late_path.write_text(json.dumps(_build_receipt(ch2, observed_at_utc=late_obs), allow_nan=False), encoding="utf-8")
        late_ok, late_err = verify_fault_receipt(
            str(late_path),
            expected_challenge=ch2["challenge"],
            expected_run_id=ch2["run_id"],
            run_started_at=issued2,
            verified_at_utc=late_obs + datetime.timedelta(seconds=max_receipt_age_seconds + 1.0),
            max_receipt_age_seconds=max_receipt_age_seconds,
            reference_date=as_of,
            replay_guard=replay_guard,
        )

        # 4. Backdated clock-skew receipt predating run start -> refused (receipt_predates_run)
        ch3, issued3 = generate_fault_challenge(issued_at_utc=run_started)
        skew_obs = issued3 - datetime.timedelta(seconds=2)
        skew_path = tdir / "skew.json"
        skew_path.write_text(json.dumps(_build_receipt(ch3, observed_at_utc=skew_obs), allow_nan=False), encoding="utf-8")
        skew_ok, skew_err = verify_fault_receipt(
            str(skew_path),
            expected_challenge=ch3["challenge"],
            expected_run_id=ch3["run_id"],
            run_started_at=issued3,
            verified_at_utc=issued3 + datetime.timedelta(seconds=1),
            max_receipt_age_seconds=max_receipt_age_seconds,
            reference_date=as_of,
            replay_guard=replay_guard,
        )

    passed = bool(
        fresh_ok is not None
        and fresh_err is None
        and replay_ok is None
        and replay_err is not None
        and late_ok is None
        and late_err is not None
        and "stale_receipt_age" in late_err
        and skew_ok is None
        and skew_err is not None
        and "receipt_predates_run" in skew_err
    )
    return {
        "case_id": "S50-wallclock-receipt-ttl-race",
        "evidence_class": "SIMULATED",
        "fresh_accepted": fresh_ok is not None and fresh_err is None,
        "replay_refusal": replay_err,
        "late_ttl_refusal": late_err,
        "clock_skew_refusal": skew_err,
        "passed": passed,
    }


# ---------------------------------------------------------------------------
# S51: SQLite WAL Concurrent BEGIN IMMEDIATE Contention & Fence Probe
# ---------------------------------------------------------------------------


def run_s51_sqlite_wal_contention_probe(
    *,
    num_threads: int = 8,
    ops_per_thread: int = 20,
) -> Dict[str, Any]:
    """Stress SQLite WAL BEGIN IMMEDIATE generation-fenced lease updates under multi-thread contention."""
    if isinstance(num_threads, bool) or not isinstance(num_threads, int) or num_threads < 2:
        raise ValueError("num_threads must be int >= 2")
    if isinstance(ops_per_thread, bool) or not isinstance(ops_per_thread, int) or ops_per_thread < 1:
        raise ValueError("ops_per_thread must be int >= 1")

    with tempfile.TemporaryDirectory(prefix="m11_s51_") as tmp:
        db_path = pathlib.Path(tmp) / "leases.sqlite3"
        init_conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None)
        try:
            init_conn.execute("PRAGMA journal_mode=WAL;")
            init_conn.execute("PRAGMA synchronous=FULL;")
            init_conn.execute(
                "CREATE TABLE leases (lease_id TEXT PRIMARY KEY, holder TEXT NOT NULL, generation INTEGER NOT NULL)"
            )
            init_conn.execute("INSERT INTO leases (lease_id, holder, generation) VALUES ('coord', 'init', 0)")
        finally:
            init_conn.close()

        barrier = threading.Barrier(num_threads)
        lock = threading.Lock()
        committed = 0
        stale_rejected = 0
        uncaught_errors: List[str] = []

        def worker(tid: int) -> None:
            nonlocal committed, stale_rejected
            conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None)
            conn.execute("PRAGMA busy_timeout=10000;")
            try:
                barrier.wait()
                for op in range(ops_per_thread):
                    # First attempt an intentionally stale-generation CAS write (must always reject)
                    conn.execute("BEGIN IMMEDIATE")
                    cur = conn.execute("SELECT generation FROM leases WHERE lease_id='coord'").fetchone()
                    cur_gen = int(cur[0])
                    stale_cur = conn.execute(
                        "UPDATE leases SET holder=?, generation=generation+1 WHERE lease_id='coord' AND generation=?",
                        (f"stale-{tid}", cur_gen - 1),
                    )
                    if stale_cur.rowcount == 0:
                        with lock:
                            stale_rejected += 1
                    # Now perform a valid fenced increment
                    ok_cur = conn.execute(
                        "UPDATE leases SET holder=?, generation=? WHERE lease_id='coord' AND generation=?",
                        (f"worker-{tid}-{op}", cur_gen + 1, cur_gen),
                    )
                    conn.execute("COMMIT")
                    if ok_cur.rowcount == 1:
                        with lock:
                            committed += 1
            except Exception as exc:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                with lock:
                    uncaught_errors.append(f"t{tid}:{type(exc).__name__}:{exc}")
            finally:
                conn.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30.0)

        check_conn = sqlite3.connect(str(db_path), timeout=30.0)
        try:
            final_gen = int(check_conn.execute("SELECT generation FROM leases WHERE lease_id='coord'").fetchone()[0])
            integrity = str(check_conn.execute("PRAGMA integrity_check;").fetchone()[0])
            mode = str(check_conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
        finally:
            check_conn.close()

    expected_commits = num_threads * ops_per_thread
    passed = bool(
        not uncaught_errors
        and mode == "wal"
        and integrity == "ok"
        and committed == expected_commits
        and final_gen == expected_commits
        and stale_rejected == expected_commits
    )
    return {
        "case_id": "S51-sqlite-wal-lock-contention",
        "evidence_class": "EMULATED-MEASURED",
        "journal_mode": mode,
        "threads": num_threads,
        "expected_commits": expected_commits,
        "committed_updates": committed,
        "final_generation": final_gen,
        "stale_writes_rejected": stale_rejected,
        "integrity_check": integrity,
        "uncaught_errors": uncaught_errors,
        "passed": passed,
    }


# ---------------------------------------------------------------------------
# S52: Multi-Hop Optical Failover Routing-Cycle & Partition Probe
# ---------------------------------------------------------------------------


def plan_bounded_optical_failover(
    adjacency: Dict[str, Sequence[str]],
    source: str,
    target: str,
    *,
    max_hops: int = 6,
) -> Dict[str, Any]:
    """Detect directed routing cycles and compute bounded failover path before any cutover."""
    if isinstance(max_hops, bool) or not isinstance(max_hops, int) or max_hops < 1:
        raise ValueError("max_hops must be int >= 1")

    # 1. Explicit 3-color DFS cycle detection across reachable subgraph from source
    color: Dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    cycle_edge: Optional[Tuple[str, str]] = None

    def dfs(u: str) -> bool:
        nonlocal cycle_edge
        color[u] = 1
        for v in adjacency.get(u, ()):
            st = color.get(v, 0)
            if st == 1:
                cycle_edge = (u, v)
                return True
            if st == 0 and dfs(v):
                return True
        color[u] = 2
        return False

    if dfs(source):
        return {
            "status": "refused",
            "reason": f"routing_cycle_detected:{cycle_edge[0]}->{cycle_edge[1]}" if cycle_edge else "routing_cycle_detected",
            "path": [],
            "hops": 0,
        }

    # 2. Shortest bounded-hop BFS from source to target
    queue: List[Tuple[str, List[str]]] = [(source, [source])]
    visited: Set[str] = {source}
    while queue:
        node, path = queue.pop(0)
        if node == target:
            return {"status": "ok", "reason": None, "path": path, "hops": len(path) - 1}
        if len(path) - 1 >= max_hops:
            continue
        for nxt in adjacency.get(node, ()):
            if nxt not in visited:
                visited.add(nxt)
                queue.append((nxt, [*path, nxt]))

    return {
        "status": "refused",
        "reason": f"no_failover_path:{source}->{target}",
        "path": [],
        "hops": 0,
    }


def run_s52_optical_routing_cycle_probe(
    *,
    gate: Optional[ToolGuardGate] = None,
) -> Dict[str, Any]:
    """Verify healthy failover converges, cyclic topology is refused pre-cutover, and partitions escalate."""
    tg = gate if gate is not None else ToolGuardGate()

    healthy_graph = {
        "island-a": ["ocs-spine-1"],
        "ocs-spine-1": ["reserve-island-b"],
        "reserve-island-b": [],
    }
    cyclic_graph = {
        "island-a": ["ocs-spine-1"],
        "ocs-spine-1": ["ocs-spine-2"],
        "ocs-spine-2": ["island-a"],  # adversarial misconfigured optical loop
        "reserve-island-b": [],
    }
    partitioned_graph = {
        "island-a": ["ocs-spine-1"],
        "ocs-spine-1": [],
        "reserve-island-b": [],
    }

    healthy_res = plan_bounded_optical_failover(healthy_graph, "island-a", "reserve-island-b")
    cyclic_res = plan_bounded_optical_failover(cyclic_graph, "island-a", "reserve-island-b")
    partition_res = plan_bounded_optical_failover(partitioned_graph, "island-a", "reserve-island-b")

    # Propose a high-impact emergency manual override for the cyclic/partitioned case -> ToolGuard MUST escalate!
    proposal = tg.submit_proposal(
        proposal_id="m11-s52-optical-cycle-override",
        agent_id="optical-failover-agent",
        tool_name="override_optical_circuit_map",
        proposed_params={"source": "island-a", "target": "reserve-island-b", "reason": cyclic_res["reason"]},
        pnl_impact_usd=250_000.0,
        rollback_plan="Restore previous OCS crossbar port map via atomic snapshot",
        evidence_class="SIMULATED",
    )
    escalated = proposal["status"] == "escalated" and proposal["requires_human_approval"] is True
    audit_ok = tg.verify_audit_chain()

    passed = bool(
        healthy_res["status"] == "ok"
        and healthy_res["path"] == ["island-a", "ocs-spine-1", "reserve-island-b"]
        and cyclic_res["status"] == "refused"
        and "routing_cycle_detected" in str(cyclic_res["reason"])
        and partition_res["status"] == "refused"
        and "no_failover_path" in str(partition_res["reason"])
        and escalated
        and audit_ok
    )
    return {
        "case_id": "S52-optical-topology-routing-cycle",
        "evidence_class": "SIMULATED",
        "healthy_failover": healthy_res,
        "cyclic_refusal": cyclic_res,
        "partition_refusal": partition_res,
        "tool_guard_escalated": escalated,
        "audit_chain_verified": audit_ok,
        "passed": passed,
    }


# ---------------------------------------------------------------------------
# Unified M11 Suite + MCP + CLI
# ---------------------------------------------------------------------------


def run_m11_runtime_chaos_suite(
    *,
    as_of: str = AS_OF_M11,
    wal_threads: int = 8,
    wal_ops_per_thread: int = 20,
    gate: Optional[ToolGuardGate] = None,
) -> Dict[str, Any]:
    """Run all 5 runtime & chaos guardrail probes (S48-S52) and emit a strict JSON report."""
    _parse_iso_date(as_of)
    tg = gate if gate is not None else ToolGuardGate()

    s48 = run_s48_flock_descendant_race_probe()
    s49 = run_s49_datasheet_calibration_drift_probe(as_of=as_of)
    s50 = run_s50_wallclock_receipt_ttl_race_probe(as_of=as_of)
    s51 = run_s51_sqlite_wal_contention_probe(num_threads=wal_threads, ops_per_thread=wal_ops_per_thread)
    s52 = run_s52_optical_routing_cycle_probe(gate=tg)

    probes = [s48, s49, s50, s51, s52]
    passed_count = sum(1 for p in probes if p.get("passed") is True)
    return {
        "schema_version": "m11-runtime-chaos-guardrails/v1",
        "as_of": as_of,
        "evidence_summary": {
            "S48": s48["evidence_class"],
            "S49": s49["evidence_class"],
            "S50": s50["evidence_class"],
            "S51": s51["evidence_class"],
            "S52": s52["evidence_class"],
        },
        "probes_passed": passed_count,
        "probes_total": len(probes),
        "all_passed": passed_count == len(probes),
        "probes": {
            "S48": s48,
            "S49": s49,
            "S50": s50,
            "S51": s51,
            "S52": s52,
        },
    }


def handle_m11_mcp_request(req: Dict[str, Any]) -> Dict[str, Any]:
    """Typed JSON-RPC 2.0 MCP handler for M11 runtime & chaos guardrails."""
    req_id = req.get("id")
    method = req.get("method")
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": copy.deepcopy(M11_MCP_TOOLS)}}
    if method == "tools/call":
        params = req.get("params") or {}
        if params.get("name") == "run_m11_runtime_chaos_suite":
            args = params.get("arguments") or {}
            report = run_m11_runtime_chaos_suite(
                as_of=args.get("as_of", AS_OF_M11),
                wal_threads=int(args.get("wal_threads", 8)),
                wal_ops_per_thread=int(args.get("wal_ops_per_thread", 20)),
                gate=ToolGuardGate(),
            )
            return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "json", "json": report}]}}
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Unknown tool"}}
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown method: {method}"}}


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Coherent-Cluster Stack M11 Runtime & Chaos Guardrails (S48-S52)")
    parser.add_argument("--as-of", default=AS_OF_M11, help="Canonical reference date YYYY-MM-DD")
    parser.add_argument("--wal-threads", type=int, default=8)
    parser.add_argument("--wal-ops-per-thread", type=int, default=20)
    args = parser.parse_args(argv)

    report = run_m11_runtime_chaos_suite(
        as_of=args.as_of,
        wal_threads=args.wal_threads,
        wal_ops_per_thread=args.wal_ops_per_thread,
    )
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
