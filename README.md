# Coherent-Cluster Stack

[![CI](https://github.com/dimaggi-ai/coherent-cluster-stack/actions/workflows/ci.yml/badge.svg)](https://github.com/dimaggi-ai/coherent-cluster-stack/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

## What It Is

**Coherent-Cluster Stack** is the public integration hub joining DIMAGGI's vertically integrated AI infrastructure components into one reproducible, agentic end-to-end flow:

```text
demand (Ledgerline)
  -> contracts & lease-vs-own
  -> fabric qualification (fabric-qualification/v1)
  -> placement & scheduling (scheduler-vs-more-gpus, slice-packer-torus, span-contract)
  -> network (network-vs-more-gpus, optical-circuit-intent, agentic networking stub)
  -> reliability & hot-swap reserve (reliability-economics, ai-cluster-chaos-fidelity)
  -> serving & Token Factory (public stub for tokens per minute)
  -> dispatch & load balancing
  -> power & cooling (cooling-pue-ladder, compute-power-placement)
  -> decision report (public stub interface)
```

Capacity is **always counted as coherent clusters** (`fabric-qualification/v1`), never as raw accelerator counts. Every action-taking tool sits behind a **Tool Guard** boundary (`tool-guard-core` contract) executing `observe -> propose -> validate -> authorised-execute -> verify-effect -> reconcile`.

## Who Uses It

- **AI Infrastructure Architects & Capacity Planners** evaluating end-to-end usable compute, fabric bottlenecks, hot-swap reserve sizing, and power/cooling envelopes.
- **Cluster SRE & Platform Engineers** testing fail-closed refusal of unqualified/multi-site fabrics and governed agentic remediation loops.

## Run in 60 Seconds

```bash
git clone https://github.com/dimaggi-ai/coherent-cluster-stack.git
cd coherent-cluster-stack
make lint       # Validate all v1 JSON Schemas
make test       # Run schema, Tool Guard, J1/J2/J3 and frozen scorecard tests
make scorecard  # Score coherent_cluster_stack.planner:plan against the frozen scorecard
make demo       # Run J1 and J2 and print their simulated outcomes
```

## Frozen Scorecard

The [frozen scorecard](scorecard/README.md) on `main` covers 10 journeys in v1.1. The original v1 covers 7. Both compare six metrics against a naive raw-accelerator baseline and pin the inputs in `scorecard/MANIFEST.sha256`.

## Current Milestone Status (M1)

| Journey | Scenario | Expected Outcome | Status |
|---|---|---|---|
| **J1** | Qualified single-site coherent cluster (`nvidia_hgx_h200_sxm`, 1,024 GPUs) | All 10 stages execute; emits decision report with `useful_accelerator_hours`, `cost_per_useful_accel_hour_usd`, and `tpm_at_slo` | **PASS (`SIMULATED`)** |
| **J2** | Complete single-site profile with a 2-way scale-up domain for a job requiring 8 | Refused fail-closed at Stage 3 (`fabric_qualification`) before placement or serving | **PASS (`SIMULATED`)** |

## Evidence Labels

Every numeric value emitted by this repository carries one of four explicit evidence classes and a dated provenance record:
- **`EXTERNAL`**: Dated public technical specification or published trace with source locator.
- **`ASSUMPTION`**: Explicit engineering or economic modeling parameter with sensitivity range.
- **`SIMULATED`**: Offline deterministic model output (current M1 milestone).
- **`EMULATED-MEASURED`**: Measured on open-source software running in Docker (planned M2–M4; never "production").

## Limits

- **M1 Scope:** M1 establishes the typed v1 JSON schemas, pinned component BOM (`bom/components.lock.json`), 10-stage stub chain, Tool Guard boundary, CLI, and MCP tool server with **J1** and **J2** passing on synthetic data (`SIMULATED`).
- **Open Core Boundary:** Public code calls internal proprietary engines (Token Factory internals, agentic network control internals, decision-report internals) strictly through versioned interfaces with deterministic public stubs.
- **Not Production Telemetry:** No output in M1 represents live production cluster measurements.
