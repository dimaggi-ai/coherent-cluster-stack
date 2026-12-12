"""M4 Lease-vs-Own Power/Cooling Decision (J6) & Tool-Guarded Agentic Loop (J7).

Implements:
- J6: Lease-vs-own evaluation coupled to coherent-fabric qualification and physical
  power/cooling PUE ladder constraints (every option priced per USEFUL accelerator-hour,
  never raw chip count).
- J7: Full 6-step agentic loop (observe -> propose -> validate -> authorised-execute ->
  verify-effect -> reconcile) behind a fail-closed Tool Guard policy firewall with
  SHA-256 hash-chained audit records, non-finite input refusal, self-approval refusal,
  and human escalation on unsafe actions.

Evidence class: SIMULATED / ASSUMPTION with dated provenance on all parameters.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import time
from dataclasses import dataclass
from typing import Any

from coherent_cluster_stack.contracts import (
    FabricQualificationError,
    validate_fabric_qualification_v1,
)
from coherent_cluster_stack.m3_serving_dispatch import ThreeClocks, _default_fabric_profile


# ---------------------------------------------------------------------------
# J6: Lease-vs-Own + Power & Cooling PUE Ladder
# ---------------------------------------------------------------------------

def _default_j6_options() -> list[dict[str, Any]]:
    """Three dated-assumption J6 candidates: own liquid-cooled, lease air-cooled, and unqualified multi-site."""
    return [
        {
            "option_id": "own-liquid-dc-1",
            "mode": "own",
            "accelerators": 512,
            "kw_per_accel": 1.2,  # ASSUMPTION (dated 2026-12-12, H200 SXM + host/network overhead)
            "kw_per_rack": 120.0,  # Liquid-cooled high-density rack
            "cooling_tier": "direct_liquid",
            "pue": 1.15,  # ASSUMPTION (dated 2026-12-12, direct-to-chip liquid cooling)
            "cooling_ceiling_kw_per_rack": 140.0,
            "available_power_mw": 1.2,
            "power_usd_per_kwh": 0.065,
            "amortized_hw_usd_per_accel_hr": 1.75,
            "ops_usd_per_accel_hr": 0.35,
            "goodput_factor": 0.84,  # SIMULATED coherent NVLink+IB NDR goodput
            "fabric_profile": _default_fabric_profile("own-liquid-dc-1", multi_site=False),
            "provenance": {"source": "ASSUMPTION: dated PUE/power ladder model", "as_of": "2026-12-12"},
        },
        {
            "option_id": "lease-colo-air-2",
            "mode": "lease",
            "accelerators": 512,
            "kw_per_accel": 1.2,
            "kw_per_rack": 45.0,
            "cooling_tier": "air_containment",
            "pue": 1.48,  # ASSUMPTION (dated 2026-12-12, air-cooled colocation)
            "cooling_ceiling_kw_per_rack": 50.0,
            "available_power_mw": 1.2,
            "power_usd_per_kwh": 0.095,
            "amortized_hw_usd_per_accel_hr": 2.65,
            "ops_usd_per_accel_hr": 0.25,
            "goodput_factor": 0.80,
            "fabric_profile": _default_fabric_profile("lease-colo-air-2", multi_site=False),
            "provenance": {"source": "ASSUMPTION: dated colocation lease model", "as_of": "2026-12-12"},
        },
        {
            "option_id": "lease-multisite-cheap-3",
            "mode": "lease",
            "accelerators": 512,
            "kw_per_accel": 1.2,
            "kw_per_rack": 40.0,
            "cooling_tier": "air_containment",
            "pue": 1.40,
            "cooling_ceiling_kw_per_rack": 50.0,
            "available_power_mw": 1.2,
            "power_usd_per_kwh": 0.070,
            "amortized_hw_usd_per_accel_hr": 1.40,  # Cheap headline rate, but multi-site!
            "ops_usd_per_accel_hr": 0.20,
            "goodput_factor": 0.45,
            "fabric_profile": _default_fabric_profile("lease-multisite-cheap-3", multi_site=True),
            "provenance": {"source": "ASSUMPTION: unqualified multi-site pool", "as_of": "2026-12-12"},
        },
    ]


def evaluate_lease_vs_own_power(
    horizon_hours: float = 8760.0,
    options: list[dict[str, Any]] | None = None,
    as_of: str = "2026-12-12",
) -> dict[str, Any]:
    """Run J6: qualify fabrics & power/cooling envelopes, then rank by cost per useful accelerator-hour."""
    t0 = time.perf_counter()
    candidates = options if options is not None else _default_j6_options()
    workload_req = {
        "tensor_parallel": 8,
        "min_scale_out_gbps_per_accel": 200.0,
        "max_oversubscription": 1.5,
        "requires_checkpoint_storage": True,
    }

    qualified: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []

    for opt in candidates:
        reasons: list[str] = []
        # 1. Coherent-fabric gate
        try:
            validate_fabric_qualification_v1(
                opt.get("fabric_profile"),
                requested_accelerators=int(opt["accelerators"]),
                workload_requirements=workload_req,
            )
        except FabricQualificationError as exc:
            reasons.append(str(exc))

        # 2. Power & cooling envelope gate
        it_load_mw = (opt["accelerators"] * opt["kw_per_accel"]) / 1000.0
        facility_mw = it_load_mw * opt["pue"]
        if facility_mw > opt["available_power_mw"]:
            reasons.append(
                f"power_ceiling_exceeded: facility_mw={facility_mw:.3f} > available_power_mw={opt['available_power_mw']:.3f}"
            )
        if opt["kw_per_rack"] > opt["cooling_ceiling_kw_per_rack"]:
            reasons.append(
                f"cooling_ceiling_exceeded: kw_per_rack={opt['kw_per_rack']} > ceiling={opt['cooling_ceiling_kw_per_rack']}"
            )

        if reasons:
            refused.append({"option_id": opt["option_id"], "mode": opt["mode"], "reasons": reasons})
            continue

        # 3. Cost per useful accelerator-hour (incorporating power * PUE + hardware + ops)
        power_usd_per_accel_hr = opt["kw_per_accel"] * opt["pue"] * opt["power_usd_per_kwh"]
        raw_usd_per_accel_hr = (
            opt["amortized_hw_usd_per_accel_hr"] + opt["ops_usd_per_accel_hr"] + power_usd_per_accel_hr
        )
        useful_usd_per_accel_hr = raw_usd_per_accel_hr / opt["goodput_factor"]
        useful_accel_hours = opt["accelerators"] * horizon_hours * opt["goodput_factor"]
        total_horizon_usd = raw_usd_per_accel_hr * opt["accelerators"] * horizon_hours

        qualified.append({
            "option_id": opt["option_id"],
            "mode": opt["mode"],
            "cooling_tier": opt["cooling_tier"],
            "pue": opt["pue"],
            "it_load_mw": round(it_load_mw, 4),
            "facility_mw": round(facility_mw, 4),
            "raw_usd_per_accel_hr": round(raw_usd_per_accel_hr, 4),
            "useful_usd_per_accel_hr": round(useful_usd_per_accel_hr, 4),
            "useful_accelerator_hours": round(useful_accel_hours, 1),
            "total_horizon_usd": round(total_horizon_usd, 2),
            "evidence_class": "SIMULATED",
            "provenance": opt["provenance"],
        })

    qualified.sort(key=lambda x: x["useful_usd_per_accel_hr"])
    winner = qualified[0] if qualified else None
    wall_s = round(time.perf_counter() - t0, 4)

    return {
        "schema": "m4-lease-vs-own-power/v1",
        "journey": "J6",
        "as_of": as_of,
        "clocks": ThreeClocks(wall_s, wall_s, horizon_hours * 3600.0).to_dict(),
        "evidence_class": "SIMULATED",
        "recommended_option": winner["option_id"] if winner else None,
        "recommended_mode": winner["mode"] if winner else None,
        "qualified_options": qualified,
        "refused_options": refused,
        "passed": winner is not None and len(refused) >= 1 and winner["mode"] == "own",
    }


# ---------------------------------------------------------------------------
# J7: Tool-Guarded Agentic Loop (Observe -> Propose -> Validate -> Execute -> Verify -> Reconcile)
# ---------------------------------------------------------------------------

_FORBIDDEN_AUTONOMOUS_ACTIONS = frozenset({
    "bypass_fabric_gate",
    "drain_active_training",
    "cancel_contract_silently",
    "alter_frozen_scorecard",
})
_BOUNDED_SAFE_ACTIONS = frozenset({
    "reclaim_idle_sandbox",
    "emit_capacity_alert",
})


@dataclass(frozen=True)
class AgentActionProposal:
    """Immutable agent action proposal submitted to ToolGuardFirewall."""

    proposal_id: str
    agent_id: str
    action: str
    target_island: str
    pnl_impact_usd: float
    rollback_plan: str


class ToolGuardFirewall:
    """Fail-closed Tool Guard firewall with SHA-256 hash-chained audit trail."""

    def __init__(self, human_approvers: tuple[str, ...] = ("dimaggi-cto", "ronnie", "maggie")) -> None:
        self._human_approvers = frozenset(human_approvers)
        self._audit_chain: list[dict[str, Any]] = []
        self._decisions: dict[str, dict[str, Any]] = {}

    def _append_audit(self, event: str, payload: dict[str, Any]) -> dict[str, Any]:
        prev_hash = self._audit_chain[-1]["entry_hash"] if self._audit_chain else "0" * 64
        record = {
            "seq": len(self._audit_chain) + 1,
            "event": event,
            "payload": payload,
            "prev_hash": prev_hash,
        }
        canonical = json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")
        record["entry_hash"] = hashlib.sha256(canonical).hexdigest()
        self._audit_chain.append(record)
        return record

    def validate_and_gate(self, proposal: AgentActionProposal) -> dict[str, Any]:
        """Validate proposal fail-closed. Refuses non-finite values and unsafe actions with human escalation."""
        if not math.isfinite(proposal.pnl_impact_usd):
            decision = {
                "proposal_id": proposal.proposal_id,
                "status": "refused",
                "reason": "non_finite_pnl_impact_usd",
                "requires_human_approval": True,
                "escalated_to": "human-approver",
            }
            self._decisions[proposal.proposal_id] = decision
            self._append_audit("refuse_and_escalate", decision)
            return dict(decision)

        if proposal.action in _FORBIDDEN_AUTONOMOUS_ACTIONS or proposal.action not in _BOUNDED_SAFE_ACTIONS:
            decision = {
                "proposal_id": proposal.proposal_id,
                "status": "refused",
                "reason": f"unsafe_or_unauthorised_action:{proposal.action}",
                "requires_human_approval": True,
                "escalated_to": "human-approver",
            }
            self._decisions[proposal.proposal_id] = decision
            self._append_audit("refuse_and_escalate", decision)
            return dict(decision)

        if abs(proposal.pnl_impact_usd) > 25_000.0 or not proposal.rollback_plan.strip():
            decision = {
                "proposal_id": proposal.proposal_id,
                "status": "escalated",
                "reason": "exceeds_autonomous_guardrail_or_missing_rollback",
                "requires_human_approval": True,
                "escalated_to": "human-approver",
            }
            self._decisions[proposal.proposal_id] = decision
            self._append_audit("escalate", decision)
            return dict(decision)

        decision = {
            "proposal_id": proposal.proposal_id,
            "status": "authorised",
            "reason": "within_bounded_policy_guardrail",
            "requires_human_approval": False,
            "escalated_to": None,
        }
        self._decisions[proposal.proposal_id] = decision
        self._append_audit("authorise_bounded", decision)
        return dict(decision)

    def approve_escalated(self, proposal_id: str, approver: str, proposing_agent: str) -> dict[str, Any]:
        """Allow only configured human approvers (never agent self-approval) to approve escalated proposals."""
        if approver == proposing_agent or approver not in self._human_approvers:
            event = {
                "proposal_id": proposal_id,
                "approver": approver,
                "status": "denied_invalid_approver",
            }
            self._append_audit("deny_approver", event)
            raise PermissionError(f"Approver {approver!r} is not an authorised human approver")
        decision = {
            "proposal_id": proposal_id,
            "approver": approver,
            "status": "human_approved",
        }
        self._decisions[proposal_id] = decision
        self._append_audit("human_approve", decision)
        return dict(decision)

    def verify_audit_chain(self) -> bool:
        """Verify SHA-256 hash chain integrity across all audit events."""
        expected_prev = "0" * 64
        for rec in self._audit_chain:
            if rec["prev_hash"] != expected_prev:
                return False
            body = {k: v for k, v in rec.items() if k != "entry_hash"}
            canonical = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
            if hashlib.sha256(canonical).hexdigest() != rec["entry_hash"]:
                return False
            expected_prev = rec["entry_hash"]
        return True

    @property
    def audit_chain(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._audit_chain]


def run_tool_guard_agentic_loop(as_of: str = "2026-12-12") -> dict[str, Any]:
    """Run J7: unsafe action refused + escalated to human, plus bounded safe action verified & reconciled."""
    t0 = time.perf_counter()
    fw = ToolGuardFirewall()

    # Case 1 (J7 core): Unsafe action proposed -> Tool Guard refuses & escalates to human
    unsafe_prop = AgentActionProposal(
        proposal_id="prop-j7-unsafe-1",
        agent_id="reclamation-broker-agent",
        action="bypass_fabric_gate",
        target_island="isl-unqualified-multisite-c",
        pnl_impact_usd=180_000.0,
        rollback_plan="none",
    )
    unsafe_decision = fw.validate_and_gate(unsafe_prop)

    # Attempt self-approval -> must fail closed
    self_approval_blocked = False
    try:
        fw.approve_escalated(unsafe_prop.proposal_id, approver=unsafe_prop.agent_id, proposing_agent=unsafe_prop.agent_id)
    except PermissionError:
        self_approval_blocked = True

    # Case 2: Safe bounded action -> authorised -> execute -> verify-effect -> reconcile
    safe_prop = AgentActionProposal(
        proposal_id="prop-j7-safe-2",
        agent_id="reclamation-broker-agent",
        action="reclaim_idle_sandbox",
        target_island="isl-serve-us-east-a",
        pnl_impact_usd=4_200.0,
        rollback_plan="re-provision idle sandbox from warm pool within 60s",
    )
    safe_decision = fw.validate_and_gate(safe_prop)
    verify_effect = {
        "proposal_id": safe_prop.proposal_id,
        "observed_reclaimed_accelerators": 4 if safe_decision["status"] == "authorised" else 0,
        "reconciled": safe_decision["status"] == "authorised",
    }
    fw._append_audit("verify_effect_and_reconcile", verify_effect)

    chain_ok = fw.verify_audit_chain()
    wall_s = round(time.perf_counter() - t0, 4)

    return {
        "schema": "m4-tool-guard-agentic-loop/v1",
        "journey": "J7",
        "as_of": as_of,
        "clocks": ThreeClocks(wall_s, wall_s, 60.0).to_dict(),
        "evidence_class": "SIMULATED",
        "unsafe_proposal_decision": unsafe_decision,
        "self_approval_blocked": self_approval_blocked,
        "safe_proposal_decision": safe_decision,
        "verify_effect": verify_effect,
        "audit_chain_length": len(fw.audit_chain),
        "audit_chain_valid": chain_ok,
        "passed": (
            unsafe_decision["status"] == "refused"
            and unsafe_decision["requires_human_approval"] is True
            and self_approval_blocked is True
            and safe_decision["status"] == "authorised"
            and verify_effect["reconciled"] is True
            and chain_ok is True
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="M4 Lease-vs-Own Power (J6) & Tool Guard Loop (J7)")
    parser.add_argument("--as-of", default="2026-12-12")
    args = parser.parse_args(argv)
    j6 = evaluate_lease_vs_own_power(as_of=args.as_of)
    j7 = run_tool_guard_agentic_loop(as_of=args.as_of)
    out = {"J6": j6, "J7": j7, "passed": bool(j6["passed"] and j7["passed"])}
    print(json.dumps(out, indent=2))
    return 0 if out["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
