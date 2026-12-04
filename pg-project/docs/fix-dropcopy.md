# FIX 4.4 drop-copy qualification

Run this read-only check inside private UAT. It compares a scope-limited export from the independent matching engine's FIX drop-copy feed with the strategy's SQLite execution journal. Use a dedicated scenario with both orders and trades. All selected orders must be created and reach a terminal state within the requested UTC interval. Supply the complete ordered stream of execution reports for the selected venue, account alias and symbol. Repeat the check for both strategy legs.

```sh
python pg-project/ops/check_dropcopy.py \
  --fix "$ENGINE_TAG_MAP_JSONL" --journal "$STRATEGY_DB_BACKUP" \
  --account "$ACCOUNT_ALIAS" --maker "$MAKER" --hedge "$HEDGE" \
  --venue "$MAKER" --symbol "$SYMBOL" --start-ms "$START_MS" --end-ms "$END_MS" \
  --trade-id-tag 1003 --require-fees > maker-dropcopy-result.json
```

Take a consistent SQLite backup after draining and reconciling the worker. Keep its canonical filename `pg-<account_scope>-<maker>-<hedge>-<PAIR>.sqlite3`. The filename binds the operator-selected account alias to the expected journal naming convention. Venue, role, symbol and window are also checked against database rows. Snapshot the database through SQLite's backup facility if WAL pages are still active. Preserve the engine export independently of the strategy journal and capture its authenticated source and extraction time in the private UAT evidence record.

Use original private identifiers inside the private runner, or apply the same stable pseudonyms across both exports. Normalise account, market and symbol names to the strategy's agreed aliases during export. Every JSONL record must be a single flat object from FIX tag numbers to string values. Required common tags are BeginString (8), MsgType (35), Account (1), SecurityExchange (207), Symbol (55), ClOrdID (11), OrderID (37), ExecID (17), ExecType (150), OrdStatus (39), Side (54), OrderQty (38), Price (44), CumQty (14), LeavesQty (151) and TransactTime (60). Retain the original ClOrdID in tag 41 of cancel reports if the cancel request has its own ID. UTC timestamps accept up to nine fractional digits. The time filter includes the start millisecond and excludes the end millisecond.

Trade reports require LastPx (31) and LastQty (32). Set `--trade-id-tag` to the engine field that matches the strategy connector's stable trade ID. The default is ExecID (17). Some venue agreements use TradeID (1003). The check uses ExecID independently to identify identical report replays; changes to transport tags may accompany a replay. Each matched trade is counted once. A conflicting replay or reused trade ID on a new report fails the check.

The profile supports basic spot LIMIT acknowledgements, trades, cancellations, expiries and definitive rejections. It checks worst permitted limit price, exact trade price/quantity, cumulative gross fills, leaves, both order identifiers and journal terminal state. A disclosed absolute commission requires Commission (12), CommType (13) equal to 3, and CommCurrency (479) equal to the base or quote token. Base-token commission is converted at LastPx and checked against both the booked quote-equivalent fee and the net base delta. Missing fee fields increment `fees_unreported`. Use `--require-fees` when fee evidence is a release condition. Unsupported corrections, busts, replacements, external fee currencies and miscellaneous fee groups fail closed and require a separately agreed normalization profile.

A successful invocation exits 0. Its JSON output contains the scoped record counts, replay count when applicable, fee coverage and SHA-256 digests of the exact FIX export, sorted journal extract and scope. The receipt excludes order, fill and account identifiers. A failed check exits 1 and includes discrepancy counts or the first structurally invalid record category. Keep raw inputs in private storage to reproduce the hashes. A matching pair of exports demonstrates agreement for that scenario. FIX session connectivity, sequence completeness before export, venue authenticity and production load capacity need their own evidence.
