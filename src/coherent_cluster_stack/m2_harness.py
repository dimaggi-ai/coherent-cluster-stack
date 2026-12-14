"""M2 Docker Emulation Harness: 3-Clock Telemetry, Live FRR Fault Injection, J3/J4 and J8–J10.

Maintains three strictly distinct clocks:
- wall_clock_seconds     : real host/process monotonic elapsed seconds (always SIMULATED)
- emulated_time_seconds  : real container-observed FRR iproute2 link-flap command duration from a
                           verified per-run challenge-bound measurement receipt (None when absent)
- simulator_time_seconds : discrete-event simulated cluster recovery horizon (always SIMULATED)

Evidence class rules (4-F1, 4-F2, 4-F6):
- `--mode docker` NEVER earns EMULATED-MEASURED by itself, and offline mode NEVER accepts live receipts.
- EMULATED-MEASURED is emitted ONLY for the observed container link-flap command duration
  (`clocks.emulated_time_seconds` / `coherent_cluster_observed_fault_recovery_seconds`) backed by a
  single-use verified measurement receipt bound to:
  1. An unpredictable per-run 256-bit harness challenge echoed by the container,
  2. The exact harness `run_id`,
  3. Expected origin (`source`, `cluster_id`, `fault_action`, `evidence_class`, UP->DOWN->UP),
  4. Real UTC timestamp (`observed_at_utc`, consistent `as_of`) within the harness run window,
     non-future, and within bounded max age,
  5. The exact link-flap scope and fab0 route loss followed by restoration on fab1,
  6. A positive duration matching both monotonic readings within the age bound.
- Simulated 512-GPU cluster hot-swap cutover and 1800s recovery remain strictly SIMULATED on J4,
  Tool Guard audit records, and the overall M2 report.

Trust model & limits (see docker/README.md):
- The challenge-response file handshake prevents stale manual receipts, cross-run/in-process replay,
  and pre-challenge compose races in co-located Docker emulation, but is NOT hardware attestation
  (no TPM/TEE/mTLS identity). A privileged local host process with volume access can still forge
  responses during the active run window. Observed duration measures Linux dummy-interface command
  latency only, not physical switch BGP/RDMA convergence or GPU training recovery.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import hmac
import http.server
import json
import math
import os
import pathlib
import re
import secrets
import signal
import sys
import threading
import time
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

from coherent_cluster_stack.contracts import ToolGuardGate, _parse_iso_date
from coherent_cluster_stack.m2_planner_checks import run_planner_checks
from coherent_cluster_stack.pipeline import (
    build_j3_multisite_request,
    run_stack_pipeline,
)
from coherent_cluster_stack.planner import plan as stack_plan

RECEIPT_SCHEMA_VERSION = "measurement-receipt/v1"
CHALLENGE_SCHEMA_VERSION = "fault-challenge/v1"
EXPECTED_FAULT_SOURCE = "frr-fabric (quay.io/frrouting/frr:10.7.1 iproute2 link-down fault injection)"
EXPECTED_CLUSTER_ID = "island-a"
EXPECTED_FAULT_ACTION = "ip link set fab0 down -> hot-swap fab1 up"
EXPECTED_RECEIPT_EVIDENCE_CLASS = "EMULATED-MEASURED"
EXPECTED_MEASUREMENT_SCOPE = "observed_link_flap_command_duration_only"
DEFAULT_MAX_RECEIPT_AGE_SECONDS = 120.0
MAX_RECEIPT_BYTES = 65536

_CHALLENGE_RE = re.compile(r"^[0-9a-f]{32,128}$")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$")
_UTC_TIMESTAMP_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,6}))?(Z|\+00:00)$"
)


class ReceiptReplayGuard:
    """Thread-safe single-use tracker rejecting replayed challenges, run IDs, or receipt digests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._challenges: set[str] = set()
        self._run_ids: set[str] = set()
        self._digests: set[str] = set()

    def check_and_consume(self, challenge: str, run_id: str, receipt_digest: str) -> Optional[str]:
        with self._lock:
            if challenge in self._challenges:
                return "replayed_receipt_challenge"
            if run_id in self._run_ids:
                return "replayed_receipt_run_id"
            if receipt_digest in self._digests:
                return "replayed_receipt_digest"
            self._challenges.add(challenge)
            self._run_ids.add(run_id)
            self._digests.add(receipt_digest)
            return None


_DEFAULT_REPLAY_GUARD = ReceiptReplayGuard()


def _is_utc_datetime(dt: Any) -> bool:
    return isinstance(dt, datetime.datetime) and dt.tzinfo is not None and dt.utcoffset() == datetime.timedelta(0)


def _parse_utc_timestamp(val: Any) -> Optional[Tuple[datetime.datetime, bool]]:
    """Parse a strict ISO-8601 UTC timestamp string; returns (utc_datetime, has_subsecond)."""
    if not isinstance(val, str):
        return None
    m = _UTC_TIMESTAMP_RE.match(val)
    if not m:
        return None
    year, month, day, hour, minute, second = (int(m.group(i)) for i in range(1, 7))
    frac = m.group(7)
    has_subsecond = frac is not None
    microsecond = int(frac.ljust(6, "0")) if frac is not None else 0
    try:
        dt = datetime.datetime(
            year, month, day, hour, minute, second, microsecond, tzinfo=datetime.timezone.utc
        )
    except ValueError:
        return None
    return (dt, has_subsecond)


def _reject_nonfinite_constant(token: str) -> Any:
    raise ValueError(f"nonfinite_json_constant:{token}")


def _no_duplicate_keys_hook(pairs: Sequence[Tuple[str, Any]]) -> Dict[str, Any]:
    obj: Dict[str, Any] = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError(f"duplicate_json_key:{k}")
        obj[k] = v
    return obj


def _contains_nonfinite_number(obj: Any) -> bool:
    if isinstance(obj, float):
        return not math.isfinite(obj)
    if isinstance(obj, dict):
        return any(_contains_nonfinite_number(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_contains_nonfinite_number(v) for v in obj)
    return False


def _escape_prom_label(val: str) -> str:
    return val.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def generate_fault_challenge(
    cluster_id: str = EXPECTED_CLUSTER_ID,
    issued_at_utc: Optional[datetime.datetime] = None,
) -> Tuple[Dict[str, str], datetime.datetime]:
    """Generate an unpredictable per-run challenge bound to a fresh run_id and real UTC timestamp."""
    if not isinstance(cluster_id, str) or not _RUN_ID_RE.match(cluster_id):
        raise ValueError(f"Invalid cluster_id for challenge: {cluster_id!r}")
    now_utc = issued_at_utc if issued_at_utc is not None else datetime.datetime.now(datetime.timezone.utc)
    if not _is_utc_datetime(now_utc):
        raise ValueError("issued_at_utc must be timezone-aware UTC")
    challenge = secrets.token_hex(32)
    run_id = f"m2-j4-{now_utc.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(8)}"
    payload = {
        "schema_version": CHALLENGE_SCHEMA_VERSION,
        "challenge": challenge,
        "run_id": run_id,
        "cluster_id": cluster_id,
        "issued_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    return (payload, now_utc)


def _write_challenge_atomically(challenge_path: str, challenge_doc: Dict[str, str]) -> pathlib.Path:
    p = pathlib.Path(challenge_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.parent / f".{p.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    content = json.dumps(challenge_doc, indent=2, sort_keys=True) + "\n"
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, p)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return p


def verify_fault_receipt(
    receipt_path: Optional[str],
    *,
    expected_challenge: Optional[str],
    expected_run_id: Optional[str],
    run_started_at: Optional[datetime.datetime],
    verified_at_utc: Optional[datetime.datetime] = None,
    max_receipt_age_seconds: float = DEFAULT_MAX_RECEIPT_AGE_SECONDS,
    expected_source: str = EXPECTED_FAULT_SOURCE,
    expected_cluster_id: str = EXPECTED_CLUSTER_ID,
    expected_fault_action: str = EXPECTED_FAULT_ACTION,
    reference_date: Optional[str] = None,
    replay_guard: Optional[ReceiptReplayGuard] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Independently verify a container-emitted J4 link-flap measurement receipt (4-F1, 4-F2, 4-F6)."""
    if not receipt_path:
        return (None, "no_fault_receipt_path")

    if not isinstance(expected_challenge, str) or not _CHALLENGE_RE.match(expected_challenge):
        return (None, "missing_or_invalid_expected_challenge")
    if not isinstance(expected_run_id, str) or not _RUN_ID_RE.match(expected_run_id):
        return (None, "missing_or_invalid_expected_run_id")
    if not isinstance(expected_source, str) or not expected_source.strip():
        return (None, "invalid_expected_source")
    if not isinstance(expected_cluster_id, str) or not expected_cluster_id.strip():
        return (None, "invalid_expected_cluster_id")
    if not isinstance(expected_fault_action, str) or not expected_fault_action.strip():
        return (None, "invalid_expected_fault_action")
    if (
        isinstance(max_receipt_age_seconds, bool)
        or not isinstance(max_receipt_age_seconds, (int, float))
        or not math.isfinite(max_receipt_age_seconds)
        or max_receipt_age_seconds <= 0.0
    ):
        return (None, f"invalid_max_receipt_age_seconds:{max_receipt_age_seconds!r}")
    if not _is_utc_datetime(run_started_at):
        return (None, "missing_or_invalid_run_started_at")
    now_utc = verified_at_utc if verified_at_utc is not None else datetime.datetime.now(datetime.timezone.utc)
    if not _is_utc_datetime(now_utc):
        return (None, "invalid_verified_at_utc")
    if now_utc < run_started_at:
        return (None, "invalid_run_time_window")

    ref_dt: Optional[datetime.date] = None
    if reference_date is not None:
        ref_dt = _parse_iso_date(reference_date)
        if ref_dt is None:
            return (None, f"invalid_reference_date:{reference_date!r}")

    p = pathlib.Path(receipt_path)
    if p.is_symlink():
        return (None, f"fault_receipt_symlink_refused:{receipt_path}")
    if not p.is_file():
        return (None, f"fault_receipt_missing:{receipt_path}")
    try:
        st = p.stat()
    except OSError as exc:
        return (None, f"fault_receipt_unreadable:{exc}")
    if st.st_size == 0:
        return (None, "fault_receipt_empty")
    if st.st_size > MAX_RECEIPT_BYTES:
        return (None, f"fault_receipt_too_large:{st.st_size}")

    try:
        raw_text = p.read_text(encoding="utf-8")
        doc = json.loads(
            raw_text,
            parse_constant=_reject_nonfinite_constant,
            object_pairs_hook=_no_duplicate_keys_hook,
        )
    except ValueError as exc:
        msg = str(exc)
        if msg.startswith("nonfinite_json_constant:"):
            return (None, f"nonfinite_receipt_value:{msg}")
        if msg.startswith("duplicate_json_key:"):
            return (None, f"malformed_receipt_json:{msg}")
        return (None, f"fault_receipt_unreadable:{exc}")
    except Exception as exc:
        return (None, f"fault_receipt_unreadable:{exc}")

    if not isinstance(doc, dict):
        return (None, "fault_receipt_not_object")
    if _contains_nonfinite_number(doc):
        return (None, "nonfinite_receipt_value")
    if doc.get("schema_version") != RECEIPT_SCHEMA_VERSION:
        return (None, f"unexpected_receipt_schema:{doc.get('schema_version')!r}")
    if doc.get("evidence_class") != EXPECTED_RECEIPT_EVIDENCE_CLASS:
        return (None, f"unexpected_receipt_evidence_class:{doc.get('evidence_class')!r}")

    for req_str in ("source", "cluster_id", "run_id", "challenge", "fault_action", "as_of", "observed_at_utc"):
        val = doc.get(req_str)
        if not isinstance(val, str) or not val.strip():
            return (None, f"missing_receipt_field:{req_str}")

    if doc["source"] != expected_source:
        return (None, f"unexpected_receipt_source:{doc['source']!r}")
    if doc["cluster_id"] != expected_cluster_id:
        return (None, f"unexpected_receipt_cluster_id:{doc['cluster_id']!r}")
    if doc["fault_action"] != expected_fault_action:
        return (None, f"unexpected_receipt_fault_action:{doc['fault_action']!r}")

    if not _RUN_ID_RE.match(doc["run_id"]):
        return (None, f"invalid_receipt_run_id:{doc['run_id']!r}")
    if not hmac.compare_digest(doc["run_id"], expected_run_id):
        return (None, "receipt_run_id_mismatch")

    if not _CHALLENGE_RE.match(doc["challenge"]):
        return (None, "invalid_receipt_challenge")
    if not hmac.compare_digest(doc["challenge"], expected_challenge):
        return (None, "receipt_challenge_mismatch")

    parsed_ts = _parse_utc_timestamp(doc["observed_at_utc"])
    if parsed_ts is None:
        return (None, f"invalid_receipt_observed_at_utc:{doc['observed_at_utc']!r}")
    observed_at_utc, has_subsecond = parsed_ts

    rec_dt = _parse_iso_date(doc["as_of"])
    if rec_dt is None:
        return (None, f"invalid_receipt_as_of:{doc['as_of']!r}")
    if rec_dt != observed_at_utc.date():
        return (None, f"receipt_as_of_timestamp_mismatch:{doc['as_of']}!={observed_at_utc.date().isoformat()}")
    if ref_dt is not None and rec_dt > ref_dt:
        return (None, f"future_receipt_as_of:{doc['as_of']}")
    if observed_at_utc > now_utc:
        return (None, f"future_receipt_timestamp:{doc['observed_at_utc']}")

    # Shell second-resolution timestamps (`date -u +%Y-%m-%dT%H:%M:%SZ`) truncate subseconds;
    # floor the run-start lower bound only for whole-second receipts while forbidding earlier seconds.
    effective_run_start = run_started_at if has_subsecond else run_started_at.replace(microsecond=0)
    if observed_at_utc < effective_run_start:
        return (None, f"receipt_predates_run:{doc['observed_at_utc']}")

    age_seconds = (now_utc - observed_at_utc).total_seconds()
    if age_seconds > float(max_receipt_age_seconds):
        return (None, f"stale_receipt_age:{age_seconds:.3f}s>{max_receipt_age_seconds}s")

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

    if doc.get("measurement_scope") != EXPECTED_MEASUREMENT_SCOPE:
        return (None, "unexpected_measurement_scope")
    routes = (doc.get("observed_route_before"), doc.get("observed_route_fault"), doc.get("observed_route_recovered"))
    if routes != ("present:fab0", "absent", "present:fab1"):
        return (None, "invalid_observed_route_transition")

    dur = doc.get("observed_duration_seconds")
    if type(dur) not in (int, float) or dur <= 0 or (isinstance(dur, float) and not math.isfinite(dur)):
        return (None, f"invalid_observed_duration_seconds:{dur!r}")
    if dur > max_receipt_age_seconds:
        return (None, f"observed_duration_exceeds_age_bound:{dur!r}>{max_receipt_age_seconds}")

    # Older receipts could contain a fixed 1 ms fallback even when the clock
    # never advanced. Require the original ticks, including for a real 1 ms run.
    if doc.get("measurement_clock") != "time.monotonic_ns":
        return (None, "unexpected_measurement_clock")
    start_ns, end_ns = doc.get("observed_start_ns"), doc.get("observed_end_ns")
    if type(start_ns) is not int or type(end_ns) is not int or not 0 <= start_ns < end_ns < 2**63:
        return (None, "invalid_monotonic_interval")
    if dur != (end_ns - start_ns) / 1_000_000_000:
        return (None, "observed_duration_mismatch")

    guard = replay_guard if replay_guard is not None else _DEFAULT_REPLAY_GUARD
    canonical_receipt = json.dumps(doc, sort_keys=True, separators=(",", ":"), allow_nan=False)
    receipt_digest = hashlib.sha256(canonical_receipt.encode("utf-8")).hexdigest()
    replay_err = guard.check_and_consume(doc["challenge"], doc["run_id"], receipt_digest)
    if replay_err is not None:
        return (None, replay_err)

    return (doc, None)


def _wait_for_receipt(
    receipt_path: Optional[str],
    wait_seconds: int,
    expected_run_id: Optional[str] = None,
    expected_challenge: Optional[str] = None,
) -> None:
    if not receipt_path or wait_seconds <= 0:
        return
    p = pathlib.Path(receipt_path)
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        try:
            ready = p.is_file() and not p.is_symlink() and p.stat().st_size > 0
        except OSError:
            ready = False
        if ready:
            if expected_run_id is None and expected_challenge is None:
                return
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                doc = None
            if isinstance(doc, dict):
                run_ok = expected_run_id is None or doc.get("run_id") == expected_run_id
                chal_ok = expected_challenge is None or doc.get("challenge") == expected_challenge
                if run_ok and chal_ok:
                    return
        time.sleep(0.1)


def run_m2_journeys(
    mode: str = "offline",
    fault_receipt_path: Optional[str] = None,
    challenge_path: Optional[str] = None,
    wait_receipt_seconds: int = 0,
    require_live_fault: bool = False,
    reference_date: Optional[str] = None,
    max_receipt_age_seconds: float = DEFAULT_MAX_RECEIPT_AGE_SECONDS,
    expected_source: str = EXPECTED_FAULT_SOURCE,
    expected_cluster_id: str = EXPECTED_CLUSTER_ID,
    expected_fault_action: str = EXPECTED_FAULT_ACTION,
    replay_guard: Optional[ReceiptReplayGuard] = None,
    on_challenge_ready: Optional[Callable[[Dict[str, str]], None]] = None,
) -> Dict[str, Any]:
    """Run multi-site refusal, reserve recovery and the three v1.1 planning journeys."""
    t_wall_start = time.monotonic()
    challenge_doc, run_started_at = generate_fault_challenge(cluster_id=expected_cluster_id)
    run_id = challenge_doc["run_id"]
    challenge = challenge_doc["challenge"]

    if mode == "docker":
        if challenge_path:
            _write_challenge_atomically(challenge_path, challenge_doc)
        if on_challenge_ready is not None:
            on_challenge_ready(dict(challenge_doc))
        _wait_for_receipt(
            fault_receipt_path,
            wait_receipt_seconds,
            expected_run_id=run_id,
            expected_challenge=challenge,
        )

    # J3: Multi-site inventory refused as one fabric (always SIMULATED)
    j3_report = run_stack_pipeline(build_j3_multisite_request())

    # J4: Synchronous 512-GPU training with 8-GPU warm reserve + Tool Guard cutover (always SIMULATED)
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

    # Independently verify live FRR container fault-injection receipt (4-F1, 4-F2, 4-F6)
    if mode != "docker":
        verified_receipt = None
        receipt_err = "no_fault_receipt_path" if not fault_receipt_path else "offline_mode_disallows_live_receipt"
    else:
        verified_receipt, receipt_err = verify_fault_receipt(
            fault_receipt_path,
            expected_challenge=challenge,
            expected_run_id=run_id,
            run_started_at=run_started_at,
            verified_at_utc=datetime.datetime.now(datetime.timezone.utc),
            max_receipt_age_seconds=max_receipt_age_seconds,
            expected_source=expected_source,
            expected_cluster_id=expected_cluster_id,
            expected_fault_action=expected_fault_action,
            reference_date=reference_date,
            replay_guard=replay_guard,
        )
    live_fault_observed = verified_receipt is not None
    # ONLY observed link-flap command duration may carry EMULATED-MEASURED (4-F6)
    observed_link_flap_ev_class = "EMULATED-MEASURED" if live_fault_observed else "SIMULATED"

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
        evidence_class="SIMULATED",
        verifier=lambda res: bool(res and res.get("cutover_succeeded") is True),
    )

    planning = run_planner_checks(stack_plan)
    wall_s = time.monotonic() - t_wall_start
    emulated_s = verified_receipt["observed_duration_seconds"] if verified_receipt else None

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
        "run_id": run_id,
        "run_started_at_utc": run_started_at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "challenge_sha256": hashlib.sha256(challenge.encode("utf-8")).hexdigest(),
        # Whole report remains SIMULATED; only clocks.emulated_time_* carries EMULATED-MEASURED (4-F6).
        "evidence_class": "SIMULATED",
        "clocks": {
            "wall_clock_seconds": round(wall_s, 6),
            "wall_clock_evidence_class": "SIMULATED",
            "emulated_time_seconds": emulated_s,
            "emulated_time_evidence_class": observed_link_flap_ev_class,
            "emulated_time_scope": EXPECTED_MEASUREMENT_SCOPE,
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
                "evidence_class": "SIMULATED",
                "fault_injection_observed": live_fault_observed,
                "require_live_fault": require_live_fault,
                "reserve_allocated": reserve_accels,
                "cutover": cutover,
                "audit_evidence_class": audit_rec["evidence_class"],
                "audit_event_hash": audit_rec["event_hash"],
            },
            **planning,
        },
        "all_passed": j3_passed and j4_passed and all(
            planning.get(journey, {}).get("passed") is True for journey in ("J8", "J9", "J10")
        ),
    }


def format_prometheus_metrics(report: Dict[str, Any]) -> str:
    """Emit Prometheus text-exposition metrics with strictly source-derived evidence_class labels."""
    journey_metrics = []
    for name, result in report["journeys"].items():
        evidence = _escape_prom_label(str(result["evidence_class"]))
        passed = int(result["passed"] is True)
        journey_metrics.append(
            f'coherent_cluster_journey_pass{{journey="{_escape_prom_label(name)}",evidence_class="{evidence}"}} {passed}'
        )
    sim_rec_s = report["clocks"]["simulator_time_seconds"]
    wall_s = report["clocks"]["wall_clock_seconds"]

    lines = [
        "# HELP coherent_cluster_journey_pass 1 if journey passed, 0 otherwise",
        "# TYPE coherent_cluster_journey_pass gauge",
        *journey_metrics,
        "# HELP coherent_cluster_simulated_recovery_seconds Simulated cluster hot-swap recovery horizon (always SIMULATED)",
        "# TYPE coherent_cluster_simulated_recovery_seconds gauge",
        f'coherent_cluster_simulated_recovery_seconds{{journey="J4",evidence_class="SIMULATED"}} {sim_rec_s}',
        "# HELP coherent_cluster_wall_clock_seconds Harness process wall-clock duration",
        "# TYPE coherent_cluster_wall_clock_seconds gauge",
        f'coherent_cluster_wall_clock_seconds{{evidence_class="SIMULATED"}} {wall_s}',
    ]
    receipt = report.get("measurement_receipt")
    if (
        isinstance(receipt, dict)
        and report["clocks"].get("emulated_time_seconds") is not None
        and report["clocks"].get("emulated_time_evidence_class") == "EMULATED-MEASURED"
    ):
        obs_s = report["clocks"]["emulated_time_seconds"]
        run_id = _escape_prom_label(str(receipt["run_id"]))
        lines.extend([
            "# HELP coherent_cluster_observed_fault_recovery_seconds Container-observed FRR link-flap command duration (EMULATED-MEASURED; does not measure simulated 512-GPU recovery)",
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
    try:
        time.sleep(max(1, seconds))
    finally:
        server.shutdown()
        server.server_close()


def _cleanup_challenge_file(challenge_path: Optional[str]) -> None:
    if not challenge_path:
        return
    try:
        pathlib.Path(challenge_path).unlink(missing_ok=True)
    except OSError:
        return


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Coherent-Cluster Stack M2 Docker Harness")
    parser.add_argument("--mode", choices=["offline", "docker"], default="offline")
    parser.add_argument(
        "--challenge-file",
        default=None,
        help="Path where the harness atomically writes its per-run challenge JSON for the FRR container",
    )
    parser.add_argument("--fault-receipt", default=None, help="Path to FRR J4 fault-injection measurement receipt JSON")
    parser.add_argument("--wait-receipt-seconds", type=int, default=0)
    parser.add_argument(
        "--max-receipt-age-seconds",
        type=float,
        default=DEFAULT_MAX_RECEIPT_AGE_SECONDS,
        help="Maximum permitted age in seconds for a verified FRR receipt",
    )
    parser.add_argument("--require-live-fault", action="store_true")
    parser.add_argument("--serve-seconds", type=int, default=0)
    parser.add_argument("--port", type=int, default=9400)
    args = parser.parse_args(argv)

    prev_sigterm = None
    installed_sigterm = False
    if args.mode == "docker" and args.challenge_file and threading.current_thread() is threading.main_thread():
        def _handle_sigterm(signum: int, frame: Any) -> None:
            raise SystemExit(143)

        prev_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _handle_sigterm)
        installed_sigterm = True

    try:
        report = run_m2_journeys(
            mode=args.mode,
            fault_receipt_path=args.fault_receipt,
            challenge_path=args.challenge_file,
            wait_receipt_seconds=args.wait_receipt_seconds,
            require_live_fault=args.require_live_fault,
            max_receipt_age_seconds=args.max_receipt_age_seconds,
        )
        print(json.dumps(report, indent=2))
        if args.serve_seconds > 0:
            _serve_metrics_temporarily(format_prometheus_metrics(report), args.port, args.serve_seconds)
        return 0 if report["all_passed"] else 1
    finally:
        if args.mode == "docker" and args.challenge_file:
            _cleanup_challenge_file(args.challenge_file)
        if installed_sigterm:
            signal.signal(signal.SIGTERM, prev_sigterm)


if __name__ == "__main__":
    sys.exit(main())
