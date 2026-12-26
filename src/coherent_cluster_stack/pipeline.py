"""M1 10-Stage Coherent-Cluster Stack Pipeline (Stub Chain with J1 Success & J2 Refusal)."""

from __future__ import annotations

import math
from decimal import Decimal
from typing import Any, Dict, List, Optional

from coherent_cluster_stack.contracts import (
    FabricQualificationError,
    ToolGuardGate,
    validate_fabric_qualification_v1,
)

AS_OF_DEFAULT = "2026-12-11"

PIPELINE_STAGES = (
    "demand",
    "contracts_lease_vs_own",
    "fabric_qualification",
    "placement_and_scheduling",
    "network",
    "reliability_and_reserve",
    "serving_and_token_factory",
    "dispatch_and_load_balancing",
    "power_and_cooling",
    "decision_report",
)


def _envelope(
    stage: str,
    status: str,
    payload: Dict[str, Any],
    provenance: str,
    evidence_class: str = "SIMULATED",
    refusal_reason: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "schema_version": "stage-envelope/v1",
        "stage": stage,
        "status": status,
        "evidence_class": evidence_class,
        "as_of": AS_OF_DEFAULT,
        "provenance": provenance,
        "refusal_reason": refusal_reason,
        "payload": payload,
    }


def build_j1_qualified_request() -> Dict[str, Any]:
    """J1 (Success): Qualified single-site HGX H200 SXM coherent cluster (1,024 GPUs)."""
    return {
        "journey_id": "J1_qualified_coherent_cluster",
        "requested_accelerators": 1024,
        "horizon_hours": 168.0,
        "target_tpm_slo": 2_400_000.0,
        "hourly_fixed_usd": 2.60,
        "workload_requirements": {
            "min_scale_up_domain": 8,
            "min_scale_out_gbps_per_accel": 200.0,
            "min_checkpoint_gbps_per_accel": 1.0,
            "max_oversubscription": 2.0,
        },
        "workload_requirements_provenance": {
            "evidence_class": "ASSUMPTION",
            "source": "J1 synchronous 1,024-GPU dense training assumption (TP=8, >=200 Gbps/accel effective scale-out, >=1.0 Gbps/accel checkpoint, <=2:1 oversubscription)",
            "as_of": "2026-12-12",
        },
        "fabric_profile": {
            "schema_version": "fabric-qualification/v1",
            "fabric_id": "fab-h200-sxm-site-a",
            "family": "nvidia_hgx_h200_sxm",
            "is_single_coherent_site": True,
            "sites": ["site-a"],
            "scale_up": {
                "domain_size": {
                    "value": 8,
                    "source": "NVIDIA HGX H200 SXM Datasheet (8-way NVSwitch)",
                    "as_of": "2026-01-15",
                },
                "bandwidth_gbps_per_accelerator_unidirectional": {
                    "value": 3600.0,
                    "source": "NVIDIA HGX H200 SXM Datasheet (900 GB/s bidirectional = 3,600 Gbps/dir)",
                    "as_of": "2026-01-15",
                },
            },
            "scale_out": {
                "bandwidth_gbps_per_accelerator": {
                    "value": 400.0,
                    "source": "NVIDIA Quantum-2 InfiniBand NDR 400 Gbps reference architecture",
                    "as_of": "2026-01-15",
                },
                "oversubscription": {
                    "value": 1.0,
                    "source": "Non-blocking 1:1 rail-optimized fat-tree assumption",
                    "as_of": "2026-12-11",
                },
                "max_accelerators_per_fabric": {
                    "value": 32768,
                    "source": "Single-site SuperPOD coherent ceiling assumption",
                    "as_of": "2026-12-11",
                },
            },
            "storage": {
                "checkpoint_bandwidth_gbps": 8192.0,
                "note": "Parallel NVMe flash tier assumption (8 Gbps/GPU)",
            },
            "failure_domains": ["hall-a-spine-1", "hall-a-spine-2"],
        },
    }


def build_j2_unqualified_request() -> Dict[str, Any]:
    """J2 (Refusal): Complete, valid 2-way PCIe profile that fails a tensor-parallel-8 training job."""
    return {
        "journey_id": "J2_refusal_workload_fabric_mismatch",
        "requested_accelerators": 512,
        "horizon_hours": 720.0,
        "target_tpm_slo": 0.0,
        "hourly_fixed_usd": 1.60,
        "workload_requirements": {
            "min_scale_up_domain": 8,
            "min_scale_out_gbps_per_accel": 200.0,
            "min_checkpoint_gbps_per_accel": 0.5,
        },
        "fabric_profile": {
            "schema_version": "fabric-qualification/v1",
            "fabric_id": "fab-pcie-pairs-site-1",
            "family": "pcie_pairs_100g",
            "is_single_coherent_site": True,
            "sites": ["site-1"],
            "scale_up": {
                "domain_size": {
                    "value": 2,
                    "source": "PCIe 2-way bridge assumption (J2 scenario)",
                    "as_of": "2026-12-11",
                },
                "bandwidth_gbps_per_accelerator_unidirectional": {
                    "value": 512.0,
                    "source": "PCIe Gen5 x16 unidirectional assumption",
                    "as_of": "2026-12-11",
                },
            },
            "scale_out": {
                "bandwidth_gbps_per_accelerator": {
                    "value": 100.0,
                    "source": "100G Ethernet NIC assumption (J2 scenario)",
                    "as_of": "2026-12-11",
                },
                "oversubscription": {
                    "value": 3.0,
                    "source": "3:1 oversubscribed Ethernet assumption (J2 scenario)",
                    "as_of": "2026-12-11",
                },
                "max_accelerators_per_fabric": {
                    "value": 1024,
                    "source": "Single-site PCIe pool ceiling assumption",
                    "as_of": "2026-12-11",
                },
            },
            "storage": {
                "checkpoint_bandwidth_gbps": 102.4,
                "note": "0.2 Gbps/accel across 512 GPUs (J2 scenario assumption)",
            },
            "failure_domains": ["rack-group-1"],
        },
    }


def build_j3_multisite_request() -> Dict[str, Any]:
    """J3 (Multi-site refusal): Two sites claimed as one coherent fabric (must fail closed)."""
    j1 = build_j1_qualified_request()
    j1["journey_id"] = "J3_refusal_multisite_as_one_fabric"
    j1["fabric_profile"]["is_single_coherent_site"] = False
    j1["fabric_profile"]["sites"] = ["site-1", "site-2"]
    return j1


def run_stack_pipeline(request: Dict[str, Any], gate: Optional[ToolGuardGate] = None) -> Dict[str, Any]:
    """Execute the 10-stage Coherent-Cluster Stack chain (M1 synthetic stub implementation)."""
    req_accels = request.get("requested_accelerators")
    horizon_h = request.get("horizon_hours", 168.0)
    hourly_fixed = request.get("hourly_fixed_usd", 2.60)
    if type(req_accels) is not int or req_accels <= 0:
        raise ValueError("requested_accelerators must be a positive integer")
    if type(horizon_h) not in (int, float) or not 0 < horizon_h < math.inf:
        raise ValueError("horizon_hours must be finite and positive")
    if type(hourly_fixed) not in (int, float) or not 0 <= hourly_fixed < math.inf:
        raise ValueError("hourly_fixed_usd must be finite and non-negative")
    try:
        raw_hours = req_accels * float(horizon_h)
        cost = raw_hours * float(hourly_fixed)
    except OverflowError as exc:
        raise ValueError("Demand or price exceeds the supported range") from exc
    if not math.isfinite(raw_hours) or not math.isfinite(cost):
        raise ValueError("Demand or cost exceeds the supported range")

    tg = gate if gate is not None else ToolGuardGate()
    journey_id = str(request["journey_id"])
    stages: List[Dict[str, Any]] = []

    def stop(stage: str, outcome: str, reason: str, provenance: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        stages.append(_envelope(stage, outcome, payload, provenance, refusal_reason=reason))
        return {
            "schema_version": "decision-report/v1",
            "journey_id": journey_id,
            "outcome": outcome,
            "evidence_class": "SIMULATED",
            "as_of": AS_OF_DEFAULT,
            "refusal_reason": reason,
            "metrics": {
                "useful_accelerator_hours": 0.0,
                "cost_per_useful_accel_hour_usd": None,
                "tokens_per_minute_at_slo": 0.0,
                "recovery_time_seconds": 0.0,
                "refused_bad_capacity_rate": float(stage == "fabric_qualification"),
                "human_interventions": int(outcome == "escalated"),
            },
            "stages": stages,
            "audit_trail": tg.audit_trail,
        }

    def guard_stop(stage: str, decision: str, audit: Dict[str, Any]) -> Dict[str, Any]:
        outcome = "refused" if decision == "deny" else "escalated"
        reason = audit.get("reason") if isinstance(audit, dict) else None
        return stop(stage, outcome, reason or f"Gate decision: {decision}", "tool-guard-action/v1", {})

    # Stage 1: Demand (Ledgerline interface stub)
    stages.append(
        _envelope(
            "demand",
            "ok",
            {"requested_accelerators": req_accels, "raw_accelerator_hours": raw_hours},
            provenance="ledgerline@a841aa4 (M1 synthetic demand stub)",
        )
    )

    # Stage 2: Contracts & Lease-vs-Own
    # Show at least two decimal places without rounding away sub-cent prices.
    whole, _, fraction = format(Decimal(str(hourly_fixed or 0)), "f").partition(".")
    price_label = f"{whole}.{fraction.ljust(2, '0')}"
    stages.append(
        _envelope(
            "contracts_lease_vs_own",
            "ok",
            {"mode": "fixed_take_or_pay", "hourly_fixed_usd": hourly_fixed, "horizon_cost_usd": round(cost, 2)},
            provenance=f"contracts_stub/v1 (ASSUMPTION ${price_label}/hr)",
        )
    )

    # Stage 3: Fabric Qualification (fail-closed gate — coherent clusters, never raw accelerators)
    try:
        qual = validate_fabric_qualification_v1(
            request.get("fabric_profile"),
            req_accels,
            workload_requirements=request.get("workload_requirements"),
        )
    except FabricQualificationError as exc:
        return stop("fabric_qualification", "refused", str(exc), "fabric-qualification/v1",
                    {"requested_accelerators": req_accels})

    stages.append(
        _envelope("fabric_qualification", "ok", qual, provenance="fabric-qualification/v1")
    )

    # Check the simulated unit rate before placement. Raw hours cancel in the
    # ratio, so rounding the displayed useful hours must not change the price.
    collective_overhead = round(0.08 * qual["oversubscription"] * (400.0 / qual["scale_out_bw_gbps"]), 4)
    reserve_share = 0.04
    goodput = max(0.1, round(1.0 - 0.02 - collective_overhead - reserve_share - 0.06, 4))
    unrounded_useful_hours = raw_hours * goodput
    if unrounded_useful_hours == 0:
        raise ValueError("useful_accelerator_hours is below the supported range")
    cost_per_useful_hr = hourly_fixed / goodput
    if not math.isfinite(cost_per_useful_hr):
        raise ValueError("cost_per_useful_accel_hour_usd exceeds the supported range")
    cost_per_useful_hr = round(cost_per_useful_hr, 4)

    # Stage 4: Placement & Scheduling (Tool Guard protected)
    decision, placement_res, audit = tg.execute_guarded(
        action_id=f"{journey_id}-place",
        tool_name="place_coherent_slices",
        proposed_params={"accelerators": float(req_accels), "domain_size": float(qual["domain_size"])},
        executor=lambda p: {"placed_accelerators": req_accels, "fragmentation_loss": 0.02},
    )
    if decision != "allow":
        return guard_stop("placement_and_scheduling", decision, audit)
    stages.append(_envelope("placement_and_scheduling", "ok", placement_res or {}, provenance="scheduler-vs-more-gpus stub"))

    # Stage 5: Network (intra-fabric collectives + agentic networking public stub)
    stages.append(
        _envelope(
            "network",
            "ok",
            {"collective_overhead_share": collective_overhead, "agentic_networking_mode": "public_stub"},
            provenance="network-vs-more-gpus + agentic_networking/v1 public stub",
        )
    )

    # Stage 6: Reliability & Hot-Swap Reserve (Tool Guard protected)
    decision, reserve_res, audit = tg.execute_guarded(
        action_id=f"{journey_id}-reserve",
        tool_name="allocate_hotswap_reserve",
        proposed_params={"reserve_share": reserve_share},
        executor=lambda p: {"warm_spare_share": reserve_share, "recovery_time_seconds": 180.0},
    )
    if decision != "allow":
        return guard_stop("reliability_and_reserve", decision, audit)
    stages.append(_envelope("reliability_and_reserve", "ok", reserve_res or {}, provenance="reliability-economics stub"))

    # Stage 7: Serving & Token Factory (public stub interface for separate internal engine)
    # Preserve sub-centihour demand when display rounding would erase it.
    useful_hours = round(unrounded_useful_hours, 2) or unrounded_useful_hours
    tpm_at_slo = round(req_accels * goodput * 3_100.0, 1)
    stages.append(
        _envelope(
            "serving_and_token_factory",
            "ok",
            {"goodput_ratio": goodput, "tokens_per_minute_at_slo": tpm_at_slo, "engine_mode": "public_stub"},
            provenance="token_factory/v1 public stub",
        )
    )

    # Stage 8: Dispatch & Load Balancing
    stages.append(
        _envelope(
            "dispatch_and_load_balancing",
            "ok",
            {"kv_prefix_hit_rate": 0.72, "p99_ttft_ms": 145.0},
            provenance="dispatch_stub/v1",
        )
    )

    # Stage 9: Power & Cooling
    it_load_mw = round((req_accels * 1.25) / 1000.0, 3)
    gross_mw = round(it_load_mw * 1.25, 3)
    stages.append(
        _envelope(
            "power_and_cooling",
            "ok",
            {"pue": 1.25, "it_load_mw": it_load_mw, "gross_power_mw": gross_mw},
            provenance="cooling-pue-ladder + compute-power-placement stub (PUE=1.25 ASSUMPTION)",
        )
    )

    # Stage 10: Decision Report (public stub interface)
    stages.append(
        _envelope(
            "decision_report",
            "ok",
            {"recommended": True, "cost_per_useful_accel_hour_usd": cost_per_useful_hr},
            provenance="decision_report/v1 public stub",
        )
    )

    return {
        "schema_version": "decision-report/v1",
        "journey_id": journey_id,
        "outcome": "approved",
        "evidence_class": "SIMULATED",
        "as_of": AS_OF_DEFAULT,
        "metrics": {
            "useful_accelerator_hours": useful_hours,
            "cost_per_useful_accel_hour_usd": cost_per_useful_hr,
            "tokens_per_minute_at_slo": tpm_at_slo,
            "recovery_time_seconds": 180.0,
            "refused_bad_capacity_rate": 0.0,
            "human_interventions": 0,
        },
        "stages": stages,
        "audit_trail": tg.audit_trail,
    }
