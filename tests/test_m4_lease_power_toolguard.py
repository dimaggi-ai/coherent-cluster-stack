"""Unit tests for M4 Lease-vs-Own Power/Cooling (J6) & Tool Guard Loop (J7): 6-F1..6-F7 & AS-6-2."""

from __future__ import annotations

import math
import unittest

import coherent_cluster_stack.m4_lease_power_toolguard as m4
from coherent_cluster_stack.contracts import HumanApprovalToken, ToolGuardGate
from coherent_cluster_stack.m4_lease_power_toolguard import (
    SimulatedSandboxCluster,
    _default_j6_options,
    evaluate_lease_vs_own_power,
    run_tool_guard_agentic_loop,
)


class TestM4LeasePowerToolGuard(unittest.TestCase):
    def test_6f3_no_duplicate_tool_guard_firewall(self) -> None:
        """6-F3 regression: ToolGuardFirewall must be deleted; M4 uses the single ToolGuardGate."""
        self.assertFalse(hasattr(m4, "ToolGuardFirewall"))

    def test_j6_selects_own_liquid_and_refuses_multisite(self) -> None:
        res = evaluate_lease_vs_own_power()
        self.assertTrue(res["passed"])
        self.assertEqual(res["recommended_option"], "own-liquid-dc-1")
        self.assertEqual(res["recommended_mode"], "own")
        refused_ids = [r["option_id"] for r in res["refused_options"]]
        self.assertIn("lease-multisite-cheap-3", refused_ids)

    def test_6f6_j6_passes_when_lease_wins_due_to_power_and_cooling_ceilings(self) -> None:
        """6-F6 regression: J6 passed must check comparison correctness, not hardcode winner=='own'."""
        opts = _default_j6_options()
        opts[0]["available_power_mw"] = 0.50
        opts[0]["cooling_ceiling_kw_per_rack"] = 100.0
        res = evaluate_lease_vs_own_power(options=opts)
        refused_map = {r["option_id"]: r["reasons"] for r in res["refused_options"]}
        self.assertIn("own-liquid-dc-1", refused_map)
        joined = " ".join(refused_map["own-liquid-dc-1"])
        self.assertIn("power_ceiling_exceeded", joined)
        self.assertIn("cooling_ceiling_exceeded", joined)
        self.assertEqual(res["recommended_option"], "lease-colo-air-2")
        self.assertEqual(res["recommended_mode"], "lease")
        self.assertTrue(res["passed"])

    def test_6f4_j6_enforces_original_tensor_parallel_and_max_oversubscription(self) -> None:
        """6-F4 regression: oversub 2.0 (max 1.5) and domain 4 (TP 8) on own-liquid-dc-1 must be refused."""
        opts_oversub = _default_j6_options()
        opts_oversub[0]["fabric_profile"]["scale_out"]["oversubscription"]["value"] = 2.0
        res1 = evaluate_lease_vs_own_power(options=opts_oversub, tensor_parallel=8, max_oversubscription=1.5)
        ref1 = {r["option_id"]: " ".join(r["reasons"]) for r in res1["refused_options"]}
        self.assertIn("own-liquid-dc-1", ref1)
        self.assertIn("oversubscription_limit", ref1["own-liquid-dc-1"])
        self.assertEqual(res1["recommended_option"], "lease-colo-air-2")

        opts_dom = _default_j6_options()
        opts_dom[0]["fabric_profile"]["scale_up"]["domain_size"]["value"] = 4
        res2 = evaluate_lease_vs_own_power(options=opts_dom, tensor_parallel=8, max_oversubscription=1.5)
        ref2 = {r["option_id"]: " ".join(r["reasons"]) for r in res2["refused_options"]}
        self.assertIn("own-liquid-dc-1", ref2)
        self.assertIn("scale_up_domain", ref2["own-liquid-dc-1"])
        self.assertEqual(res2["recommended_option"], "lease-colo-air-2")

    def test_6f5_validates_goodput_factor_in_open_zero_closed_one(self) -> None:
        """6-F5 regression: goodput_factor 0, NaN, and 5.0 must all be refused cleanly (no crash, no NaN win)."""
        for bad_gp in (0.0, -0.5, math.nan, math.inf, 5.0):
            opts = _default_j6_options()
            opts[0]["goodput_factor"] = bad_gp
            res = evaluate_lease_vs_own_power(options=opts)
            ref = {r["option_id"]: " ".join(r["reasons"]) for r in res["refused_options"]}
            self.assertIn("own-liquid-dc-1", ref, f"Expected refusal for goodput_factor={bad_gp!r}")
            self.assertIn("invalid_goodput_factor", ref["own-liquid-dc-1"])
            self.assertEqual(res["recommended_option"], "lease-colo-air-2")
            self.assertTrue(res["passed"])

    def test_6f1_blocker_approve_escalated_blocks_refused_unknown_and_unauthenticated(self) -> None:
        """6-F1 regression: approve_escalated refuses forbidden actions, NaN refusals, unknown IDs, bare strings, forged tokens."""
        tg = ToolGuardGate()

        # 1. A forbidden proposal cannot have signable approval bytes.
        d_forb = tg.submit_proposal(
            "p-forb", "agent-a", "bypass_fabric_gate", {}, 100.0, "rollback"
        )
        self.assertEqual(d_forb["status"], "refused")
        with self.assertRaises(PermissionError):
            tg.approval_payload("p-forb", "dimaggi-cto", "dimaggi-cto", 4102444800)
        tok_forb = HumanApprovalToken("dimaggi-cto", "dimaggi-cto", "p-forb", "invalid", 4102444800)
        with self.assertRaises(PermissionError):
            tg.approve_escalated("p-forb", tok_forb)

        # 2. NaN-refused proposal cannot be approved
        d_nan = tg.submit_proposal(
            "p-nan", "agent-a", "reclaim_idle_sandbox", {}, math.nan, "rollback"
        )
        self.assertEqual(d_nan["status"], "refused")
        with self.assertRaises(PermissionError):
            tg.approval_payload("p-nan", "dimaggi-cto", "dimaggi-cto", 4102444800)
        tok_nan = HumanApprovalToken("dimaggi-cto", "dimaggi-cto", "p-nan", "invalid", 4102444800)
        with self.assertRaises(PermissionError):
            tg.approve_escalated("p-nan", tok_nan)

        # 3. Unknown proposal ID cannot be approved
        with self.assertRaises(PermissionError):
            tg.approval_payload("never-submitted", "dimaggi-cto", "dimaggi-cto", 4102444800)
        tok_unk = HumanApprovalToken("dimaggi-cto", "dimaggi-cto", "never-submitted", "invalid", 4102444800)
        with self.assertRaises(PermissionError):
            tg.approve_escalated("never-submitted", tok_unk)

        # 4. An escalated proposal rejects a bare string and an unverified token.
        d_esc = tg.submit_proposal(
            "p-esc", "agent-a", "reclaim_idle_sandbox", {}, 80_000.0, "rollback"
        )
        self.assertEqual(d_esc["status"], "escalated")
        with self.assertRaises(PermissionError):
            tg.approve_escalated("p-esc", "dimaggi-cto")
        forged = HumanApprovalToken("dimaggi-cto", "dimaggi-cto", "p-esc", "0" * 64)
        with self.assertRaises(PermissionError):
            tg.approve_escalated("p-esc", forged)

        # The positive path uses the separate test process in test_m4_approval.py.
        self.assertNotIn("human_approve", [row["event"] for row in tg.audit_trail])
        self.assertTrue(tg.verify_audit_chain())

    def test_6f2_and_as62_j7_observes_real_state_transition_and_escalates_noop(self) -> None:
        """6-F2 & AS-6-2 regression: verify_effect reads real cluster state; a no-op effector is NOT reconciled."""
        cluster = SimulatedSandboxCluster(idle_accelerators=4, active_accelerators=60)
        res = run_tool_guard_agentic_loop(cluster=cluster)
        self.assertTrue(res["passed"])
        self.assertEqual(res["verify_effect"]["state_before"]["idle_accelerators"], 4)
        self.assertEqual(res["verify_effect"]["state_after"]["idle_accelerators"], 0)
        self.assertEqual(res["verify_effect"]["observed_reclaimed_accelerators"], 4)
        self.assertTrue(res["verify_effect"]["reconciled"])
        self.assertTrue(res["audit_chain_valid"])

        # Cluster with 0 idle accelerators -> effector fails -> Tool Guard escalates, reconciled=False!
        empty_cluster = SimulatedSandboxCluster(idle_accelerators=0, active_accelerators=64)
        res_fail = run_tool_guard_agentic_loop(cluster=empty_cluster)
        self.assertEqual(res_fail["verify_effect"]["exec_decision"], "escalate")
        self.assertEqual(res_fail["verify_effect"]["observed_reclaimed_accelerators"], 0)
        self.assertFalse(res_fail["verify_effect"]["reconciled"])
        self.assertFalse(res_fail["passed"])


if __name__ == "__main__":
    unittest.main()
