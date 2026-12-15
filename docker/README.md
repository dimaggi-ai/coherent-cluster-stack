# M2 Docker Emulation Harness

[S] The [M2 harness](../src/coherent_cluster_stack/m2_harness.py) runs J3
(multi-site refusal), J4 (simulated 512-GPU hot-swap with an optional observed
FRR link flap), and three simulated [planner checks](../src/coherent_cluster_stack/m2_planner_checks.py).
The command exits successfully only if all five journeys pass. Each journey
exports its own `coherent_cluster_journey_pass` gauge, labelled `SIMULATED`.

### Planner checks

[S] J4 uses the [public training inputs](https://github.com/dimaggi-ai/coherent-cluster-stack/blob/5ea0f9cb0b357e9ae45c8e01d2fb48dc8fb5b366/scorecard/scenarios/J4.json)
dated 2026-12-11. The planner receives a copy. The harness checks the original
demand against fabric bandwidth, scale-up and checkpoint requirements. It
counts spares only on the island hosting the full 512-accelerator job. The
job plus reserve must fit within 520 accelerators. Tool Guard denies cutover
if fewer than eight spares qualify. A failed plan sets the J4 gauge to zero
and leaves the other journey checks running.

[S] The J8, J9 and J10 inputs come from the public decision fields of
[the v1.1 scenarios at eefd391](https://github.com/dimaggi-ai/coherent-cluster-stack/tree/eefd391f61338c5b21b800d19a6a31e4fdad5bc9/scorecard/scenarios).
The [tests](../tests/test_m2_planner_checks.py) pin each projection with SHA-256
over compact JSON with sorted keys. The projection includes `scenario_version`,
`id`, `evidence`, `as_of`, `horizon_hours`, `islands`, `jobs`, `proposed_actions`
and either `physical_pools` or `evidence_policy` when present. At runtime the
planner receives a fresh copy, with no evaluator, scenario files or answer key.

| Journey | What the harness verifies |
|---|---|
| [S] J8 | Each job fits its assigned fabric after accounting for checkpoint bandwidth, scale-out bandwidth and oversubscription. Three jobs fit and three require refusal. |
| [S] J9 | Either job can use the shared pod. Allocations and reserves across both listings count against one pool. |
| [S] J10 | Either job can use the trusted island. All allocations and positive reserves require a matching receipt within the scenario's age limit. Receipt examples are synthetic inputs. |

[J] Use these checks for integration regressions. Run the independent frozen
scorecard separately for qualification. Neither test establishes physical
cluster performance.

## Usage

### Offline / CI Mode (No Docker Required)

```bash
make m2-demo
# Equivalent:
PYTHONPATH=src:. python3 -m coherent_cluster_stack.m2_harness --mode offline
```

- Runs completely offline with zero network calls and zero container/volume writes.
- Emits `SIMULATED` on all clocks, journeys, and the overall report (`emulated_time_seconds` is `null`).
- Passing `--fault-receipt` in `--mode offline` is refused fail-closed (`offline_mode_disallows_live_receipt`).

### Docker Compose Mode

```bash
docker compose -f docker/docker-compose.yml up --build -d
# Scrape Prometheus exposition at http://localhost:9400/metrics and PromQL at http://localhost:9090
docker compose -f docker/docker-compose.yml down -v
```

## 4-F6 Challenge-Bound Receipt Protocol & Race Prevention

To prevent stale manual receipts (e.g. dated `2026-01-01`), replays, and startup races from earning `EMULATED-MEASURED`:

1. **Harness issues per-run challenge first:** `coherent-stack` starts without waiting on `frr-fabric`, generates a fresh 256-bit CSPRNG `challenge` (`secrets.token_hex(32)`) and unique `run_id`, and atomically writes `/run/m2-challenge/frr_j4_challenge.json` (`fault-challenge/v1`).
2. **Compose gates container startup:** `coherent-stack` exposes a Docker `healthcheck` (`test -s /run/m2-challenge/frr_j4_challenge.json`), and `frr-fabric` declares `depends_on: coherent-stack: condition: service_healthy`.
3. **Script fails closed before writing:** `frr_j4_fault.sh` independently polls for a valid `fault-challenge/v1` challenge file (bounded by `M2_CHALLENGE_WAIT_SECONDS`, default `15`) and exits non-zero without running `iproute2` or writing any receipt if absent or malformed.
4. **Volume directional isolation:**
   - `m2-challenge` is mounted read-write on `coherent-stack` and `:ro` on `frr-fabric`.
   - `m2-telemetry` is mounted read-write on `frr-fabric` and `:ro` on `coherent-stack`.
5. **Strict receipt verification (`verify_fault_receipt`):** `coherent-stack` verifies all of the following before accepting a receipt:
   - Regular non-symlink file, non-empty, bounded size (`<= 65536` bytes), strict UTF-8 JSON with no duplicate keys and no `NaN`/`Infinity`/overflow non-finite values.
   - Exact schema (`measurement-receipt/v1`), evidence class (`EMULATED-MEASURED`), origin (`source`, `cluster_id`, `fault_action`) and scope (`observed_link_flap_command_duration_only`).
   - The links must transition `UP -> DOWN -> UP`, and the route to `10.250.0.0/24` must transition `present:fab0 -> absent -> present:fab1`.
   - Constant-time match against the harness's in-memory `challenge` and `run_id`.
   - Strict ISO-8601 UTC `observed_at_utc` consistent with `as_of`, non-future relative to verification UTC time (and optional `reference_date`), not predating harness `run_started_at`, and within `max_receipt_age_seconds` (default `120s`).
   - With `measurement_clock` set to `time.monotonic_ns`, the integer readings must satisfy `0 <= observed_start_ns < observed_end_ns < 2**63`. The duration in seconds must equal `(observed_end_ns - observed_start_ns) / 1_000_000_000` and stay within `max_receipt_age_seconds`. The duration must also fit between challenge issuance and both the observation and the verification. The verifier allows less than one unit of truncation at each timestamp's precision. For example, a receipt observed at 1.000 s can support a 1.0005 s command if verification was late enough, but cannot support a 1.001 s command.
   - Single-use consumption via `ReceiptReplayGuard` (rejects replayed `challenge`, `run_id`, or canonical receipt digest).
6. **Cleanup:** `coherent-stack` removes the challenge file on exit (including `SIGTERM`) so stale challenges are not left on reused volumes.

## Evidence-Class Boundaries

Only the container-observed `iproute2` link-flap command duration can carry `EMULATED-MEASURED`:

| Output Field / Metric | Evidence Class (with verified live receipt) | Evidence Class (offline / invalid receipt) |
|---|---|---|
| `clocks.emulated_time_seconds` (`clocks.emulated_time_evidence_class`) | `EMULATED-MEASURED` (`observed_link_flap_command_duration_only`) | `SIMULATED` (`null` value) |
| `coherent_cluster_observed_fault_recovery_seconds` (Prometheus) | `EMULATED-MEASURED` (emitted only when verified) | Not emitted |
| `clocks.simulator_time_seconds` / `coherent_cluster_simulated_recovery_seconds` | `SIMULATED` (`1800.0s`) | `SIMULATED` (`1800.0s`) |
| `journeys.J4.evidence_class` & `journeys.J4.cutover` & Tool Guard audit | `SIMULATED` | `SIMULATED` |
| `journeys.J3.evidence_class` | `SIMULATED` | `SIMULATED` |
| Whole report `evidence_class` & `coherent_cluster_journey_pass` | `SIMULATED` | `SIMULATED` |

## Trust Model and Limits

- **What this enforces:** Prevents accidental stale/manual receipts, cross-run and same-challenge replays, missing/malformed/nonfinite/future receipts, pre-challenge compose write races, and over-promotion of simulated recovery to `EMULATED-MEASURED`.
- **Co-located Docker trust boundary (not hardware attestation):** The per-run `challenge` is a plaintext nonce shared over a local Docker volume without TPM/TEE attestation, signed container identities, or mTLS. A privileged host process or user with direct access to the Docker volumes during an active run window can read the challenge file and craft a matching receipt.
- **In-process replay guard:** `ReceiptReplayGuard` tracks consumed receipts in process memory; cross-process/cross-run replay protection relies on fresh 256-bit per-run challenges and UTC run-window checks.
- **Measurement limits.** This emulation provides no evidence of hardware switch convergence, RDMA or NVLink failover, checkpoint reload or production training recovery.
- **Shared host UTC clock assumption:** Both containers run on the same Docker host kernel clock; distributed cross-host clock skew is out of scope for M2 local emulation.

## What the J4 timer includes

[S] The [FRR script](frr_j4_fault.sh) uses one Python 3 process inside the
container. This exercises Linux dummy links and a directly connected route.
The harness does not run a leaf-spine topology, BGP or ECMP.
It verifies the primary dummy link and route before timing. It
starts the monotonic clock immediately before bringing `fab0` down and
stops it after assigning the address on `fab1`. The interval includes the
`ip` processes, the intervening check for loss of the route, and creation
and activation of the replacement link. Python startup and the final check
for the restored route fall outside the interval. Each `ip` command has a
two-second timeout. A failed command, unexpected transition or clock that
fails to advance prevents receipt creation.

[S] The [verifier](../src/coherent_cluster_stack/m2_harness.py) now refuses
older receipts without clock readings, including those that substituted a
fixed 1 ms when the clock failed to advance. A measured 1 ms remains valid
when both readings support it. Keep historical evidence and run a fresh
challenge to obtain a new receipt. The [offline tests](../tests/test_m2_docker_harness.py)
use mocked command output and clock readings.
