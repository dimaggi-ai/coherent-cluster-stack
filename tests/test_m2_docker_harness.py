"""M2 tests: 3-clock telemetry, 4-F1 receipt-gated EMULATED-MEASURED, 4-F2 live fault, 4-F3 Tool Guard, 4-F5 BOM, 4-F6 challenge binding."""

from __future__ import annotations

import contextlib
import datetime
import io
import json
import os
import pathlib
import runpy
import sys
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from typing import Any, Dict, Optional

from coherent_cluster_stack.contracts import ToolGuardGate
from coherent_cluster_stack.m2_harness import (
    EXPECTED_CLUSTER_ID,
    EXPECTED_FAULT_ACTION,
    EXPECTED_FAULT_SOURCE,
    ReceiptReplayGuard,
    format_prometheus_metrics,
    generate_fault_challenge,
    main as m2_main,
    run_m2_journeys,
    verify_fault_receipt,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _build_receipt(
    *,
    challenge: str,
    run_id: str,
    observed_at_utc: str,
    as_of: Optional[str] = None,
    source: str = EXPECTED_FAULT_SOURCE,
    cluster_id: str = EXPECTED_CLUSTER_ID,
    fault_action: str = EXPECTED_FAULT_ACTION,
    evidence_class: str = "EMULATED-MEASURED",
    observed_duration_seconds: Any = 0.0421,
    state_before: str = "UP",
    state_fault: str = "DOWN",
    state_recovered: str = "UP",
    schema_version: str = "measurement-receipt/v1",
) -> Dict[str, Any]:
    return {
        "schema_version": schema_version,
        "source": source,
        "as_of": as_of if as_of is not None else observed_at_utc[:10],
        "observed_at_utc": observed_at_utc,
        "cluster_id": cluster_id,
        "run_id": run_id,
        "challenge": challenge,
        "evidence_class": evidence_class,
        "measurement_scope": "observed_link_flap_command_duration_only",
        "fault_action": fault_action,
        "observed_state_before": state_before,
        "observed_state_fault": state_fault,
        "observed_state_recovered": state_recovered,
        "observed_route_before": "present:fab0",
        "observed_route_fault": "absent",
        "observed_route_recovered": "present:fab1",
        "measurement_clock": "time.monotonic_ns",
        "observed_start_ns": 1_000_000_000,
        "observed_end_ns": 1_042_100_000,
        "observed_duration_seconds": observed_duration_seconds,
    }


def _write_json_atomic(path: pathlib.Path, doc: Dict[str, Any]) -> None:
    tmp = path.parent / f".{path.name}.tmp"
    tmp.write_text(json.dumps(doc), encoding="utf-8")
    os.replace(tmp, path)


class TestM2DockerHarness(unittest.TestCase):
    def test_4f5_m2_bom_pins_are_valid_and_mark_exercise_status(self) -> None:
        bom = json.loads((REPO_ROOT / "bom" / "m2-docker.lock.json").read_text(encoding="utf-8"))
        self.assertEqual(bom["schema_version"], "m2-bom/v1")
        by_name = {c["name"]: c for c in bom["components"]}
        for required in ("kind", "kwok", "kueue", "frr", "prometheus"):
            self.assertIn(required, by_name)
        exercised = {n for n, c in by_name.items() if c.get("exercise_status") == "exercised"}
        not_exercised = {n for n, c in by_name.items() if c.get("exercise_status") == "identity-pinned, not exercised"}
        self.assertEqual(exercised, {"frr", "prometheus"})
        self.assertEqual(len(not_exercised), 8)
        self.assertIn("dummy", by_name["frr"]["role"])
        self.assertNotIn("BGP/ECMP routing", by_name["frr"]["role"])
        for comp in bom["components"]:
            self.assertTrue(comp["commit"])
            self.assertTrue(comp["license"])

    def test_m2_j3_j4_and_three_clocks_offline(self) -> None:
        report = run_m2_journeys(mode="offline")
        self.assertTrue(report["all_passed"])
        self.assertEqual(report["evidence_class"], "SIMULATED")
        self.assertTrue(report["journeys"]["J3"]["passed"])
        self.assertEqual(report["journeys"]["J3"]["evidence_class"], "SIMULATED")
        self.assertTrue(report["journeys"]["J4"]["passed"])
        self.assertEqual(report["journeys"]["J4"]["evidence_class"], "SIMULATED")
        self.assertEqual(report["journeys"]["J4"]["audit_evidence_class"], "SIMULATED")
        self.assertFalse(report["journeys"]["J4"]["fault_injection_observed"])
        clocks = report["clocks"]
        self.assertGreaterEqual(clocks["wall_clock_seconds"], 0.0)
        self.assertEqual(clocks["wall_clock_evidence_class"], "SIMULATED")
        self.assertIsNone(clocks["emulated_time_seconds"])
        self.assertEqual(clocks["emulated_time_evidence_class"], "SIMULATED")
        self.assertEqual(clocks["simulator_time_seconds"], 1800.0)
        self.assertEqual(clocks["simulator_time_evidence_class"], "SIMULATED")

        # Offline CLI path remains intact for CI (`make m2-demo`)
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = m2_main(["--mode", "offline"])
        self.assertEqual(rc, 0)
        cli_report = json.loads(stdout.getvalue())
        self.assertTrue(cli_report["all_passed"])
        self.assertEqual(cli_report["evidence_class"], "SIMULATED")

    def test_4f1_docker_flag_alone_never_earns_emulated_measured(self) -> None:
        """4-F1 regression: --mode docker without a live verified receipt MUST stay SIMULATED."""
        report = run_m2_journeys(mode="docker")
        self.assertEqual(report["evidence_class"], "SIMULATED")
        self.assertEqual(report["journeys"]["J4"]["evidence_class"], "SIMULATED")
        self.assertEqual(report["clocks"]["emulated_time_evidence_class"], "SIMULATED")
        self.assertIsNone(report["measurement_receipt"])
        self.assertIsNone(report["clocks"]["emulated_time_seconds"])
        prom = format_prometheus_metrics(report)
        self.assertNotIn('evidence_class="EMULATED-MEASURED"', prom)
        self.assertIn('coherent_cluster_simulated_recovery_seconds{journey="J4",evidence_class="SIMULATED"} 1800.0', prom)

    def test_4f1_4f2_4f6_challenge_bound_receipt_scopes_emulated_measured_to_link_flap_only(self) -> None:
        """4-F1, 4-F2 & 4-F6: live challenge-echo receipt earns EMULATED-MEASURED ONLY on link-flap duration."""
        failed_report = run_m2_journeys(mode="docker", require_live_fault=True)
        self.assertFalse(failed_report["journeys"]["J4"]["passed"])
        self.assertFalse(failed_report["all_passed"])

        with tempfile.TemporaryDirectory() as tmp:
            challenge_path = pathlib.Path(tmp) / "frr_j4_challenge.json"
            receipt_path = pathlib.Path(tmp) / "frr_j4_fault_receipt.json"
            observed_challenge: Dict[str, Any] = {}

            def _emulated_frr_container() -> None:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if challenge_path.is_file() and challenge_path.stat().st_size > 0:
                        chal_doc = json.loads(challenge_path.read_text(encoding="utf-8"))
                        observed_challenge.update(chal_doc)
                        time.sleep(0.05)  # Allow the synthetic 42.1 ms interval to elapse.
                        now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                        receipt = _build_receipt(
                            challenge=chal_doc["challenge"],
                            run_id=chal_doc["run_id"],
                            cluster_id=chal_doc["cluster_id"],
                            observed_at_utc=now_utc,
                            observed_duration_seconds=0.0421,
                        )
                        _write_json_atomic(receipt_path, receipt)
                        return
                    time.sleep(0.02)

            worker = threading.Thread(target=_emulated_frr_container, daemon=True)
            worker.start()
            ok_report = run_m2_journeys(
                mode="docker",
                challenge_path=str(challenge_path),
                fault_receipt_path=str(receipt_path),
                wait_receipt_seconds=5,
                require_live_fault=True,
                replay_guard=ReceiptReplayGuard(),
            )
            worker.join(timeout=5.0)

            self.assertTrue(ok_report["all_passed"], ok_report["measurement_receipt_status"])
            self.assertEqual(ok_report["measurement_receipt_status"], "verified")
            self.assertIsNotNone(ok_report["measurement_receipt"])
            self.assertEqual(ok_report["measurement_receipt"]["challenge"], observed_challenge["challenge"])
            self.assertEqual(ok_report["measurement_receipt"]["run_id"], ok_report["run_id"])

            # 4-F6: ONLY observed link-flap command duration carries EMULATED-MEASURED.
            self.assertEqual(ok_report["clocks"]["emulated_time_seconds"], 0.0421)
            self.assertEqual(ok_report["clocks"]["emulated_time_evidence_class"], "EMULATED-MEASURED")
            self.assertEqual(ok_report["clocks"]["emulated_time_scope"], "observed_link_flap_command_duration_only")

            # Simulated recovery remains strictly SIMULATED on J4, Tool Guard audit, and whole report.
            self.assertEqual(ok_report["evidence_class"], "SIMULATED")
            self.assertEqual(ok_report["journeys"]["J3"]["evidence_class"], "SIMULATED")
            self.assertEqual(ok_report["journeys"]["J4"]["evidence_class"], "SIMULATED")
            self.assertEqual(ok_report["journeys"]["J4"]["cutover"]["simulated_recovery_evidence_class"], "SIMULATED")
            self.assertEqual(ok_report["journeys"]["J4"]["audit_evidence_class"], "SIMULATED")
            self.assertEqual(ok_report["clocks"]["simulator_time_evidence_class"], "SIMULATED")
            self.assertEqual(ok_report["clocks"]["wall_clock_evidence_class"], "SIMULATED")

            prom = format_prometheus_metrics(ok_report)
            run_id = ok_report["run_id"]
            self.assertIn(
                f'coherent_cluster_observed_fault_recovery_seconds{{journey="J4",evidence_class="EMULATED-MEASURED",run_id="{run_id}"}} 0.0421',
                prom,
            )
            self.assertIn(
                'coherent_cluster_simulated_recovery_seconds{journey="J4",evidence_class="SIMULATED"} 1800.0',
                prom,
            )
            self.assertIn('coherent_cluster_journey_pass{journey="J4",evidence_class="SIMULATED"} 1', prom)
            emulated_metric_lines = [
                line for line in prom.splitlines()
                if not line.startswith("#") and 'evidence_class="EMULATED-MEASURED"' in line
            ]
            self.assertEqual(len(emulated_metric_lines), 1)
            self.assertTrue(emulated_metric_lines[0].startswith("coherent_cluster_observed_fault_recovery_seconds{"))

    def test_4f6_rejects_stale_manual_receipt_2026_01_01_and_age_expired_receipts(self) -> None:
        """4-F6 regression: stale manual receipt dated 2026-01-01 MUST NOT earn EMULATED-MEASURED."""
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Legacy stale manual receipt dated 2026-01-01 (no challenge, no observed_at_utc)
            manual_path = pathlib.Path(tmp) / "manual_2026_01_01.json"
            manual_path.write_text(
                json.dumps({
                    "schema_version": "measurement-receipt/v1",
                    "source": EXPECTED_FAULT_SOURCE,
                    "as_of": "2026-01-01",
                    "cluster_id": "island-a",
                    "run_id": "manual-stale-run",
                    "evidence_class": "EMULATED-MEASURED",
                    "observed_state_before": "UP",
                    "observed_state_fault": "DOWN",
                    "observed_state_recovered": "UP",
                    "observed_duration_seconds": 0.0421,
                }),
                encoding="utf-8",
            )
            report = run_m2_journeys(
                mode="docker",
                fault_receipt_path=str(manual_path),
                require_live_fault=True,
                replay_guard=ReceiptReplayGuard(),
            )
            self.assertFalse(report["all_passed"])
            self.assertFalse(report["journeys"]["J4"]["passed"])
            self.assertFalse(report["journeys"]["J4"]["fault_injection_observed"])
            self.assertIsNone(report["measurement_receipt"])
            self.assertIsNone(report["clocks"]["emulated_time_seconds"])
            self.assertEqual(report["clocks"]["emulated_time_evidence_class"], "SIMULATED")
            self.assertEqual(report["evidence_class"], "SIMULATED")
            self.assertNotIn("EMULATED-MEASURED", format_prometheus_metrics(report))

            # 2. Stale 2026-01-01 receipt even if it echoes the exact live challenge & run_id
            stale_echo_path = pathlib.Path(tmp) / "stale_echo_2026_01_01.json"

            def _write_stale_echo(chal_doc: Dict[str, str]) -> None:
                _write_json_atomic(
                    stale_echo_path,
                    _build_receipt(
                        challenge=chal_doc["challenge"],
                        run_id=chal_doc["run_id"],
                        observed_at_utc="2026-01-01T00:00:00Z",
                        as_of="2026-01-01",
                    ),
                )

            stale_report = run_m2_journeys(
                mode="docker",
                fault_receipt_path=str(stale_echo_path),
                require_live_fault=True,
                on_challenge_ready=_write_stale_echo,
                replay_guard=ReceiptReplayGuard(),
            )
            self.assertFalse(stale_report["all_passed"])
            self.assertIn("receipt_predates_run", stale_report["measurement_receipt_status"])
            self.assertNotIn("EMULATED-MEASURED", format_prometheus_metrics(stale_report))

            # 3. Age-expired receipt rejected even when run_started_at predates the receipt
            t_old = datetime.datetime(2026, 12, 13, 9, 0, 0, tzinfo=datetime.timezone.utc)
            t_obs = datetime.datetime(2026, 12, 13, 9, 0, 1, tzinfo=datetime.timezone.utc)
            t_verify = datetime.datetime(2026, 12, 13, 9, 5, 0, tzinfo=datetime.timezone.utc)
            chal_doc, _ = generate_fault_challenge(issued_at_utc=t_old)
            aged_path = pathlib.Path(tmp) / "aged_receipt.json"
            _write_json_atomic(
                aged_path,
                _build_receipt(
                    challenge=chal_doc["challenge"],
                    run_id=chal_doc["run_id"],
                    observed_at_utc=t_obs.strftime("%Y-%m-%dT%H:%M:%SZ"),
                ),
            )
            doc, err = verify_fault_receipt(
                str(aged_path),
                expected_challenge=chal_doc["challenge"],
                expected_run_id=chal_doc["run_id"],
                run_started_at=t_old,
                verified_at_utc=t_verify,
                max_receipt_age_seconds=120.0,
                replay_guard=ReceiptReplayGuard(),
            )
            self.assertIsNone(doc)
            self.assertIsNotNone(err)
            self.assertTrue(err.startswith("stale_receipt_age:"), err)

    def test_4f6_rejects_challenge_run_id_origin_and_offline_mismatches(self) -> None:
        """4-F6: receipts must match unpredictable challenge, exact run_id, expected origin, and docker mode."""
        t0 = datetime.datetime(2026, 12, 13, 9, 10, 0, tzinfo=datetime.timezone.utc)
        t1 = datetime.datetime(2026, 12, 13, 9, 10, 1, tzinfo=datetime.timezone.utc)
        chal_a, _ = generate_fault_challenge(issued_at_utc=t0)
        chal_b, _ = generate_fault_challenge(issued_at_utc=t0)
        self.assertNotEqual(chal_a["challenge"], chal_b["challenge"])
        self.assertNotEqual(chal_a["run_id"], chal_b["run_id"])
        self.assertEqual(len(chal_a["challenge"]), 64)

        with tempfile.TemporaryDirectory() as tmp:
            cases = [
                ("challenge_mismatch", {"challenge": chal_b["challenge"]}, "receipt_challenge_mismatch"),
                ("run_id_mismatch", {"run_id": chal_b["run_id"]}, "receipt_run_id_mismatch"),
                ("wrong_source", {"source": "manual-script"}, "unexpected_receipt_source:"),
                ("wrong_cluster", {"cluster_id": "island-b"}, "unexpected_receipt_cluster_id:"),
                ("wrong_action", {"fault_action": "echo fake"}, "unexpected_receipt_fault_action:"),
                ("wrong_ev", {"evidence_class": "SIMULATED"}, "unexpected_receipt_evidence_class:"),
            ]
            for name, overrides, expected_prefix in cases:
                with self.subTest(case=name):
                    p = pathlib.Path(tmp) / f"{name}.json"
                    params: Dict[str, Any] = {
                        "challenge": chal_a["challenge"],
                        "run_id": chal_a["run_id"],
                        "observed_at_utc": t1.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    }
                    params.update(overrides)
                    rec = _build_receipt(**params)
                    _write_json_atomic(p, rec)
                    doc, err = verify_fault_receipt(
                        str(p),
                        expected_challenge=chal_a["challenge"],
                        expected_run_id=chal_a["run_id"],
                        run_started_at=t0,
                        verified_at_utc=t1,
                        replay_guard=ReceiptReplayGuard(),
                    )
                    self.assertIsNone(doc)
                    self.assertIsNotNone(err)
                    self.assertTrue(err.startswith(expected_prefix), f"{name}: got {err}")

            # Missing challenge field
            p_missing_chal = pathlib.Path(tmp) / "missing_chal.json"
            rec_no_chal = _build_receipt(
                challenge=chal_a["challenge"],
                run_id=chal_a["run_id"],
                observed_at_utc=t1.strftime("%Y-%m-%dT%H:%M:%SZ"),
            )
            del rec_no_chal["challenge"]
            _write_json_atomic(p_missing_chal, rec_no_chal)
            doc, err = verify_fault_receipt(
                str(p_missing_chal),
                expected_challenge=chal_a["challenge"],
                expected_run_id=chal_a["run_id"],
                run_started_at=t0,
                verified_at_utc=t1,
                replay_guard=ReceiptReplayGuard(),
            )
            self.assertIsNone(doc)
            self.assertEqual(err, "missing_receipt_field:challenge")

            # Offline mode MUST reject receipt paths and never emit EMULATED-MEASURED
            p_valid = pathlib.Path(tmp) / "valid_for_offline_check.json"
            _write_json_atomic(
                p_valid,
                _build_receipt(
                    challenge=chal_a["challenge"],
                    run_id=chal_a["run_id"],
                    observed_at_utc=t1.strftime("%Y-%m-%dT%H:%M:%SZ"),
                ),
            )
            offline_rep = run_m2_journeys(
                mode="offline",
                fault_receipt_path=str(p_valid),
                require_live_fault=True,
                replay_guard=ReceiptReplayGuard(),
            )
            self.assertFalse(offline_rep["all_passed"])
            self.assertIn("offline_mode_disallows_live_receipt", offline_rep["measurement_receipt_status"])
            self.assertEqual(offline_rep["clocks"]["emulated_time_evidence_class"], "SIMULATED")

    def test_4f6_rejects_replay_across_runs_and_same_challenge(self) -> None:
        """4-F6: replaying a previously verified receipt across runs or within the same guard MUST fail."""
        with tempfile.TemporaryDirectory() as tmp:
            receipt_path = pathlib.Path(tmp) / "frr_j4_fault_receipt.json"
            guard = ReceiptReplayGuard()

            def _echo_current(chal_doc: Dict[str, str]) -> None:
                time.sleep(0.05)  # This receipt also reports a 42.1 ms command.
                now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                _write_json_atomic(
                    receipt_path,
                    _build_receipt(
                        challenge=chal_doc["challenge"],
                        run_id=chal_doc["run_id"],
                        observed_at_utc=now_utc,
                    ),
                )

            run1 = run_m2_journeys(
                mode="docker",
                fault_receipt_path=str(receipt_path),
                require_live_fault=True,
                on_challenge_ready=_echo_current,
                replay_guard=guard,
            )
            self.assertTrue(run1["all_passed"])
            self.assertEqual(run1["clocks"]["emulated_time_evidence_class"], "EMULATED-MEASURED")

            # Cross-run replay: Run 2 points to Run 1's receipt without container echoing Run 2's challenge
            run2 = run_m2_journeys(
                mode="docker",
                fault_receipt_path=str(receipt_path),
                require_live_fault=True,
                replay_guard=guard,
            )
            self.assertFalse(run2["all_passed"])
            self.assertFalse(run2["journeys"]["J4"]["fault_injection_observed"])
            self.assertEqual(run2["clocks"]["emulated_time_evidence_class"], "SIMULATED")
            self.assertIn("receipt_run_id_mismatch", run2["measurement_receipt_status"])

            # Direct replay: same receipt verified twice with identical expected_challenge & expected_run_id
            t0 = datetime.datetime(2026, 12, 13, 9, 20, 0, tzinfo=datetime.timezone.utc)
            t1 = datetime.datetime(2026, 12, 13, 9, 20, 1, tzinfo=datetime.timezone.utc)
            chal_doc, _ = generate_fault_challenge(issued_at_utc=t0)
            direct_path = pathlib.Path(tmp) / "direct_replay.json"
            _write_json_atomic(
                direct_path,
                _build_receipt(
                    challenge=chal_doc["challenge"],
                    run_id=chal_doc["run_id"],
                    observed_at_utc=t1.strftime("%Y-%m-%dT%H:%M:%SZ"),
                ),
            )
            doc1, err1 = verify_fault_receipt(
                str(direct_path),
                expected_challenge=chal_doc["challenge"],
                expected_run_id=chal_doc["run_id"],
                run_started_at=t0,
                verified_at_utc=t1,
                replay_guard=guard,
            )
            self.assertIsNotNone(doc1)
            self.assertIsNone(err1)

            doc2, err2 = verify_fault_receipt(
                str(direct_path),
                expected_challenge=chal_doc["challenge"],
                expected_run_id=chal_doc["run_id"],
                run_started_at=t0,
                verified_at_utc=t1,
                replay_guard=guard,
            )
            self.assertIsNone(doc2)
            self.assertEqual(err2, "replayed_receipt_challenge")

            # Replayed run_id with a different challenge
            chal_fresh, _ = generate_fault_challenge(issued_at_utc=t0)
            reuse_run_path = pathlib.Path(tmp) / "reused_run_id.json"
            _write_json_atomic(
                reuse_run_path,
                _build_receipt(
                    challenge=chal_fresh["challenge"],
                    run_id=chal_doc["run_id"],
                    observed_at_utc=t1.strftime("%Y-%m-%dT%H:%M:%SZ"),
                ),
            )
            doc3, err3 = verify_fault_receipt(
                str(reuse_run_path),
                expected_challenge=chal_fresh["challenge"],
                expected_run_id=chal_doc["run_id"],
                run_started_at=t0,
                verified_at_utc=t1,
                replay_guard=guard,
            )
            self.assertIsNone(doc3)
            self.assertEqual(err3, "replayed_receipt_run_id")

    def test_4f6_rejects_missing_malformed_and_nonfinite_receipts(self) -> None:
        """4-F6: missing, empty, symlink, malformed JSON, duplicate keys, and nonfinite receipts MUST fail closed."""
        t0 = datetime.datetime(2026, 12, 13, 9, 30, 0, tzinfo=datetime.timezone.utc)
        t1 = datetime.datetime(2026, 12, 13, 9, 30, 1, tzinfo=datetime.timezone.utc)
        chal_doc, _ = generate_fault_challenge(issued_at_utc=t0)
        ts = t1.strftime("%Y-%m-%dT%H:%M:%SZ")

        # Missing path (None) and missing file
        doc, err = verify_fault_receipt(
            None,
            expected_challenge=chal_doc["challenge"],
            expected_run_id=chal_doc["run_id"],
            run_started_at=t0,
            verified_at_utc=t1,
            replay_guard=ReceiptReplayGuard(),
        )
        self.assertIsNone(doc)
        self.assertEqual(err, "no_fault_receipt_path")

        with tempfile.TemporaryDirectory() as tmp:
            missing_p = pathlib.Path(tmp) / "does_not_exist.json"
            doc, err = verify_fault_receipt(
                str(missing_p),
                expected_challenge=chal_doc["challenge"],
                expected_run_id=chal_doc["run_id"],
                run_started_at=t0,
                verified_at_utc=t1,
                replay_guard=ReceiptReplayGuard(),
            )
            self.assertIsNone(doc)
            self.assertTrue(str(err).startswith("fault_receipt_missing:"))

            # Symlink refusal
            real_p = pathlib.Path(tmp) / "real.json"
            _write_json_atomic(real_p, _build_receipt(challenge=chal_doc["challenge"], run_id=chal_doc["run_id"], observed_at_utc=ts))
            link_p = pathlib.Path(tmp) / "link.json"
            link_p.symlink_to(real_p)
            doc, err = verify_fault_receipt(
                str(link_p),
                expected_challenge=chal_doc["challenge"],
                expected_run_id=chal_doc["run_id"],
                run_started_at=t0,
                verified_at_utc=t1,
                replay_guard=ReceiptReplayGuard(),
            )
            self.assertIsNone(doc)
            self.assertTrue(str(err).startswith("fault_receipt_symlink_refused:"))

            # Raw malformed / nonfinite payloads
            base_valid = _build_receipt(challenge=chal_doc["challenge"], run_id=chal_doc["run_id"], observed_at_utc=ts)
            raw_cases = [
                ("empty", "", "fault_receipt_empty"),
                ("truncated_json", "{not valid json", "fault_receipt_unreadable:"),
                ("list_root", "[]", "fault_receipt_not_object"),
                ("scalar_root", '"hello"', "fault_receipt_not_object"),
                (
                    "duplicate_key",
                    '{"as_of": "2026-01-01", "as_of": "2026-12-13"}',
                    "malformed_receipt_json:duplicate_json_key:as_of",
                ),
                (
                    "nan_duration",
                    json.dumps(base_valid).replace("0.0421", "NaN"),
                    "nonfinite_receipt_value:",
                ),
                (
                    "inf_duration",
                    json.dumps(base_valid).replace("0.0421", "Infinity"),
                    "nonfinite_receipt_value:",
                ),
                (
                    "neg_inf_duration",
                    json.dumps(base_valid).replace("0.0421", "-Infinity"),
                    "nonfinite_receipt_value:",
                ),
                (
                    "overflow_float_duration",
                    json.dumps(base_valid).replace("0.0421", "1e400"),
                    "nonfinite_receipt_value",
                ),
                (
                    "overflow_extra_field",
                    json.dumps(base_valid)[:-1] + ', "extra_metric": 1e400}',
                    "nonfinite_receipt_value",
                ),
            ]
            for name, raw_text, expected_prefix in raw_cases:
                with self.subTest(raw_case=name):
                    p = pathlib.Path(tmp) / f"{name}.json"
                    p.write_text(raw_text, encoding="utf-8")
                    doc, err = verify_fault_receipt(
                        str(p),
                        expected_challenge=chal_doc["challenge"],
                        expected_run_id=chal_doc["run_id"],
                        run_started_at=t0,
                        verified_at_utc=t1,
                        replay_guard=ReceiptReplayGuard(),
                    )
                    self.assertIsNone(doc)
                    self.assertIsNotNone(err)
                    self.assertTrue(err.startswith(expected_prefix), f"{name}: got {err}")

            # Invalid durations, bad schema, bad state transition
            struct_cases = [
                ("zero_duration", {"observed_duration_seconds": 0.0}, "invalid_observed_duration_seconds:"),
                ("neg_duration", {"observed_duration_seconds": -0.05}, "invalid_observed_duration_seconds:"),
                ("bool_duration", {"observed_duration_seconds": True}, "invalid_observed_duration_seconds:"),
                ("str_duration", {"observed_duration_seconds": "0.0421"}, "invalid_observed_duration_seconds:"),
                ("huge_duration", {"observed_duration_seconds": 500.0}, "observed_duration_exceeds_age_bound:"),
                ("bad_schema", {"schema_version": "measurement-receipt/v0"}, "unexpected_receipt_schema:"),
                ("no_fault_state", {"state_fault": "UP"}, "missing_observed_state_transition:"),
            ]
            for name, overrides, expected_prefix in struct_cases:
                with self.subTest(struct_case=name):
                    p = pathlib.Path(tmp) / f"{name}.json"
                    _write_json_atomic(
                        p,
                        _build_receipt(
                            challenge=chal_doc["challenge"],
                            run_id=chal_doc["run_id"],
                            observed_at_utc=ts,
                            **overrides,
                        ),
                    )
                    doc, err = verify_fault_receipt(
                        str(p),
                        expected_challenge=chal_doc["challenge"],
                        expected_run_id=chal_doc["run_id"],
                        run_started_at=t0,
                        verified_at_utc=t1,
                        max_receipt_age_seconds=120.0,
                        replay_guard=ReceiptReplayGuard(),
                    )
                    self.assertIsNone(doc)
                    self.assertIsNotNone(err)
                    self.assertTrue(err.startswith(expected_prefix), f"{name}: got {err}")

    def test_4f6_rejects_future_predating_and_non_utc_timestamps(self) -> None:
        """4-F6: future, predating, naive, non-UTC, and mismatched as_of receipts MUST be rejected."""
        t_start = datetime.datetime(2026, 12, 13, 9, 40, 10, 500000, tzinfo=datetime.timezone.utc)
        t_verify = datetime.datetime(2026, 12, 13, 9, 40, 12, 0, tzinfo=datetime.timezone.utc)
        chal_doc, _ = generate_fault_challenge(issued_at_utc=t_start)

        with tempfile.TemporaryDirectory() as tmp:
            bad_ts_cases = [
                ("future_2s", "2026-12-13T09:40:14Z", None, None, "future_receipt_timestamp:"),
                ("future_1us", "2026-12-13T09:40:12.000001Z", None, None, "future_receipt_timestamp:"),
                ("future_ref_date", "2026-12-13T09:40:11Z", "2026-12-13", "2026-12-12", "future_receipt_as_of:"),
                ("as_of_mismatch", "2026-12-13T09:40:11Z", "2026-12-14", None, "receipt_as_of_timestamp_mismatch:"),
                ("predates_whole_sec", "2026-12-13T09:40:09Z", None, None, "receipt_predates_run:"),
                ("predates_subsec", "2026-12-13T09:40:10.400000Z", None, None, "receipt_predates_run:"),
                ("trailing_newline", "2026-12-13T09:40:11Z\n", None, None, "invalid_receipt_observed_at_utc:"),
                ("naive_ts", "2026-12-13T09:40:11", "2026-12-13", None, "invalid_receipt_observed_at_utc:"),
                ("non_utc_offset", "2026-12-13T12:40:11+03:00", "2026-12-13", None, "invalid_receipt_observed_at_utc:"),
                ("invalid_calendar_day", "2026-02-30T09:40:11Z", "2026-02-30", None, "invalid_receipt_observed_at_utc:"),
            ]
            for name, obs_ts, as_of_val, ref_date, expected_prefix in bad_ts_cases:
                with self.subTest(ts_case=name):
                    p = pathlib.Path(tmp) / f"{name}.json"
                    _write_json_atomic(
                        p,
                        _build_receipt(
                            challenge=chal_doc["challenge"],
                            run_id=chal_doc["run_id"],
                            observed_at_utc=obs_ts,
                            as_of=as_of_val,
                        ),
                    )
                    doc, err = verify_fault_receipt(
                        str(p),
                        expected_challenge=chal_doc["challenge"],
                        expected_run_id=chal_doc["run_id"],
                        run_started_at=t_start,
                        verified_at_utc=t_verify,
                        reference_date=ref_date,
                        replay_guard=ReceiptReplayGuard(),
                    )
                    self.assertIsNone(doc)
                    self.assertIsNotNone(err)
                    self.assertTrue(err.startswith(expected_prefix), f"{name}: got {err}")

            # Whole-second shell timestamp (`date -u +%Y-%m-%dT%H:%M:%SZ`) in same second as t_start MUST pass
            p_same_sec = pathlib.Path(tmp) / "same_second_shell.json"
            _write_json_atomic(
                p_same_sec,
                _build_receipt(
                    challenge=chal_doc["challenge"],
                    run_id=chal_doc["run_id"],
                    observed_at_utc="2026-12-13T09:40:10Z",
                ),
            )
            doc_ok, err_ok = verify_fault_receipt(
                str(p_same_sec),
                expected_challenge=chal_doc["challenge"],
                expected_run_id=chal_doc["run_id"],
                run_started_at=t_start,
                verified_at_utc=t_verify,
                replay_guard=ReceiptReplayGuard(),
            )
            self.assertIsNotNone(doc_ok, f"Expected same-second shell UTC timestamp to pass, got {err_ok}")
            self.assertIsNone(err_ok)

    def test_receipt_requires_exact_scope_routes_and_elapsed_clock(self) -> None:
        """A failed check must neither publish measurements nor consume the valid retry."""
        now = datetime.datetime.now(datetime.timezone.utc)
        chal, _ = generate_fault_challenge(issued_at_utc=now)
        valid = _build_receipt(
            challenge=chal["challenge"], run_id=chal["run_id"],
            observed_at_utc=(now + datetime.timedelta(milliseconds=50)).isoformat(),
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "receipt.json"
            guard = ReceiptReplayGuard()

            def verify(doc):
                _write_json_atomic(path, doc)
                return verify_fault_receipt(
                    str(path), expected_challenge=chal["challenge"], expected_run_id=chal["run_id"],
                    run_started_at=now, verified_at_utc=now + datetime.timedelta(seconds=1), replay_guard=guard,
                )

            for key, wrong in (
                ("measurement_scope", "all_metrics"), ("measurement_clock", "time.time_ns"),
                ("observed_route_before", "absent"), ("observed_route_fault", "present:fab0"),
                ("observed_route_recovered", "present:fab0"), ("observed_route_recovered", "absent"),
                ("observed_start_ns", True), ("observed_start_ns", -1), ("observed_end_ns", 1_042_100_000.0),
                ("observed_end_ns", 1_000_000_000), ("observed_end_ns", 999_999_999),
                ("observed_end_ns", 2**63), ("observed_duration_seconds", 0.001),
                ("observed_duration_seconds", 10**400),
            ):
                for variant in ("missing", "wrong"):
                    with self.subTest(key=key, variant=variant, value=wrong):
                        doc = dict(valid)
                        if variant == "missing":
                            del doc[key]
                        else:
                            doc[key] = wrong
                        result, err = verify(doc)
                        self.assertIsNone(result)
                        self.assertTrue(err)

            # A genuine one-millisecond observation is valid when its ticks agree.
            valid.update(observed_end_ns=1_001_000_000, observed_duration_seconds=0.001)
            self.assertEqual(verify(valid), (valid, None))
            self.assertEqual(verify(valid), (None, "replayed_receipt_challenge"))

    def test_command_duration_must_fit_observation_and_verification_windows(self) -> None:
        start = datetime.datetime(2026, 12, 13, 9, 10, 0, tzinfo=datetime.timezone.utc)
        chal, _ = generate_fault_challenge(issued_at_utc=start)
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "receipt.json"
            guard = ReceiptReplayGuard()

            def check(stamp, ticks, verification_us=2_000_000):
                receipt = _build_receipt(
                    challenge=chal["challenge"], run_id=chal["run_id"],
                    observed_at_utc="2026-12-13T09:10:" + stamp + "Z",
                    observed_duration_seconds=ticks / 1_000_000_000,
                )
                receipt["observed_end_ns"] = receipt["observed_start_ns"] + ticks
                _write_json_atomic(path, receipt)
                return verify_fault_receipt(
                    str(path), expected_challenge=chal["challenge"], expected_run_id=chal["run_id"],
                    run_started_at=start, verified_at_utc=start + datetime.timedelta(microseconds=verification_us),
                    replay_guard=guard,
                )

            for stamp, ticks, verified_us in (
                ("01.000000", 60_000_000_000, 2_000_000),
                ("01.000000", 1_000_001_000, 2_000_000),
                ("00.042", 43_000_000, 2_000_000),
                ("00", 1_000_000_000, 2_000_000),
                ("00", 42_100_000, 20_000),
            ):
                with self.subTest(stamp=stamp, ticks=ticks):
                    self.assertEqual(check(stamp, ticks, verified_us), (None, "observed_duration_outside_run"))

            # 42.1 ms fits a timestamp truncated to 42 ms. Only this valid retry consumes the challenge.
            self.assertIsNone(check("00.042", 42_100_000)[1])
            self.assertEqual(check("00.042", 42_100_000)[1], "replayed_receipt_challenge")

    def test_unverified_measurements_stay_out_of_prometheus(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "receipt.json"
            for issue in ("legacy", "route", "scope", "mismatch"):
                def respond(chal):
                    doc = _build_receipt(
                        challenge=chal["challenge"], run_id=chal["run_id"],
                        observed_at_utc=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    )
                    if issue == "legacy":
                        for key in ("observed_start_ns", "observed_end_ns", "measurement_clock"):
                            del doc[key]
                        doc["observed_duration_seconds"] = 0.001
                    elif issue == "route":
                        doc["observed_route_fault"] = "present:fab0"
                    elif issue == "scope":
                        doc["measurement_scope"] = "all_metrics"
                    else:
                        doc["observed_duration_seconds"] = 0.001
                    _write_json_atomic(path, doc)

                with self.subTest(issue=issue):
                    report = run_m2_journeys(
                        mode="docker", fault_receipt_path=str(path), on_challenge_ready=respond,
                        require_live_fault=True, replay_guard=ReceiptReplayGuard(),
                    )
                    self.assertFalse(report["journeys"]["J4"]["passed"])
                    self.assertFalse(report["journeys"]["J4"]["fault_injection_observed"])
                    self.assertIsNone(report["measurement_receipt"])
                    self.assertIsNone(report["clocks"]["emulated_time_seconds"])
                    self.assertNotIn("EMULATED-MEASURED", format_prometheus_metrics(report))

    def test_frr_script_measures_observed_transition_or_writes_nothing(self) -> None:
        """Run the script's Python payload with synthetic ip output and a controlled clock."""
        source = (REPO_ROOT / "docker/frr_j4_fault.sh").read_text(encoding="utf-8")
        payload = source.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        prefix = "10.250.0.0/24"
        route0 = [{"dst": prefix, "dev": "fab0"}]
        route1 = [{"dst": prefix, "dev": "fab1"}]
        up = ["BROADCAST", "UP", "LOWER_UP"]
        commands = [
            ("link add fab0 type dummy", None),
            ("link set fab0 up", None),
            ("addr replace 10.250.0.1/24 dev fab0", None),
            ("-j link show dev fab0", [{"ifname": "fab0", "flags": up}]),
            ("-j -4 route show exact " + prefix, route0),
            ("link set fab0 down", None),
            ("-j link show dev fab0", [{"ifname": "fab0", "flags": ["BROADCAST"]}]),
            ("-j -4 route show exact " + prefix, []),
            ("link add fab1 type dummy", None),
            ("link set fab1 up", None),
            ("addr replace 10.250.0.1/24 dev fab1", None),
            ("-j link show dev fab1", [{"ifname": "fab1", "flags": up}]),
            ("-j -4 route show exact " + prefix, route1),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            script, request, receipt = root / "measurement.py", root / "challenge.json", root / "receipt.json"
            script.write_text(payload, encoding="utf-8")

            def measure(chal, *, changes=None, ticks=(100, 133)):
                _write_json_atomic(request, chal)
                argv = [str(script), str(request), str(receipt), chal["challenge"], chal["run_id"], chal["cluster_id"]]
                readings = iter(ticks)

                def fake_ip(args, **kwargs):
                    step = run.call_count - 1
                    cmd, response = commands[step]
                    self.assertEqual(args, ["ip", *cmd.split()])
                    self.assertIs(kwargs["check"], True)
                    self.assertEqual(kwargs["timeout"], 2)
                    value = (changes or {}).get(step, response)
                    if isinstance(value, Exception):
                        raise value
                    return subprocess.CompletedProcess(args, 0, stdout=json.dumps(value))

                def read_clock():
                    self.assertEqual(run.call_count, (5, 11)[clock.call_count - 1])
                    return next(readings)

                with patch.object(sys, "argv", argv), patch.object(subprocess, "run", side_effect=fake_ip) as run, \
                        patch.object(time, "monotonic_ns", side_effect=read_clock) as clock:
                    runpy.run_path(str(script), run_name="__main__")
                    self.assertEqual(run.call_count, len(commands))
                    self.assertEqual(clock.call_count, 2)

            challenge, _ = generate_fault_challenge()
            for step, value, error in (
                (0, subprocess.CalledProcessError(1, "ip"), subprocess.CalledProcessError),
                (7, subprocess.TimeoutExpired("ip", 2), subprocess.TimeoutExpired),
                (4, [], ValueError),
                (6, [{"ifname": "fab0", "flags": up}], ValueError),
                (7, route0, ValueError),
                (12, [], ValueError),
                (12, route0, ValueError),
                (12, route1 + route0, ValueError),
                (12, [dict(route1[0], flags=["linkdown"])], ValueError),
                (12, [dict(route1[0], type="unreachable")], ValueError),
                (12, [dict(route1[0], dst="10.250.99.0/24")], ValueError),
            ):
                with self.subTest(step=step, value=value):
                    with self.assertRaises(error):
                        measure(challenge, changes={step: value})
                    self.assertFalse(receipt.exists())
            for ticks in ((100, 100), (100, 99), (-1, 101), (True, 101)):
                with self.subTest(ticks=ticks):
                    with self.assertRaises(ValueError):
                        measure(challenge, ticks=ticks)
                    self.assertFalse(receipt.exists())

            # A sub-microsecond synthetic interval must survive receipt and export unchanged.
            report = run_m2_journeys(
                mode="docker", fault_receipt_path=str(receipt), on_challenge_ready=measure,
                require_live_fault=True, replay_guard=ReceiptReplayGuard(),
            )
            self.assertTrue(report["all_passed"], report["measurement_receipt_status"])
            self.assertEqual(report["clocks"]["emulated_time_seconds"], 33 / 1_000_000_000)
            self.assertEqual(report["measurement_receipt"]["observed_start_ns"], 100)
            self.assertEqual(report["measurement_receipt"]["observed_end_ns"], 133)
            self.assertIn(" 3.3e-08", format_prometheus_metrics(report))

    def test_4f6_compose_and_frr_script_prevent_pre_challenge_write_race(self) -> None:
        """4-F6 race prevention: FRR script refuses to write before challenge exists; compose gates startup."""
        script_path = REPO_ROOT / "docker" / "frr_j4_fault.sh"
        compose_path = REPO_ROOT / "docker" / "docker-compose.yml"

        # 1. Shell script syntax check
        syntax = subprocess.run(["sh", "-n", str(script_path)], capture_output=True, text=True, check=False)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            missing_chal = pathlib.Path(tmp) / "missing_challenge.json"
            receipt_out = pathlib.Path(tmp) / "receipt_should_not_exist.json"

            # 2. Missing challenge -> must fail closed and NOT write receipt
            env = {
                **os.environ,
                "M2_CHALLENGE_FILE": str(missing_chal),
                "M2_RECEIPT_FILE": str(receipt_out),
                "M2_CHALLENGE_WAIT_SECONDS": "0",
                "M2_HOLD_SECONDS": "0",
            }
            res_missing = subprocess.run(["sh", str(script_path)], env=env, capture_output=True, text=True, check=False)
            self.assertNotEqual(res_missing.returncode, 0)
            self.assertFalse(receipt_out.exists(), "frr_j4_fault.sh MUST NOT write receipt when challenge is missing")

            # 3. Malformed challenge -> must fail closed and NOT write receipt
            bad_chal = pathlib.Path(tmp) / "bad_challenge.json"
            bad_chal.write_text('{"schema_version": "fault-challenge/v1", "challenge": "not-hex"}', encoding="utf-8")
            env_bad = {**env, "M2_CHALLENGE_FILE": str(bad_chal)}
            res_bad = subprocess.run(["sh", str(script_path)], env=env_bad, capture_output=True, text=True, check=False)
            self.assertNotEqual(res_bad.returncode, 0)
            self.assertFalse(receipt_out.exists(), "frr_j4_fault.sh MUST NOT write receipt when challenge is malformed")

            # 4. Verify frr_j4_fault.sh's POSIX awk parser extracts every field from a real harness challenge JSON
            chal_doc, _ = generate_fault_challenge()
            valid_chal = pathlib.Path(tmp) / "valid_challenge.json"
            valid_chal.write_text(json.dumps(chal_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            script_src = script_path.read_text(encoding="utf-8")
            parser_prefix = script_src.split("# Avoid pre-challenge race", 1)[0]
            extract_cmd = (
                parser_prefix
                + "\n"
                + 'printf "%s\\n%s\\n%s\\n%s\\n" '
                + '$(json_str_field "schema_version" "$1") '
                + '$(json_str_field "challenge" "$1") '
                + '$(json_str_field "run_id" "$1") '
                + '$(json_str_field "cluster_id" "$1")\n'
            )
            parsed_out = subprocess.run(
                ["sh", "-c", extract_cmd, "_", str(valid_chal)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(parsed_out.returncode, 0, parsed_out.stderr)
            self.assertEqual(
                parsed_out.stdout.splitlines(),
                [chal_doc["schema_version"], chal_doc["challenge"], chal_doc["run_id"], chal_doc["cluster_id"]],
            )

            # 5. Harness CLI cleans up its challenge file on exit even when require_live_fault fails
            cli_chal = pathlib.Path(tmp) / "cli_challenge.json"
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = m2_main([
                    "--mode", "docker",
                    "--challenge-file", str(cli_chal),
                    "--fault-receipt", str(receipt_out),
                    "--require-live-fault",
                ])
            self.assertEqual(rc, 1)
            self.assertFalse(cli_chal.exists(), "m2_harness CLI must remove challenge file on exit")

        # 6. Compose ordering and volume boundaries prevent pre-challenge writes
        compose_text = compose_path.read_text(encoding="utf-8")
        self.assertIn("test -s /run/m2-challenge/frr_j4_challenge.json", compose_text)
        self.assertIn("condition: service_healthy", compose_text)
        self.assertIn("--challenge-file", compose_text)
        self.assertIn("/run/m2-challenge/frr_j4_challenge.json", compose_text)
        self.assertIn("--require-live-fault", compose_text)
        self.assertIn("m2-challenge:/run/m2-challenge:ro", compose_text)
        self.assertIn("m2-telemetry:/run/m2-telemetry:ro", compose_text)

    def test_4f3_tool_guard_refuses_zero_reserve_cutover_and_escalates_failed_effect(self) -> None:
        """4-F3 regression: cutover with insufficient reserve is denied; failed effect is escalated."""
        tg = ToolGuardGate()
        decision, val, rec = tg.execute_guarded(
            action_id="review-zero-reserve",
            tool_name="execute_hotswap_cutover",
            proposed_params={"failed_accelerators": 8.0, "reserve_accelerators": 0.0},
            executor=lambda p: {"cutover_succeeded": p["reserve_accelerators"] >= p["failed_accelerators"]},
            evidence_class="SIMULATED",
        )
        self.assertEqual(decision, "deny")
        self.assertIsNone(val)
        self.assertIn("escalate", rec["phase_trace"])

        # Even if reserve >= failed, if execution fails post-check, Tool Guard MUST escalate
        dec_fail, val_fail, rec_fail = tg.execute_guarded(
            action_id="review-failed-effect",
            tool_name="execute_hotswap_cutover",
            proposed_params={"failed_accelerators": 8.0, "reserve_accelerators": 8.0},
            executor=lambda p: {"cutover_succeeded": False},
            evidence_class="SIMULATED",
        )
        self.assertEqual(dec_fail, "escalate")
        self.assertEqual(val_fail, {"cutover_succeeded": False})
        self.assertIn("escalate", rec_fail["phase_trace"])
        self.assertTrue(tg.verify_audit_chain())


if __name__ == "__main__":
    unittest.main()
