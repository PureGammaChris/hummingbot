# Live worker health

Live uses the data directory below. In UAT, the health file, stop marker and journal sit under `data/pg-uat/`. The health file is `data/pg-<account_scope>-<maker>-<hedge>-<PAIR>.health.json`. With the default account, venues and pair, set `PG_HEALTH_PATH=data/pg-pg-primary-binance-kucoin-ETH-USDT.health.json`. Use a read-only volume mount for a separate monitoring process. Set the timeout above the strategy clock interval and expected filesystem latency. The default timeout is 10 seconds.

```sh
python -m pgmm.live_health "$PG_HEALTH_PATH" --max-age-ms 10000
```

Exit code 0 means the worker recently reported enabled execution, both connectors ready, both books fresh, a known net exposure and a known working-order count. Every other state returns a nonzero exit code. A positive result reports the worker's latest view of its dedicated strategy accounts. Independent venue reconciliation is a separate check.

| State | Operational meaning |
| --- | --- |
| `starting`, `disabled`, `stopped` | Worker has started, execution is disabled, or the worker reported shutdown. Inspect `pending_orders` to see the last known working count. |
| `connector_unready`, `book_stale` | A connector or book failed the worker's readiness check. Per-venue flags identify the affected leg. |
| `unreconciled` | Net exposure or order count is unknown. |
| `draining` | Maker quoting is suspended. The worker can cancel and hedge outstanding risk. Inspect order count and exposure until both reach the configured tolerances. |
| `halted` | The worker latched a halt. The category is in `halt_reason`. Consult the local journal and private logs for details. |
| `heartbeat_expired`, `clock_mismatch` | Last update is too old or timestamped in the future. Pending orders and exposure are historical observations. |
| `unavailable`, `invalid_snapshot` | The probe cannot read a complete, valid record. |

The strategy atomically replaces this file on each health update. A process crash leaves the last record on disk. A probe in an independent process must continue to run to detect an expired heartbeat. The CLI reads local state without contacting venues. Health records contain aggregate order count and net base exposure. They exclude exchange payloads, order IDs, credentials and raw customer flows.

## Draining one worker

Create the marker beside that worker's health file on the writable operator volume.

```sh
touch "${PG_HEALTH_PATH}.drain"
python -m pgmm.live_health "$PG_HEALTH_PATH"
```

Keep the worker running as cancel and hedge acknowledgements arrive. Check that maker orders are cancelled, hedge orders are settled, net exposure is within dust tolerance and venue records agree with the local journal. Removing the marker permits the next eligible strategy tick to resume quoting. The separate `data/STOP_PG_LIVE` marker latches a persistent halt. Reconcile venue orders, fills and balances against the journal before resuming from a hard stop.

Use the same account scope, venue pair, instrument and data volume for every worker that could control the same accounts. The execution journal holds an exclusive local file lock until close or process death. Separate hosts with independent volumes require an external single-owner deployment policy.
