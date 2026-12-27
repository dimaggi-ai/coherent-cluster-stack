"""M9 Typed Scheduling & Contiguous Placement Stage Adapters for Coherent-Cluster Stack.

Integrates two hardened public scheduling/placement repositories as typed `stage-envelope/v1` stages
without copying component internals and without touching `scorecard/`:
  1. `pd_disaggregation`  -> `dimaggi-ai/scheduler-vs-more-gpus` (`capacity.pd_disaggregation`)
  2. `gang_fragmentation` -> `dimaggi-ai/slice-packer-torus` (`slicepacker.gang_fragmentation`)

Every stage:
  - Calls Contract v1 `validate_fabric_qualification_v1` directly BEFORE any downstream economics,
    plus explicit site/workload/bandwidth validation.
  - Uses the component module when mounted on `PYTHONPATH` (`binding_mode="live_component_module"`),
    and falls back to a contract-only preview (`binding_mode="contract_stub_component_unmounted"`)
    when unmounted — withholding all simulated economics (`None` + `economics_unavailable_reason`)
    so previews NEVER fabricate shadow quotes that disagree with mounted simulations.
  - Masks actionable quotes on any refused or escalated stage or non-`ok` joint report.
  - Routes gang placement/repacking proposals through `ToolGuardGate` in `contracts.py`.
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
from typing import Any, Dict, List, Optional

from coherent_cluster_stack.contracts import (
    FabricQualificationError,
    ToolGuardGate,
    validate_fabric_qualification_v1,
)
from coherent_cluster_stack.pipeline import build_j1_qualified_request

AS_OF_M9 = "2026-12-27"
_ISO_DATE_RE = re.compile(r"\A\d{4}-\d{2}-\d{2}\Z")
BOM_PATH = pathlib.Path(__file__).resolve().parents[2] / "bom" / "components.lock.json"

M9_STAGE_COMPONENTS = {
    "pd_disaggregation": "scheduler-vs-more-gpus",
    "gang_fragmentation": "slice-packer-torus",
}
_UNMOUNTED = "contract_stub_component_unmounted"
_VALID_PD_MODES = frozenset({"intra_site_disaggregated_pd", "colocated_monolithic", "naive_raw_gpu_pool"})
_VALID_KV_PROTOCOLS = frozenset({"rdma_nvlink_ib", "roce_rdma", "ethernet_tcp"})
_VALID_PACKING_POLICIES = frozenset({
    "naive_first_fit_raw_count",
    "topology_aware_best_fit_defrag",
    "preemptive_elastic_backfill",
})
_MODEL_OUTPUTS = {
    "pd_disaggregation": (
        "slo_met",
        "ttft_p99_ms",
        "tpot_p99_ms",
        "kv_transfer_utilization_ratio",
        "tokens_per_minute_at_slo",
        "useful_output_tokens_total",
        "cost_per_million_useful_tokens_usd",
        "equivalent_extra_raw_gpus_saved",
    ),
    "gang_fragmentation": (
        "contiguous_placeable_fraction",
        "gang_admission_rate",
        "useful_accelerator_hours",
        "fragmentation_waste_usd",
        "cost_per_useful_accelerator_hour_usd",
        "capacity_buckets",
    ),
}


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
        for stage, comp in M9_STAGE_COMPONENTS.items()
        if comp in by_name
    }


def _preview_digest(stage: str, request: Dict[str, Any], as_of: str, ref: str) -> str:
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
    payload["economics_unavailable_reason"] = reason
    for field in _MODEL_OUTPUTS[stage]:
        payload[field] = None


def _stage_envelope(
    stage: str,
    status: str,
    payload: Dict[str, Any],
    provenance: str,
    as_of: str = AS_OF_M9,
    evidence_class: str = "SIMULATED",
    refusal_reason: Optional[str] = None,
) -> Dict[str, Any]:
    _parse_iso_date(as_of, "as_of")
    preview = payload["binding_mode"] == _UNMOUNTED
    payload["economics_unavailable_reason"] = None
    if preview or status != "ok":
        reason = "component_unmounted" if status == "ok" else f"stage_{status}"
        _withhold_economics(stage, payload, reason)
        if stage == "gang_fragmentation":
            payload["topology_placement_admitted"] = False
            payload["coherent_cluster_admitted"] = False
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
    """Import component module cleanly; fallback to pure-stdlib leaf if package __init__ needs optional deps."""
    top_pkg = dotted_name.split(".")[0]
    try:
        return importlib.import_module(dotted_name)
    except ModuleNotFoundError as exc:
        if exc.name == top_pkg:
            return None
    for base in sys.path:
        if not base:
            continue
        candidate = pathlib.Path(base) / rel_py_path
        if candidate.is_file():
            mod_key = f"_m9_direct_{dotted_name.replace('.', '_')}"
            if mod_key in sys.modules:
                return sys.modules[mod_key]
            spec = importlib.util.spec_from_file_location(mod_key, str(candidate))
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[mod_key] = mod
                spec.loader.exec_module(mod)
                return mod
    return None


def _check_m9_expectations(request: Dict[str, Any], qualified: Dict[str, Any]) -> None:
    requirements = request.get("workload_requirements")
    if not isinstance(requirements, dict):
        raise FabricQualificationError("missing or invalid workload_requirements")
    for field in ("site_id", "workload_id"):
        val = request.get(field)
        if type(val) is not str or not val or val.strip() != val or not val.isprintable():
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


def build_m9_default_request() -> Dict[str, Any]:
    """Default coherent-cluster request exercising both M9 scheduling & placement stages."""
    base = build_j1_qualified_request()
    return {
        **base,
        "journey_id": "M9_integrated_scheduling_stages",
        "site_id": "site-a",
        "workload_id": "m9-serving-pd-and-gang",
        "requested_accelerators": 64,
        "as_of": AS_OF_M9,
        "pd_disaggregation": {
            "mode": "intra_site_disaggregated_pd",
            "prompt_tokens": 4096,
            "output_tokens": 512,
            "kv_bytes_per_token": 131072,
            "ttft_slo_ms": 250.0,
            "tpot_slo_ms": 25.0,
            "tensor_parallel": 8,
            "prefill_fraction": 0.375,
            "enable_disaggregation": True,
            "hbm_bw_tbps_per_accel": 4.8,
            "kv_transfer_protocol": "rdma_nvlink_ib",
            "hourly_cost_per_accelerator_usd": 2.80,
            "horizon_hours": 720.0,
        },
        "gang_fragmentation": {
            "policy": "topology_aware_best_fit_defrag",
            "torus_dims": [4, 2],
            "accelerators_per_node": 8,
            "warm_reserve_nodes": 1,
            "unavailable_nodes": 0,
            "hourly_cost_per_accelerator_usd": 2.80,
            "horizon_hours": 168.0,
            "allow_non_preemptible_eviction": False,
            "estimated_pnl_impact_usd": 11_000.0,
            "rollback_plan": "Revert slice placement map to prior checkpoint boundary.",
            "jobs": [
                {
                    "job_id": "train-gang-1",
                    "job_class": "synchronous_training",
                    "required_nodes": 4,
                    "contiguous_subgrid_required": True,
                    "priority": 10,
                    "preemptible": False,
                    "duration_hours": 168.0,
                },
                {
                    "job_id": "eval-backfill-1",
                    "job_class": "elastic_backfill",
                    "required_nodes": 2,
                    "contiguous_subgrid_required": False,
                    "priority": 2,
                    "preemptible": True,
                    "duration_hours": 48.0,
                },
            ],
        },
    }


def run_pd_disaggregation_stage(
    request: Dict[str, Any],
    *,
    as_of: str = AS_OF_M9,
) -> Dict[str, Any]:
    """Stage 1: Intra-site prefill/decode disaggregation economics behind Contract v1."""
    _parse_iso_date(as_of, "as_of")
    pins = _load_bom_pins()["pd_disaggregation"]
    try:
        qual = validate_fabric_qualification_v1(
            request.get("fabric_profile"),
            request.get("requested_accelerators"),
            workload_requirements=request.get("workload_requirements"),
            reference_date=as_of,
        )
        _check_m9_expectations(request, qual)
    except FabricQualificationError as exc:
        return _stage_envelope(
            "pd_disaggregation",
            "refused",
            {
                "component_pin": pins,
                "binding_mode": "refused_before_component_call",
                "coherent_fabric_qualified": False,
            },
            provenance=f"{pins['component']}@{pins['ref'][:7]}",
            as_of=as_of,
            refusal_reason=str(exc),
        )

    cfg = copy.deepcopy(request.get("pd_disaggregation") or {})
    accels = _require_pos_int(request["requested_accelerators"], "requested_accelerators")
    mode = str(cfg.get("mode", "intra_site_disaggregated_pd"))
    if mode not in _VALID_PD_MODES:
        raise ValueError(f"unsupported pd mode: {mode!r}")
    kv_proto = str(cfg.get("kv_transfer_protocol", "rdma_nvlink_ib"))
    if kv_proto not in _VALID_KV_PROTOCOLS:
        raise ValueError(f"unsupported kv_transfer_protocol: {kv_proto!r}")
    enable_disagg = _require_strict_bool(cfg.get("enable_disaggregation", True), "enable_disaggregation")
    prompt_tok = _require_pos_int(cfg.get("prompt_tokens", 4096), "prompt_tokens")
    out_tok = _require_pos_int(cfg.get("output_tokens", 512), "output_tokens")
    kv_bytes = _require_pos_int(cfg.get("kv_bytes_per_token", 131072), "kv_bytes_per_token")
    ttft_slo = _require_finite_float(cfg.get("ttft_slo_ms", 250.0), "ttft_slo_ms", lo=1.0, hi=60_000.0)
    tpot_slo = _require_finite_float(cfg.get("tpot_slo_ms", 25.0), "tpot_slo_ms", lo=0.5, hi=5_000.0)
    tp = _require_pos_int(cfg.get("tensor_parallel", 8), "tensor_parallel")
    prefill_frac = _require_finite_float(cfg.get("prefill_fraction", 0.375), "prefill_fraction", lo=0.0, hi=1.0, strict_lo=True)
    if prefill_frac >= 1.0:
        raise ValueError("prefill_fraction must be strictly in (0, 1)")
    hbm_tbps = _require_finite_float(cfg.get("hbm_bw_tbps_per_accel", 4.8), "hbm_bw_tbps_per_accel", lo=0.1, hi=100.0)
    hourly_usd = _require_finite_float(cfg.get("hourly_cost_per_accelerator_usd", 2.80), "hourly_cost_per_accelerator_usd", lo=0.01, hi=500.0)
    horizon_h = _require_finite_float(cfg.get("horizon_hours", 720.0), "horizon_hours", lo=1.0, hi=87_600.0)

    pd_mod = _try_import_component("capacity.pd_disaggregation", "capacity/pd_disaggregation.py")
    if pd_mod is not None:
        fp = request["fabric_profile"]
        su, so = fp["scale_up"], fp["scale_out"]
        fabric = pd_mod.CoherentServingFabric(
            fabric_id=qual["fabric_id"],
            single_coherent_site=True,
            accelerators=accels,
            max_accelerators_per_fabric=int(qual["max_accelerators_per_fabric"]),
            scale_up_domain_size=int(qual["domain_size"]),
            failure_domains=tuple(fp["failure_domains"]),
            scale_up_bw_gbps_unidir=pd_mod.DatedParameter(
                float(qual["scale_up_bw_gbps"]),
                su["bandwidth_gbps_per_accelerator_unidirectional"]["source"],
                su["bandwidth_gbps_per_accelerator_unidirectional"]["as_of"],
                "EXTERNAL",
            ),
            scale_out_bw_gbps=pd_mod.DatedParameter(
                float(qual["scale_out_bw_gbps"]),
                so["bandwidth_gbps_per_accelerator"]["source"],
                so["bandwidth_gbps_per_accelerator"]["as_of"],
                "EXTERNAL",
            ),
            scale_out_oversubscription=pd_mod.DatedParameter(
                float(qual["oversubscription"]),
                so["oversubscription"]["source"],
                so["oversubscription"]["as_of"],
                "ASSUMPTION",
            ),
            hbm_bw_tbps_per_accel=pd_mod.DatedParameter(hbm_tbps, "M9 HBM assumption", as_of, "ASSUMPTION"),
            kv_transfer_protocol=pd_mod.DatedParameter(kv_proto, "M9 KV transport assumption", as_of, "ASSUMPTION"),
        )
        wreq = request.get("workload_requirements") or {}
        wl = pd_mod.ServingWorkloadSpec(
            workload_id=str(request["workload_id"]),
            prompt_tokens=prompt_tok,
            output_tokens=out_tok,
            kv_bytes_per_token=kv_bytes,
            ttft_slo_ms=ttft_slo,
            tpot_slo_ms=tpot_slo,
            tensor_parallel=tp,
            prefill_fraction=prefill_frac,
            enable_disaggregation=enable_disagg,
            hourly_cost_per_accelerator_usd=hourly_usd,
            horizon_hours=horizon_h,
            min_scale_up_domain_size=int(wreq.get("min_scale_up_domain", tp)),
            min_scale_up_bw_gbps_unidir=float(wreq.get("min_scale_up_bw_gbps_unidir", 1600.0)),
            min_scale_out_bw_gbps=float(wreq.get("min_scale_out_gbps_per_accel", 100.0)),
            max_oversubscription=float(wreq.get("max_oversubscription", 2.0)),
        )
        res = pd_mod.evaluate_serving_architecture(fabric, wl, mode=mode, reference_date=as_of, clock_date=as_of)
        binding_mode = "live_component_module"
        payload_data = {
            "mode": mode,
            "coherent_fabric_qualified": res["coherent_fabric_qualified"],
            "slo_met": res["slo_met"],
            "ttft_p99_ms": res["ttft_p99_ms"],
            "tpot_p99_ms": res["tpot_p99_ms"],
            "kv_transfer_utilization_ratio": res["kv_transfer_utilization_ratio"],
            "tokens_per_minute_at_slo": res["tokens_per_minute_at_slo"],
            "useful_output_tokens_total": res["useful_output_tokens_total"],
            "cost_per_million_useful_tokens_usd": res["cost_per_million_useful_tokens_usd"],
            "equivalent_extra_raw_gpus_saved": res.get("equivalent_extra_raw_gpus_saved"),
            "refusal_reasons": list(res.get("refusal_reasons", ())),
            "input_digest": res["input_digest"],
        }
        stage_ok = bool(res["coherent_fabric_qualified"])
    else:
        binding_mode = _UNMOUNTED
        payload_data = {
            "mode": mode,
            "coherent_fabric_qualified": False,
            "refusal_reasons": [],
            "input_digest": _preview_digest("pd_disaggregation", request, as_of, pins["ref"]),
        }
        stage_ok = True

    return _stage_envelope(
        "pd_disaggregation",
        "ok" if stage_ok else "refused",
        {"component_pin": pins, "binding_mode": binding_mode, "fabric_id": qual["fabric_id"], **payload_data},
        provenance=f"{pins['component']}@{pins['ref'][:7]} ({binding_mode})",
        as_of=as_of,
        refusal_reason=None if stage_ok else (";".join(payload_data["refusal_reasons"]) or "pd_unqualified"),
    )


def run_gang_fragmentation_stage(
    request: Dict[str, Any],
    *,
    gate: Optional[ToolGuardGate] = None,
    as_of: str = AS_OF_M9,
) -> Dict[str, Any]:
    """Stage 2: Topology-aware contiguous slice packing & gang fragmentation behind Contract v1 + Tool Guard."""
    _parse_iso_date(as_of, "as_of")
    pins = _load_bom_pins()["gang_fragmentation"]
    try:
        qual = validate_fabric_qualification_v1(
            request.get("fabric_profile"),
            request.get("requested_accelerators"),
            workload_requirements=request.get("workload_requirements"),
            reference_date=as_of,
        )
        _check_m9_expectations(request, qual)
    except FabricQualificationError as exc:
        return _stage_envelope(
            "gang_fragmentation",
            "refused",
            {
                "component_pin": pins,
                "binding_mode": "refused_before_component_call",
                "topology_placement_admitted": False,
                "coherent_cluster_admitted": False,
            },
            provenance=f"{pins['component']}@{pins['ref'][:7]}",
            as_of=as_of,
            refusal_reason=str(exc),
        )

    cfg = copy.deepcopy(request.get("gang_fragmentation") or {})
    accels = _require_pos_int(request["requested_accelerators"], "requested_accelerators")
    policy = str(cfg.get("policy", "topology_aware_best_fit_defrag"))
    if policy not in _VALID_PACKING_POLICIES:
        raise ValueError(f"unsupported packing policy: {policy!r}")
    dims_raw = cfg.get("torus_dims", [4, 2])
    if not isinstance(dims_raw, (list, tuple)) or len(dims_raw) not in (2, 3):
        raise ValueError("torus_dims must be a 2D or 3D sequence of positive ints")
    torus_dims = tuple(_require_pos_int(d, "torus_dim") for d in dims_raw)
    accels_per_node = _require_pos_int(cfg.get("accelerators_per_node", 8), "accelerators_per_node")
    total_nodes = math.prod(torus_dims)
    if total_nodes * accels_per_node != accels:
        raise ValueError("prod(torus_dims) * accelerators_per_node must equal requested_accelerators")
    warm_res = _require_pos_int(cfg.get("warm_reserve_nodes", 1), "warm_reserve_nodes", allow_zero=True)
    unavail = _require_pos_int(cfg.get("unavailable_nodes", 0), "unavailable_nodes", allow_zero=True)
    if warm_res + unavail > total_nodes:
        raise ValueError("warm_reserve_nodes + unavailable_nodes exceeds total_nodes")
    hourly_usd = _require_finite_float(cfg.get("hourly_cost_per_accelerator_usd", 2.80), "hourly_cost_per_accelerator_usd", lo=0.01, hi=500.0)
    horizon_h = _require_finite_float(cfg.get("horizon_hours", 168.0), "horizon_hours", lo=1.0, hi=87_600.0)
    allow_evict = _require_strict_bool(cfg.get("allow_non_preemptible_eviction", False), "allow_non_preemptible_eviction")
    pnl_impact = _require_finite_float(cfg.get("estimated_pnl_impact_usd", 11_000.0), "estimated_pnl_impact_usd")
    rollback_plan = cfg.get("rollback_plan", "Revert slice placement map to prior checkpoint boundary.")
    if type(rollback_plan) is not str:
        raise ValueError("rollback_plan must be a str")

    jobs_raw = cfg.get("jobs") or []
    if not isinstance(jobs_raw, list) or not jobs_raw:
        raise ValueError("jobs must be a non-empty list")
    validated_jobs: List[Dict[str, Any]] = []
    for j in jobs_raw:
        if not isinstance(j, dict):
            raise ValueError("each job must be a dict")
        validated_jobs.append({
            "job_id": str(j["job_id"]).strip(),
            "job_class": str(j["job_class"]),
            "required_nodes": _require_pos_int(j["required_nodes"], "required_nodes"),
            "contiguous_subgrid_required": _require_strict_bool(j["contiguous_subgrid_required"], "contiguous_subgrid_required"),
            "priority": _require_pos_int(j["priority"], "priority"),
            "preemptible": _require_strict_bool(j["preemptible"], "preemptible"),
            "duration_hours": _require_finite_float(j["duration_hours"], "duration_hours", lo=0.1, hi=87_600.0),
        })

    # Tool Guard boundary: evicting non-preemptible active training triggers forbidden `drain_active_training`
    active_gate = gate if gate is not None else ToolGuardGate()
    tool_name = "drain_active_training" if allow_evict else "place_coherent_slices"
    tg_decision = active_gate.submit_proposal(
        proposal_id=f"m9-gang-{qual['fabric_id']}-{policy}-{len(validated_jobs)}",
        agent_id="m9-gang-placement-adapter",
        tool_name=tool_name,
        proposed_params={
            "fabric_id": qual["fabric_id"],
            "policy": policy,
            "total_nodes": total_nodes,
            "job_count": len(validated_jobs),
            "allow_non_preemptible_eviction": allow_evict,
        },
        pnl_impact_usd=pnl_impact,
        rollback_plan=rollback_plan,
        evidence_class="SIMULATED",
    )

    gf_mod = _try_import_component("slicepacker.gang_fragmentation", "slicepacker/gang_fragmentation.py")
    if gf_mod is not None:
        fp = request["fabric_profile"]
        upstream = gf_mod.UpstreamFabricQualification(
            qualification_id=f"ccs-v1-{qual['fabric_id']}",
            site_id=qual["site_id"],
            fabric_id=qual["fabric_id"],
            workload_id=str(request["workload_id"]),
            scale_up_domain_size=int(qual["domain_size"]),
            scale_out_bw_gbps_per_accel=float(qual["scale_out_bw_gbps"]),
            storage_checkpoint_bw_gbps=float(qual["checkpoint_bandwidth_gbps"] or 0.0),
            qualified_as_of=as_of,
            evidence_class="SIMULATED",
        )
        topo = gf_mod.TorusFabricTopology(
            fabric_id=qual["fabric_id"],
            single_coherent_site=True,
            torus_dims=torus_dims,
            accelerators_per_node=accels_per_node,
            scale_up_domain_size=int(qual["domain_size"]),
            max_accelerators_per_fabric=int(qual["max_accelerators_per_fabric"]),
            warm_reserve_nodes=warm_res,
            unavailable_nodes=unavail,
            failure_domains=tuple(fp["failure_domains"]),
            site_id=qual["site_id"],
        )
        job_objs = [gf_mod.GangJobRequest(**j) for j in validated_jobs]
        cost_assump = gf_mod.DatedAssumption(hourly_usd, "M9 hourly accelerator cost assumption", as_of, "ASSUMPTION")
        res = gf_mod.evaluate_packing_policy(
            topo,
            job_objs,
            policy=policy,
            hourly_cost_per_accelerator_usd=cost_assump,
            reference_date=as_of,
            clock_date=as_of,
            upstream_qualification=upstream,
            horizon_hours=horizon_h,
        )
        binding_mode = "live_component_module"
        cap = res.capacity
        payload_data = {
            "policy": res.policy,
            "topology_placement_admitted": res.topology_placement_admitted,
            "coherent_cluster_admitted": res.coherent_cluster_admitted,
            "coherent_cluster_reason": res.coherent_cluster_reason,
            "contiguous_placeable_fraction": res.contiguous_placeable_fraction,
            "gang_admission_rate": res.gang_admission_rate,
            "useful_accelerator_hours": res.useful_accelerator_hours,
            "fragmentation_waste_usd": res.fragmentation_waste_usd,
            "cost_per_useful_accelerator_hour_usd": res.cost_per_useful_accelerator_hour_usd,
            "capacity_buckets": {
                "installed": cap.installed_accelerators,
                "placed_training": cap.placed_training_accelerators,
                "placed_backfill": cap.placed_backfill_accelerators,
                "topology_fragmented_stranded": cap.topology_fragmented_stranded_accelerators,
                "warm_reserve": cap.warm_reserve_accelerators,
                "unavailable": cap.unavailable_accelerators,
            },
            "input_digest": res.input_digest,
        }
    else:
        binding_mode = _UNMOUNTED
        payload_data = {
            "policy": policy,
            "topology_placement_admitted": False,
            "coherent_cluster_admitted": False,
            "coherent_cluster_reason": "component_unmounted",
            "input_digest": _preview_digest("gang_fragmentation", request, as_of, pins["ref"]),
        }

    status = "ok"
    refusal_reason = None
    if tg_decision["status"] == "refused":
        status = "refused"
        refusal_reason = tg_decision["reason"]
    elif gf_mod is not None and not payload_data["coherent_cluster_admitted"]:
        status = "refused"
        refusal_reason = payload_data["coherent_cluster_reason"]
    elif tg_decision["status"] == "escalated":
        status = "escalated"

    return _stage_envelope(
        "gang_fragmentation",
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


def run_m9_scheduling_stages(
    request: Optional[Dict[str, Any]] = None,
    *,
    gate: Optional[ToolGuardGate] = None,
    as_of: str = AS_OF_M9,
) -> Dict[str, Any]:
    """Run both M9 typed scheduling/placement stages and mask quotes on non-`ok` joint reports."""
    req = copy.deepcopy(request) if request is not None else build_m9_default_request()
    active_gate = gate if gate is not None else ToolGuardGate()

    pd_env = run_pd_disaggregation_stage(req, as_of=as_of)
    gf_env = run_gang_fragmentation_stage(req, gate=active_gate, as_of=as_of)

    stages = [pd_env, gf_env]
    statuses = [s["status"] for s in stages]
    if "refused" in statuses:
        overall = "refused"
    elif "escalated" in statuses:
        overall = "escalated"
    else:
        overall = "ok"

    if overall != "ok":
        for stage in stages:
            if stage["payload"]["economics_unavailable_reason"] is None:
                _withhold_economics(stage["stage"], stage["payload"], f"report_{overall}")

    report = {
        "schema_version": "m9-scheduling-stages/v1",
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


M9_MCP_TOOLS = [
    {
        "name": "run_m9_scheduling_stages",
        "description": "Execute typed prefill/decode disaggregation and topology gang fragmentation stages behind Contract v1 and Tool Guard.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "as_of": {"type": "string", "pattern": "^\\d{4}-\\d{2}-\\d{2}$"},
                "mode": {"type": "string", "enum": ["intra_site_disaggregated_pd", "colocated_monolithic", "naive_raw_gpu_pool"]},
                "policy": {"type": "string", "enum": ["naive_first_fit_raw_count", "topology_aware_best_fit_defrag", "preemptive_elastic_backfill"]},
            },
        },
    }
]


def handle_m9_mcp_request(req: Dict[str, Any]) -> Dict[str, Any]:
    """Typed JSON-RPC 2.0 MCP handler for M9 scheduling & placement stages under Tool Guard."""
    req_id = req.get("id")
    method = req.get("method")
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": copy.deepcopy(M9_MCP_TOOLS)}}
    if method == "tools/call":
        params = req.get("params") or {}
        if params.get("name") == "run_m9_scheduling_stages":
            args = params.get("arguments") or {}
            payload = build_m9_default_request()
            if "mode" in args:
                payload["pd_disaggregation"]["mode"] = args["mode"]
            if "policy" in args:
                payload["gang_fragmentation"]["policy"] = args["policy"]
            report = run_m9_scheduling_stages(payload, gate=ToolGuardGate(), as_of=args.get("as_of", payload["as_of"]))
            return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "json", "json": report}]}}
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Unknown tool"}}
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown method: {method}"}}


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Coherent-Cluster Stack M9 Scheduling & Placement Adapters")
    parser.add_argument("--as-of", default=AS_OF_M9, help="Canonical reference date YYYY-MM-DD")
    args = parser.parse_args(argv)
    report = run_m9_scheduling_stages(as_of=args.as_of)
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0 if report["overall_status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
