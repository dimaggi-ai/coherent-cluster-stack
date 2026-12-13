"""6-F7. Offline, synthetic consent only. No infrastructure operation is run."""

import json
import math
import subprocess
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import Mock, patch

from coherent_cluster_stack.contracts import HumanApprovalToken, ToolGuardGate
from coherent_cluster_stack.m4_lease_power_toolguard import run_tool_guard_agentic_loop


# This subprocess signs a single fixture and then only verifies. The ephemeral
# test key never enters the process holding the gate. No external service.
_APPROVER = """
import hmac, json, secrets, sys
key = secrets.token_bytes(32)
def tag(payload):
    return hmac.digest(key, payload.encode('ascii'), 'sha256').hex()
print(tag(sys.stdin.readline().rstrip('\\n')), flush=True)
for line in sys.stdin:
    payload, signature = json.loads(line)
    print(json.dumps(hmac.compare_digest(tag(payload), signature)), flush=True)
"""


def submit(gate, pid="p1", params=None):
    return gate.submit_proposal(
        pid, "agent-x", "execute_hotswap_cutover", {"n": 1} if params is None else params,
        pnl_impact_usd=1e9, rollback_plan="rb",
    )


class ExternalConsent(unittest.TestCase):
    def setUp(self):
        self.expires = int(time.time()) + 600
        self.actors = {"reviewer": "verifier", "owner": "owner", "agent-x": "owner"}

    def sign_fixture(self, payload):
        process = subprocess.Popen(
            [sys.executable, "-I", "-c", _APPROVER], env={}, text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )
        self.addCleanup(process.__exit__, None, None, None)
        process.stdin.write(payload.decode("ascii") + "\n")
        process.stdin.flush()
        signature = process.stdout.readline().strip()

        def verify(message, proof):
            process.stdin.write(json.dumps([message.decode("ascii"), proof]) + "\n")
            process.stdin.flush()
            return json.loads(process.stdout.readline())

        self.verify = verify
        return HumanApprovalToken("reviewer", "verifier", "p1", signature, self.expires)

    def test_gate_alone_cannot_produce_consent(self):
        gate = ToolGuardGate()
        self.assertEqual(submit(gate)["status"], "escalated")
        self.assertFalse(hasattr(gate, "issue_approval_token"))
        self.assertFalse(hasattr(gate, "_secret_key"))
        token = HumanApprovalToken("dimaggi-cto", "dimaggi-cto", "p1", "invalid", self.expires)
        with self.assertRaises(PermissionError):
            gate.approve_escalated("p1", token)
        self.assertNotIn("human_approve", [e.get("event") for e in gate.audit_trail])

    def test_exact_action_bound_once_and_never_copied_from_caller_state(self):
        gate = ToolGuardGate(authorized_actors=self.actors,
                             approval_verifier=lambda data, sig: self.verify(data, sig))
        params = {"items": [{"count": 1}]}
        decision = submit(gate, params=params)
        payload = gate.approval_payload("p1", "reviewer", "verifier", self.expires)
        action = json.loads(payload)["action"]
        self.assertEqual(action["proposed_params"], params)
        self.assertEqual(action["rollback_plan"], "rb")
        self.assertEqual(action["pnl_impact_usd"], 1e9)
        self.assertEqual(action["tool_name"], "execute_hotswap_cutover")
        self.assertEqual(action["agent_id"], "agent-x")
        self.assertEqual(action["evidence_class"], "SIMULATED")
        token = self.sign_fixture(payload)
        params["items"][0]["count"] = 10
        decision["agent_id"] = "reviewer"
        gate.audit_trail[0]["tool_name"] = "changed"
        self.actors.clear()
        self.assertEqual(payload, gate.approval_payload("p1", "reviewer", "verifier", self.expires))
        submit(gate, "p2")
        for bad in (replace(token, actor_id="owner", role="owner"),
                    replace(token, actor_id="agent-x", role="owner"),
                    replace(token, role="owner"), replace(token, signature="invalid"),
                    replace(token, expires_at=self.expires + 1), replace(token, proposal_id="p2")):
            with self.subTest(bad=bad), self.assertRaises(PermissionError):
                gate.approve_escalated("p1", bad)
        with self.assertRaises(PermissionError):
            gate.approve_escalated("p2", replace(token, proposal_id="p2"))
        other = ToolGuardGate(authorized_actors={"reviewer": "verifier"}, approval_verifier=self.verify)
        submit(other, params={"items": [{"count": 1}]})
        with self.assertRaises(PermissionError):
            other.approve_escalated("p1", token)
        approved = gate.approve_escalated("p1", token)
        self.assertEqual(approved["status"], "human_approved")
        self.assertEqual(approved["approved_by"], "reviewer")
        self.assertEqual(approved["approved_role"], "verifier")
        self.assertEqual(approved["action_sha256"], decision["action_sha256"])
        with self.assertRaises(PermissionError):
            gate.approve_escalated("p1", token)
        self.assertNotIn(token.signature, json.dumps(gate.audit_trail))
        self.assertTrue(gate.verify_audit_chain())

    def test_invalid_proposal_inputs_never_become_signable(self):
        for params in ({"nested": [math.nan]}, {1: 2}, {"x": object()}):
            gate = ToolGuardGate(authorized_actors=self.actors)
            self.assertEqual(submit(gate, params=params)["status"], "refused")
            with self.assertRaises(PermissionError):
                gate.approval_payload("p1", "reviewer", "verifier", self.expires)
        for bad in ("", " p1", True, None):
            with self.assertRaises(PermissionError):
                submit(ToolGuardGate(), pid=bad)
        with self.assertRaises(ValueError):
            ToolGuardGate(max_autonomous_pnl_usd=math.nan)

    def test_signed_different_action_cannot_approve_original(self):
        gate = ToolGuardGate(authorized_actors=self.actors,
                             approval_verifier=lambda data, sig: self.verify(data, sig))
        submit(gate)
        changed = json.loads(gate.approval_payload("p1", "reviewer", "verifier", self.expires))
        changed["action"]["proposed_params"]["n"] = 2
        proof = self.sign_fixture(json.dumps(changed, sort_keys=True, separators=(",", ":")).encode())
        with self.assertRaises(PermissionError):
            gate.approve_escalated("p1", proof)

    def test_verifier_failures_and_malformed_proofs_fail_closed(self):
        def unavailable(*args):
            raise RuntimeError("sensitive verifier detail")

        token = HumanApprovalToken("reviewer", "verifier", "p1", "invalid", self.expires)
        for verifier in (None, False, unavailable, lambda *_: 1, lambda *_: "yes", lambda *_: None):
            with self.subTest(verifier=verifier):
                gate = ToolGuardGate(authorized_actors=self.actors, approval_verifier=verifier)
                submit(gate)
                with self.assertRaises(PermissionError):
                    gate.approve_escalated("p1", token)
                self.assertNotIn("sensitive verifier detail", json.dumps(gate.audit_trail))
        verify = Mock(return_value=False)
        gate = ToolGuardGate(authorized_actors=self.actors, approval_verifier=verify)
        submit(gate)
        for field in ("actor_id", "role", "proposal_id", "signature", "expires_at"):
            for value in (None, [], "", " ", True, math.inf, math.nan):
                with self.subTest(field=field, value=value), self.assertRaises(PermissionError):
                    gate.approve_escalated("p1", replace(token, **{field: value}))
        with self.assertRaises(PermissionError):
            gate.approval_payload("p1", "agent-x", "owner", self.expires)
        verify.assert_not_called()
        empty = ToolGuardGate(authorized_actors={})
        submit(empty)
        with self.assertRaises(PermissionError):
            empty.approval_payload("p1", "dimaggi-cto", "dimaggi-cto", self.expires)

    def test_expired_or_bad_clock_fails_closed_before_and_after_verification(self):
        gate = ToolGuardGate(authorized_actors=self.actors,
                             approval_verifier=lambda data, sig: self.verify(data, sig))
        submit(gate)
        token = self.sign_fixture(gate.approval_payload("p1", "reviewer", "verifier", self.expires))
        for timestamp in (self.expires, math.nan, math.inf, None, True):
            with patch("coherent_cluster_stack.contracts.time.time", return_value=timestamp):
                with self.assertRaises(PermissionError):
                    gate.approve_escalated("p1", token)
        with patch("coherent_cluster_stack.contracts.time.time", side_effect=[self.expires-1, self.expires]):
            with self.assertRaises(PermissionError):
                gate.approve_escalated("p1", token)

    def test_two_concurrent_verifications_consume_one_approval(self):
        both_verified = threading.Barrier(2, timeout=4)
        fixture_lock = threading.Lock()

        def verify(data, sig):
            with fixture_lock:
                result = self.verify(data, sig)
            both_verified.wait()
            return result

        gate = ToolGuardGate(authorized_actors=self.actors, approval_verifier=verify)
        submit(gate)
        token = self.sign_fixture(gate.approval_payload("p1", "reviewer", "verifier", self.expires))

        def approve():
            try:
                return gate.approve_escalated("p1", token)["status"]
            except PermissionError:
                return "refused"

        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(approve) for _ in range(2)]
            self.assertCountEqual([call.result(timeout=8) for call in calls], ["refused", "human_approved"])
        self.assertEqual(sum(e.get("event") == "human_approve" for e in gate.audit_trail), 1)
        self.assertTrue(gate.verify_audit_chain())

    def test_j7_leaves_review_pending_and_never_runs_escalated_sandbox_actions(self):
        for limit, reclaimed in [(25000, 4), (0, 0)]:
            gate = ToolGuardGate(max_autonomous_pnl_usd=limit)
            journey = run_tool_guard_agentic_loop(gate=gate)
            self.assertEqual(journey["approval_step"]["evidence_class"], "SIMULATED")
            self.assertEqual(journey["approval_step"]["status"], "pending_external_approval")
            self.assertIsNone(journey["human_approved_decision"])
            self.assertEqual(journey["verify_effect"]["observed_reclaimed_accelerators"], reclaimed)
            self.assertEqual(journey["passed"], bool(reclaimed))
            self.assertNotIn("human_approve", [e.get("event") for e in gate.audit_trail])
