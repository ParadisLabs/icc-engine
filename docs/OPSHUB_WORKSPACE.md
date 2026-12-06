# OpsHub ICC workspace contract

`icc_v2.dashboard.build_workspace_snapshot` is the stable, read-only
JSON contract for the OpsHub Markets workspace.

The engine remains the owner of market data, setup generation, backtesting,
risk checks and paper execution. OpsHub is a presentation/control plane; it
must not recreate strategy logic or imply a broker connection.

## Payload

- `watchlist`: per-symbol availability, price, source and event/receive times.
- `charts`: up to 500 normalized candle/event rows per symbol.
- `setups`: engine-generated setup candidates, serialized without loss of
  decimal precision.
- `backtest`: real result or an explicit unavailable reason.
- `paper_trading`: bounded recent event ledger.
- `live_execution_enabled`: always false in this read-only contract.

## Integration rules

1. OpsHub must obtain the payload from an authenticated, owner-controlled
   engine workflow or API. Do not expose a public unauthenticated engine endpoint.
2. Keep market source, market type, event timestamp and receive timestamp.
3. Do not label REST snapshots as streaming data.
4. Missing quotes stay unavailable; never render them as zero.
5. The dashboard may display and dispatch research/backtest/paper tasks, but
   live broker execution remains separately disabled and owner-authorized.
6. Treat a stale or absent engine heartbeat as offline, not as healthy.

## Tests

Run from the repository root:

```bash
PYTHONPATH=v2 python -m unittest v2.tests.test_dashboard -v
```
