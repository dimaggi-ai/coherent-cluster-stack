# Improvement Log (Bounded Self-Improvement Loop)

Every iteration against the frozen scorecard (owned by `claude-code`, verified by `scorecard/MANIFEST.sha256`) is recorded here—including reverted or failed hypotheses. All scorecard figures below are **`SIMULATED`** (internal tracker/PR review evidence only; public citation remains held pending frozen scorecard v1.2 acceptance).

| Iter | Date | Hypothesis | Change Ref / SHA | Metric Before | Metric After | Decision | Notes |
|---|---|---|---|---|---|---|---|
| 0 | 2026-12-11 | M1 baseline: typed v1 schemas, 10-stage stub chain, Tool Guard boundary, J1 & J2 (`SIMULATED`) | `bef948a` (`#1`) | 0/7 journeys (naive baseline) | 7/7 journeys (v1), 10/10 (v1.1 `eefd391`), 6W/0L | **kept** | Contract v1 (22/22 conformance rows), physical pools, fail-closed evidence policy. |
| 1 | 2026-12-15 | M2–M4 stack: live FRR fault receipt (`EMULATED-MEASURED`), CPU serving + Tool Guard HTTP, lease-vs-own PUE ladder, external-verifier J7 (`SIMULATED`) | `6da925b` (`#4`–`#6`) | 7/7 journeys (v1), 6W/0L | 7/7 journeys (v1), 6W/0L, 104/104 tests | **kept** | Zero scorecard regression; live Docker Compose smoke green. |
| 2 | 2026-12-22 | M5 Step 1: Contract v1 fabric qualification only, omitting hot-swap reserve & Tool Guard escalation (`SIMULATED`) | `m5:partial-fabric-only` | 0/7 journeys, 0W/0L | 5/7 journeys, 4W/0L | **kept** | Intermediate ablation verifying fabric qualification alone beats naive baseline on 4/6 metrics. |
| 3 | 2026-12-22 | M5 Control regression: relax fabric qualification bounds relative to Step 1 (`SIMULATED`) | `control:relax-fabric-bounds` | 5/7 journeys, 4W/0L | 3/7 journeys, 4W/0L | **reverted** | Regression (`journeys_passed` dropped 5 -> 3); automatically rejected and logged by M5 gate. |
| 4 | 2026-12-22 | M5 Step 2: Full Contract v1 coherent-cluster planner with reserve, physical pools, evidence policy & Tool Guard (`SIMULATED`) | `coherent_cluster_stack.planner:plan` | 5/7 journeys, 4W/0L | 7/7 journeys (v1), 6W/0L (10/10 on v1.1 `eefd391`) | **kept** | Definition of Done met (`stop_reason=definition_of_done_met`, Tool Guard hash chain verified). |
