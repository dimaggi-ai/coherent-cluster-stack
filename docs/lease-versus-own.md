# Lease versus own (J6)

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

The frozen [evaluator](../scorecard/evaluator.py) compares unrounded binary
floats, so it can disagree on sub-cent differences. For example, with 224
active devices, 8 spares, 2,160 hours and a residual fraction of 0.84745,
both J6 alternatives cost $1,503,360.00. The planner chooses lease, while
the evaluator scores ownership as fractionally cheaper.

## Check an original scenario file

Run the examples from the repository root. For the Python example, set
`PYTHONPATH=src:.` as in the commands below.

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

## Serving demand in a procurement scenario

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
