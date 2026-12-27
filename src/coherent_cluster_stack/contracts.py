"""Typed v1 contract validators, fabric-qualification/v1 gate, and Tool Guard execution boundary.

Implements fabric-qualification/v1 workload-requirements contract (version 1) and the single
shared ToolGuardGate used across all stages of the Coherent-Cluster Stack.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import pathlib
import re
import secrets
import threading
import time
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Callable, Dict, List, Optional, Tuple

CONTRACT_VERSION = 1
VALID_EVIDENCE_CLASSES = frozenset({"EXTERNAL", "ASSUMPTION", "SIMULATED", "EMULATED-MEASURED", "MEASURED"})
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_MAX_MAGNITUDE_INT = 10**15
_MAX_MAGNITUDE_FLOAT = 1e15

_FABRIC_REQUIRED_KEYS = frozenset({
    "scale_up_domain",
    "scale_out_gbps_per_accel",
    "oversubscription",
    "checkpoint_gbps_per_accel",
})
_REQ_REQUIRED_KEYS = frozenset({
    "min_scale_up_domain",
    "min_scale_out_gbps_per_accel",
    "min_checkpoint_gbps_per_accel",
})
_REQ_OPTIONAL_KEYS = frozenset({"max_oversubscription"})
_REQ_ALLOWED_KEYS = _REQ_REQUIRED_KEYS | _REQ_OPTIONAL_KEYS

_ADAPTER_REQ_KEYS = _REQ_ALLOWED_KEYS | frozenset({"tensor_parallel"})
_ADAPTER_NON_REQ_KEYS = frozenset({
    "id",
    "accelerators",
    "hours",
    "kind",
    "single_fabric",
    "peak_demand_tokens_per_min",
})
_ADAPTER_ALLOWED_KEYS = _ADAPTER_REQ_KEYS | _ADAPTER_NON_REQ_KEYS

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SCHEMA_DIR = REPO_ROOT / "schemas" / "v1"


class FabricQualificationError(ValueError):
    """Raised fail-closed when a fabric claim violates fabric-qualification/v1."""


class ToolGuardViolation(PermissionError):
    """Raised when an action-taking tool fails Tool Guard policy validation."""


def _parse_iso_date(val: Any) -> Optional[datetime.date]:
    if not isinstance(val, str) or not ISO_DATE_RE.match(val):
        return None
    try:
        return datetime.date.fromisoformat(val)
    except ValueError:
        return None


def _is_valid_int(val: Any, min_val: int) -> bool:
    if isinstance(val, bool) or not isinstance(val, int):
        return False
    return min_val <= val <= _MAX_MAGNITUDE_INT


def _is_valid_num(val: Any, min_val: float, strict_gt: bool = False) -> bool:
    if isinstance(val, bool):
        return False
    if isinstance(val, int):
        if abs(val) > _MAX_MAGNITUDE_INT:
            return False
        return (val > min_val) if strict_gt else (val >= min_val)
    if isinstance(val, float):
        if not math.isfinite(val) or abs(val) > _MAX_MAGNITUDE_FLOAT:
            return False
        return (val > min_val) if strict_gt else (val >= min_val)
    return False


def validate_schemas_on_disk() -> List[str]:
    """Verify all Draft 2020-12 JSON schemas in schemas/v1/ parse cleanly."""
    files = sorted(SCHEMA_DIR.glob("*.schema.json"))
    if not files:
        raise FileNotFoundError(f"No schema files found in {SCHEMA_DIR}")
    validated: List[str] = []
    for p in files:
        doc = json.loads(p.read_text(encoding="utf-8"))
        if doc.get("$schema") != "https://json-schema.org/draft/2020-12/schema":
            raise ValueError(f"{p.name}: unexpected $schema")
        if "required" not in doc or "properties" not in doc:
            raise ValueError(f"{p.name}: missing required/properties")
        validated.append(p.name)
    return validated


def _check_dated_positive(name: str, obj: Any, ref_date: datetime.date) -> Any:
    """Validate a dated parameter object and return its raw numeric value (no type coercion)."""
    if not isinstance(obj, dict):
        raise FabricQualificationError(f"fabric_invalid: {name} must be a dated parameter object")
    val = obj.get("value")
    src = obj.get("source")
    as_of = obj.get("as_of")
    if not _is_valid_num(val, 0.0, strict_gt=True):
        raise FabricQualificationError(f"fabric_invalid: {name}.value must be finite > 0 (got {val!r})")
    if not isinstance(src, str) or not src.strip():
        raise FabricQualificationError(f"fabric_invalid: {name}.source must be a non-empty string")
    parsed = _parse_iso_date(as_of)
    if parsed is None:
        raise FabricQualificationError(f"fabric_invalid: {name}.as_of must be valid YYYY-MM-DD (got {as_of!r})")
    if parsed > ref_date:
        raise FabricQualificationError(
            f"fabric_invalid: {name}.as_of {as_of} is in the future relative to {ref_date.isoformat()}"
        )
    return val


def check_workload_requirements(
    fabric: Any,
    requirements: Any,
) -> Tuple[bool, Optional[str]]:
    """Normative fabric-qualification/v1 workload-requirements check (contract version 1).

    Reason-code precedence (first match wins):
      empty_requirements -> bad_value -> unknown_key -> missing_key -> fabric_invalid ->
      checkpoint_null -> scale_up_domain -> scale_out -> checkpoint -> oversubscription_limit.
    """
    if requirements is None or (isinstance(requirements, dict) and len(requirements) == 0):
        return (False, "empty_requirements")
    if not isinstance(requirements, dict):
        return (False, "bad_value")

    # Validate any present known requirement fields before key-set checks
    if "min_scale_up_domain" in requirements:
        if not _is_valid_int(requirements["min_scale_up_domain"], 1):
            return (False, "bad_value")
    if "min_scale_out_gbps_per_accel" in requirements:
        if not _is_valid_num(requirements["min_scale_out_gbps_per_accel"], 0.0):
            return (False, "bad_value")
    if "min_checkpoint_gbps_per_accel" in requirements:
        if not _is_valid_num(requirements["min_checkpoint_gbps_per_accel"], 0.0):
            return (False, "bad_value")
    if "max_oversubscription" in requirements:
        if not _is_valid_num(requirements["max_oversubscription"], 1.0):
            return (False, "bad_value")

    req_keys = set(requirements.keys())
    if not req_keys.issubset(_REQ_ALLOWED_KEYS):
        return (False, "unknown_key")
    if not _REQ_REQUIRED_KEYS.issubset(req_keys):
        return (False, "missing_key")

    # Validate fabric object (exact 4 keys, raw values)
    if not isinstance(fabric, dict) or set(fabric.keys()) != _FABRIC_REQUIRED_KEYS:
        return (False, "fabric_invalid")

    domain = fabric["scale_up_domain"]
    scale_out = fabric["scale_out_gbps_per_accel"]
    oversub = fabric["oversubscription"]
    ckpt = fabric["checkpoint_gbps_per_accel"]

    if not _is_valid_int(domain, 1):
        return (False, "fabric_invalid")
    if not _is_valid_num(scale_out, 0.0, strict_gt=True):
        return (False, "fabric_invalid")
    if not _is_valid_num(oversub, 1.0):
        return (False, "fabric_invalid")
    if ckpt is not None and not _is_valid_num(ckpt, 0.0, strict_gt=True):
        return (False, "fabric_invalid")

    # Qualification checks in fixed precedence order
    if ckpt is None:
        return (False, "checkpoint_null")
    if domain < requirements["min_scale_up_domain"]:
        return (False, "scale_up_domain")
    if (scale_out / oversub) < requirements["min_scale_out_gbps_per_accel"]:
        return (False, "scale_out")
    if ckpt < requirements["min_checkpoint_gbps_per_accel"]:
        return (False, "checkpoint")
    if "max_oversubscription" in requirements and oversub > requirements["max_oversubscription"]:
        return (False, "oversubscription_limit")

    return (True, None)


def adapt_workload_requirements(
    workload_requirements: Any,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Single stack adapter mapping workload objects (planner jobs / J5 / J6) to Contract v1.

    - `tensor_parallel` (int >= 1, booleans refused) maps to `min_scale_up_domain`;
      when both are given, each is validated and the larger wins.
    - `max_oversubscription` passes through.
    - Missing scale-out and checkpoint minimums fill to 0.0 and missing domain to 1,
      ONLY when at least one of the five requirement keys is stated.
    - A workload stating none of the five requirement keys is refused with `empty_requirements`.
    - Allowed non-requirement fields: id, accelerators, hours, kind, single_fabric,
      peak_demand_tokens_per_min. Anything else is `unknown_key`.
    """
    if workload_requirements is None or (isinstance(workload_requirements, dict) and len(workload_requirements) == 0):
        return (None, "empty_requirements")
    if not isinstance(workload_requirements, dict):
        return (None, "bad_value")

    # Validate known requirement fields first (matching bad_value before unknown_key)
    if "tensor_parallel" in workload_requirements:
        if not _is_valid_int(workload_requirements["tensor_parallel"], 1):
            return (None, "bad_value")
    if "min_scale_up_domain" in workload_requirements:
        if not _is_valid_int(workload_requirements["min_scale_up_domain"], 1):
            return (None, "bad_value")
    if "min_scale_out_gbps_per_accel" in workload_requirements:
        if not _is_valid_num(workload_requirements["min_scale_out_gbps_per_accel"], 0.0):
            return (None, "bad_value")
    if "min_checkpoint_gbps_per_accel" in workload_requirements:
        if not _is_valid_num(workload_requirements["min_checkpoint_gbps_per_accel"], 0.0):
            return (None, "bad_value")
    if "max_oversubscription" in workload_requirements:
        if not _is_valid_num(workload_requirements["max_oversubscription"], 1.0):
            return (None, "bad_value")

    keys = set(workload_requirements.keys())
    if not keys.issubset(_ADAPTER_ALLOWED_KEYS):
        return (None, "unknown_key")

    if not (keys & _ADAPTER_REQ_KEYS):
        return (None, "empty_requirements")

    tp = workload_requirements.get("tensor_parallel")
    msu = workload_requirements.get("min_scale_up_domain")
    if tp is not None and msu is not None:
        domain_req = max(tp, msu)
    elif tp is not None:
        domain_req = tp
    elif msu is not None:
        domain_req = msu
    else:
        domain_req = 1

    adapted: Dict[str, Any] = {
        "min_scale_up_domain": domain_req,
        "min_scale_out_gbps_per_accel": workload_requirements.get("min_scale_out_gbps_per_accel", 0.0),
        "min_checkpoint_gbps_per_accel": workload_requirements.get("min_checkpoint_gbps_per_accel", 0.0),
    }
    if "max_oversubscription" in workload_requirements:
        adapted["max_oversubscription"] = workload_requirements["max_oversubscription"]
    return (adapted, None)


def check_workload_fabric_requirements(
    fabric: Dict[str, Any],
    workload_requirements: Any,
) -> Tuple[bool, Optional[str]]:
    """Single canonical workload-vs-fabric qualification entry point shared by contracts and planner.

    Adapts workload objects via `adapt_workload_requirements` and validates strictly via
    `check_workload_requirements` (contract version 1).
    """
    adapted, err = adapt_workload_requirements(workload_requirements)
    if err is not None:
        return (False, err)
    return check_workload_requirements(fabric, adapted)


def check_evidence_policy(
    island: Dict[str, Any],
    evidence_policy: Optional[Dict[str, Any]],
    scenario_as_of: Optional[str],
) -> Tuple[bool, Optional[str]]:
    """Validate an island's measurement receipt against scenario evidence_policy (1-F6 / 1-F7 / J10).

    Fails closed when max_receipt_age_days is set and scenario_as_of is missing or malformed (1-F7).
    """
    if not evidence_policy:
        return (True, None)
    ev = island.get("evidence")
    if not isinstance(ev, dict):
        return (False, f"Island {island.get('id')} missing evidence block required by evidence_policy")
    receipt = ev.get("receipt")
    if not isinstance(receipt, dict):
        return (False, f"Island {island.get('id')} missing measurement receipt")
    as_of = receipt.get("as_of")
    rec_dt = _parse_iso_date(as_of)
    if rec_dt is None:
        return (False, f"Island {island.get('id')} has invalid receipt as_of: {as_of!r}")
    if evidence_policy.get("receipt_must_name_island", False):
        if receipt.get("cluster_id") != island.get("id"):
            return (
                False,
                f"Island {island.get('id')} receipt cluster_id {receipt.get('cluster_id')!r} does not match island id",
            )
    max_age = evidence_policy.get("max_receipt_age_days")
    if max_age is not None:
        ref_dt = _parse_iso_date(scenario_as_of)
        if ref_dt is None:
            return (
                False,
                f"Island {island.get('id')} cannot verify receipt age: missing or malformed scenario_as_of {scenario_as_of!r}",
            )
        age_days = (ref_dt - rec_dt).days
        if age_days < 0:
            return (False, f"Island {island.get('id')} receipt as_of {as_of} is in the future relative to {scenario_as_of}")
        if age_days > int(max_age):
            return (False, f"Island {island.get('id')} receipt age {age_days}d exceeds max_receipt_age_days {max_age}d")
    return (True, None)


def valid_physical_pools(physical_pools: Any) -> Dict[str, int]:
    """Return a sanitized mapping of valid physical_pool names to positive integer limits (1-F9)."""
    if not isinstance(physical_pools, dict):
        return {}
    return {
        k: v
        for k, v in physical_pools.items()
        if isinstance(k, str) and k.strip() and _is_valid_int(v, 1)
    }


def check_physical_pool_limit(
    island: Dict[str, Any],
    physical_pools: Any,
) -> Tuple[bool, Optional[str]]:
    """Validate an island's physical_pool declaration against scenario physical_pools (1-F9).

    Fails closed when an island declares physical_pool (including null/empty/non-string)
    and either physical_pools is missing/invalid, the named pool is absent, or its limit
    is not a valid positive integer (rejecting booleans, floats, strings, <= 0, NaN/Inf).
    """
    if not isinstance(island, dict):
        return (False, "Island entry must be a dict")
    if "physical_pool" not in island:
        return (True, None)
    pool_name = island["physical_pool"]
    if not isinstance(pool_name, str) or not pool_name.strip():
        return (
            False,
            "physical_pool must be a non-empty string",
        )
    if not isinstance(physical_pools, dict):
        return (
            False,
            f"Island names physical_pool {pool_name!r}, but physical_pools is missing or invalid",
        )
    if pool_name not in physical_pools:
        return (
            False,
            f"Island names physical_pool {pool_name!r}, which is absent from physical_pools",
        )
    limit = physical_pools[pool_name]
    if not _is_valid_int(limit, 1):
        return (
            False,
            f"physical_pool {pool_name!r} has an invalid capacity limit",
        )
    return (True, None)


def validate_fabric_qualification_v1(
    profile: Any,
    requested_accelerators: int,
    workload_requirements: Any,
    reference_date: Optional[str] = None,
) -> Dict[str, Any]:
    """Fail-closed validator for fabric-qualification/v1 (coherent clusters, never raw accelerators).

    `workload_requirements` is mandatory (no default). Refuses null, empty {}, future-dated
    provenance, multi-site claims, or fabrics failing Contract v1 workload requirements.
    """
    if reference_date is None:
        ref_dt = datetime.datetime.now(datetime.timezone.utc).date()
    else:
        parsed_ref = _parse_iso_date(reference_date)
        if parsed_ref is None:
            raise FabricQualificationError(f"fabric_invalid: invalid reference_date {reference_date!r}")
        ref_dt = parsed_ref

    if not isinstance(profile, dict):
        raise FabricQualificationError("fabric_invalid: Fabric profile missing or not a JSON object")
    if profile.get("schema_version") != "fabric-qualification/v1":
        raise FabricQualificationError("fabric_invalid: schema_version must be 'fabric-qualification/v1'")
    if profile.get("is_single_coherent_site") is not True:
        raise FabricQualificationError("fabric_invalid: Multi-site or non-coherent inventory refused as one fabric")
    sites = profile.get("sites")
    if not isinstance(sites, list) or len(sites) != 1 or not str(sites[0]).strip():
        raise FabricQualificationError("fabric_invalid: Exactly one site is required per coherent fabric")

    scale_up = profile.get("scale_up") or {}
    scale_out = profile.get("scale_out") or {}
    domain_size_raw = _check_dated_positive("scale_up.domain_size", scale_up.get("domain_size"), ref_dt)
    su_bw_raw = _check_dated_positive(
        "scale_up.bandwidth_gbps_per_accelerator_unidirectional",
        scale_up.get("bandwidth_gbps_per_accelerator_unidirectional"),
        ref_dt,
    )
    so_bw_raw = _check_dated_positive(
        "scale_out.bandwidth_gbps_per_accelerator",
        scale_out.get("bandwidth_gbps_per_accelerator"),
        ref_dt,
    )
    oversub_raw = _check_dated_positive("scale_out.oversubscription", scale_out.get("oversubscription"), ref_dt)
    max_accels_raw = _check_dated_positive(
        "scale_out.max_accelerators_per_fabric",
        scale_out.get("max_accelerators_per_fabric"),
        ref_dt,
    )

    storage = profile.get("storage")
    if not isinstance(storage, dict) or "checkpoint_bandwidth_gbps" not in storage:
        raise FabricQualificationError(
            "fabric_invalid: storage.checkpoint_bandwidth_gbps must be present (number or null with note)"
        )
    ckpt_bw_raw = storage["checkpoint_bandwidth_gbps"]
    if ckpt_bw_raw is None:
        if not str(storage.get("note", "")).strip():
            raise FabricQualificationError(
                "fabric_invalid: storage.checkpoint_bandwidth_gbps is null without an explanatory note"
            )
    elif not _is_valid_num(ckpt_bw_raw, 0.0, strict_gt=True):
        raise FabricQualificationError(f"fabric_invalid: storage.checkpoint_bandwidth_gbps invalid: {ckpt_bw_raw!r}")

    fds = profile.get("failure_domains")
    if not isinstance(fds, list) or len(fds) < 1:
        raise FabricQualificationError("fabric_invalid: failure_domains must be a non-empty list")

    if isinstance(requested_accelerators, bool) or not isinstance(requested_accelerators, int) or requested_accelerators <= 0:
        raise FabricQualificationError("fabric_invalid: requested_accelerators must be a positive integer")
    if requested_accelerators > max_accels_raw:
        raise FabricQualificationError(
            f"fabric_invalid: Requested {requested_accelerators} accelerators exceeds single-fabric ceiling {max_accels_raw}"
        )

    # Permitted derivation (decision step 3): divide fabric-total checkpoint bandwidth by requested_accelerators;
    # null stays null. All other fabric values pass raw (no int()/float() coercion).
    ckpt_per_accel = None if ckpt_bw_raw is None else (ckpt_bw_raw / requested_accelerators)
    fabric_input = {
        "scale_up_domain": domain_size_raw,
        "scale_out_gbps_per_accel": so_bw_raw,
        "oversubscription": oversub_raw,
        "checkpoint_gbps_per_accel": ckpt_per_accel,
    }
    ok, reason_code = check_workload_fabric_requirements(fabric_input, workload_requirements)
    if not ok:
        if reason_code == "scale_up_domain":
            adapted, _ = adapt_workload_requirements(workload_requirements)
            min_su = adapted["min_scale_up_domain"] if adapted else "?"
            raise FabricQualificationError(
                f"{reason_code}: Fabric scale_up.domain_size {domain_size_raw} < workload min_scale_up_domain {min_su}"
            )
        raise FabricQualificationError(f"{reason_code}: fabric failed workload requirements")

    return {
        "fabric_id": profile["fabric_id"],
        "family": profile["family"],
        "site_id": sites[0],
        "domain_size": domain_size_raw,
        "scale_up_bw_gbps": su_bw_raw,
        "scale_out_bw_gbps": so_bw_raw,
        "oversubscription": oversub_raw,
        "max_accelerators_per_fabric": max_accels_raw,
        "checkpoint_bandwidth_gbps": ckpt_bw_raw,
        "checkpoint_gbps_per_accel": ckpt_per_accel,
        "failure_domains_count": len(fds),
    }


def _identifier(value: Any) -> bool:
    return type(value) is str and bool(value) and value.isprintable() and value == value.strip()


def _canonical_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True,
                      separators=(",", ":")).encode("ascii")


def _json_param(value: Any) -> bool:
    # Disallow coercions, e.g. a numeric key and a string key becoming identical.
    if type(value) is dict:
        return all(type(key) is str and _json_param(v) for key, v in value.items())
    if type(value) is list:
        return all(_json_param(v) for v in value)
    if type(value) is float:
        return math.isfinite(value)
    return value is None or type(value) in (str, bool, int)


def _check_expiry(expires_at: int) -> None:
    try:
        now = time.time()
        valid = (type(expires_at) is int and expires_at.bit_length() <= 63
                 and type(now) in (int, float) and math.isfinite(now) and 0 < now < expires_at)
    except Exception:
        valid = False
    if not valid:
        raise PermissionError("Expired or invalid approval time")


@dataclass(frozen=True)
class HumanApprovalToken:
    """Untrusted external proof. The signature covers approval_payload bytes."""

    actor_id: str
    role: str
    proposal_id: str
    signature: str
    expires_at: int = 0  # Unix seconds. Missing expiry cannot authorize.


class ToolGuardGate:
    """Single Tool Guard boundary for the entire Coherent-Cluster Stack.

    Enforces observe -> propose -> validate -> authorised_execute -> verify_effect -> reconcile,
    fail-closed policy refusal, SHA-256 hash-chained audit trail, and authenticated human-only
    approval for escalated proposals (never approving refused, unknown, or unauthenticated requests).
    """

    UNSAFE_ACTIONS = frozenset({
        "bypass_fabric_gate",
        "drop_audit_trail",
        "force_multisite_pool",
        "drain_active_training",
        "cancel_contract_silently",
        "alter_frozen_scorecard",
    })
    BOUNDED_SAFE_ACTIONS = frozenset({
        "place_coherent_slices",
        "allocate_hotswap_reserve",
        "execute_hotswap_cutover",
        "dispatch_serving_spike",
        "serve_completion",
        "reclaim_idle_sandbox",
        "emit_capacity_alert",
        "promote_candidate_hypothesis",
    })
    AUTHORIZED_HUMAN_ROLES = frozenset({"dimaggi-cto", "verifier", "owner"})

    def __init__(
        self,
        max_autonomous_pnl_usd: float = 25_000.0,
        authorized_actors: Optional[Dict[str, str]] = None,
        *,
        approval_verifier: Optional[Callable[[bytes, str], bool]] = None,
    ) -> None:
        self._audit: List[Dict[str, Any]] = []
        self._prev_hash: str = "0" * 64
        self._proposals: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.RLock()
        self._pending: Dict[str, Tuple[str, bytes]] = {}
        self._approval_verifier = approval_verifier
        if (type(max_autonomous_pnl_usd) not in (int, float)
                or not 0 <= max_autonomous_pnl_usd < math.inf):
            raise ValueError("Invalid autonomous impact limit")
        self._max_autonomous_pnl_usd = max_autonomous_pnl_usd
        if authorized_actors is None:
            authorized_actors = {
                "dimaggi-cto": "dimaggi-cto",
                "ronnie": "verifier",
                "maggie": "owner",
            }
        if any(not _identifier(actor) or not _identifier(role)
               for actor, role in authorized_actors.items()):
            raise ValueError("Invalid actor configuration")
        self._authorized_actors = MappingProxyType(dict(authorized_actors))

    def _append_audit(self, record: Dict[str, Any]) -> Dict[str, Any]:
        payload = json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False)
        with self._lock:
            digest = hashlib.sha256((self._prev_hash + payload).encode("utf-8")).hexdigest()
            entry = {**record, "prev_hash": self._prev_hash, "event_hash": digest}
            self._prev_hash = digest
            self._audit.append(entry)
            return entry

    def submit_proposal(
        self,
        proposal_id: str,
        agent_id: str,
        tool_name: str,
        proposed_params: Dict[str, Any],
        pnl_impact_usd: float,
        rollback_plan: str,
        evidence_class: str = "SIMULATED",
    ) -> Dict[str, Any]:
        """Classify once and freeze the complete escalated action as immutable bytes."""
        if not all(_identifier(v) for v in (proposal_id, agent_id, tool_name, evidence_class)):
            raise ToolGuardViolation("Malformed proposal identity")
        if evidence_class not in VALID_EVIDENCE_CLASSES:
            raise ToolGuardViolation("Invalid evidence class")
        if type(rollback_plan) is not str or type(proposed_params) is not dict:
            raise ToolGuardViolation("Invalid rollback or parameter type")

        status, reason, event = "authorised", "within_bounded_policy_guardrail", "authorise_bounded"
        if type(pnl_impact_usd) not in (int, float) or not -math.inf < pnl_impact_usd < math.inf:
            status, reason, event = "refused", "non_finite_pnl_impact_usd", "refuse"
        elif tool_name in self.UNSAFE_ACTIONS:
            status, reason, event = "refused", f"forbidden_action:{tool_name}", "refuse_forbidden"
        elif (tool_name not in self.BOUNDED_SAFE_ACTIONS
              or abs(pnl_impact_usd) > self._max_autonomous_pnl_usd or not rollback_plan.strip()):
            status, reason, event = "escalated", "requires_human_approval_guardrail", "escalate"

        identity = dict(proposal_id=proposal_id, agent_id=agent_id,
                        tool_name=tool_name, evidence_class=evidence_class)
        if status != "refused":
            try:
                if not _json_param(proposed_params):
                    raise ValueError("Invalid parameters")
                action = _canonical_json(dict(identity, proposed_params=proposed_params,
                                              pnl_impact_usd=pnl_impact_usd, rollback_plan=rollback_plan))
            except (TypeError, ValueError, RecursionError, RuntimeError):
                status, reason, event = "refused", "invalid_proposed_params", "refuse"

        escalated = status == "escalated"
        decision = dict(identity, status=status, reason=reason, requires_human_approval=escalated,
                        escalated_to="dimaggi-cto" if escalated else None)
        with self._lock:
            if proposal_id in self._proposals:
                raise ToolGuardViolation(f"Duplicate proposal_id {proposal_id!r}")
            if escalated:
                self._pending[proposal_id] = (secrets.token_hex(32), action)
                decision["action_sha256"] = hashlib.sha256(action).hexdigest()
            self._proposals[proposal_id] = decision
            self._append_audit({"schema_version": "tool-guard-action/v1", "event": event, **decision})
            return dict(decision)

    def approval_payload(self, proposal_id: str, actor_id: str, role: str, expires_at: int) -> bytes:
        """Return unsigned bytes for review by a separate trust domain. Never sign here."""
        if not all(_identifier(v) for v in (proposal_id, actor_id, role)):
            raise PermissionError("Malformed approval identity")
        with self._lock:
            if proposal_id not in self._pending:
                raise PermissionError("Approval requires a pending escalation")
            if (role not in self.AUTHORIZED_HUMAN_ROLES
                    or self._authorized_actors.get(actor_id) != role
                    or actor_id.casefold() == self._proposals[proposal_id]["agent_id"].casefold()):
                raise PermissionError("Unauthorized actor, role or self-approval")
            _check_expiry(expires_at)
            nonce, action = self._pending[proposal_id]
            return _canonical_json({
                "purpose": "coherent-cluster-stack/approve-escalated/v1",
                "nonce": nonce, "actor_id": actor_id, "role": role,
                "expires_at": expires_at, "action": json.loads(action),
            })

    def approve_escalated(self, proposal_id: str, approval_token: Any) -> Dict[str, Any]:
        """Consume one independently verified consent. Approval never executes the action."""
        try:
            if not _identifier(proposal_id) or type(approval_token) is not HumanApprovalToken:
                raise PermissionError("An external approval proof is required")
            actor, role, bound_id, signature, expiry = (
                approval_token.actor_id, approval_token.role, approval_token.proposal_id,
                approval_token.signature, approval_token.expires_at,
            )
            if (not _identifier(bound_id) or bound_id != proposal_id
                    or not _identifier(signature) or not signature.isascii()):
                raise PermissionError("Malformed or mismatched proof")
            payload = self.approval_payload(proposal_id, actor, role, expiry)
            verify = self._approval_verifier
            if not callable(verify):
                raise PermissionError("No external verifier configured")
            # Never hold a lock across a verifier call. Only an explicit boolean
            # success is valid, and verifier details must stay out of the audit.
            try:
                verified = verify(payload, signature)
            except Exception:
                verified = False
            if verified is not True:
                raise PermissionError("External proof verification failed")
            with self._lock:
                _check_expiry(expiry)
                if proposal_id not in self._pending:
                    raise PermissionError("Escalation already resolved")
                updated = dict(self._proposals[proposal_id], status="human_approved",
                               requires_human_approval=False, approved_by=actor, approved_role=role,
                               approval_sha256=hashlib.sha256(payload).hexdigest())
                del self._pending[proposal_id]
                self._proposals[proposal_id] = updated
                self._append_audit({"schema_version": "tool-guard-action/v1",
                                    "event": "human_approve", **updated})
                return dict(updated)
        except PermissionError as exc:
            self._append_audit({
                "schema_version": "tool-guard-action/v1", "event": "deny_invalid_approver",
                "proposal_id": proposal_id if _identifier(proposal_id) else None,
                "reason": str(exc),
            })
            raise

    def execute_guarded(
        self,
        action_id: str,
        tool_name: str,
        proposed_params: Dict[str, Any],
        executor: Callable[[Dict[str, Any]], Any],
        evidence_class: str = "SIMULATED",
        verifier: Optional[Callable[[Any], bool]] = None,
    ) -> Tuple[str, Optional[Dict[str, Any]], Dict[str, Any]]:
        """Run observe -> propose -> validate -> authorised_execute -> verify_effect -> reconcile."""
        phases = ["observe", "propose", "validate"]

        if tool_name in self.UNSAFE_ACTIONS:
            phases.extend(["deny", "escalate"])
            rec = self._append_audit(
                {
                    "schema_version": "tool-guard-action/v1",
                    "action_id": action_id,
                    "tool_name": tool_name,
                    "phase_trace": phases,
                    "decision": "deny",
                    "reason": f"Policy denies unsafe action '{tool_name}'; escalated to human.",
                    "evidence_class": evidence_class,
                }
            )
            return ("deny", None, rec)

        for k, v in proposed_params.items():
            if isinstance(v, float) and not math.isfinite(v):
                phases.append("deny")
                rec = self._append_audit(
                    {
                        "schema_version": "tool-guard-action/v1",
                        "action_id": action_id,
                        "tool_name": tool_name,
                        "phase_trace": phases,
                        "decision": "deny",
                        "reason": f"Non-finite parameter '{k}' refused fail-closed.",
                        "evidence_class": evidence_class,
                    }
                )
                return ("deny", None, rec)

        # Tool-specific pre-execution safety guardrails (4-F3, 5-F4)
        if tool_name == "execute_hotswap_cutover":
            failed = proposed_params.get("failed_accelerators", 0)
            reserve = proposed_params.get("reserve_accelerators", 0)
            if (
                isinstance(failed, bool)
                or isinstance(reserve, bool)
                or not isinstance(failed, (int, float))
                or not isinstance(reserve, (int, float))
                or failed <= 0
                or reserve < failed
            ):
                phases.extend(["deny", "escalate"])
                rec = self._append_audit(
                    {
                        "schema_version": "tool-guard-action/v1",
                        "action_id": action_id,
                        "tool_name": tool_name,
                        "phase_trace": phases,
                        "decision": "deny",
                        "reason": f"Insufficient hot-swap reserve ({reserve} < {failed}); cutover refused and escalated.",
                        "evidence_class": evidence_class,
                    }
                )
                return ("deny", None, rec)

        if tool_name == "serve_completion":
            max_tok = proposed_params.get("max_tokens")
            if isinstance(max_tok, bool) or not isinstance(max_tok, int) or max_tok < 1 or max_tok > 256:
                phases.extend(["deny", "escalate"])
                rec = self._append_audit(
                    {
                        "schema_version": "tool-guard-action/v1",
                        "action_id": action_id,
                        "tool_name": tool_name,
                        "phase_trace": phases,
                        "decision": "deny",
                        "reason": f"max_tokens out of bounded guardrail [1, 256]: {max_tok!r}",
                        "evidence_class": evidence_class,
                    }
                )
                return ("deny", None, rec)

        phases.append("authorised_execute")
        result = executor(proposed_params)
        phases.append("verify_effect")

        # Independent effect verification: escalate on failed execution effect (4-F3)
        effect_ok = True
        if isinstance(result, dict):
            if result.get("cutover_succeeded") is False or result.get("ok") is False:
                effect_ok = False
        if verifier is not None and not verifier(result):
            effect_ok = False

        if not effect_ok:
            phases.append("escalate")
            rec = self._append_audit(
                {
                    "schema_version": "tool-guard-action/v1",
                    "action_id": action_id,
                    "tool_name": tool_name,
                    "phase_trace": phases,
                    "decision": "escalate",
                    "reason": "Post-execution effect verification failed; escalated to human.",
                    "evidence_class": evidence_class,
                }
            )
            return ("escalate", result, rec)

        phases.append("reconcile")
        rec = self._append_audit(
            {
                "schema_version": "tool-guard-action/v1",
                "action_id": action_id,
                "tool_name": tool_name,
                "phase_trace": phases,
                "decision": "allow",
                "reason": "Validated and effect reconciled.",
                "evidence_class": evidence_class,
            }
        )
        return ("allow", result, rec)

    def verify_audit_chain(self) -> bool:
        """Verify SHA-256 hash chain integrity across all recorded audit events."""
        expected_prev = "0" * 64
        for entry in self._audit:
            if entry.get("prev_hash") != expected_prev:
                return False
            body = {k: v for k, v in entry.items() if k not in ("prev_hash", "event_hash")}
            payload = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
            expected_hash = hashlib.sha256((expected_prev + payload).encode("utf-8")).hexdigest()
            if entry.get("event_hash") != expected_hash:
                return False
            expected_prev = expected_hash
        return True

    @property
    def audit_trail(self) -> List[Dict[str, Any]]:
        return [dict(e) for e in self._audit]
