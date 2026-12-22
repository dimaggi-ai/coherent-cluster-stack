# Coherent-Cluster Stack

[![CI](https://github.com/dimaggi-ai/coherent-cluster-stack/actions/workflows/ci.yml/badge.svg)](https://github.com/dimaggi-ai/coherent-cluster-stack/actions/workflows/ci.yml)
[![Docker Smoke](https://github.com/dimaggi-ai/coherent-cluster-stack/actions/workflows/m2-docker-smoke.yml/badge.svg)](https://github.com/dimaggi-ai/coherent-cluster-stack/actions/workflows/m2-docker-smoke.yml)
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
- **Cluster SRE & Platform Engineers** testing fail-closed refusal of unqualified/multi-site fabrics, live container fault recovery, and governed agentic remediation loops.

## Run in 60 Seconds

```bash
git clone https://github.com/dimaggi-ai/coherent-cluster-stack.git
cd coherent-cluster-stack
make lint       # Validate all v1 JSON Schemas
make test       # Run schema, Contract v1 (22 rows), Tool Guard, and M1-M6 tests
make scorecard  # Score coherent_cluster_stack.planner:plan against the frozen scorecard
make demo       # Run J1 + J2 + J3 end-to-end chain and emit structured decision reports
make m2-demo    # Run M2 J3 + J4 offline harness (live FRR fault: docker compose -f docker/docker-compose.yml up --build)
make m3-demo    # Run M3 J5 CPU serving & dispatch harness
make m4-demo    # Run M4 J6 lease-vs-own power & J7 Tool Guard loop
make m5-demo    # Run M5 bounded self-improvement loop against the frozen scorecard
```

## Results Figure

![Coherent-Cluster Stack Architecture](docs/architecture.svg)

- **Frozen Scorecard:** Every milestone is evaluated against [`scorecard/README.md`](scorecard/README.md) (pinned by `scorecard/MANIFEST.sha256`). Public citation of scorecard pass counts is intentionally held until frozen scorecard v1.2 (held-out variants + evaluator-side answer key) is accepted; run `make scorecard` locally to reproduce.
- **Bounded Improvement Log:** [`IMPROVEMENT_LOG.md`](IMPROVEMENT_LOG.md) records kept and reverted hypotheses (`SIMULATED`).
- **Draft Site & Release Package:** [`docs/index.html`](docs/index.html), [`CHANGELOG.md`](CHANGELOG.md), and [`docs/VISIBILITY_AND_RELEASE_DRAFT.md`](docs/VISIBILITY_AND_RELEASE_DRAFT.md) (drafts pending owner sign-off).

### M3 serving and dispatch (J5)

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

### J7 approval boundary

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

## Evidence Labels

Every numeric value emitted by this repository carries one of four explicit evidence classes and a dated provenance record:
- **`EXTERNAL`**: Dated public technical specification or published trace with source locator.
- **`ASSUMPTION`**: Explicit engineering or economic modeling parameter with sensitivity range.
- **`SIMULATED`**: Offline deterministic model output (never presented as live production evidence).
- **`EMULATED-MEASURED`**: Measured on open-source software running in Docker with a dated measurement receipt (never "production").

## Limits

- **Open Core Boundary:** Public code calls internal proprietary engines (Token Factory internals, agentic network control internals, decision-report internals) strictly through versioned interfaces with deterministic public stubs.
- **Not Production Telemetry:** No output in this repository represents live production cluster measurements.
- **Draft Visibility Artifacts:** GitHub Pages, release tags, and external package registries remain drafts pending explicit owner approval.
