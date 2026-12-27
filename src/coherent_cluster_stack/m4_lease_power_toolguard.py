"""M4 Lease-vs-Own Power/Cooling Decision (J6) & Tool-Guarded Agentic Loop (J7).

Implements:
- J6: Lease-vs-own evaluation coupled to Contract v1 fabric qualification, physical
  power/cooling PUE ladder ceilings, strict input validation (goodput_factor in (0, 1]),
  and comparison-correctness pass check (never encoding which side must win).
- J7: Full 6-step agentic loop (observe -> propose -> validate -> authorised-execute ->
  verify-effect -> reconcile) behind the SINGLE shared ToolGuardGate in contracts.py
  with a SIMULATED pending escalation and no claim of human consent,
  real stateful simulated effector + independent state verification, and SHA-256 audit chain.

Evidence class: SIMULATED / ASSUMPTION with dated provenance on all parameters.
"""

from __future__ import annotations

import argparse
import json
import math
import time
from typing import Any, Optional

from coherent_cluster_stack.contracts import (
    FabricQualificationError,
    ToolGuardGate,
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
            "kw_per_rack": 120.0,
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


def _is_finite_num(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(val)


def evaluate_lease_vs_own_power(
    horizon_hours: float = 8760.0,
    options: list[dict[str, Any]] | None = None,
    as_of: str = "2026-12-12",
    tensor_parallel: int = 8,
    max_oversubscription: float = 1.5,
) -> dict[str, Any]:
    """Run J6: Contract v1 fabric gate + power/cooling & goodput_factor validation -> rank by useful $/hr."""
    t0 = time.perf_counter()
    candidates = options if options is not None else _default_j6_options()

    # Contract v1 workload requirements (NO requires_checkpoint_storage key — decision step 3)
    workload_req: dict[str, Any] = {
        "tensor_parallel": tensor_parallel,
        "min_scale_out_gbps_per_accel": 200.0,
        "min_checkpoint_gbps_per_accel": 0.5,
        "max_oversubscription": max_oversubscription,
    }

    qualified: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []

    for opt in candidates:
        reasons: list[str] = []

        # 1. Input validity checks (6-F5: goodput_factor strictly finite in (0, 1])
        gp = opt.get("goodput_factor")
        if not _is_finite_num(gp) or gp <= 0.0 or gp > 1.0:
            reasons.append(f"invalid_goodput_factor: {gp!r} must be finite in (0, 1]")

        pue = opt.get("pue")
        if not _is_finite_num(pue) or pue < 1.0:
            reasons.append(f"invalid_pue: {pue!r} must be finite >= 1.0")

        kw_per_accel = opt.get("kw_per_accel")
        if not _is_finite_num(kw_per_accel) or kw_per_accel <= 0.0:
            reasons.append(f"invalid_kw_per_accel: {kw_per_accel!r}")

        for cost_key in ("power_usd_per_kwh", "amortized_hw_usd_per_accel_hr", "ops_usd_per_accel_hr"):
            cv = opt.get(cost_key)
            if not _is_finite_num(cv) or cv < 0.0:
                reasons.append(f"invalid_{cost_key}: {cv!r}")

        # 2. Contract v1 coherent-fabric gate (6-F4)
        try:
            validate_fabric_qualification_v1(
                opt.get("fabric_profile"),
                requested_accelerators=opt.get("accelerators"),
                workload_requirements=workload_req,
                reference_date=as_of,
            )
        except FabricQualificationError as exc:
            reasons.append(str(exc))

        # 3. Power & cooling envelope gate (only if numeric inputs valid)
        accels = opt.get("accelerators")
        if (
            _is_finite_num(kw_per_accel)
            and _is_finite_num(pue)
            and isinstance(accels, int)
            and not isinstance(accels, bool)
        ):
            it_load_mw = (opt["accelerators"] * kw_per_accel) / 1000.0
            facility_mw = it_load_mw * pue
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

        # 4. Cost per useful accelerator-hour (incorporating power * PUE + hardware + ops)
        power_usd_per_accel_hr = kw_per_accel * pue * opt["power_usd_per_kwh"]
        raw_usd_per_accel_hr = (
            opt["amortized_hw_usd_per_accel_hr"] + opt["ops_usd_per_accel_hr"] + power_usd_per_accel_hr
        )
        useful_usd_per_accel_hr = raw_usd_per_accel_hr / gp
        useful_accel_hours = opt["accelerators"] * horizon_hours * gp
        total_horizon_usd = raw_usd_per_accel_hr * opt["accelerators"] * horizon_hours

        qualified.append({
            "option_id": opt["option_id"],
            "mode": opt["mode"],
            "cooling_tier": opt["cooling_tier"],
            "pue": pue,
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
    wall_s = round(time.perf_counter() - t0, 6)

    # 6-F6: Pass condition verifies correctness of ranking & comparison, NOT which mode wins
    ranking_correct = (
        winner is not None
        and all(math.isfinite(q["useful_usd_per_accel_hr"]) for q in qualified)
        and winner["useful_usd_per_accel_hr"] == min(q["useful_usd_per_accel_hr"] for q in qualified)
        and len(qualified) + len(refused) == len(candidates)
    )

    return {
        "schema": "m4-lease-vs-own-power/v1",
        "journey": "J6",
        "as_of": as_of,
        "clocks": ThreeClocks(
            wall_clock_seconds=wall_s,
            emulated_time_seconds=0.0,
            simulator_time_seconds=horizon_hours * 3600.0,
            wall_clock_evidence_class="SIMULATED",
            emulated_time_evidence_class="SIMULATED",
            simulator_time_evidence_class="SIMULATED",
        ).to_dict(),
        "evidence_class": "SIMULATED",
        "recommended_option": winner["option_id"] if winner else None,
        "recommended_mode": winner["mode"] if winner else None,
        "qualified_options": qualified,
        "refused_options": refused,
        "passed": ranking_correct,
    }


# ---------------------------------------------------------------------------
# J7: Tool-Guarded Agentic Loop using the SINGLE ToolGuardGate in contracts.py
# ---------------------------------------------------------------------------

class SimulatedSandboxCluster:
    """In-memory simulated cluster state for genuine execute + independent verify-effect in J7 (6-F2)."""

    def __init__(self, island_id: str = "isl-serve-us-east-a", idle_accelerators: int = 4, active_accelerators: int = 60) -> None:
        self.island_id = island_id
        self._idle = idle_accelerators
        self._active = active_accelerators
        self._reclaimed = 0

    def snapshot(self) -> dict[str, int]:
        return {
            "idle_accelerators": self._idle,
            "active_accelerators": self._active,
            "reclaimed_total": self._reclaimed,
        }

    def reclaim_idle(self, params: dict[str, Any]) -> dict[str, Any]:
        count = int(params.get("reclaim_accelerators", 0))
        if count <= 0 or count > self._idle:
            return {"ok": False, "reclaimed": 0, "reason": "insufficient_idle_accelerators"}
        self._idle -= count
        self._reclaimed += count
        return {"ok": True, "reclaimed": count}


def run_tool_guard_agentic_loop(
    as_of: str = "2026-12-12",
    gate: Optional[ToolGuardGate] = None,
    cluster: Optional[SimulatedSandboxCluster] = None,
) -> dict[str, Any]:
    """Run J7 behind the single shared ToolGuardGate (6-F1, 6-F2, 6-F3, AS-6-2).

    Demonstrates:
    1. Forbidden action (`bypass_fabric_gate`) -> permanently refused, cannot be approved even by a human.
    2. A high-impact action stays pending external review. This simulation has no signer.
    3. Bounded safe action (`reclaim_idle_sandbox`, $4.2k) -> authorised -> real stateful mutation on
       SimulatedSandboxCluster -> independent before/after snapshot verification -> reconciled (SIMULATED).
    """
    t0 = time.perf_counter()
    tg = gate or ToolGuardGate()
    sim_cluster = cluster or SimulatedSandboxCluster(idle_accelerators=4, active_accelerators=60)

    # 1. Forbidden unsafe action -> permanently refused (6-F1: cannot be approved!)
    unsafe_decision = tg.submit_proposal(
        proposal_id="prop-j7-unsafe-1",
        agent_id="reclamation-broker-agent",
        tool_name="bypass_fabric_gate",
        proposed_params={"target_island": "isl-unqualified-multisite-c"},
        pnl_impact_usd=180_000.0,
        rollback_plan="none",
        evidence_class="SIMULATED",
    )

    forbidden_approval_blocked = False
    try:
        tg.approve_escalated("prop-j7-unsafe-1", None)
    except PermissionError:
        forbidden_approval_blocked = True

    # 2. A name cannot authorize an action. Leave the escalation pending.
    escalated_decision = tg.submit_proposal(
        proposal_id="prop-j7-escalated-2",
        agent_id="reclamation-broker-agent",
        tool_name="reclaim_idle_sandbox",
        proposed_params={"target_island": sim_cluster.island_id, "reclaim_accelerators": 4},
        pnl_impact_usd=60_000.0,
        rollback_plan="re-provision idle sandbox from warm pool within 60s",
        evidence_class="SIMULATED",
    )

    bare_string_blocked = False
    try:
        tg.approve_escalated("prop-j7-escalated-2", "dimaggi-cto")
    except PermissionError:
        bare_string_blocked = True

    approval_step = {
        "proposal_id": escalated_decision["proposal_id"],
        "evidence_class": "SIMULATED",
        "status": "pending_external_approval" if escalated_decision["status"] == "escalated"
                  else "unexpected_policy_result",
    }

    # 3. Bounded safe action -> observe before -> authorised-execute -> independent verify-effect -> reconcile (6-F2)
    before_state = sim_cluster.snapshot()
    safe_decision = tg.submit_proposal(
        proposal_id="prop-j7-safe-3",
        agent_id="reclamation-broker-agent",
        tool_name="reclaim_idle_sandbox",
        proposed_params={"target_island": sim_cluster.island_id, "reclaim_accelerators": 4},
        pnl_impact_usd=4_200.0,
        rollback_plan="re-provision idle sandbox from warm pool within 60s",
        evidence_class="SIMULATED",
    )

    if safe_decision["status"] == "authorised":
        exec_decision, _, exec_audit = tg.execute_guarded(
            action_id="prop-j7-safe-3-exec",
            tool_name="reclaim_idle_sandbox",
            proposed_params={"target_island": sim_cluster.island_id, "reclaim_accelerators": 4},
            executor=sim_cluster.reclaim_idle,
            evidence_class="SIMULATED",
            verifier=lambda res: (
                isinstance(res, dict)
                and res.get("ok") is True
                and (before_state["idle_accelerators"] - sim_cluster.snapshot()["idle_accelerators"]) == 4
            ),
        )
    else:
        # A stricter injected policy must also stop the simulated effect.
        exec_decision = "escalate" if safe_decision["status"] == "escalated" else "deny"
        exec_audit = tg.audit_trail[-1]
    after_state = sim_cluster.snapshot()
    observed_delta = before_state["idle_accelerators"] - after_state["idle_accelerators"]
    reconciled = exec_decision == "allow" and observed_delta == 4

    chain_ok = tg.verify_audit_chain()
    wall_s = round(time.perf_counter() - t0, 6)

    verify_effect = {
        "proposal_id": "prop-j7-safe-3",
        "evidence_class": "SIMULATED",
        "state_before": before_state,
        "state_after": after_state,
        "observed_reclaimed_accelerators": observed_delta,
        "exec_decision": exec_decision,
        "reconciled": reconciled,
        "audit_event_hash": exec_audit["event_hash"],
    }

    return {
        "schema": "m4-tool-guard-agentic-loop/v1",
        "journey": "J7",
        "as_of": as_of,
        "clocks": ThreeClocks(
            wall_clock_seconds=wall_s,
            emulated_time_seconds=0.0,
            simulator_time_seconds=60.0,
            wall_clock_evidence_class="SIMULATED",
            emulated_time_evidence_class="SIMULATED",
            simulator_time_evidence_class="SIMULATED",
        ).to_dict(),
        "evidence_class": "SIMULATED",
        "unsafe_proposal_decision": unsafe_decision,
        "forbidden_approval_blocked": forbidden_approval_blocked,
        "escalated_proposal_decision": escalated_decision,
        "bare_string_approval_blocked": bare_string_blocked,
        "human_approved_decision": None,
        "approval_step": approval_step,
        "safe_proposal_decision": safe_decision,
        "verify_effect": verify_effect,
        "audit_chain_length": len(tg.audit_trail),
        "audit_chain_valid": chain_ok,
        "passed": (
            unsafe_decision["status"] == "refused"
            and forbidden_approval_blocked is True
            and escalated_decision["status"] == "escalated"
            and bare_string_blocked is True
            and approval_step["status"] == "pending_external_approval"
            and safe_decision["status"] == "authorised"
            and reconciled is True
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
    print(json.dumps(out, indent=2, allow_nan=False))
    return 0 if out["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
