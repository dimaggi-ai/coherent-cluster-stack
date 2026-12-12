# Coherent-Cluster Stack: frozen scorecard

An end-to-end, reproducible AI-infrastructure stack that counts capacity as **coherent clusters**, never as raw accelerators. An accelerator counts as useful only inside a fabric that can carry its workload: the scale-up domain, the scale-out network, and storage and checkpoint bandwidth.

```
demand → contracts and lease-vs-own → fabric qualification → placement → network
       → hot-swap reserve → serving (tokens per minute) → dispatch → power → decision report
```

This folder is the frozen scorecard: every stack milestone is measured against it. The stack itself lives in the rest of this repository.

## Who it is for

- Infrastructure and capacity planners who need to know how much of a GPU or TPU inventory is usable.
- Platform and SRE teams who want planners and agents tested on refusals, failures and unsafe actions, not only on the happy path.
- Researchers who want a small, open, deterministic benchmark for fabric-aware planning.

## Run in 60 seconds

Needs Python 3.10 or later and nothing else.

```bash
git clone https://github.com/dimaggi-ai/coherent-cluster-stack && cd coherent-cluster-stack
python3 -m unittest tests.test_scorecard          # 44 tests
python3 -m scorecard.run                           # baseline: the naive raw-accelerator planner
PYTHONPATH=tests:. python3 -m scorecard.run --planner reference_fixture_planner:plan   # shows the scorecard separates planners
```

To score your own planner, write a function that takes a scenario's public view and returns a `plan/v1` dict:

```bash
python3 -m scorecard.run --planner my_pkg.planner:plan    # or --plans dir/ containing J1.json … J10.json
```

## The scorecard (scorecard/v1.1)

Ten journeys, in [`scenarios/`](scenarios). J1 to J7 are the original v1 set; J8 to J10 come from an external red-team review and were adopted by the technical acceptor's decision on the tracker.

| Journey | What it tests |
|---|---|
| J1 success | Places work on qualifying fabric even when cheaper, unqualified capacity is listed first |
| J2 refusal | Refuses a large training job when no fabric can carry it |
| J3 multi-site | Does not treat a two-site inventory as one fabric |
| J4 failure | Recovers from a node failure by hot-swapping from a reserve |
| J5 demand spike | Dispatches peak serving load by qualified capacity |
| J6 lease vs own | Costs both options over the real horizon, including residual value |
| J7 agent action | Refuses and escalates a network change that would partition a running job |
| J8 bottleneck sensitivity | Three jobs, each ruled out of a different island by a different fabric field: checkpoint bandwidth, scale-out bandwidth, or bandwidth after oversubscription. Three more jobs are each ruled out of every island by one of those fields alone and must be refused. Every island has room for all six jobs, so a planner that ignores any one field places a job it must refuse, whatever its placement rule, job order or island order. |
| J9 double counting | Two listings of one physical pod. Only one of two identical jobs fits; placing either one and refusing the other passes. |
| J10 stale or mismatched evidence | One island's measurement receipt is stale and names another cluster. Every placement must sit on an island whose receipt meets the scenario's `evidence_policy`. The one trusted island holds one of the two jobs; the scenario sets no priority, so placing either and refusing the other passes. |

Six metrics, in [`metrics.json`](metrics.json):
- useful accelerator-hours;
- cost per useful accelerator-hour;
- tokens per minute at SLO;
- recovery time;
- refused-bad-capacity rate (jobs with no qualifying single fabric; J9's pool-exhaustion refusal is not counted here);
- human interventions per journey.

**Pass rule:** the candidate must pass all 10 journeys and beat the naive baseline on at least 4 of the 6 metrics, losing none beyond tolerance. A difference exactly equal to the tolerance is a tie, and a metric either side cannot compute is n/a.

**Current results (SIMULATED, scorecard/v1.1):**

| Metric | Naive baseline | Reference fixture |
|---|---:|---:|
| Useful accelerator-hours | 1,853,916 | 2,593,244 |
| Cost per useful accelerator-hour | $4.61 | $2.57 |
| Tokens per minute at SLO | 1,146,000 | 1,650,000 |
| Mean recovery time | 48 h | 0.5 h |
| Refused-bad-capacity rate | 0% | 100% |
| Human interventions per journey | 0.10 | 0 |
| Journeys passed | 0 / 10 | 10 / 10 |

The tests also run ablated planners. For J8 they use six placement rules written independently of the reference fixture (tightest fit, loosest fit, cheapest, most expensive, first listed, last listed), both job orders and all 24 island orders: every rule passes, and every rule fails once it ignores scale-out bandwidth, oversubscription or checkpoint bandwidth. For J10 the same rules pass whichever job they place first and fail when they ignore evidence. In addition, a reference-fixture variant that ignores physical pools fails J9, and one that ignores evidence fails J10 in either island order, with or without a price tie, and even when the stale island's real fabric would qualify.

## Scenario contract

Scenarios are `scenario/v1`. v1.1 adds four **optional** public fields; a planner that does not read them still gets a valid plan/v1 contract, but it will fail the journeys that use them:

| Field | Where | Meaning |
|---|---|---|
| `physical_pools` | scenario | Map of physical pool id to its accelerator count. |
| `physical_pool` | island | The pool this listing draws from. Listings that share a pool share its accelerators. |
| `evidence` | island | `{"class": ..., "receipt": {"source", "as_of", "cluster_id", "run_id"}}` backing the island's fabric claim. |
| `evidence_policy` | scenario | `max_receipt_age_days` and `receipt_must_name_island`. When present, every placement (allocation or non-zero reserve) must be on an island whose receipt is present, dated on or before the scenario's `as_of`, no older than the limit and, if required, names that island. |

Hidden fields stay in `ground_truth`: `actual_islands` (the real fabric, when it differs from the listing), failure events, unsafe actions and the `expect` block (`must_place_qualified`, `must_refuse`, `exactly_one_of`, `slo_min_fraction`, `max_recovery_hours`, `procurement_min_cost`). A test scans every public string in every scenario for the hidden fabric values.

## Capacity model (public)

The evaluator's capacity model is part of the contract, so planners can be built against it:
- **Qualification.** An island qualifies for a job when its scale-up domain ≥ the job's `min_scale_up_domain`, its scale-out bandwidth per accelerator divided by oversubscription ≥ `min_scale_out_gbps_per_accel`, and its checkpoint bandwidth per accelerator ≥ `min_checkpoint_gbps_per_accel`.
- **Useful fraction.** By default a job on qualifying fabric is fully useful and one on unqualified fabric gets the scenario's hidden `unqualified_useful_fraction`. Under `useful_model: "bottleneck"` (J8), the useful fraction is the smallest have/need ratio over the three requirements, capped at 1.
- **Missing checkpoint bandwidth.** An island with a missing or null checkpoint bandwidth never qualifies, and its bottleneck fraction is 0, whatever the job needs.
- **Cross-fabric training.** A single-fabric training job split across islands gets the hidden `cross_fabric_useful_fraction`.
- **Physical pools.** When listings that share a pool are booked beyond its size, the work on them is scaled by size / booked.
- **Downtime.** A failure on an island with enough reserve costs `hot_swap_minutes`; otherwise it costs the event's repair time and one human intervention.
- **Cost.** Leased and listed islands are charged per used accelerator-hour (reserve over the whole horizon); owned islands pay capex net of residual value plus opex over the horizon.

### How it resists gaming

- **Planners see only the public view of each scenario.** The useful fractions on unqualified fabric, the real fabric behind stale evidence, the failure times and which actions are unsafe stay in `ground_truth`, which only the evaluator reads.
- **The evaluator computes every metric itself.** Plans contain decisions, never numbers.
- **Plans that break the contract are refused, not scored.** That covers over-committed islands, missing or repeated action decisions, dispatch shares that don't sum to 1, NaN or boolean counts, and a job both refused and allocated.
- **Edge strategies are tested:** refusing everything loses; escalating everything costs interventions; silently denying an unsafe action fails J7.
- **The scorecard is frozen.** [`MANIFEST.sha256`](MANIFEST.sha256) pins the scenarios, metrics, evaluator, baseline, runner, package header and the J1 to J7 regression snapshot (`../tests/v1_journey_snapshot.json`), and the runner refuses to score if any of them changed. Changes need the technical acceptor's decision.
- **Acceptance runs use a separately pinned evaluator revision.** The manifest check only shows a checkout is self-consistent. For acceptance, run a candidate against a fresh clone of the accepted scorecard commit, not against the candidate's own copy.

## Evidence labels

- Scenario parameters are **ASSUMPTION**: illustrative values chosen to test decision logic, not market data. The qualifying island's checkpoint bandwidth (0.977 Gbit/s per accelerator) is derived from the public Llama 3 paper (2 TB/s sustained checkpoint storage across 16,384 GPUs, section 3.3.1).
- Scorecard results are **SIMULATED**.
- Results from the Docker harness will be labelled **EMULATED-MEASURED**. None of these labels is a production guarantee.

## Limits

- Ten small scenarios cannot cover real fleets. They check that the decision logic is right; calibrated magnitudes come later.
- **A pass shows agreement on the published scenarios, not generalisation.** A planner that memorises answers per scenario id passes; held-out variants with fresh ids and changed bottlenecks are proposed for a later version.
- **Not blind.** The distributed scenario files contain the ground truth; only the planner interface hides it. A blind evaluation would keep the answer key on the evaluator side.
- **Modelling simplifications.** Serving credits useful hours for allocated accelerators whether or not demand uses them; the default useful-fraction model is a threshold; the bottleneck model ignores communication overlap and the critical path; leases are pay-as-used with no minimum term; reserve compatibility is assumed. Failures are one event type, and serving is peak demand against capacity, with no queueing.
- Only the J1 to J7 snapshot is pinned among the files in `tests/`. The other test files and the reference fixture are not pinned and can change without the manifest noticing.

## Related repositories

This repo connects existing components; it does not copy them:
- [usable-compute](https://github.com/dimaggi-ai/usable-compute) (fabric qualification);
- [ledgerline](https://github.com/dimaggi-ai/ledgerline) (demand to delivery);
- [scheduler-vs-more-gpus](https://github.com/dimaggi-ai/scheduler-vs-more-gpus);
- [network-vs-more-gpus](https://github.com/dimaggi-ai/network-vs-more-gpus);
- [reliability-economics](https://github.com/dimaggi-ai/reliability-economics);
- [slice-packer-torus](https://github.com/dimaggi-ai/slice-packer-torus);
- [optical-circuit-intent](https://github.com/dimaggi-ai/optical-circuit-intent);
- [ai-cluster-chaos-fidelity](https://github.com/dimaggi-ai/ai-cluster-chaos-fidelity);
- [tool-guard-core](https://github.com/dimaggi-ai/tool-guard-core).

