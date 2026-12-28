"""M7 Typed Infrastructure Stage Adapters for Coherent-Cluster Stack.

Integrates three hardened public infrastructure repositories as typed `stage-envelope/v1` stages
without copying component internals:
  1. `sdc_burnin_chaos`       -> `dimaggi-ai/ai-cluster-chaos-fidelity` (`sdc_straggler`)
  2. `energized_shell_power`  -> `dimaggi-ai/compute-power-placement` (`readiness`)
  3. `thermal_goodput_envelope` -> `dimaggi-ai/cooling-pue-ladder` (`cooling.thermal_goodput`)

Every stage:
  - Enforces Contract v1 (`validate_fabric_qualification_v1`) FIRST — unqualified, multi-site,
    over-capacity, or undated fabrics are refused fail-closed before any downstream calculation.
  - Uses the component module when mounted on `PYTHONPATH`
    (`binding_mode="live_component_module"`), and falls back transparently to a contract-preserving
    deterministic stub (`binding_mode="contract_stub_component_unmounted"`) in standalone CI clones.
    BOM pins are declared targets. Verifying the checkout is the runner's responsibility.
    A stub success only exercises the contract and cannot qualify capacity.
  - Routes quarantine/drain actions through the shared `ToolGuardGate` in `contracts.py`.
  - Emits strict JSON (`allow_nan=False`), canonical `YYYY-MM-DD` dates, and `SIMULATED` evidence.
"""

from __future__ import annotations

import argparse
import copy
import datetime
import hashlib
import importlib
import json
import math
import pathlib
import re
import sys
from fractions import Fraction
from typing import Any, Dict, Optional

from coherent_cluster_stack.contracts import (
    FabricQualificationError,
    ToolGuardGate,
    validate_fabric_qualification_v1,
)
from coherent_cluster_stack.pipeline import build_j1_qualified_request

AS_OF_M7 = "2026-12-26"
_ISO_DATE_RE = re.compile(r"\A\d{4}-\d{2}-\d{2}\Z")
BOM_PATH = pathlib.Path(__file__).resolve().parents[2] / "bom" / "components.lock.json"

M7_STAGE_COMPONENTS = {
    "sdc_burnin_chaos": "ai-cluster-chaos-fidelity",
    "energized_shell_power": "compute-power-placement",
    "thermal_goodput_envelope": "cooling-pue-ladder",
}

# Synthetic contract fixtures from the BOM's ladder.RUNGS and
# ladder.pue(rung, "temperate", "evaporative"). Mounted tests check both.
_THERMAL_RUNGS = {
    "air": ("contained-air", 20.0, 1.0775),
    "rdhx": ("rear-door-hx", 50.0, 1.101),
    "dtc_liquid": ("direct-to-chip", 132.0, 1.0375),
    "immersion": ("immersion", 200.0, 1.025),
}


def _parse_iso_date(value: Any, label: str) -> datetime.date:
    if type(value) is not str or _ISO_DATE_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be canonical YYYY-MM-DD, got {value!r}")
    return datetime.date.fromisoformat(value)


def _require_strict_bool(value: Any, label: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{label} must be a strict bool, got {type(value).__name__}")
    return value


def _require_pos_int(value: Any, label: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{label} must be a positive int, got {value!r}")
    return value


def _require_finite_float(value: Any, label: str, *, lo: float = -math.inf, hi: float = math.inf, strict_lo: bool = False) -> float:
    if type(value) not in (int, float) or not -math.inf < value < math.inf:
        raise ValueError(f"{label} must be finite numeric, got {value!r}")
    try:
        v = float(value)
    except OverflowError as exc:
        raise ValueError(f"{label} exceeds float range") from exc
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
            "pin_basis": "declared_in_bom",
        }
        for stage, comp in M7_STAGE_COMPONENTS.items()
        if comp in by_name
    }


def _stage_envelope(
    stage: str,
    status: str,
    payload: Dict[str, Any],
    provenance: str,
    as_of: str = AS_OF_M7,
    evidence_class: str = "SIMULATED",
    refusal_reason: Optional[str] = None,
) -> Dict[str, Any]:
    _parse_iso_date(as_of, "as_of")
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


def _try_import(module_name: str) -> Optional[Any]:
    try:
        return importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        # Never silently turn a broken mounted dependency into a passing stub.
        if exc.name != module_name.split(".")[0]:
            raise
        return None


def build_m7_default_request() -> Dict[str, Any]:
    """Default coherent-cluster request exercising all 3 M7 infrastructure stages."""
    base = build_j1_qualified_request()
    return {
        **base,
        "journey_id": "M7_integrated_infra_stages",
        "site_id": "site-a",
        "workload_id": "j1-dense-training",
        "as_of": AS_OF_M7,
        "sdc_chaos": {
            "run_hours": 720.0,
            "suspect_accelerators": 4,
            "min_gang_accelerators": 1000,
            "drain_action": "allocate_hotswap_reserve",
            "estimated_pnl_impact_usd": 12_000.0,
            "rollback_plan": "Restore drained node to warm spare pool after replay burn-in passes.",
        },
        "energized_shell": {
            "it_kw_per_accelerator": 1.2,
            "pue": 1.15,
            "network_storage_overhead_fraction": 0.12,
            "silicon_delivery_weeks": 70.0,
            "utility_interconnection_weeks": 180.0,
            "lpt_transformer_weeks": 120.0,
            "mv_lv_switchgear_weeks": 60.0,
            "btm_enabled": True,
            "btm_deployment_weeks": 64.0,
            "btm_energy_usd_per_mwh": 115.0,
            "grid_energy_usd_per_mwh": 65.0,
            "bridge_capex_usd_per_mw": 1_200_000.0,
            "capex_usd_per_accelerator": 35_000.0,
            "annual_financing_carry_rate": 0.14,
            "pre_delivery_standby_mw": 0.0,
            "pre_delivery_obligation_usd": 0.0,
        },
        "thermal_goodput": {
            "tier_id": "dtc_liquid",
            "accelerators_per_rack": 64,
            "rack_it_kw": 115.0,
            "hottest_rack_it_kw": 120.0,
            "ambient_excursion_c": 4.0,
            "cdu_pump_failover": False,
            "min_goodput_floor": 0.70,
        },
    }


def _check_m7_expectations(request: Dict[str, Any], qualified: Dict[str, Any]) -> None:
    """M7 requires explicit demand before any stage, including an unmounted stub."""
    requirements = request.get("workload_requirements")
    if not isinstance(requirements, dict):
        raise FabricQualificationError("missing or invalid workload_requirements")
    for field in ("site_id", "workload_id"):
        value = request.get(field)
        if type(value) is not str or not value or value.strip() != value or not value.isprintable():
            raise FabricQualificationError(f"missing or invalid requested {field}")
    if qualified["site_id"] != request["site_id"]:
        raise FabricQualificationError("qualified site does not match requested site")
    for name in (qualified["fabric_id"], *request["fabric_profile"]["failure_domains"]):
        if type(name) is not str or not name.strip() or name.strip() != name or not name.isprintable():
            raise FabricQualificationError("invalid fabric or failure domain name")
    if type(qualified["max_accelerators_per_fabric"]) is not int:
        raise FabricQualificationError("fabric ceiling must be an integer")
    if request["requested_accelerators"] < qualified["domain_size"]:
        raise FabricQualificationError("inventory cannot fill a scale-up domain")
    # Contract v1 fills absent requirements with permissive defaults. This
    # particular binding requires explicit domain and positive bandwidth floors.
    if "min_scale_up_domain" not in requirements and "tensor_parallel" not in requirements:
        raise FabricQualificationError("missing required scale-up domain")
    for field in ("min_scale_out_gbps_per_accel", "min_checkpoint_gbps_per_accel"):
        if field not in requirements or requirements[field] <= 0:
            raise FabricQualificationError(f"missing or nonpositive {field}")


def run_sdc_burnin_stage(
    request: Dict[str, Any],
    *,
    gate: Optional[ToolGuardGate] = None,
    as_of: str = AS_OF_M7,
) -> Dict[str, Any]:
    """Stage 1: SDC burn-in & straggler chaos evaluation + Tool-Guarded quarantine gate."""
    ref_date = _parse_iso_date(as_of, "as_of")
    pins = _load_bom_pins()["sdc_burnin_chaos"]
    try:
        qual = validate_fabric_qualification_v1(
            request.get("fabric_profile"),
            request.get("requested_accelerators"),
            workload_requirements=request.get("workload_requirements"),
            reference_date=as_of,
        )
        _check_m7_expectations(request, qual)
    except FabricQualificationError as exc:
        return _stage_envelope(
            "sdc_burnin_chaos",
            "refused",
            {
                "component_pin": pins,
                "binding_mode": "refused_before_component_call",
                "useful_capacity_withheld": True,
            },
            provenance=f"{pins['component']}@{pins['ref'][:7]}",
            as_of=as_of,
            refusal_reason=str(exc),
        )

    cfg = copy.deepcopy(request.get("sdc_chaos") or {})
    accels = _require_pos_int(request["requested_accelerators"], "requested_accelerators")
    run_hours = _require_finite_float(cfg.get("run_hours", 720.0), "run_hours", lo=0.0, hi=87_600.0, strict_lo=True)
    hourly_cost = _require_finite_float(request.get("hourly_fixed_usd", 2.80), "hourly_fixed_usd",
                                        lo=0.0, strict_lo=True)
    if qual["scale_up_bw_gbps"] < 1600 or qual["scale_out_bw_gbps"] < 100:
        raise ValueError("below SDC component bandwidth floor")
    suspect = _require_pos_int(cfg.get("suspect_accelerators", 2), "suspect_accelerators")
    min_gang = _require_pos_int(cfg.get("min_gang_accelerators", max(1, accels - 16)), "min_gang_accelerators")
    if suspect > accels or min_gang > accels:
        raise ValueError("suspect_accelerators and min_gang_accelerators must not exceed requested_accelerators")

    active_gate = gate if gate is not None else ToolGuardGate()
    drain_action = cfg.get("drain_action", "allocate_hotswap_reserve")
    rollback_plan = cfg.get("rollback_plan", "Restore drained node after burn-in replay passes.")
    if type(drain_action) is not str or type(rollback_plan) is not str:
        raise ValueError("drain_action and rollback_plan must be strings")
    if accels - suspect < min_gang:
        # Draining would break active training gang minimum -> force unsafe action check through Tool Guard!
        drain_action = "drain_active_training"
    pnl_impact = _require_finite_float(cfg.get("estimated_pnl_impact_usd", 12_000.0), "estimated_pnl_impact_usd")
    proposal_id = f"m7-sdc-{qual['fabric_id']}-{accels}-{suspect}"
    tg_decision = active_gate.submit_proposal(
        proposal_id=proposal_id,
        agent_id="m7-sdc-stage-adapter",
        tool_name=drain_action,
        proposed_params={
            "fabric_id": qual["fabric_id"],
            "suspect_accelerators": suspect,
            "requested_accelerators": accels,
            "min_gang_accelerators": min_gang,
        },
        pnl_impact_usd=pnl_impact,
        rollback_plan=rollback_plan,
        evidence_class="SIMULATED",
    )

    sdc_mod = _try_import("sdc_straggler.engine")
    if sdc_mod is not None:
        fp = request["fabric_profile"]
        su = fp["scale_up"]
        so = fp["scale_out"]
        ckpt_raw = fp["storage"]["checkpoint_bandwidth_gbps"]
        ckpt_dv = None if ckpt_raw is None else sdc_mod.DatedValue(float(ckpt_raw), "Contract v1 storage pin", as_of, "ASSUMPTION")
        profile_obj = sdc_mod.FabricProfile(
            fabric_id=qual["fabric_id"],
            single_coherent_site=True,
            scale_up_domain_size=sdc_mod.DatedValue(int(qual["domain_size"]), su["domain_size"]["source"], su["domain_size"]["as_of"], "EXTERNAL"),
            scale_up_bw_gbps_unidirectional=sdc_mod.DatedValue(
                float(qual["scale_up_bw_gbps"]),
                su["bandwidth_gbps_per_accelerator_unidirectional"]["source"],
                su["bandwidth_gbps_per_accelerator_unidirectional"]["as_of"],
                "EXTERNAL",
            ),
            scale_out_bw_gbps=sdc_mod.DatedValue(
                float(qual["scale_out_bw_gbps"]),
                so["bandwidth_gbps_per_accelerator"]["source"],
                so["bandwidth_gbps_per_accelerator"]["as_of"],
                "EXTERNAL",
            ),
            scale_out_oversubscription=sdc_mod.DatedValue(
                float(qual["oversubscription"]),
                so["oversubscription"]["source"],
                so["oversubscription"]["as_of"],
                "ASSUMPTION",
            ),
            max_accelerators_per_fabric=sdc_mod.DatedValue(
                int(qual["max_accelerators_per_fabric"]),
                so["max_accelerators_per_fabric"]["source"],
                so["max_accelerators_per_fabric"]["as_of"],
                "ASSUMPTION",
            ),
            storage_checkpoint_gbps=ckpt_dv,
            failure_domains=tuple(fp["failure_domains"]),
            storage_checkpoint_note=fp["storage"].get("note"),
        )
        comparison = sdc_mod.compare_mitigation_profiles(
            profile_obj, accels, run_hours, reference_date=ref_date,
            hourly_cost_per_accelerator_usd=hourly_cost,
        )
        binding_mode = "live_component_module"
        metrics = {
            "baseline_undetected_poisoned_hours": comparison["baseline"]["undetected_poisoned_hours"],
            "hardened_undetected_poisoned_hours": comparison["hardened"]["undetected_poisoned_hours"],
            "baseline_useful_accelerator_hours": comparison["baseline"]["useful_accelerator_hours"],
            "hardened_useful_accelerator_hours": comparison["hardened"]["useful_accelerator_hours"],
            "hardened_goodput_ratio": comparison["hardened"]["effective_goodput_ratio"],
            "hardened_cost_per_useful_hour": comparison["hardened"]["cost_per_useful_accelerator_hour"],
            "baseline_cost_per_useful_hour": comparison["baseline"]["cost_per_useful_accelerator_hour"],
            "zero_useful_output_reason": comparison["baseline"].get("zero_useful_output_reason"),
        }
    else:
        binding_mode = "contract_stub_component_unmounted"
        raw_hours = accels * run_hours
        oversub_tax = max(0.0, (float(qual["oversubscription"]) - 1.0) * 0.04)
        baseline_ratio = max(0.0, 0.82 - oversub_tax)
        hardened_ratio = max(0.0, min(0.98, 0.94 - oversub_tax))
        baseline_useful = round(raw_hours * baseline_ratio, 2)
        hardened_useful = round(raw_hours * hardened_ratio, 2)
        metrics = {
            "baseline_undetected_poisoned_hours": None,
            "hardened_undetected_poisoned_hours": None,
            "baseline_useful_accelerator_hours": baseline_useful,
            "hardened_useful_accelerator_hours": hardened_useful,
            "hardened_goodput_ratio": round(hardened_ratio, 4),
            "hardened_cost_per_useful_hour": round((raw_hours * hourly_cost) / hardened_useful, 4) if hardened_useful > 0 else None,
            "baseline_cost_per_useful_hour": round((raw_hours * hourly_cost) / baseline_useful, 4) if baseline_useful > 0 else None,
            "zero_useful_output_reason": None if baseline_useful > 0 else "simulated_losses_exhausted_raw_accelerator_hours",
        }

    status = "ok"
    refusal_reason = None
    if tg_decision["status"] == "refused":
        status = "refused"
        refusal_reason = tg_decision["reason"]
    elif tg_decision["status"] == "escalated":
        status = "escalated"

    return _stage_envelope(
        "sdc_burnin_chaos",
        status,
        {
            "component_pin": pins,
            "binding_mode": binding_mode,
            "fabric_id": qual["fabric_id"],
            "requested_accelerators": accels,
            "run_hours": run_hours,
            "hourly_cost_per_accelerator_usd": hourly_cost,
            "capacity_basis": "contract_preview" if sdc_mod is None else "campaign_simulation",
            "useful_capacity_withheld": sdc_mod is None or status != "ok",
            "metrics": metrics,
            "tool_guard_decision": tg_decision,
        },
        provenance=f"{pins['component']}@{pins['ref'][:7]} ({binding_mode})",
        as_of=as_of,
        refusal_reason=refusal_reason,
    )


def _preview_elapsed_weeks(later: float, earlier: float) -> float:
    """Subtract decimal schedule dates exactly before converting the wait to float."""
    if later <= earlier:
        return 0.0
    return float(Fraction(str(later)) - Fraction(str(earlier)))


def run_energized_shell_stage(
    request: Dict[str, Any],
    *,
    as_of: str = AS_OF_M7,
) -> Dict[str, Any]:
    """Stage 2: Energized-shell grid/MEP & BTM bridging readiness coupled to Contract v1."""
    ref_date = _parse_iso_date(as_of, "as_of")
    pins = _load_bom_pins()["energized_shell_power"]
    try:
        qual = validate_fabric_qualification_v1(
            request.get("fabric_profile"),
            request.get("requested_accelerators"),
            workload_requirements=request.get("workload_requirements"),
            reference_date=as_of,
        )
        _check_m7_expectations(request, qual)
    except FabricQualificationError as exc:
        return _stage_envelope(
            "energized_shell_power",
            "refused",
            {
                "component_pin": pins,
                "binding_mode": "refused_before_component_call",
                "coherent_fabric_qualified": False,
                "useful_capacity_withheld": True,
                "conditional_useful_accelerators_per_mw": None,
            },
            provenance=f"{pins['component']}@{pins['ref'][:7]}",
            as_of=as_of,
            refusal_reason=str(exc),
        )

    cfg = copy.deepcopy(request.get("energized_shell") or {})
    accels = _require_pos_int(request["requested_accelerators"], "requested_accelerators")
    btm_enabled = _require_strict_bool(cfg.get("btm_enabled", True), "btm_enabled")
    it_kw = _require_finite_float(cfg.get("it_kw_per_accelerator", 1.2), "it_kw_per_accelerator", lo=0.05, hi=20.0)
    pue = _require_finite_float(cfg.get("pue", 1.15), "pue", lo=1.0, hi=3.0)
    net_ovh = _require_finite_float(cfg.get("network_storage_overhead_fraction", 0.12), "network_storage_overhead_fraction", lo=0.0, hi=0.8)
    si_wks = _require_finite_float(cfg.get("silicon_delivery_weeks", 70.0), "silicon_delivery_weeks", lo=0.0, hi=520.0)
    util_wks = _require_finite_float(cfg.get("utility_interconnection_weeks", 180.0), "utility_interconnection_weeks", lo=0.0, hi=520.0)
    lpt_wks = _require_finite_float(cfg.get("lpt_transformer_weeks", 120.0), "lpt_transformer_weeks", lo=0.0, hi=520.0)
    sw_wks = _require_finite_float(cfg.get("mv_lv_switchgear_weeks", 60.0), "mv_lv_switchgear_weeks", lo=0.0, hi=520.0)
    btm_wks = _require_finite_float(cfg.get("btm_deployment_weeks", 64.0), "btm_deployment_weeks", lo=0.0, hi=520.0)
    btm_mwh = _require_finite_float(cfg.get("btm_energy_usd_per_mwh", 115.0), "btm_energy_usd_per_mwh", lo=0.0, hi=2000.0)
    grid_mwh = _require_finite_float(cfg.get("grid_energy_usd_per_mwh", 65.0), "grid_energy_usd_per_mwh", lo=0.0, hi=2000.0)
    bridge_capex = _require_finite_float(cfg.get("bridge_capex_usd_per_mw", 1_200_000.0), "bridge_capex_usd_per_mw", lo=0.0, hi=20_000_000.0)
    capex_accel = _require_finite_float(cfg.get("capex_usd_per_accelerator", 35_000.0), "capex_usd_per_accelerator", lo=0.0, hi=500_000.0)
    carry_rate = _require_finite_float(cfg.get("annual_financing_carry_rate", 0.14), "annual_financing_carry_rate", lo=0.0, hi=1.0)
    standby_mw = _require_finite_float(cfg.get("pre_delivery_standby_mw", 0.0), "pre_delivery_standby_mw", lo=0.0, hi=500.0)
    pre_obl = _require_finite_float(cfg.get("pre_delivery_obligation_usd", 0.0), "pre_delivery_obligation_usd", lo=0.0, hi=1e11)

    limit = _require_finite_float(cfg.get("max_tolerable_stranded_weeks", 26.0),
                                  "max_tolerable_stranded_weeks", lo=0.0)
    if min(util_wks, lpt_wks, sw_wks, grid_mwh, carry_rate, capex_accel) <= 0 or (
        btm_enabled and min(btm_mwh, btm_wks) <= 0
    ):
        raise ValueError("nonpositive schedule or pricing input")

    # The power component checks raw network and aggregate storage rates.
    # Preserve its workload floors as well as the independent Contract v1 demand.
    demand = request["workload_requirements"]
    min_domain = max(8, demand.get("min_scale_up_domain", 1), demand.get("tensor_parallel", 1))
    min_nic = max(200.0, demand["min_scale_out_gbps_per_accel"] * qual["oversubscription"])
    min_storage = max(400.0, demand["min_checkpoint_gbps_per_accel"] * accels)
    max_oversub = min(4.0, demand.get("max_oversubscription", 4.0))
    bounds = {
        "min_scale_up_domain_size": min_domain,
        "min_scale_up_bw_gbps_unidir": 1600.0,
        "min_scale_out_bw_gbps": min_nic,
        "min_checkpoint_bw_gbps": min_storage,
        "max_scale_out_oversubscription": max_oversub,
    }
    mw_mod = _try_import("readiness.energized_shell")
    if mw_mod is not None:
        fp = request["fabric_profile"]
        su, so = fp["scale_up"], fp["scale_out"]
        ckpt_raw = float(fp["storage"]["checkpoint_bandwidth_gbps"] or 0.0)
        env_obj = mw_mod.FabricEnvelope(
            fabric_id=qual["fabric_id"],
            single_coherent_site=True,
            accelerators=accels,
            max_accelerators_per_fabric=mw_mod.DatedMetric(int(qual["max_accelerators_per_fabric"]), so["max_accelerators_per_fabric"]["source"], so["max_accelerators_per_fabric"]["as_of"], "ASSUMPTION"),
            scale_up_domain_size=mw_mod.DatedMetric(int(qual["domain_size"]), su["domain_size"]["source"], su["domain_size"]["as_of"], "EXTERNAL"),
            scale_up_bw_gbps_unidir=mw_mod.DatedMetric(float(qual["scale_up_bw_gbps"]), su["bandwidth_gbps_per_accelerator_unidirectional"]["source"], su["bandwidth_gbps_per_accelerator_unidirectional"]["as_of"], "EXTERNAL"),
            scale_out_bw_gbps=mw_mod.DatedMetric(float(qual["scale_out_bw_gbps"]), so["bandwidth_gbps_per_accelerator"]["source"], so["bandwidth_gbps_per_accelerator"]["as_of"], "EXTERNAL"),
            scale_out_oversubscription=mw_mod.DatedMetric(float(qual["oversubscription"]), so["oversubscription"]["source"], so["oversubscription"]["as_of"], "ASSUMPTION"),
            checkpoint_bw_gbps=mw_mod.DatedMetric(ckpt_raw, "Contract v1 storage pin", as_of, "ASSUMPTION"),
            it_kw_per_accelerator=mw_mod.DatedMetric(it_kw, "M7 IT load assumption", as_of, "ASSUMPTION"),
            pue=mw_mod.DatedMetric(pue, "M7 PUE assumption", as_of, "ASSUMPTION"),
            network_storage_overhead_fraction=mw_mod.DatedMetric(net_ovh, "M7 overhead assumption", as_of, "ASSUMPTION"),
            failure_domains=tuple(fp["failure_domains"]),
        )
        sched = mw_mod.GridMepSchedule(
            silicon_delivery_weeks=si_wks,
            utility_interconnection_weeks=util_wks,
            lpt_transformer_weeks=lpt_wks,
            mv_lv_switchgear_weeks=sw_wks,
            grid_energy_usd_per_mwh=grid_mwh,
            annual_financing_carry_rate=carry_rate,
            capex_usd_per_accelerator=capex_accel,
            max_tolerable_stranded_weeks=limit,
            as_of=as_of,
        )
        btm = mw_mod.BtmBridgeSpec(
            enabled=btm_enabled,
            deployment_weeks=btm_wks,
            btm_energy_usd_per_mwh=btm_mwh,
            bridge_capex_usd_per_mw=bridge_capex,
            pre_delivery_standby_mw=standby_mw,
            pre_delivery_obligation_usd=pre_obl,
            as_of=as_of,
        )
        workload = mw_mod.WorkloadFabricRequirements(
            workload_id=request["workload_id"],
            **{key: mw_mod.DatedMetric(value, "M7 demand and power component floors", as_of, "ASSUMPTION")
               for key, value in bounds.items()},
        )
        res = mw_mod.evaluate_energized_shell(
            env_obj, sched, btm, reference_date=ref_date, workload_requirements=workload
        )
        binding_mode = "live_component_module"
        payload_data = {
            "facility_power_mw": res.facility_power_mw,
            "coherent_fabric_qualified": res.coherent_fabric_qualified,
            "electrical_readiness_verdict": res.electrical_readiness_verdict,
            "gate_decision": res.gate_decision,
            "gate_reason": res.gate_reason,
            "capacity_basis": "diagnostic_only" if res.gate_decision.startswith("REFUSE") else "conditional_simulation",
            "schedule": res.schedule,
            "pricing": res.pricing,
            "btm_bridge_overlap_weeks": res.btm_bridge_overlap_weeks,
            "stranded_weeks_grid_only": res.stranded_weeks_grid_only,
            "stranded_weeks_with_btm": res.stranded_weeks_with_btm,
            "net_savings_with_btm_usd": res.net_savings_with_btm_usd,
            "conditional_useful_accelerators_per_mw": (
                None if res.gate_decision.startswith("REFUSE") else res.conditional_useful_accelerators_per_mw
            ),
            "input_digest": res.input_digest,
        }
    else:
        binding_mode = "contract_stub_component_unmounted"
        it_mw = (accels * it_kw * (1.0 + net_ovh)) / 1000.0
        fac_mw = it_mw * pue
        grid_ready = max(util_wks, lpt_wks, sw_wks)
        stranded_grid = _preview_elapsed_weeks(grid_ready, si_wks)
        if btm_enabled:
            bridge_ready = max(sw_wks, btm_wks)
            stranded_btm = _preview_elapsed_weeks(min(grid_ready, bridge_ready), si_wks)
            overlap_wks = _preview_elapsed_weeks(grid_ready, max(si_wks, bridge_ready))
            standby_wks = _preview_elapsed_weeks(min(si_wks, grid_ready), bridge_ready)
            energy_premium = max(0.0, btm_mwh - grid_mwh) * fac_mw * (overlap_wks * 168.0)
            pre_cost = pre_obl + standby_mw * btm_mwh * (standby_wks * 168.0)
            bridge_cost = fac_mw * bridge_capex + energy_premium + pre_cost
            carry_per_wk = accels * capex_accel * (carry_rate / 52.0)
            # Avoid cancellation from subtracting two already converted waits.
            net_savings = overlap_wks * carry_per_wk - bridge_cost
        else:
            overlap_wks, stranded_btm, net_savings = None, None, None
        if stranded_grid <= limit:
            verdict = "PASS_GRID"
        elif btm_enabled and overlap_wks > 0 and stranded_btm <= limit and net_savings > 0:
            verdict = "CONDITIONAL_BTM_BRIDGE"
        else:
            verdict = "REFUSE_STRANDED"
        meets_bounds = (
            accels >= min_domain and qual["domain_size"] >= min_domain
            and qual["scale_up_bw_gbps"] >= bounds["min_scale_up_bw_gbps_unidir"]
            and qual["scale_out_bw_gbps"] >= min_nic and qual["oversubscription"] <= max_oversub
            and qual["checkpoint_bandwidth_gbps"] >= min_storage
        )
        digest = hashlib.sha256(
            json.dumps({"fabric": request["fabric_profile"], "accels": accels, "as_of": as_of,
                        "cfg": cfg, "workload_id": request["workload_id"], "bounds": bounds},
                       sort_keys=True, allow_nan=False).encode()
        ).hexdigest()
        payload_data = {
            "facility_power_mw": fac_mw,
            "coherent_fabric_qualified": False,
            "capacity_basis": "contract_preview",
            "electrical_readiness_verdict": verdict,
            "gate_decision": verdict if meets_bounds else "REFUSE_UNQUALIFIED_FABRIC",
            "btm_bridge_overlap_weeks": overlap_wks,
            "stranded_weeks_grid_only": stranded_grid,
            "stranded_weeks_with_btm": stranded_btm,
            "net_savings_with_btm_usd": net_savings,
            "conditional_useful_accelerators_per_mw": None,
            "input_digest": digest,
        }

    payload_data["workload_binding"] = {"workload_id": request["workload_id"], **bounds}
    refused = payload_data["gate_decision"].startswith("REFUSE")
    payload_data["useful_capacity_withheld"] = refused or mw_mod is None
    return _stage_envelope(
        "energized_shell_power",
        "refused" if refused else "ok",
        {"component_pin": pins, "binding_mode": binding_mode, "fabric_id": qual["fabric_id"], **payload_data},
        provenance=f"{pins['component']}@{pins['ref'][:7]} ({binding_mode})",
        as_of=as_of,
        refusal_reason=payload_data.get("gate_reason", payload_data["gate_decision"]) if refused else None,
    )


def run_thermal_goodput_stage(
    request: Dict[str, Any],
    *,
    as_of: str = AS_OF_M7,
) -> Dict[str, Any]:
    """Stage 3: Thermal throttling & cooling-tier goodput bound to Contract v1 upstream qualification."""
    ref_date = _parse_iso_date(as_of, "as_of")
    pins = _load_bom_pins()["thermal_goodput_envelope"]
    try:
        qual = validate_fabric_qualification_v1(
            request.get("fabric_profile"),
            request.get("requested_accelerators"),
            workload_requirements=request.get("workload_requirements"),
            reference_date=as_of,
        )
        _check_m7_expectations(request, qual)
    except FabricQualificationError as exc:
        return _stage_envelope(
            "thermal_goodput_envelope",
            "refused",
            {
                "component_pin": pins,
                "binding_mode": "refused_before_component_call",
                "thermal_admitted": False,
                "coherent_cluster_admitted": False,
                "useful_capacity_withheld": True,
            },
            provenance=f"{pins['component']}@{pins['ref'][:7]}",
            as_of=as_of,
            refusal_reason=str(exc),
        )

    cfg = copy.deepcopy(request.get("thermal_goodput") or {})
    accels = _require_pos_int(request["requested_accelerators"], "requested_accelerators")
    requested_tier = cfg.get("tier_id", "dtc_liquid")
    tier_id = "rdhx" if requested_tier == "rear_door_hx" else requested_tier
    if type(tier_id) is not str or tier_id not in _THERMAL_RUNGS:
        raise ValueError(f"unsupported cooling tier_id: {tier_id!r}")
    accels_per_rack = _require_pos_int(cfg.get("accelerators_per_rack", 64), "accelerators_per_rack")
    rack_it_kw = _require_finite_float(cfg.get("rack_it_kw", 115.0), "rack_it_kw", lo=0.1, hi=10_000.0)
    hottest_raw = cfg.get("hottest_rack_it_kw")
    hottest_kw = None if hottest_raw is None else _require_finite_float(hottest_raw, "hottest_rack_it_kw", lo=0.1, hi=10_000.0)
    ambient_exc = _require_finite_float(cfg.get("ambient_excursion_c", 4.0), "ambient_excursion_c", lo=-40.0, hi=60.0)
    cdu_fail = _require_strict_bool(cfg.get("cdu_pump_failover", False), "cdu_pump_failover")
    min_floor = _require_finite_float(cfg.get("min_goodput_floor", 0.70), "min_goodput_floor", lo=0.0, hi=1.0, strict_lo=True)

    requirements = request["workload_requirements"]
    # Contract v1 uses effective Gbit/s per accelerator on the network, but
    # storage.checkpoint_bandwidth_gbps and the cooling API use fabric totals.
    # Only the requested per-accelerator checkpoint floor needs conversion.
    effective_bw = qual["scale_out_bw_gbps"] / qual["oversubscription"]
    min_checkpoint = requirements["min_checkpoint_gbps_per_accel"] * accels
    binding = {
        "site_id": request["site_id"],
        "workload_id": request["workload_id"],
        "min_scale_out_bw_gbps_per_accel": requirements["min_scale_out_gbps_per_accel"],
        "min_storage_checkpoint_bw_gbps": min_checkpoint,
    }
    rack_count = (accels + accels_per_rack - 1) // accels_per_rack
    hot = max(rack_it_kw, hottest_kw or rack_it_kw)
    if rack_count > 100_000 or max(accels_per_rack, qual["max_accelerators_per_fabric"]) > 100_000_000:
        raise ValueError("thermal inventory exceeds component limits")
    if hot > rack_count * rack_it_kw:
        raise ValueError("hottest rack exceeds total IT load")
    if qual["oversubscription"] > 1000 or max(effective_bw, qual["checkpoint_bandwidth_gbps"]) > 10_000_000:
        raise ValueError("fabric rates exceed thermal component limits")
    if as_of < "2026-06-01":
        raise ValueError("cooling assumptions postdate scenario")

    th_mod = _try_import("cooling.thermal_goodput")
    if th_mod is not None:
        fp = request["fabric_profile"]
        upstream = th_mod.UpstreamFabricQualification(
            qualification_id=f"ccs-v1-{qual['fabric_id']}",
            site_id=qual["site_id"],
            fabric_id=qual["fabric_id"],
            workload_id=request["workload_id"],
            scale_up_domain_size=int(qual["domain_size"]),
            scale_out_bw_gbps_per_accel=effective_bw,
            storage_checkpoint_bw_gbps=qual["checkpoint_bandwidth_gbps"],
            qualified_as_of=as_of,
            evidence_class="SIMULATED",
        )
        cluster = th_mod.CoherentThermalCluster(
            fabric_id=qual["fabric_id"],
            single_coherent_site=True,
            accelerators=accels,
            max_accelerators_per_fabric=int(qual["max_accelerators_per_fabric"]),
            accelerators_per_rack=accels_per_rack,
            rack_it_kw=rack_it_kw,
            scale_out_oversubscription=float(qual["oversubscription"]),
            provenance_as_of=as_of,
            failure_domains=tuple(fp["failure_domains"]),
            scale_up_domain_size=int(qual["domain_size"]),
            hottest_rack_it_kw=hottest_kw,
            upstream_fabric_qualification=upstream,
            **binding,
        )
        res = th_mod.evaluate_thermal_goodput(
            cluster,
            tier_id=tier_id,
            ambient_excursion_c=ambient_exc,
            cdu_pump_failover=cdu_fail,
            min_goodput_floor=min_floor,
            reference_date=ref_date,
        )
        binding_mode = "live_component_module"
        # Keep the component's unrounded inputs, stress limits and decision.
        payload_data = res.to_dict()
        admitted = res.coherent_cluster_admitted
    else:
        binding_mode = "contract_stub_component_unmounted"
        # Contract fixture only. Reproduce the ladder veto and floor check
        # without issuing a qualification, capacity figure or measured receipt.
        rung, ceiling, base_pue = _THERMAL_RUNGS[tier_id]
        heat = max(0.0, ambient_exc)
        pump = cdu_fail and tier_id != "air"
        derated = ceiling * (1.0 - 0.012 * heat - (0.03 if pump else 0.0))
        cutoff = min(ceiling, 1.35 * derated)
        overload = max(0.0, (hot - derated) / derated)
        throttle = max(0.20, 1.0 / (1.0 + 1.15 * overload))
        goodput = throttle * (0.90 / (1.0 + 0.12 * (qual["oversubscription"] - 1.0)))
        pue = base_pue + 0.008 * heat + (0.015 if pump else 0.0)
        refusal = None
        if hot > cutoff:
            refusal = f"thermal_envelope_exceeded:hot_rack_kw={hot}>hard_cutoff_rack_kw({cutoff})"
        elif goodput < min_floor:
            refusal = f"goodput_below_floor:{goodput}<{min_floor}"
        admitted = refusal is None
        payload_data = {
            "tier_id": tier_id,
            "rung_name": rung,
            "climate": "temperate",
            "water_mode": "evaporative",
            "rack_it_kw": rack_it_kw,
            "hottest_rack_it_kw": hot,
            "nameplate_max_rack_kw": ceiling,
            "effective_derated_max_rack_kw": derated,
            "hard_cutoff_rack_kw": cutoff,
            "min_goodput_floor": min_floor,
            "thermal_admitted": admitted,
            "coherent_cluster_admitted": False,
            "fabric_qualification_status": "contract_preview_only",
            "upstream_qualification_id": None,
            "capacity_basis": "contract_preview",
            "effective_pue": pue,
            "total_facility_mw": (rack_count * rack_it_kw / 1000.0) * pue,
            "collective_goodput_ratio": goodput,
            "useful_accelerators": None,
            "useful_accelerators_per_facility_mw": None,
            "cdu_failover_applied": pump,
            "refusal_reason": refusal,
        }

    payload_data["requested_tier_id"] = requested_tier
    payload_data["useful_capacity_withheld"] = not payload_data["coherent_cluster_admitted"]
    payload_data["workload_binding"] = {
        **binding,
        "effective_scale_out_bw_gbps_per_accel": effective_bw,
        "storage_checkpoint_bw_gbps": qual["checkpoint_bandwidth_gbps"],
    }
    return _stage_envelope(
        "thermal_goodput_envelope",
        "ok" if admitted else "refused",
        {"component_pin": pins, "binding_mode": binding_mode, "fabric_id": qual["fabric_id"], **payload_data},
        provenance=f"{pins['component']}@{pins['ref'][:7]} ({binding_mode})",
        as_of=as_of,
        refusal_reason=payload_data.get("refusal_reason"),
    )


def run_m7_infra_stages(
    request: Optional[Dict[str, Any]] = None,
    *,
    gate: Optional[ToolGuardGate] = None,
    as_of: str = AS_OF_M7,
) -> Dict[str, Any]:
    """Run all three M7 typed infrastructure stages sequentially and return a strict JSON report."""
    req = copy.deepcopy(request) if request is not None else build_m7_default_request()
    active_gate = gate if gate is not None else ToolGuardGate()

    sdc_env = run_sdc_burnin_stage(req, gate=active_gate, as_of=as_of)
    mw_env = run_energized_shell_stage(req, as_of=as_of)
    th_env = run_thermal_goodput_stage(req, as_of=as_of)

    stages = [sdc_env, mw_env, th_env]
    statuses = [s["status"] for s in stages]
    if "refused" in statuses:
        overall = "refused"
    elif "escalated" in statuses:
        overall = "escalated"
    else:
        overall = "ok"

    report = {
        "schema_version": "m7-infra-stages/v1",
        "as_of": as_of,
        "evidence_class": "SIMULATED",
        "overall_status": overall,
        "all_components_mounted": all(
            stage["payload"]["binding_mode"] == "live_component_module" for stage in stages
        ),
        "bom_pins": _load_bom_pins(),
        "stages": stages,
        "audit_chain_length": len(active_gate.audit_trail),
        "audit_chain_valid": active_gate.verify_audit_chain(),
    }
    json.dumps(report, allow_nan=False)
    return report


M7_MCP_TOOLS = [
    {
        "name": "run_m7_infra_stages",
        "description": "Execute typed SDC burn-in, energized-shell power, and thermal-goodput stages behind Contract v1 and Tool Guard.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "as_of": {"type": "string", "pattern": "^\\d{4}-\\d{2}-\\d{2}$"},
                "tier_id": {"type": "string", "enum": [*_THERMAL_RUNGS, "rear_door_hx"]},
            },
        },
    }
]


def handle_m7_mcp_request(req: Dict[str, Any]) -> Dict[str, Any]:
    """Typed JSON-RPC 2.0 MCP handler for M7 infrastructure stages under Tool Guard."""
    req_id = req.get("id")
    method = req.get("method")
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": copy.deepcopy(M7_MCP_TOOLS)}}
    if method == "tools/call":
        params = req.get("params") or {}
        if params.get("name") == "run_m7_infra_stages":
            args = params.get("arguments") or {}
            payload = build_m7_default_request()
            if "tier_id" in args:
                payload["thermal_goodput"]["tier_id"] = args["tier_id"]
            report = run_m7_infra_stages(payload, gate=ToolGuardGate(), as_of=args.get("as_of", payload["as_of"]))
            return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "json", "json": report}]}}
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Unknown tool"}}
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown method: {method}"}}


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Coherent-Cluster Stack M7 Infra Stage Adapters")
    parser.add_argument("--as-of", default=AS_OF_M7, help="Canonical reference date YYYY-MM-DD")
    args = parser.parse_args(argv)
    report = run_m7_infra_stages(as_of=args.as_of)
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0 if report["overall_status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
