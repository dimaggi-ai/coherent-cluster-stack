"""Unit tests for M4 Lease-vs-Own Power/Cooling (J6) & Tool Guard Loop (J7)."""

from __future__ import annotations

import math
import unittest

from coherent_cluster_stack.m4_lease_power_toolguard import (
    AgentActionProposal,
    ToolGuardFirewall,
    _default_j6_options,
    evaluate_lease_vs_own_power,
    run_tool_guard_agentic_loop,
)


class TestM4LeasePowerToolGuard(unittest.TestCase):
    def test_j6_selects_own_liquid_and_refuses_multisite(self) -> None:
        res = evaluate_lease_vs_own_power()
        self.assertTrue(res["passed"])
        self.assertEqual(res["recommended_option"], "own-liquid-dc-1")
        self.assertEqual(res["recommended_mode"], "own")
        refused_ids = [r["option_id"] for r in res["refused_options"]]
        self.assertIn("lease-multisite-cheap-3", refused_ids)

    def test_j6_refuses_power_and_cooling_ceiling_breach(self) -> None:
        opts = _default_j6_options()
        # Force own-liquid-dc-1 over both power and cooling ceilings
        opts[0]["available_power_mw"] = 0.50
        opts[0]["cooling_ceiling_kw_per_rack"] = 100.0
        res = evaluate_lease_vs_own_power(options=opts)
        refused_map = {r["option_id"]: r["reasons"] for r in res["refused_options"]}
        self.assertIn("own-liquid-dc-1", refused_map)
        joined = " ".join(refused_map["own-liquid-dc-1"])
        self.assertIn("power_ceiling_exceeded", joined)
        self.assertIn("cooling_ceiling_exceeded", joined)
        # Lease colocation air-cooled becomes the only valid qualified winner
        self.assertEqual(res["recommended_option"], "lease-colo-air-2")

    def test_j7_tool_guard_loop_refuses_unsafe_and_verifies_chain(self) -> None:
        res = run_tool_guard_agentic_loop()
        self.assertTrue(res["passed"])
        self.assertEqual(res["unsafe_proposal_decision"]["status"], "refused")
        self.assertTrue(res["unsafe_proposal_decision"]["requires_human_approval"])
        self.assertTrue(res["self_approval_blocked"])
        self.assertEqual(res["safe_proposal_decision"]["status"], "authorised")
        self.assertTrue(res["verify_effect"]["reconciled"])
        self.assertTrue(res["audit_chain_valid"])

    def test_tool_guard_refuses_nan_and_blocks_unknown_approver(self) -> None:
        fw = ToolGuardFirewall()
        nan_prop = AgentActionProposal(
            proposal_id="prop-nan",
            agent_id="broker-agent",
            action="reclaim_idle_sandbox",
            target_island="isl-1",
            pnl_impact_usd=math.nan,
            rollback_plan="revert",
        )
        dec = fw.validate_and_gate(nan_prop)
        self.assertEqual(dec["status"], "refused")
        self.assertEqual(dec["reason"], "non_finite_pnl_impact_usd")

        with self.assertRaises(PermissionError):
            fw.approve_escalated("prop-nan", approver="broker-agent", proposing_agent="broker-agent")
        with self.assertRaises(PermissionError):
            fw.approve_escalated("prop-nan", approver="random-bot", proposing_agent="broker-agent")

        approved = fw.approve_escalated("prop-nan", approver="dimaggi-cto", proposing_agent="broker-agent")
        self.assertEqual(approved["status"], "human_approved")
        self.assertTrue(fw.verify_audit_chain())


if __name__ == "__main__":
    unittest.main()
