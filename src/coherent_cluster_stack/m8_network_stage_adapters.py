"""M8 Typed Network & Optical Failover Stage Adapters for Coherent-Cluster Stack.

Integrates two hardened public networking repositories as typed `stage-envelope/v1` stages
without copying component internals and without touching `scorecard/`:
  1. `fabric_cost_per_bit` -> `dimaggi-ai/network-vs-more-gpus` (`netcap.fabric_cost_per_bit`)
  2. `optical_failover`    -> `dimaggi-ai/optical-circuit-intent` (`ocintent.failover_economics`)

Every stage:
  - Calls Contract v1 `validate_fabric_qualification_v1` directly BEFORE any downstream economics.
  - Uses the component module when mounted on `PYTHONPATH`
    (`binding_mode="live_component_module"`), and falls back transparently to a contract-preserving
    deterministic stub (`binding_mode="contract_stub_component_unmounted"`) in standalone CI clones.
    Stub success exercises the contract only. Economics require the corresponding mounted
    simulation and a passing stage. Verify checkouts against the BOM pins before running.
  - Routes optical failover cutover proposals through `ToolGuardGate` in `contracts.py`.
  - Emits strict JSON (`allow_nan=False`), canonical `YYYY-MM-DD` dates, and `SIMULATED` evidence.
"""

from __future__ import annotations

import argparse
import copy
import datetime
import hashlib
import importlib
import importlib.util
import json
import math
import pathlib
import re
import sys
from typing import Any, Dict, Optional

from coherent_cluster_stack.contracts import (
    FabricQualificationError,
    ToolGuardGate,
    validate_fabric_qualification_v1,
)
from coherent_cluster_stack.pipeline import build_j1_qualified_request

AS_OF_M8 = "2026-12-26"
_ISO_DATE_RE = re.compile(r"\A\d{4}-\d{2}-\d{2}\Z")
BOM_PATH = pathlib.Path(__file__).resolve().parents[2] / "bom" / "components.lock.json"

M8_STAGE_COMPONENTS = {
    "fabric_cost_per_bit": "network-vs-more-gpus",
    "optical_failover": "optical-circuit-intent",
}
_VALID_TRANSPORTS = frozenset({"infiniband_ndr", "rocev2_pfc_ecn", "ultra_ethernet_spray"})
_VALID_OPTICAL_TECH = frozenset({"mems_3d_ocs", "lc_wavelength_ocs", "electrical_spine_baseline"})
_UNMOUNTED = "contract_stub_component_unmounted"
_MODEL_OUTPUTS = {
    "fabric_cost_per_bit": (
        "effective_goodput_ratio", "useful_accelerator_hours", "useful_petabits_delivered",
        "network_power_mw", "equivalent_extra_raw_gpus_to_match_nonblocking",
        "cost_per_useful_petabit_usd", "cost_per_useful_accelerator_hour_usd",
    ),
    "optical_failover": (
        "avoids_collective_timeout", "saved_useful_accel_hours_per_fault",
        "annualized_goodput_gain_pp", "payback_months", "cost_per_useful_accelerator_hour_usd",
    ),
}


def _preview_digest(stage: str, request: Dict[str, Any], as_of: str, ref: str) -> str:
    """Identify preview inputs, including capacity and demand, separately from component digests."""
    inputs = {
        "mode": _UNMOUNTED,
        "stage": stage,
        "ref": ref,
        "as_of": as_of,
        "journey_id": request.get("journey_id"),
        "site_id": request.get("site_id"),
        "workload_id": request.get("workload_id"),
        "requested_accelerators": request["requested_accelerators"],
        "fabric_profile": request["fabric_profile"],
        "workload_requirements": request["workload_requirements"],
        "scenario": request.get(stage),
    }
    encoded = json.dumps(inputs, sort_keys=True, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def _withhold_economics(stage: str, payload: Dict[str, Any], reason: str) -> None:
    """Withhold decision metrics without fabricating a zero cost, gain or recovery time."""
    payload["economics_unavailable_reason"] = reason
    for field in _MODEL_OUTPUTS[stage]:
        payload[field] = None
    if stage == "optical_failover":
        payload["payback_unavailable_reason"] = reason


def _parse_iso_date(value: Any, label: str) -> datetime.date:
    if type(value) is not str or _ISO_DATE_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be canonical YYYY-MM-DD, got {value!r}")
    return datetime.date.fromisoformat(value)


def _require_strict_bool(value: Any, label: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{label} must be a strict bool, got {type(value).__name__}")
    return value


def _require_pos_int(value: Any, label: str, *, allow_zero: bool = False) -> int:
    lo = 0 if allow_zero else 1
    if type(value) is not int or value < lo:
        raise ValueError(f"{label} must be an int >= {lo}, got {value!r}")
    return value


def _require_finite_float(
    value: Any,
    label: str,
    *,
    lo: float = -math.inf,
    hi: float = math.inf,
    strict_lo: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"{label} must be finite numeric, got {value!r}")
    v = float(value)
    if (v <= lo if strict_lo else v < lo) or v > hi:
        raise ValueError(f"{label}={v} outside allowed bounds [{lo}, {hi}]")
    return v


def _load_bom_pins() -> Dict[str, Dict[str, Any]]:
    raw = json.loads(BOM_PATH.read_text(encoding="utf-8"))
    by_name = {c["name"]: c for c in raw.get("public_components", [])}
    return {
        stage: {
            "component": comp,
            "repo": by_name[comp]["repo"],
            "ref": by_name[comp]["ref"],
        }
        for stage, comp in M8_STAGE_COMPONENTS.items()
        if comp in by_name
    }


def _stage_envelope(
    stage: str,
    status: str,
    payload: Dict[str, Any],
    provenance: str,
    as_of: str = AS_OF_M8,
    evidence_class: str = "SIMULATED",
    refusal_reason: Optional[str] = None,
) -> Dict[str, Any]:
    _parse_iso_date(as_of, "as_of")
    preview = payload["binding_mode"] == _UNMOUNTED
    payload["economics_unavailable_reason"] = None
    if preview or status != "ok":
        reason = "component_unmounted" if status == "ok" else f"stage_{status}"
        _withhold_economics(stage, payload, reason)
        # Report final stage admission. A component result cannot override
        # a refused cutover, and a successful preview supplies no qualification.
        if stage == "optical_failover":
            payload["optical_envelope_admitted"] = False
            payload["coherent_cluster_admitted"] = False
            reasons = payload.setdefault("refusal_reasons", [])
            if refusal_reason and not reasons:
                reasons.append(refusal_reason)
        else:
            payload["coherent_fabric_qualified"] = False
    env = {
        "schema_version": "stage-envelope/v1",
        "stage": stage,
        "status": status,
        "evidence_class": evidence_class,
        "as_of": as_of,
        "provenance": provenance,
        "refusal_reason": refusal_reason,
        "payload": payload,
    }
    json.dumps(env, allow_nan=False)
    return env


def _try_import_component(dotted_name: str, rel_py_path: str) -> Optional[Any]:
    """Import component module; if package __init__ has an optional third-party dep, load pure-stdlib leaf file."""
    try:
        return importlib.import_module(dotted_name)
    except ImportError:
        pass
    for base in sys.path:
        if not base:
            continue
        candidate = pathlib.Path(base) / rel_py_path
        if candidate.is_file():
            mod_key = f"_m8_direct_{dotted_name.replace('.', '_')}"
            if mod_key in sys.modules:
                return sys.modules[mod_key]
            spec = importlib.util.spec_from_file_location(mod_key, str(candidate))
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[mod_key] = mod
                spec.loader.exec_module(mod)
                return mod
    return None


def build_m8_default_request() -> Dict[str, Any]:
    """Default coherent-cluster request exercising both M8 networking stages."""
    base = build_j1_qualified_request()
    return {
        **base,
        "journey_id": "M8_integrated_network_stages",
        "as_of": AS_OF_M8,
        "fabric_cost_per_bit": {
            "fabric_transport": "infiniband_ndr",
            "allreduce_share": 0.55,
            "alltoall_moe_share": 0.30,
            "checkpoint_burst_share": 0.15,
            "adaptive_routing_enabled": True,
            "cnp_ecn_tuned": True,
            "horizon_hours": 720.0,
            "accelerator_hour_cost_usd": 2.80,
            "network_port_capex_amortized_usd_per_accel_hour": 0.22,
            "network_power_watts_per_accel": 65.0,
            "energy_price_usd_per_kwh": 0.075,
            "pue": 1.15,
        },
        "optical_failover": {
            "profile_id": "ocs-mems-prestaged",
            "switch_technology": "mems_3d_ocs",
            "reconfig_ms": 20.0,
            "pre_staged_backup_paths": True,
            "insertion_loss_db": 2.2,
            "max_optical_budget_db": 4.5,
            "capex_per_spare_port_usd": 3_200.0,
            "active_optical_links": 128,
            "spare_radix_ports": 16,
            "failed_links": 4,
            "min_gang_accelerators": 960,
            "annual_spine_faults": 12.0,
            "collective_timeout_ms": 150.0,
            "checkpoint_interval_minutes": 30.0,
            "rollback_recovery_minutes": 18.0,
            "hourly_cost_per_accelerator_usd": 2.80,
            "run_hours": 720.0,
            "estimated_pnl_impact_usd": 14_000.0,
            "rollback_plan": "Restore original spine waveband map after optical transceiver replacement.",
        },
    }


def run_fabric_cost_per_bit_stage(
    request: Dict[str, Any],
    *,
    as_of: str = AS_OF_M8,
) -> Dict[str, Any]:
    """Stage 1: Per-flow fabric cost-per-bit & congestion-tail economics behind Contract v1."""
    _parse_iso_date(as_of, "as_of")
    pins = _load_bom_pins()["fabric_cost_per_bit"]
    try:
        qual = validate_fabric_qualification_v1(
            request.get("fabric_profile"),
            request.get("requested_accelerators"),
            workload_requirements=request.get("workload_requirements"),
            reference_date=as_of,
        )
    except FabricQualificationError as exc:
        return _stage_envelope(
            "fabric_cost_per_bit",
            "refused",
            {
                "component_pin": pins,
                "binding_mode": "refused_before_component_call",
                "coherent_fabric_qualified": False,
                "cost_per_useful_petabit_usd": None,
                "cost_per_useful_accelerator_hour_usd": None,
            },
            provenance=f"{pins['component']}@{pins['ref'][:7]}",
            as_of=as_of,
            refusal_reason=str(exc),
        )

    cfg = copy.deepcopy(request.get("fabric_cost_per_bit") or {})
    accels = _require_pos_int(request["requested_accelerators"], "requested_accelerators")
    transport = str(cfg.get("fabric_transport", "infiniband_ndr"))
    if transport not in _VALID_TRANSPORTS:
        raise ValueError(f"unsupported fabric_transport: {transport!r}")
    allreduce = _require_finite_float(cfg.get("allreduce_share", 0.55), "allreduce_share", lo=0.0, hi=1.0)
    alltoall = _require_finite_float(cfg.get("alltoall_moe_share", 0.30), "alltoall_moe_share", lo=0.0, hi=1.0)
    ckpt_share = _require_finite_float(cfg.get("checkpoint_burst_share", 0.15), "checkpoint_burst_share", lo=0.0, hi=1.0)
    if abs((allreduce + alltoall + ckpt_share) - 1.0) > 1e-6:
        raise ValueError("traffic shares must sum to 1.0")
    adaptive = _require_strict_bool(cfg.get("adaptive_routing_enabled", True), "adaptive_routing_enabled")
    cnp_tuned = _require_strict_bool(cfg.get("cnp_ecn_tuned", True), "cnp_ecn_tuned")
    horizon_h = _require_finite_float(cfg.get("horizon_hours", 720.0), "horizon_hours", lo=1.0, hi=87_600.0)
    accel_hr_usd = _require_finite_float(cfg.get("accelerator_hour_cost_usd", 2.80), "accelerator_hour_cost_usd", lo=0.01, hi=500.0)
    net_capex_hr = _require_finite_float(cfg.get("network_port_capex_amortized_usd_per_accel_hour", 0.22), "network_port_capex_amortized_usd_per_accel_hour", lo=0.0, hi=100.0)
    net_watts = _require_finite_float(cfg.get("network_power_watts_per_accel", 65.0), "network_power_watts_per_accel", lo=1.0, hi=2000.0)
    energy_kwh = _require_finite_float(cfg.get("energy_price_usd_per_kwh", 0.075), "energy_price_usd_per_kwh", lo=0.0, hi=5.0)
    pue = _require_finite_float(cfg.get("pue", 1.15), "pue", lo=1.0, hi=3.0)

    fcb_mod = _try_import_component("netcap.fabric_cost_per_bit", "netcap/fabric_cost_per_bit.py")
    if fcb_mod is not None:
        fp = request["fabric_profile"]
        su, so = fp["scale_up"], fp["scale_out"]
        ckpt_raw = fp["storage"]["checkpoint_bandwidth_gbps"]
        ckpt_param = None if ckpt_raw is None else fcb_mod.DatedParam(float(ckpt_raw), "Contract v1 storage pin", as_of, "ASSUMPTION")
        fabric_spec = fcb_mod.CoherentFabricSpec(
            fabric_id=qual["fabric_id"],
            fabric_transport=transport,
            single_coherent_site=True,
            accelerators=accels,
            max_accelerators_per_fabric=int(qual["max_accelerators_per_fabric"]),
            scale_up_domain_size=int(qual["domain_size"]),
            failure_domains=tuple(fp["failure_domains"]),
            scale_up_bw_gbps_unidir=fcb_mod.DatedParam(
                float(qual["scale_up_bw_gbps"]),
                su["bandwidth_gbps_per_accelerator_unidirectional"]["source"],
                su["bandwidth_gbps_per_accelerator_unidirectional"]["as_of"],
                "EXTERNAL",
            ),
            scale_out_bw_gbps=fcb_mod.DatedParam(
                float(qual["scale_out_bw_gbps"]),
                so["bandwidth_gbps_per_accelerator"]["source"],
                so["bandwidth_gbps_per_accelerator"]["as_of"],
                "EXTERNAL",
            ),
            scale_out_oversubscription=fcb_mod.DatedParam(
                float(qual["oversubscription"]),
                so["oversubscription"]["source"],
                so["oversubscription"]["as_of"],
                "ASSUMPTION",
            ),
            checkpoint_bw_gbps=ckpt_param,
            checkpoint_bw_note=str(fp["storage"].get("note") or ""),
        )
        wreq = request.get("workload_requirements") or {}
        req_obj = fcb_mod.WorkloadFabricRequirements(
            min_scale_up_domain_size=int(wreq.get("min_scale_up_domain", 1)),
            min_scale_up_bw_gbps_unidir=float(wreq.get("min_scale_up_bw_gbps_unidir", 1600.0)),
            min_scale_out_bw_gbps=float(wreq.get("min_scale_out_gbps_per_accel", 100.0)),
            max_oversubscription=float(wreq.get("max_oversubscription", 2.0)),
            min_checkpoint_bw_gbps_per_accel=float(wreq.get("min_checkpoint_gbps_per_accel", 0.0)),
        )
        wl = fcb_mod.WorkloadFlowProfile(
            workload_id=str(request.get("journey_id", "m8-flow")),
            allreduce_share=allreduce,
            alltoall_moe_share=alltoall,
            checkpoint_burst_share=ckpt_share,
            adaptive_routing_enabled=adaptive,
            cnp_ecn_tuned=cnp_tuned,
            requirements=req_obj,
            horizon_hours=horizon_h,
        )
        econ = fcb_mod.FabricEconomicsSpec(
            accelerator_hour_cost_usd=fcb_mod.DatedParam(accel_hr_usd, "M8 econ assumption", as_of, "ASSUMPTION"),
            network_port_capex_amortized_usd_per_accel_hour=fcb_mod.DatedParam(net_capex_hr, "M8 net capex assumption", as_of, "ASSUMPTION"),
            network_power_watts_per_accel=fcb_mod.DatedParam(net_watts, "M8 net power assumption", as_of, "ASSUMPTION"),
            energy_price_usd_per_kwh=fcb_mod.DatedParam(energy_kwh, "M8 energy price assumption", as_of, "ASSUMPTION"),
            pue=fcb_mod.DatedParam(pue, "M8 PUE assumption", as_of, "ASSUMPTION"),
        )
        res = fcb_mod.evaluate_fabric_cost_per_bit(fabric_spec, wl, econ, reference_date=as_of, clock_date=as_of)
        binding_mode = "live_component_module"
        payload_data = {
            "fabric_transport": transport,
            "coherent_fabric_qualified": res["coherent_fabric_qualified"],
            "cnp_ecn_tuning_applicable": res["cnp_ecn_tuning_applicable"],
            "effective_goodput_ratio": res["effective_goodput_ratio"],
            "useful_accelerator_hours": res["useful_accelerator_hours"],
            "useful_petabits_delivered": res["useful_petabits_delivered"],
            "cost_per_useful_petabit_usd": res["cost_per_useful_petabit_usd"],
            "cost_per_useful_accelerator_hour_usd": res["cost_per_useful_accelerator_hour_usd"],
            "network_power_mw": res["network_power_mw"],
            "equivalent_extra_raw_gpus_to_match_nonblocking": res["equivalent_extra_raw_gpus_to_match_nonblocking"],
            "zero_useful_output_reason": res.get("zero_useful_output_reason"),
            "input_digest": res["input_digest"],
        }
    else:
        binding_mode = _UNMOUNTED
        payload_data = {
            "fabric_transport": transport,
            "coherent_fabric_qualified": False,
            "cnp_ecn_tuning_applicable": transport == "rocev2_pfc_ecn",
            "zero_useful_output_reason": None,
            "input_digest": _preview_digest("fabric_cost_per_bit", request, as_of, pins["ref"]),
        }

    stage_ok = fcb_mod is None or bool(payload_data["coherent_fabric_qualified"])
    return _stage_envelope(
        "fabric_cost_per_bit",
        "ok" if stage_ok else "refused",
        {"component_pin": pins, "binding_mode": binding_mode, "fabric_id": qual["fabric_id"], **payload_data},
        provenance=f"{pins['component']}@{pins['ref'][:7]} ({binding_mode})",
        as_of=as_of,
        refusal_reason=None if stage_ok else "unqualified_fabric_for_flow_workload",
    )


def run_optical_failover_stage(
    request: Dict[str, Any],
    *,
    gate: Optional[ToolGuardGate] = None,
    as_of: str = AS_OF_M8,
) -> Dict[str, Any]:
    """Stage 2: Optical Circuit Switch failover & reconfiguration economics behind Contract v1 + Tool Guard."""
    ref_date = _parse_iso_date(as_of, "as_of")
    pins = _load_bom_pins()["optical_failover"]
    try:
        qual = validate_fabric_qualification_v1(
            request.get("fabric_profile"),
            request.get("requested_accelerators"),
            workload_requirements=request.get("workload_requirements"),
            reference_date=as_of,
        )
    except FabricQualificationError as exc:
        return _stage_envelope(
            "optical_failover",
            "refused",
            {
                "component_pin": pins,
                "binding_mode": "refused_before_component_call",
                "optical_envelope_admitted": False,
                "coherent_cluster_admitted": False,
            },
            provenance=f"{pins['component']}@{pins['ref'][:7]}",
            as_of=as_of,
            refusal_reason=str(exc),
        )

    cfg = copy.deepcopy(request.get("optical_failover") or {})
    accels = _require_pos_int(request["requested_accelerators"], "requested_accelerators")
    tech = str(cfg.get("switch_technology", "mems_3d_ocs"))
    if tech not in _VALID_OPTICAL_TECH:
        raise ValueError(f"unsupported switch_technology: {tech!r}")
    has_optical = tech != "electrical_spine_baseline"
    profile_id = str(cfg.get("profile_id", f"m8-{tech}"))
    reconfig_ms = _require_finite_float(cfg.get("reconfig_ms", 20.0), "reconfig_ms", lo=0.01, hi=600_000.0)
    pre_staged = _require_strict_bool(cfg.get("pre_staged_backup_paths", True), "pre_staged_backup_paths")
    ins_loss = None if not has_optical else _require_finite_float(cfg.get("insertion_loss_db", 2.2), "insertion_loss_db", lo=0.0, hi=50.0)
    max_budget = None if not has_optical else _require_finite_float(cfg.get("max_optical_budget_db", 4.5), "max_optical_budget_db", lo=0.1, hi=50.0)
    capex_port = _require_finite_float(cfg.get("capex_per_spare_port_usd", 3_200.0), "capex_per_spare_port_usd", lo=0.0, hi=1_000_000.0)
    active_links = _require_pos_int(cfg.get("active_optical_links", 128), "active_optical_links")
    spare_ports = _require_pos_int(cfg.get("spare_radix_ports", 16), "spare_radix_ports", allow_zero=True)
    failed_links = _require_pos_int(cfg.get("failed_links", 4), "failed_links")
    min_gang = _require_pos_int(cfg.get("min_gang_accelerators", 960), "min_gang_accelerators")
    if failed_links > active_links or min_gang > accels:
        raise ValueError("failed_links must be <= active_optical_links and min_gang_accelerators <= requested_accelerators")
    annual_faults = _require_finite_float(cfg.get("annual_spine_faults", 12.0), "annual_spine_faults", lo=0.0, hi=10_000.0)
    timeout_ms = _require_finite_float(cfg.get("collective_timeout_ms", 150.0), "collective_timeout_ms", lo=0.1, hi=600_000.0)
    ckpt_min = _require_finite_float(cfg.get("checkpoint_interval_minutes", 30.0), "checkpoint_interval_minutes", lo=0.5, hi=1440.0)
    rollback_min = _require_finite_float(cfg.get("rollback_recovery_minutes", 18.0), "rollback_recovery_minutes", lo=0.1, hi=1440.0)
    hourly_usd = _require_finite_float(cfg.get("hourly_cost_per_accelerator_usd", 2.80), "hourly_cost_per_accelerator_usd", lo=0.01, hi=500.0)
    run_hours = _require_finite_float(cfg.get("run_hours", 720.0), "run_hours", lo=1.0, hi=87_600.0)
    pnl_impact = _require_finite_float(cfg.get("estimated_pnl_impact_usd", 14_000.0), "estimated_pnl_impact_usd")
    rollback_plan = str(cfg.get("rollback_plan", "Restore original spine waveband map after hardware replacement."))

    # Tool Guard check on optical failover cutover action
    active_gate = gate if gate is not None else ToolGuardGate()
    unrecovered = max(0, failed_links - spare_ports) if has_optical else failed_links
    surviving_est = math.floor(accels * (1.0 - unrecovered / active_links))
    tool_name = "drain_active_training" if surviving_est < min_gang else "execute_hotswap_cutover"
    tg_decision = active_gate.submit_proposal(
        proposal_id=f"m8-ocs-{qual['fabric_id']}-{profile_id}-{failed_links}",
        agent_id="m8-optical-failover-adapter",
        tool_name=tool_name,
        proposed_params={
            "fabric_id": qual["fabric_id"],
            "profile_id": profile_id,
            "failed_links": failed_links,
            "spare_radix_ports": spare_ports,
            "surviving_accelerators": surviving_est,
            "min_gang_accelerators": min_gang,
        },
        pnl_impact_usd=pnl_impact,
        rollback_plan=rollback_plan,
        evidence_class="SIMULATED",
    )

    ofe_mod = _try_import_component("ocintent.failover_economics", "ocintent/failover_economics.py")
    if ofe_mod is not None:
        fp = request["fabric_profile"]
        upstream = ofe_mod.UpstreamFabricQualification(
            qualification_id=f"ccs-v1-{qual['fabric_id']}",
            site_id=qual["site_id"],
            fabric_id=qual["fabric_id"],
            workload_id=str(request.get("journey_id", "m8-workload")),
            scale_up_domain_size=int(qual["domain_size"]),
            scale_out_bw_gbps_per_accel=float(qual["scale_out_bw_gbps"]),
            storage_checkpoint_bw_gbps=float(qual["checkpoint_bandwidth_gbps"] or 0.0),
            qualified_as_of=as_of,
            evidence_class="SIMULATED",
        )
        cluster = ofe_mod.OpticalFabricCluster(
            fabric_id=qual["fabric_id"],
            single_coherent_site=True,
            accelerators=accels,
            max_accelerators_per_fabric=int(qual["max_accelerators_per_fabric"]),
            scale_up_domain_size=int(qual["domain_size"]),
            min_gang_accelerators=min_gang,
            active_optical_links=active_links,
            spare_radix_ports=spare_ports,
            failure_domains=tuple(fp["failure_domains"]),
        )
        profile = ofe_mod.OcsSwitchProfile(
            profile_id=profile_id,
            switch_technology=tech,
            reconfig_ms=reconfig_ms,
            pre_staged_backup_paths=pre_staged,
            capex_per_spare_port_usd=capex_port,
            as_of=as_of,
            source="M8 optical failover profile assumption",
            evidence_class="ASSUMPTION",
            insertion_loss_db=ins_loss,
            max_optical_budget_db=max_budget,
        )
        scen = ofe_mod.FailoverScenario(
            failed_links=failed_links,
            annual_spine_faults=annual_faults,
            collective_timeout_ms=timeout_ms,
            checkpoint_interval_minutes=ckpt_min,
            rollback_recovery_minutes=rollback_min,
            hourly_cost_per_accelerator_usd=hourly_usd,
            run_hours=run_hours,
        )
        res = ofe_mod.evaluate_failover_economics(
            cluster, profile, scen,
            reference_date=as_of,
            upstream_qualification=upstream,
            current_date=ref_date,
        )
        binding_mode = "live_component_module"
        payload_data = {
            "profile_id": res.profile_id,
            "switch_technology": res.switch_technology,
            "has_optical_path": res.has_optical_path,
            "optical_envelope_admitted": res.optical_envelope_admitted,
            "coherent_cluster_admitted": res.coherent_cluster_admitted,
            "optical_link_budget_status": res.optical_link_budget_status,
            "spare_radix_status": res.spare_radix_status,
            "avoids_collective_timeout": res.avoids_collective_timeout,
            "saved_useful_accel_hours_per_fault": res.saved_useful_accel_hours_per_fault,
            "annualized_goodput_gain_pp": res.annualized_goodput_gain_pp,
            "payback_months": res.payback_months,
            "payback_unavailable_reason": res.payback_unavailable_reason,
            "cost_per_useful_accelerator_hour_usd": res.cost_per_useful_accelerator_hour_usd,
            "refusal_reasons": list(res.refusal_reasons),
            "input_digest": res.input_digest,
        }
    else:
        binding_mode = _UNMOUNTED
        reasons = []
        if has_optical and ins_loss is not None and max_budget is not None and ins_loss > max_budget:
            reasons.append("optical_link_budget_exceeded")
        if surviving_est < min_gang:
            reasons.append("surviving_accelerators_below_min_gang")
        admitted_opt = len(reasons) == 0
        payload_data = {
            "profile_id": profile_id,
            "switch_technology": tech,
            "has_optical_path": has_optical,
            "optical_envelope_admitted": admitted_opt,
            "coherent_cluster_admitted": admitted_opt,
            "optical_link_budget_status": "not_applicable_electrical_spine" if not has_optical else ("pass" if "optical_link_budget_exceeded" not in reasons else "exceeded"),
            "spare_radix_status": "not_applicable_electrical_spine" if not has_optical else ("sufficient" if unrecovered == 0 else "degraded"),
            "refusal_reasons": reasons,
            "input_digest": _preview_digest("optical_failover", request, as_of, pins["ref"]),
        }

    status = "ok"
    refusal_reason = None
    if tg_decision["status"] == "refused":
        status = "refused"
        refusal_reason = tg_decision["reason"]
    elif not payload_data["coherent_cluster_admitted"]:
        status = "refused"
        refusal_reason = ";".join(payload_data["refusal_reasons"]) or "optical_envelope_refused"
    elif tg_decision["status"] == "escalated":
        status = "escalated"

    return _stage_envelope(
        "optical_failover",
        status,
        {
            "component_pin": pins,
            "binding_mode": binding_mode,
            "fabric_id": qual["fabric_id"],
            "tool_guard_decision": tg_decision,
            **payload_data,
        },
        provenance=f"{pins['component']}@{pins['ref'][:7]} ({binding_mode})",
        as_of=as_of,
        refusal_reason=refusal_reason,
    )


def run_m8_network_stages(
    request: Optional[Dict[str, Any]] = None,
    *,
    gate: Optional[ToolGuardGate] = None,
    as_of: str = AS_OF_M8,
) -> Dict[str, Any]:
    """Run both M8 typed networking stages sequentially and return a strict JSON report."""
    req = copy.deepcopy(request) if request is not None else build_m8_default_request()
    active_gate = gate if gate is not None else ToolGuardGate()

    fcb_env = run_fabric_cost_per_bit_stage(req, as_of=as_of)
    ocs_env = run_optical_failover_stage(req, gate=active_gate, as_of=as_of)

    stages = [fcb_env, ocs_env]
    statuses = [s["status"] for s in stages]
    if "refused" in statuses:
        overall = "refused"
    elif "escalated" in statuses:
        overall = "escalated"
    else:
        overall = "ok"

    # Standalone calls retain each admitted model's simulation. In the joint
    # report, a refused or pending proposal must not leave an actionable quote.
    if overall != "ok":
        for stage in stages:
            if stage["payload"]["economics_unavailable_reason"] is None:
                _withhold_economics(stage["stage"], stage["payload"], f"report_{overall}")

    report = {
        "schema_version": "m8-network-stages/v1",
        "economics_complete": all(s["payload"]["economics_unavailable_reason"] is None for s in stages),
        "as_of": as_of,
        "evidence_class": "SIMULATED",
        "overall_status": overall,
        "bom_pins": _load_bom_pins(),
        "stages": stages,
        "audit_chain_length": len(active_gate.audit_trail),
        "audit_chain_valid": active_gate.verify_audit_chain(),
    }
    json.dumps(report, allow_nan=False)
    return report


M8_MCP_TOOLS = [
    {
        "name": "run_m8_network_stages",
        "description": "Execute typed per-flow fabric cost-per-bit and optical failover economics stages behind Contract v1 and Tool Guard.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "as_of": {"type": "string", "pattern": "^\\d{4}-\\d{2}-\\d{2}$"},
                "fabric_transport": {"type": "string", "enum": ["infiniband_ndr", "rocev2_pfc_ecn", "ultra_ethernet_spray"]},
                "switch_technology": {"type": "string", "enum": ["mems_3d_ocs", "lc_wavelength_ocs", "electrical_spine_baseline"]},
            },
        },
    }
]


def handle_m8_mcp_request(req: Dict[str, Any]) -> Dict[str, Any]:
    """Typed JSON-RPC 2.0 MCP handler for M8 networking stages under Tool Guard."""
    req_id = req.get("id")
    method = req.get("method")
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": copy.deepcopy(M8_MCP_TOOLS)}}
    if method == "tools/call":
        params = req.get("params") or {}
        if params.get("name") == "run_m8_network_stages":
            args = params.get("arguments") or {}
            payload = build_m8_default_request()
            if "fabric_transport" in args:
                payload["fabric_cost_per_bit"]["fabric_transport"] = args["fabric_transport"]
            if "switch_technology" in args:
                payload["optical_failover"]["switch_technology"] = args["switch_technology"]
            report = run_m8_network_stages(payload, gate=ToolGuardGate(), as_of=args.get("as_of", payload["as_of"]))
            return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "json", "json": report}]}}
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Unknown tool"}}
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown method: {method}"}}


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Coherent-Cluster Stack M8 Network Stage Adapters")
    parser.add_argument("--as-of", default=AS_OF_M8, help="Canonical reference date YYYY-MM-DD")
    args = parser.parse_args(argv)
    report = run_m8_network_stages(as_of=args.as_of)
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0 if report["overall_status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
