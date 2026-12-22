# Changelog

> **DRAFT — Do not create release tags or publish packages without explicit owner sign-off.**

All notable changes to `dimaggi-ai/coherent-cluster-stack` are documented in this file.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased] — v0.1.0-draft

### Added
- **M1 (`#1`) — Typed v1 Contracts, Planner & Tool Guard Boundary:**
  - Draft 2020-12 JSON schemas (`schemas/v1/`), pinned component BOM (`bom/components.lock.json`), 10-stage pipeline (`pipeline.py`), CLI (`cli.py`), and JSON-RPC 2.0 MCP server (`mcp_server.py`).
  - Normative `fabric-qualification/v1` workload-requirements contract (version 1) with 22-row conformance vector test suite (`tests/conformance/workload_requirements.json`), stack adapter, call-site discovery guard, physical-pool conservation, and fail-closed receipt age validation.
  - Unified `ToolGuardGate` with SHA-256 hash-chained audit trail and external-verifier approval boundary.
- **M2 (`#4`) — Open-Source Docker Emulation Harness (J3 & J4):**
  - Pinned OSI BOM (`bom/m2-docker.lock.json`) distinguishing `exercised` vs `identity-pinned, not exercised` components.
  - Docker Compose stack (`FRR 10.7.1` + `coherent-stack` + `Prometheus v3.17.0`) executing live `iproute2` link-down fault injection (`fab0 -> fab1`) with dated measurement receipts (`EMULATED-MEASURED`), 3-clock separation, and non-empty PromQL CI verification.
- **M3 (`#5`) — CPU Serving & Coherent-Island Dispatch (J5):**
  - Real CPU token-generation loop (`CpuRealTokenBackend`) with per-probe UTC timestamps and dated receipts, honest HTTP serving adapter, Tool-Guarded `POST /v1/completions` and dispatch, and Prometheus source-derived `evidence_class` labels.
- **M4 (`#6`) — Lease-vs-Own Power/Cooling (J6) & Tool-Guarded Agentic Loop (J7):**
  - J6 lease-vs-own comparison coupled to Contract v1 fabric qualification, PUE power/cooling ceilings, strict `goodput_factor in (0, 1]` validation, and comparison-correctness pass check.
  - J7 6-step agentic loop behind `ToolGuardGate` with external-verifier approval enforcement and stateful simulated sandbox reclamation verification.
- **M5 (`#8`) — Bounded Self-Improvement Loop:**
  - Manifest-verified bounded improvement runner (`m5_improvement_loop.py`) with Tool-Guarded candidate promotion, regression reversion, 3-consecutive-non-improvement hard stop, and populated `IMPROVEMENT_LOG.md`.
- **M6 (`#9`) — Public Site & Visibility Drafts:**
  - Zero-CDN GitHub Pages site (`docs/index.html`) using approved DIMAGGI star mark SVGs (`docs/assets/shared-mark-*.svg`), proofread SVG architecture diagram (`docs/architecture.svg`), standardized README ordering, `CHANGELOG.md`, and drafted release/visibility checklist (`docs/VISIBILITY_AND_RELEASE_DRAFT.md`).
