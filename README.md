# Coherent-Cluster Stack

[![CI](https://github.com/dimaggi-ai/coherent-cluster-stack/actions/workflows/ci.yml/badge.svg)](https://github.com/dimaggi-ai/coherent-cluster-stack/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

## What It Is

**Coherent-Cluster Stack** models how fabric limits affect usable compute, serving throughput and cost. The M1 demo runs ten local simulation stages for a qualifying workload and stops early when a check fails.

```text
demand
  -> contracts & lease-vs-own
  -> fabric qualification (fabric-qualification/v1)
  -> placement & scheduling
  -> network
  -> reliability & hot-swap reserve
  -> serving & Token Factory
  -> dispatch & load balancing
  -> power & cooling
  -> decision report
```

Fabric qualification checks scale-up domain size, effective scale-out bandwidth and checkpoint bandwidth against the workload. A multi-site inventory cannot qualify as one coherent fabric. Simulated placement and reserve allocation go through the in-process `ToolGuardGate`.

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
| **J1** | Qualified single-site coherent cluster (`nvidia_hgx_h200_sxm`, 1,024 GPUs) | All 10 stages run and report `useful_accelerator_hours`, `cost_per_useful_accel_hour_usd`, and `tokens_per_minute_at_slo` | **PASS (`SIMULATED`)** |
| **J2** | Complete single-site profile with a 2-way scale-up domain for a job requiring 8 | Refused fail-closed at Stage 3 (`fabric_qualification`) before placement or serving | **PASS (`SIMULATED`)** |

## Evidence and provenance

M1 uses synthetic scenarios. Stage envelopes record `evidence_class`, `as_of` and `provenance`. Dated fabric parameters include a source and an as-of date. The report labels the run `SIMULATED` and gives its date. Individual values in the top-level `metrics` object have no separate provenance records.

- **`EXTERNAL`** identifies an external specification or trace.
- **`ASSUMPTION`** identifies an engineering or pricing input, such as the hourly price shown in the contracts stage.
- **`SIMULATED`** identifies model output. M1 makes no claims about measured production performance.
- **`EMULATED-MEASURED`** is reserved for measurements in an emulated environment.

## Limits

- **Component revisions.** The [component inventory](bom/components.lock.json) pins 12 source revisions and records their license status. These references do not establish that the components run together. M1 uses local deterministic stubs for Token Factory, agentic networking and decision reporting. It makes no calls to internal engines.
- **Proposal IDs.** The simulated gate checks a proposal's USD impact when it is submitted. Execution under that ID requires a matching, authorised or human-approved proposal and can run only once. A tool on `BOUNDED_SAFE_ACTIONS` can also run under an ID with no proposal. In that case no proposal or USD limit is checked, even if the same tool and parameters were escalated under another ID. Tool-specific checks still apply. Use the proposal ID when executing a proposal.
- **Approval simulation.** Code holding the gate can issue approval tokens through `issue_approval_token`. The default approvers are role labels. This simulation cannot establish independent human consent.
- **MCP compatibility.** The JSON-RPC stub handles `tools/list` and `tools/call` for journeys `j1` and `j2`. It returns “Unknown method” for `initialize`, so a standard MCP client cannot complete the handshake. Use `make demo` to run the examples offline.
