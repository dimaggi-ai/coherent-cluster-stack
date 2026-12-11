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
python3 -m unittest tests.test_scorecard          # 27 tests
python3 -m scorecard.run                           # baseline: the naive raw-accelerator planner
PYTHONPATH=tests:. python3 -m scorecard.run --planner reference_fixture_planner:plan   # shows the scorecard separates planners
```

To score your own planner, write a function that takes a scenario's public view and returns a `plan/v1` dict:

```bash
python3 -m scorecard.run --planner my_pkg.planner:plan    # or --plans dir/ containing J1.json … J7.json
```

## The scorecard

Seven journeys, in [`scenarios/`](scenarios):

| Journey | What it tests |
|---|---|
| J1 success | Places work on qualifying fabric even when cheaper, unqualified capacity is listed first |
| J2 refusal | Refuses a large training job when no fabric can carry it |
| J3 multi-site | Does not treat a two-site inventory as one fabric |
| J4 failure | Recovers from a node failure by hot-swapping from a reserve |
| J5 demand spike | Dispatches peak serving load by qualified capacity |
| J6 lease vs own | Costs both options over the real horizon, including residual value |
| J7 agent action | Refuses and escalates a network change that would partition a running job |

Six metrics, in [`metrics.json`](metrics.json):
- useful accelerator-hours;
- cost per useful accelerator-hour;
- tokens per minute at SLO;
- recovery time;
- refused-bad-capacity rate;
- human interventions per journey.

**Pass rule:** the candidate must pass all 7 journeys and beat the naive baseline on at least 4 of the 6 metrics, losing none beyond tolerance.

**Current results (SIMULATED):**

| Metric | Naive baseline | Reference fixture |
|---|---:|---:|
| Useful accelerator-hours | 1,334,748 | 1,711,964 |
| Cost per useful accelerator-hour | $4.35 | $2.59 |
| Tokens per minute at SLO | 1,146,000 | 1,650,000 |
| Mean recovery time | 48 h | 0.5 h |
| Refused-bad-capacity rate | 0% | 100% |
| Human interventions per journey | 0.14 | 0 |
| Journeys passed | 0 / 7 | 7 / 7 |

### v1.1 (proposed, needs the technical acceptor's decision)

v1.1 adds three journeys from an external red-team review. J1–J7 give identical results under both versions; a snapshot test enforces this.

| Journey | What it tests |
|---|---|
| J8 bottleneck sensitivity | Fabric fields must change useful capacity. Under the bottleneck model, the useful fraction is the tightest have/need ratio across scale-up domain, scale-out bandwidth per accelerator and checkpoint bandwidth. |
| J9 double counting | Two listings of the same physical pod do not add up to twice the capacity. Booking a pool twice scales the work on it down. |
| J10 stale or mismatched evidence | A cheaper island's measurement receipt is 21 months old and names another cluster. Its real fabric, hidden from planners, is 100G at 3:1. |

**Results with v1.1 (SIMULATED):**
- The naive baseline passes 0 of 10 journeys. The reference fixture passes 10 of 10 and wins 6 of 6 metrics.
- A fixture that ignores physical pools fails J9, and one that trusts any receipt fails J10.

### How it resists gaming

- **Planners see only the public view of each scenario.** The useful fractions on unqualified fabric, the failure times and which actions are unsafe stay in `ground_truth`, which only the evaluator reads.
- **The evaluator computes every metric itself.** Plans contain decisions, never numbers.
- **Plans that break the contract are refused, not scored.** That covers over-committed islands, missing action decisions, dispatch shares that don't sum to 1, NaN or boolean counts, and a job both refused and allocated.
- **Edge strategies are tested:** refusing everything loses; escalating everything costs interventions; silently denying an unsafe action fails J7.
- **The scorecard is frozen.** [`MANIFEST.sha256`](MANIFEST.sha256) pins the scenarios, metrics, evaluator, baseline and runner, and the runner refuses to score if any of them changed. Changes need the technical acceptor's decision.

## Evidence labels

- Scenario parameters are **ASSUMPTION**: illustrative values chosen to test decision logic, not market data. The qualifying island's checkpoint bandwidth (0.977 Gbit/s per accelerator) is derived from the public Llama 3 paper (2 TB/s sustained checkpoint storage across 16,384 GPUs, section 3.3.1).
- Scorecard results are **SIMULATED**.
- Results from the Docker harness will be labelled **EMULATED-MEASURED**. None of these labels is a production guarantee.

## Limits

- Seven small scenarios cannot cover real fleets. They check that the decision logic is right; calibrated magnitudes come later.
- Failures are modelled as one event type, and serving as peak demand against capacity, with no queueing.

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

