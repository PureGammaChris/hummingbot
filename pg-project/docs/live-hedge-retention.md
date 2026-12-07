# Live hedge retention

The live strategy normally requests a hedge as soon as confirmed net inventory exceeds `hedge_dust_base`. To retain a bounded amount, add this optional block to the strategy YAML. Quantities here use the base asset. The sample sets a 0.015 internal limit inside the 0.03 portfolio hard limit.

```yaml
hedge_retention:
  internal_limit: '0.015'
  partial_ratio: '0.5'
  max_wait_ms: 3000
```

The strategy evaluates confirmed maker and hedge fills plus independent buy-side and sell-side open-order outcomes. The larger absolute outcome determines urgency. At or below the internal limit the strategy can continue quoting with the retained inventory. Proposed quotes must keep each side inside the internal budget while inventory exceeds dust. Above the internal limit it targets the configured fraction of confirmed net exposure. At the hard limit, on a drain request, or once the wait expires, it targets the entire confirmed net exposure. Starting a new worker with inherited inventory also selects urgent covering until the exposure returns to dust.

At quote creation and immediately before submission, the strategy caps the total remaining maker quantity on the order's side against both the portfolio limit and the maker account's inventory limit. Each lot reserves its gross base quantity plus the configured `maker_fee_bps` buffer for a base-denominated sell fee or buy rebate. A 0.01 base cap, a 0.001 lot and a 10 bps buffer support a maximum 0.009 base order when starting flat. The fee setting should cover the venue's actual maximum base charge or rebate.

Each order remains subject to outstanding maker cancellations, fee buffers, depth, available balances, minimum size, price protection and one external child at a time. A partially filled child keeps its remaining reservation while the strategy awaits authoritative venue receipts. Pending orders can raise the tier; the strategy sizes new child orders using actual filled inventory. The hard elapsed-time halt still applies if exposure stays above dust for `max_exposure_seconds`, including time spent waiting on stale market data and execution acknowledgements.

The retention timer starts at the first observed above-dust position, using the strategy clock on fill ingestion. It resets upon returning to dust. The configured soft deadline must be shorter than the hard elapsed-time halt. Leave enough time between both deadlines for a cancel acknowledgement, venue recheck and executable hedge.

The offline native connector rehearsal in `pg-project/integration/hedge_retention_smoke.py` covers internal quoting, partial size, soft deadline and operator drain. Inspect the live heartbeat's hedge tier alongside pending order count and confirmed net exposure.
