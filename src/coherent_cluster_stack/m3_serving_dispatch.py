"""M3 Serving and Dispatch Harness (J5: real CPU tokens per minute + coherent-island routing).

Open-core boundary:
- Public repo provides the typed ServingBackend protocol, a deterministic CPU-only
  real-token generator (EMULATED-MEASURED with dated receipt), an OpenAI-compatible HTTP
  adapter for external vLLM / SGLang / llm-d containers (reporting ONLY observed fields),
  and a SIMULATED at-scale dispatch projection.
- Every action-taking surface (dispatch_serving_spike and POST /v1/completions) runs behind
  the single ToolGuardGate in contracts.py.
- Fabric qualification uses Contract v1 (validate_fabric_qualification_v1) with no silent drops
  and refuses future-dated fabric parameters.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import math
import time
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Optional, Protocol

from coherent_cluster_stack.contracts import (
    FabricQualificationError,
    ToolGuardGate,
    _parse_iso_date,
    validate_fabric_qualification_v1,
)

_VOCAB = (
    "coherent", "cluster", "fabric", "nvlink", "infiniband", "roce", "slice",
    "token", "prefill", "decode", "latency", "slo", "dispatch", "island",
    "goodput", "reserve", "rail", "topology", "metric", "verified",
    "qualified", "bandwidth", "quorum", "schedule", "route", "serve",
    "batch", "kvcache", "memory", "network", "packet", "telemetry",
)

_MAX_COMPLETION_TOKENS = 256
_MAX_HTTP_BODY_BYTES = 16_384


@dataclass(frozen=True)
class ThreeClocks:
    """Explicit 3-clock separation with per-clock evidence classes (AS-5-4)."""

    wall_clock_seconds: float
    emulated_time_seconds: float
    simulator_time_seconds: float
    wall_clock_evidence_class: str = "SIMULATED"
    emulated_time_evidence_class: str = "SIMULATED"
    simulator_time_evidence_class: str = "SIMULATED"

    def to_dict(self) -> dict[str, Any]:
        return {
            "wall_clock_seconds": self.wall_clock_seconds,
            "wall_clock_evidence_class": self.wall_clock_evidence_class,
            "emulated_time_seconds": self.emulated_time_seconds,
            "emulated_time_evidence_class": self.emulated_time_evidence_class,
            "simulator_time_seconds": self.simulator_time_seconds,
            "simulator_time_evidence_class": self.simulator_time_evidence_class,
        }


def _has_valid_receipt(receipt: Any, reference_date: str) -> bool:
    if not isinstance(receipt, dict):
        return False
    for key in ("source", "cluster_id", "run_id"):
        val = receipt.get(key)
        if not isinstance(val, str) or not val.strip():
            return False
    rec_dt = _parse_iso_date(receipt.get("as_of"))
    ref_dt = _parse_iso_date(reference_date)
    if rec_dt is None or ref_dt is None or rec_dt > ref_dt:
        return False
    return True


def _default_fabric_profile(island_id: str, multi_site: bool = False) -> dict[str, Any]:
    """Build a valid fabric-qualification/v1 profile (single coherent site or refused multi-site)."""
    dated = {"source": "NVIDIA HGX H200 SXM / InfiniBand NDR public datasheet", "as_of": "2026-12-12"}
    return {
        "schema_version": "fabric-qualification/v1",
        "fabric_id": island_id,
        "family": "nvidia_hgx_h200_sxm",
        "is_single_coherent_site": not multi_site,
        "sites": ["us-east-dc1", "us-west-dc2"] if multi_site else [f"{island_id}-site"],
        "evidence_class": "SIMULATED",
        "scale_up": {
            "technology": "NVLink-4 NVSwitch",
            "domain_size": {"value": 8, **dated},
            "bandwidth_gbps_per_accelerator_unidirectional": {"value": 3600.0, **dated},
        },
        "scale_out": {
            "technology": "InfiniBand NDR",
            "bandwidth_gbps_per_accelerator": {"value": 400.0, **dated},
            "oversubscription": {"value": 1.0, **dated},
            "max_accelerators_per_fabric": {"value": 2048, **dated},
        },
        "storage": {
            "checkpoint_bandwidth_gbps": 800.0,
        },
        "failure_domains": ["rack-1", "rack-2"],
    }


@dataclass(frozen=True)
class ServingSample:
    """Measured or simulated output of a single serving request (honest None when unobserved)."""

    backend_name: str
    prompt_tokens: Optional[int]
    output_tokens: Optional[int]
    ttft_ms: Optional[float]
    tpot_ms: Optional[float]
    total_latency_ms: float
    tokens_per_minute: Optional[float]
    generated_text: str
    evidence_class: str
    as_of: str
    receipt: Optional[dict[str, Any]] = None


class ServingBackend(Protocol):
    """Open-core boundary protocol for CPU / vLLM / SGLang / internal Token Factory engines."""

    name: str

    def generate(self, prompt: str, max_tokens: int, as_of: str = "2026-12-12") -> ServingSample:
        """Execute an inference call and return telemetry with honest evidence class and receipt."""
        ...


class CpuRealTokenBackend:
    """Deterministic CPU-only token generator with real prefill + autoregressive decode loops.

    Measures real per-token wall-clock TTFT, TPOT, and TPM and emits a dated measurement receipt.
    """

    def __init__(self, hidden_dim: int = 48, seed: int = 42, cluster_id: str = "local-cpu-emulated") -> None:
        self.name = "cpu-tiny-decode-v1"
        self.hidden_dim = hidden_dim
        self.seed = seed
        self.cluster_id = cluster_id
        self._seq = 0
        self._weights: list[list[float]] = []
        for idx, tok in enumerate(_VOCAB):
            row: list[float] = []
            for d in range(hidden_dim):
                h = hashlib.sha256(f"{seed}:{idx}:{tok}:{d}".encode("utf-8")).digest()
                val = ((int.from_bytes(h[:2], "big") / 65535.0) * 2.0) - 1.0
                row.append(val)
            self._weights.append(row)

    def _step_vector(self, state: list[float], token_id: int) -> list[float]:
        w = self._weights[token_id]
        inv_norm = 1.0 / math.sqrt(self.hidden_dim)
        return [math.tanh((s + w[i]) * inv_norm) for i, s in enumerate(state)]

    def _select_next_token(self, state: list[float], step: int, prev_id: int = -1) -> int:
        best_id = 0
        best_score = -1e9
        for tok_id, w in enumerate(self._weights):
            if tok_id == prev_id:
                continue
            dot = sum(a * b for a, b in zip(state, w))
            score = dot + 0.15 * math.sin((step + 1) * 1.7 + tok_id)
            if score > best_score:
                best_score = score
                best_id = tok_id
        return best_id

    def generate(self, prompt: str, max_tokens: int = 24, as_of: str = "2026-12-12") -> ServingSample:
        if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens <= 0 or max_tokens > _MAX_COMPLETION_TOKENS:
            raise ValueError(f"max_tokens must be an integer in [1, {_MAX_COMPLETION_TOKENS}]")
        prompt_words = [w for w in prompt.strip().split() if w] or ["coherent"]
        t0 = time.perf_counter()

        state = [0.0] * self.hidden_dim
        for word in prompt_words:
            tok_id = sum(ord(c) for c in word) % len(_VOCAB)
            state = self._step_vector(state, tok_id)

        next_id = self._select_next_token(state, 0, prev_id=-1)
        t_first = time.perf_counter()
        ttft_ms = max(0.001, (t_first - t0) * 1000.0)

        generated = [_VOCAB[next_id]]
        state = self._step_vector(state, next_id)

        for step in range(1, max_tokens):
            next_id = self._select_next_token(state, step, prev_id=next_id)
            generated.append(_VOCAB[next_id])
            state = self._step_vector(state, next_id)

        t_end = time.perf_counter()
        total_ms = max(0.001, (t_end - t0) * 1000.0)
        decode_ms = max(0.001, (t_end - t_first) * 1000.0)
        decode_steps = max(1, max_tokens - 1)
        tpot_ms = decode_ms / decode_steps
        tpm = (max_tokens / (total_ms / 1000.0)) * 60.0

        self._seq += 1
        receipt = {
            "schema_version": "measurement-receipt/v1",
            "source": f"{self.name} (Python perf_counter token loop)",
            "as_of": as_of,
            "cluster_id": self.cluster_id,
            "run_id": f"{self.name}-seq-{self._seq}-{int(time.time())}",
            "observed_tokens": max_tokens,
            "observed_latency_ms": round(total_ms, 3),
        }

        return ServingSample(
            backend_name=self.name,
            prompt_tokens=len(prompt_words),
            output_tokens=max_tokens,
            ttft_ms=round(ttft_ms, 3),
            tpot_ms=round(tpot_ms, 3),
            total_latency_ms=round(total_ms, 3),
            tokens_per_minute=round(tpm, 2),
            generated_text=" ".join(generated),
            evidence_class="EMULATED-MEASURED",
            as_of=as_of,
            receipt=receipt,
        )


class OpenAICompatibleHttpBackend:
    """Adapter for external vLLM / SGLang / llm-d OpenAI-compatible HTTP serving containers.

    5-F3 & AS-5-2: Never fabricates TTFT/TPOT from fixed latency ratios or falls back to
    max_tokens when response usage is absent. Only reports genuinely observed fields.
    """

    def __init__(self, base_url: str, model: str = "tiny-cpu", cluster_id: str = "http-serving-backend") -> None:
        self.name = f"openai-http:{model}"
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.cluster_id = cluster_id
        self._seq = 0

    def generate(self, prompt: str, max_tokens: int = 24, as_of: str = "2026-12-12") -> ServingSample:
        if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens <= 0 or max_tokens > _MAX_COMPLETION_TOKENS:
            raise ValueError(f"max_tokens must be an integer in [1, {_MAX_COMPLETION_TOKENS}]")
        payload = json.dumps({
            "model": self.model,
            "prompt": prompt,
            "max_tokens": max_tokens,
            "temperature": 0.0,
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/v1/completions",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        t0 = time.perf_counter()
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        total_ms = max(0.001, (time.perf_counter() - t0) * 1000.0)

        text = str(body.get("choices", [{}])[0].get("text", ""))
        usage = body.get("usage")
        observed_out = (
            usage.get("completion_tokens")
            if isinstance(usage, dict)
            and isinstance(usage.get("completion_tokens"), int)
            and not isinstance(usage.get("completion_tokens"), bool)
            and usage.get("completion_tokens") > 0
            else None
        )
        observed_prompt = (
            usage.get("prompt_tokens")
            if isinstance(usage, dict)
            and isinstance(usage.get("prompt_tokens"), int)
            and not isinstance(usage.get("prompt_tokens"), bool)
            and usage.get("prompt_tokens") >= 0
            else None
        )

        # Non-streaming HTTP does NOT observe TTFT or TPOT; only adopt server-reported observed telemetry
        # if accompanied by a valid receipt, otherwise keep None (never invent 25%/75% ratios!).
        telem = body.get("telemetry") if isinstance(body.get("telemetry"), dict) else {}
        telem_receipt = telem.get("receipt") if _has_valid_receipt(telem.get("receipt"), as_of) else None
        obs_ttft = (
            float(telem["ttft_ms"])
            if telem_receipt is not None
            and isinstance(telem.get("ttft_ms"), (int, float))
            and not isinstance(telem.get("ttft_ms"), bool)
            and math.isfinite(telem["ttft_ms"])
            else None
        )
        obs_tpot = (
            float(telem["tpot_ms"])
            if telem_receipt is not None
            and isinstance(telem.get("tpot_ms"), (int, float))
            and not isinstance(telem.get("tpot_ms"), bool)
            and math.isfinite(telem["tpot_ms"])
            else None
        )

        if observed_out is not None:
            tpm = round((observed_out / (total_ms / 1000.0)) * 60.0, 2)
            self._seq += 1
            receipt = {
                "schema_version": "measurement-receipt/v1",
                "source": f"{self.name} ({self.base_url}/v1/completions)",
                "as_of": as_of,
                "cluster_id": self.cluster_id,
                "run_id": f"http-seq-{self._seq}-{int(time.time())}",
                "observed_tokens": observed_out,
                "observed_latency_ms": round(total_ms, 3),
            }
            ev_class = "EMULATED-MEASURED"
        else:
            # Missing usage block: cannot measure token rate — stay honest (None, SIMULATED, no receipt)
            tpm = None
            receipt = None
            ev_class = "SIMULATED"

        return ServingSample(
            backend_name=self.name,
            prompt_tokens=observed_prompt,
            output_tokens=observed_out,
            ttft_ms=round(obs_ttft, 3) if obs_ttft is not None else None,
            tpot_ms=round(obs_tpot, 3) if obs_tpot is not None else None,
            total_latency_ms=round(total_ms, 3),
            tokens_per_minute=tpm,
            generated_text=text,
            evidence_class=ev_class,
            as_of=as_of,
            receipt=receipt,
        )


def _default_j5_islands() -> list[dict[str, Any]]:
    """Build J5 serving fleet: 2 qualified coherent islands + 1 unqualified multi-site pool."""
    return [
        {
            "island_id": "isl-serve-us-east-a",
            "site": "us-east-dc1",
            "accelerators": 64,
            "usd_per_accel_hour": 2.95,
            "sim_tokens_per_min_per_accel": 4200.0,  # ASSUMPTION (dated 2026-12-12, 70B FP8 decode)
            "base_ttft_ms": 62.0,
            "base_tpot_ms": 14.5,
            "fabric_profile": _default_fabric_profile("isl-serve-us-east-a", multi_site=False),
        },
        {
            "island_id": "isl-serve-us-west-b",
            "site": "us-west-dc2",
            "accelerators": 64,
            "usd_per_accel_hour": 3.25,
            "sim_tokens_per_min_per_accel": 3900.0,  # ASSUMPTION (dated 2026-12-12, 70B FP8 decode)
            "base_ttft_ms": 74.0,
            "base_tpot_ms": 16.0,
            "fabric_profile": _default_fabric_profile("isl-serve-us-west-b", multi_site=False),
        },
        {
            "island_id": "isl-unqualified-multisite-c",
            "site": "multi-region-pool",
            "accelerators": 256,
            "usd_per_accel_hour": 1.85,  # Cheaper headline price, but NOT a coherent fabric
            "sim_tokens_per_min_per_accel": 4500.0,
            "base_ttft_ms": 55.0,
            "base_tpot_ms": 13.0,
            "fabric_profile": _default_fabric_profile("isl-unqualified-multisite-c", multi_site=True),
        },
    ]


def dispatch_serving_spike(
    spike_tpm_demand: float = 420_000.0,
    ttft_slo_ms: float = 120.0,
    tpot_slo_ms: float = 25.0,
    tensor_parallel_degree: int = 8,
    max_oversubscription: float = 2.0,
    islands: list[dict[str, Any]] | None = None,
    backend: ServingBackend | None = None,
    as_of: str = "2026-12-12",
    gate: Optional[ToolGuardGate] = None,
) -> dict[str, Any]:
    """Run J5: guarded demand spike -> Contract v1 fabric gate -> SLO-aware dispatch.

    - Preserves backend evidence class & receipt without ever upgrading (5-F2 / AS-5-1).
    - Enforces Contract v1 workload requirements including tensor_parallel & max_oversubscription (5-F1).
    - Refuses future-dated fabric provenance relative to `as_of` (5-F5).
    - Runs behind ToolGuardGate with fail-closed validation and audit trail (5-F4).
    """
    t0 = time.perf_counter()
    tg = gate or ToolGuardGate()
    active_backend = backend or CpuRealTokenBackend()
    candidates = islands if islands is not None else _default_j5_islands()

    # 1. Live serving readiness probe (preserve source evidence class & receipt; never upgrade!)
    live_probes: list[ServingSample] = []
    for req_idx in range(4):
        sample = active_backend.generate(
            prompt=f"coherent cluster dispatch spike request {req_idx} route healthy island",
            max_tokens=24,
            as_of=as_of,
        )
        live_probes.append(sample)

    # Evidence promotion guard (5-F2 / AS-5-1): only EMULATED-MEASURED if ALL probes are
    # EMULATED-MEASURED AND carry valid dated receipts; otherwise conservatively SIMULATED.
    all_measured_with_receipt = all(
        s.evidence_class == "EMULATED-MEASURED"
        and _has_valid_receipt(s.receipt, as_of)
        and s.tokens_per_minute is not None
        for s in live_probes
    )
    live_ev_class = "EMULATED-MEASURED" if all_measured_with_receipt else "SIMULATED"
    valid_tpms = [s.tokens_per_minute for s in live_probes if s.tokens_per_minute is not None]
    measured_tpm = round(sum(valid_tpms) / len(valid_tpms), 2) if valid_tpms else None
    valid_ttfts = [s.ttft_ms for s in live_probes if s.ttft_ms is not None]
    measured_ttft_ms = round(max(valid_ttfts), 3) if valid_ttfts else None
    valid_tpots = [s.tpot_ms for s in live_probes if s.tpot_ms is not None]
    measured_tpot_ms = round(max(valid_tpots), 3) if valid_tpots else None
    probe_receipts = [s.receipt for s in live_probes if s.receipt is not None]

    # Backend readiness gate: dispatch requires a healthy positive-throughput serving probe
    backend_ready = measured_tpm is not None and measured_tpm > 0.0

    # 2. Contract v1 workload requirements (NO requires_checkpoint_storage key — decision step 3)
    workload_req: dict[str, Any] = {
        "tensor_parallel": tensor_parallel_degree,
        "min_scale_out_gbps_per_accel": 100.0,
        "min_checkpoint_gbps_per_accel": 0.0,
        "max_oversubscription": max_oversubscription,
    }

    def _run_dispatch(_params: dict[str, Any]) -> dict[str, Any]:
        qualified: list[dict[str, Any]] = []
        refused: list[dict[str, Any]] = []

        for isl in candidates:
            try:
                validate_fabric_qualification_v1(
                    isl.get("fabric_profile"),
                    requested_accelerators=isl["accelerators"],
                    workload_requirements=workload_req,
                    reference_date=as_of,
                )
            except FabricQualificationError as exc:
                refused.append({
                    "island_id": isl["island_id"],
                    "reasons": [str(exc)],
                })
                continue

            if isl["base_ttft_ms"] > ttft_slo_ms or isl["base_tpot_ms"] > tpot_slo_ms:
                refused.append({
                    "island_id": isl["island_id"],
                    "reasons": [
                        f"slo_breach: base_ttft_ms={isl['base_ttft_ms']}>{ttft_slo_ms} "
                        f"or base_tpot_ms={isl['base_tpot_ms']}>{tpot_slo_ms}"
                    ],
                })
                continue

            max_tpm = isl["accelerators"] * isl["sim_tokens_per_min_per_accel"]
            usd_per_million_tokens = (
                (isl["usd_per_accel_hour"] * isl["accelerators"] / 60.0) / (max_tpm / 1_000_000.0)
            )
            qualified.append({
                **isl,
                "max_useful_tpm": max_tpm,
                "usd_per_million_tokens": round(usd_per_million_tokens, 4),
            })

        qualified.sort(key=lambda x: (x["usd_per_million_tokens"], x["base_tpot_ms"]))
        remaining_tpm = float(spike_tpm_demand) if backend_ready else float(spike_tpm_demand)
        routes: list[dict[str, Any]] = []

        if backend_ready:
            for isl in qualified:
                if remaining_tpm <= 0:
                    break
                slo_safe_cap = isl["max_useful_tpm"] * 0.90
                assigned_tpm = min(remaining_tpm, slo_safe_cap)
                utilization = assigned_tpm / isl["max_useful_tpm"]
                queue_factor = 1.0 + (0.45 * utilization)
                est_ttft = round(isl["base_ttft_ms"] * queue_factor, 2)
                est_tpot = round(isl["base_tpot_ms"] * queue_factor, 2)
                routes.append({
                    "island_id": isl["island_id"],
                    "assigned_tpm": round(assigned_tpm, 1),
                    "max_useful_tpm": round(isl["max_useful_tpm"], 1),
                    "utilization": round(utilization, 4),
                    "estimated_ttft_ms": est_ttft,
                    "estimated_tpot_ms": est_tpot,
                    "slo_met": est_ttft <= ttft_slo_ms and est_tpot <= tpot_slo_ms,
                    "usd_per_million_tokens": isl["usd_per_million_tokens"],
                    "evidence_class": "SIMULATED",
                })
                remaining_tpm -= assigned_tpm

        served_tpm = round(spike_tpm_demand - max(0.0, remaining_tpm), 1) if backend_ready else 0.0
        shed_tpm = round(max(0.0, remaining_tpm), 1)
        return {
            "evidence_class": "SIMULATED",
            "dispatch_throughput_source": "SIMULATED_ISLAND_ASSUMPTIONS",
            "backend_ready": backend_ready,
            "spike_tpm_demand": spike_tpm_demand,
            "served_tpm": served_tpm,
            "shed_tpm": shed_tpm,
            "slo_all_met": all(r["slo_met"] for r in routes) and len(routes) > 0,
            "qualified_islands_used": len(routes),
            "refused_islands": refused,
            "routes": routes,
        }

    # 3. Execute dispatch behind ToolGuardGate (5-F4)
    tg_decision, disp_result, tg_rec = tg.execute_guarded(
        action_id="j5-dispatch-serving-spike",
        tool_name="dispatch_serving_spike",
        proposed_params={
            "spike_tpm_demand": float(spike_tpm_demand),
            "ttft_slo_ms": float(ttft_slo_ms),
            "tpot_slo_ms": float(tpot_slo_ms),
        },
        executor=_run_dispatch,
        evidence_class="SIMULATED",
    )

    wall_s = round(time.perf_counter() - t0, 4)
    clocks = ThreeClocks(
        wall_clock_seconds=wall_s,
        emulated_time_seconds=round(sum(s.total_latency_ms for s in live_probes) / 1000.0, 4),
        simulator_time_seconds=60.0,
        wall_clock_evidence_class="SIMULATED",
        emulated_time_evidence_class=live_ev_class,
        simulator_time_evidence_class="SIMULATED",
    )

    disp = disp_result or {
        "evidence_class": "SIMULATED",
        "backend_ready": backend_ready,
        "spike_tpm_demand": spike_tpm_demand,
        "served_tpm": 0.0,
        "shed_tpm": spike_tpm_demand,
        "slo_all_met": False,
        "qualified_islands_used": 0,
        "refused_islands": [],
        "routes": [],
    }

    passed = (
        tg_decision == "allow"
        and backend_ready
        and len(disp["refused_islands"]) >= 1
        and len(disp["routes"]) >= 2
        and disp["served_tpm"] >= spike_tpm_demand
        and disp["slo_all_met"]
    )

    return {
        "schema": "m3-serving-dispatch/v1",
        "journey": "J5",
        "as_of": as_of,
        "clocks": clocks.to_dict(),
        "tool_guard": {
            "decision": tg_decision,
            "audit_event_hash": tg_rec["event_hash"],
            "phase_trace": tg_rec["phase_trace"],
        },
        "live_cpu_serving": {
            "backend": active_backend.name,
            "evidence_class": live_ev_class,
            "role": "readiness_and_local_cpu_benchmark",
            "probes": len(live_probes),
            "measured_tokens_per_minute": measured_tpm,
            "pmax_ttft_ms": measured_ttft_ms,
            "pmax_tpot_ms": measured_tpot_ms,
            "sample_text": live_probes[0].generated_text,
            "receipts": probe_receipts if all_measured_with_receipt else [],
        },
        "dispatch": disp,
        "passed": passed,
    }


def render_m3_prometheus_metrics(report: dict[str, Any]) -> str:
    """Export M3 serving and dispatch metrics taking every evidence_class from its source (5-F5 / AS-5-3)."""
    live = report["live_cpu_serving"]
    disp = report["dispatch"]
    live_ev = live["evidence_class"]
    disp_ev = disp["evidence_class"]
    lines = [
        "# HELP coherent_stack_serving_cpu_tpm CPU serving probe tokens per minute (source-derived evidence_class)",
        "# TYPE coherent_stack_serving_cpu_tpm gauge",
        f'coherent_stack_serving_cpu_tpm{{backend="{live["backend"]}",evidence_class="{live_ev}"}} {live["measured_tokens_per_minute"] or 0.0}',
        "# HELP coherent_stack_serving_cpu_ttft_ms CPU serving probe max TTFT in ms (source-derived evidence_class)",
        "# TYPE coherent_stack_serving_cpu_ttft_ms gauge",
        f'coherent_stack_serving_cpu_ttft_ms{{backend="{live["backend"]}",evidence_class="{live_ev}"}} {live["pmax_ttft_ms"] or 0.0}',
        "# HELP coherent_stack_dispatch_served_tpm Routed spike tokens per minute (source-derived evidence_class)",
        "# TYPE coherent_stack_dispatch_served_tpm gauge",
        f'coherent_stack_dispatch_served_tpm{{journey="J5",evidence_class="{disp_ev}"}} {disp["served_tpm"]}',
        "# HELP coherent_stack_dispatch_refused_islands Unqualified islands refused by fabric gate (source-derived evidence_class)",
        "# TYPE coherent_stack_dispatch_refused_islands gauge",
        f'coherent_stack_dispatch_refused_islands{{journey="J5",evidence_class="{disp_ev}"}} {len(disp["refused_islands"])}',
    ]
    for route in disp["routes"]:
        r_ev = route["evidence_class"]
        lines.append(
            f'coherent_stack_dispatch_island_tpm{{island="{route["island_id"]}",evidence_class="{r_ev}"}} {route["assigned_tpm"]}'
        )
    return "\n".join(lines) + "\n"


def serve_m3_http(
    report: dict[str, Any],
    backend: ServingBackend,
    port: int = 9401,
    serve_seconds: int = 10,
    gate: Optional[ToolGuardGate] = None,
    ready_event: Any = None,
) -> None:
    """Serve /metrics, /m3/j5, and Tool-Guarded POST /v1/completions for Docker smoke tests."""
    metrics_payload = render_m3_prometheus_metrics(report).encode("utf-8")
    report_payload = json.dumps(report, indent=2).encode("utf-8")
    tg = gate or ToolGuardGate()

    class _Handler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, obj: dict[str, Any]) -> None:
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/metrics":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4")
                self.end_headers()
                self.wfile.write(metrics_payload)
            elif self.path == "/m3/j5":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(report_payload)
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/v1/completions":
                self.send_response(404)
                self.end_headers()
                return

            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(400, {"error": "invalid_content_length"})
                return
            if length < 0 or length > _MAX_HTTP_BODY_BYTES:
                self._send_json(413, {"error": "payload_too_large"})
                return

            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                req = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "invalid_json"})
                return
            if not isinstance(req, dict):
                self._send_json(400, {"error": "json_body_must_be_object"})
                return

            prompt = str(req.get("prompt", "coherent cluster"))
            max_tokens = req.get("max_tokens", 16)

            # 5-F4: Route POST /v1/completions through ToolGuardGate (enforces bounded max_tokens [1, 256])
            decision, result, rec = tg.execute_guarded(
                action_id=f"http-completion-{len(tg.audit_trail) + 1}",
                tool_name="serve_completion",
                proposed_params={"max_tokens": max_tokens},
                executor=lambda p: backend.generate(prompt=prompt, max_tokens=p["max_tokens"]),
                evidence_class="EMULATED-MEASURED",
            )
            if decision != "allow" or result is None:
                self._send_json(
                    400,
                    {
                        "error": "tool_guard_refused",
                        "reason": rec["reason"],
                        "audit_event_hash": rec["event_hash"],
                    },
                )
                return

            sample: ServingSample = result
            self._send_json(
                200,
                {
                    "id": "cmpl-ccs-cpu-1",
                    "object": "text_completion",
                    "model": sample.backend_name,
                    "choices": [{"index": 0, "text": sample.generated_text, "finish_reason": "length"}],
                    "usage": {
                        "prompt_tokens": sample.prompt_tokens,
                        "completion_tokens": sample.output_tokens,
                        "total_tokens": (
                            (sample.prompt_tokens or 0) + sample.output_tokens
                            if sample.output_tokens is not None
                            else None
                        ),
                    },
                    "telemetry": {
                        "tokens_per_minute": sample.tokens_per_minute,
                        "ttft_ms": sample.ttft_ms,
                        "tpot_ms": sample.tpot_ms,
                        "evidence_class": sample.evidence_class,
                        "receipt": sample.receipt,
                        "audit_event_hash": rec["event_hash"],
                    },
                },
            )

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    server = HTTPServer(("0.0.0.0", port), _Handler)
    server.timeout = 0.5
    if ready_event is not None:
        ready_event.set()
    deadline = time.monotonic() + serve_seconds
    while time.monotonic() < deadline:
        server.handle_request()
    server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="M3 Serving and Dispatch Harness (J5)")
    parser.add_argument("--mode", choices=("offline", "docker"), default="offline")
    parser.add_argument("--port", type=int, default=9401)
    parser.add_argument("--serve-seconds", type=int, default=0)
    args = parser.parse_args(argv)

    backend = CpuRealTokenBackend()
    report = dispatch_serving_spike(backend=backend)
    print(json.dumps(report, indent=2))
    if args.serve_seconds > 0:
        serve_m3_http(report, backend=backend, port=args.port, serve_seconds=args.serve_seconds)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
