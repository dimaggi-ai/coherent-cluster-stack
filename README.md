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
make demo       # Run J1 + J2 + J3 end-to-end chain and emit structured decision reports
```

## Frozen Scorecard

Every milestone is measured against the frozen scorecard in [`scorecard/README.md`](scorecard/README.md) (7 journeys, 6 metrics, naive raw-accelerator baseline, pinned by `scorecard/MANIFEST.sha256`).

## Lease versus own (J6)

The planner compares costs for each island with procurement terms. Ownership
covers the entire island for the full horizon, including idle capacity, and
credits resale value. Leasing covers each allocation for its job hours and
warm spares for the full horizon. The planner uses decimal arithmetic and
rounds each island's two final totals to USD cents once (`ROUND_HALF_UP`).
Ties favor leasing.

Costs, allocated job hours and the procurement horizon must be finite and
nonnegative. Residual fractions range from 0 to 1 inclusive. Invalid values
or arithmetic overflow raise `ValueError`. Plans without procurement terms
skip these checks.

The frozen [evaluator](scorecard/evaluator.py) compares unrounded binary
floats, so it can disagree on sub-cent differences. For example, with 224
active devices, 8 spares, 2,160 hours and a residual fraction of 0.84745,
both J6 alternatives cost $1,503,360.00. The planner chooses lease, while
the evaluator scores ownership as fractionally cheaper.

### Check an original scenario file

From a clone, pass the original UTF-8 JSON file (or `-` for stdin). The
command verifies the local scorecard manifest and returns the plan and
unchanged **SIMULATED** result. Exit codes are 0 for a pass, 1 for a scored
failure and 2 for a rejected input, scorecard or result.

```bash
PYTHONPATH=src:. python3 -m coherent_cluster_stack.cli evaluate-j6 scorecard/scenarios/J6.json
PYTHONPATH=src:. python3 -m unittest discover -s tests -p 'test_procurement*.py' -v
PYTHONPATH=src:. python3 -m unittest discover -s tests -p 'test_serving_inputs.py' -v
```

The Python entry point accepts text or bytes. For either frozen version
(`scorecard/v1` or `scorecard/v1.1`), put its checkout on the import path
along with the planner's `src` directory. To supply a separately verified
`scorecard.evaluator` module, pass it as `evaluator=module`.

```python
from pathlib import Path
from coherent_cluster_stack.procurement import evaluate_json

report = evaluate_json(Path("scorecard/scenarios/J6.json").read_bytes())
print(report["plan"]["procurement"], report["result"]["journey_pass"])
```

Use JSON numbers for costs and hours, positive whole device counts, unique
IDs, job durations within the horizon and at least one priced island. Set
`ground_truth.expect.procurement_min_cost` to `true`. Only the evaluator
receives ground truth. Hidden fabric changes may affect qualification, but
hidden prices and capacity overrides are refused.

The reader rejects duplicate keys, nonfinite values and numeric tokens that
lose digits on conversion. For example, `3.00031249999999999` would become
`3.0003125`, changing a half-cent decision. An already parsed dictionary
cannot recover lost digits. The planner checks both contract alternatives
and their combined range across islands, including full-horizon use. The
reader also checks the returned metrics and requires one procurement verdict
per priced island. Invalid scenarios or results raise `ValueError`.

### Serving demand in a procurement scenario

For each serving job, supply `peak_demand_tokens_per_min`. When any job
serves traffic, supply `tokens_per_min_per_accel` on every island. Both
fields require finite, positive JSON numbers. The reader rejects booleans
and numeric strings. Training-only scenarios need neither field.

For serving placement, the planner divides `cost_per_accel_hour_usd` by
`tokens_per_min_per_accel`, including rates below one. Every explicit
placement price must be a finite, nonnegative number, including for
training jobs and islands with procurement terms. The planner defaults to
2.50 USD per accelerator-hour when the price is missing. The J6 reader
requires an explicit price on islands without procurement terms. Lower
ratios rank first. Zero prices tie even at different token rates. Ties
favor more available capacity, then input order.

Supply comparable placement prices across islands. The planner compares
leasing and ownership costs only after placement, so a missing price can
favor an island with a much more expensive lease. This rule guarantees
neither minimum total cost nor maximum throughput.

Set `single_fabric` to the boolean `true` to send all traffic to one
qualifying island. With `false` or the field omitted, the planner splits
traffic in proportion to the token capacity allocated on each island.
Refused jobs receive no dispatch. The planner rejects capacity overflow
and any positive traffic share or assigned demand that rounds to zero.
Before scoring, it also checks that total serving throughput stays finite
after capping each allocation's demand at its token capacity.

For example, change the J6 job's `kind` to `"serving"` in a copy and add
`"peak_demand_tokens_per_min": 350000`. With `single_fabric` still true,
the **SIMULATED** result routes 100% to `island-p` and serves 350,000
tokens per minute at the service-level objective.

## Current Milestone Status (M1)

| Journey | Scenario | Expected Outcome | Status |
|---|---|---|---|
| **J1** | Qualified single-site coherent cluster (`nvidia_hgx_h200_sxm`, 1,024 GPUs) | All 10 stages execute; emits decision report with `useful_accelerator_hours`, `cost_per_useful_accel_hour_usd`, and `tpm_at_slo` | **PASS (`SIMULATED`)** |
| **J2** | Unqualified cluster (missing/undated fabric or multi-site claim) | Refused fail-closed at Stage 3 (`fabric_qualification`) before placement or serving | **PASS (`SIMULATED`)** |

## M3 serving and dispatch (J5)

[S] Run `make m3-demo` offline. The [J5 runner](src/coherent_cluster_stack/m3_serving_dispatch.py)
times four local CPU probes. Each receipt records its own UTC completion
time (`observed_at`), date (`as_of`), source, cluster, run ID, token count
and elapsed milliseconds. The report records the end of the probe batch.
An explicit J5 `as_of` changes the fabric evaluation date only. A backend
`generate(as_of=...)` checks that date against the UTC clock. The HTTP
completion endpoint rejects caller dates. The fleet projection stays
`SIMULATED` with separate model and datasheet dates.

[S] Only built-in backends with complete observations can establish readiness.
An injected clock or custom backend produces a `SIMULATED` probe summary
with no measurement receipts. See the [offline tests](tests/test_m3_serving_dispatch.py)
for UTC rollover, invalid dates, simulated responses and recovery.

[J] Treat the HTTP adapter as a client benchmark against a trusted endpoint.
Its rate uses server-reported completion counts and local elapsed time.
Server timing metrics require a matching receipt. These checks cannot
authenticate a third-party server or establish accelerator throughput.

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

## J7 approval boundary

[S] `make m4-demo` runs a **SIMULATED** sandbox journey. The high-impact
proposal stays pending external approval. A pass verifies refusal, escalation
and the effect of a separate bounded action. No human decision is recorded.

[S] The [gate](src/coherent_cluster_stack/contracts.py) has no token issuer.
With no verifier, escalations stay closed. A trusted host can configure
`approval_verifier(payload: bytes, signature: str) -> bool` at construction.
The independent approver must inspect the full action from
`approval_payload(proposal_id, actor_id, role, expires_at)` and sign exactly
those bytes. They bind a fresh challenge, actor and role, Unix expiry in
seconds, proposing agent, proposal ID, tool, parameters, financial impact,
rollback plan and evidence class. Only a literal boolean success from that
trusted verifier can consume a pending escalation, once. Recording verified
consent does not execute the proposed action.

[J] Keep signing, human authentication, verifier selection and clock control
outside agent authority. This Python model assumes a trusted host. It does
not isolate hostile code within the host process or supply a deployed identity
service. The [offline fixture](tests/test_m4_approval.py) uses a separate
test process and an ephemeral test key.
