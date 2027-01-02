# ICC Market Data Resilience, Gann Square of 9, and Convex Recovery Report

Generated: 2027-01-02 (UTC). Scope: `ParadisLabs/icc-engine` and `ParadisLabs/opshub`.
No paid subscription was added, no live trading or order execution was enabled, and no
Convex deployment was reset or deployed into the development deployment.

## Status legend

- **VERIFIED WORKING** — exercised against the real target, with evidence recorded.
- **FIXED AND VERIFIED** — a defect was found, fixed, and re-verified.
- **IMPLEMENTED BUT UNVERIFIED** — code and tests exist, but the real target was not proven.
- **BLOCKED** — external condition prevents verification.
- **REQUIRES OWNER ACTION** — an owner-controlled secret/configuration is needed.

## 1. Provider coverage matrix

| Provider | Role | Auth state at audit | Symbols / timeframes | Observed result (run `53324169288`) | Classification |
| --- | --- | --- | --- | --- | --- |
| Twelve Data | Live XAU/USD (first priority) | Secret `TWELVEDATA_API` configured, API **rejected** (HTTP 401 `apikey parameter is incorrect or not specified`) | XAU/USD M1, M5, M15, M30, H1, H4, D1 all attempted | All 7 timeframes `PROVIDER_ERROR`, `auth_status=rejected`; credits, limits and candle completeness could not be measured | **BLOCKED** / **REQUIRES OWNER ACTION** |
| Dukascopy | Historical/backtesting only | Not required | XAUUSD historical; M1 base with resampling | Runner probe M15/H1 returned `PROVIDER_ERROR` (HTTP 503 from runner; earlier sandbox: one HTTP 200 of 16,515 bytes on legacy `.bi5`, later 429; modern feed returned 202 empty). Decoder is unit-tested on synthetic LZMA records only | **IMPLEMENTED BUT UNVERIFIED** (live decode); excluded from live priority |
| Alpha Vantage | Historical / spot reference | No API key configured | XAU/USD spot (`GOLD_SILVER_SPOT`) and history (daily/weekly/monthly) | Not probed without a key. Free-tier docs checked: spot and daily/weekly/monthly history exist; intraday FX is premium. History is price-only, not full OHLC | **BLOCKED** / **REQUIRES OWNER ACTION**; no free intraday claim |
| Yahoo Finance | Fallback live/diagnostic | Not required | XAUUSD maps to `GC=F` futures proxy (not spot); BTCUSD | XAUUSD H1 `STALE` (age 156,225s, 1,446 bars, 260ms); XAUUSD D1 `DELAYED` (age 213,825s, 251 bars, 159ms); BTCUSD H1 `DELAYED` (age 5s, 2,210 bars, 172ms); BTCUSD D1 `DELAYED` (age 59,025s, 366 bars, 162ms) | **IMPLEMENTED BUT UNVERIFIED** for fresh XAUUSD; verified as delayed/proxy |
| Stooq | Historical daily | Not required | XAUUSD D1 | Bot challenge blocks automated CSV access (`PROVIDER_ERROR`) | **BLOCKED** (provider-side anti-bot) |
| Binance | Crypto live candle source | Public, no key | BTCUSD H1, D1 | H1 `REALTIME` (300 bars, age 1,426s, 696ms); D1 `REALTIME` (300 bars, age 59,027s, 667ms). Live fetch for backtest also succeeded locally (1,000 D1 bars) | **VERIFIED WORKING** (BTCUSD only) |
| FRED | Macro reference | Not required | VIXCLS etc.; not OHLC | Returns macro series only; candle fetch correctly reports `MISSING` | **VERIFIED WORKING** as macro reference, not a candle feed |
| CNBC | Keyless fallback | Not required | XAUUSD maps to `@GC.1` proxy | H1 `STALE` (128 bars, age 145,428s, 634ms) | **IMPLEMENTED BUT UNVERIFIED** for live XAUUSD |
| OANDA practice | Legacy live candidate | `OANDA_PRACTICE_TOKEN` not configured | XAU/USD | Adapter present, not tested against real endpoint | **BLOCKED** / **REQUIRES OWNER ACTION**; unit tests only |
| CoinGecko | Crypto fallback | Not required | BTCUSD | Existing adapter covered by unit tests; not part of this audit run | **IMPLEMENTED BUT UNVERIFIED** in this audit |

All adapters expose the same interface via `engine/providers.py`: auth status, supported symbols
and timeframes, latest candle timestamp, freshness, latency, rate-limit state, consecutive
failures, last success, completeness, price-source characteristics, bounded exponential-backoff
retries, per-provider circuit breakers, caching, rate-limit-aware scheduling, deduplication,
UTC timestamps, strict OHLC validation, and state classification
(`REALTIME`, `DELAYED`, `HISTORICAL`, `STALE`, `MISSING`, `PROVIDER_ERROR`).
HTTP 200 alone does not mark a provider healthy. Provider failover records a source change;
candles are never merged across providers into an unlabelled continuous series.

## 2. Twelve Data actual free-plan results

- Organization secret `TWELVEDATA_API` is present but the API returned HTTP 401 on every request
  (`**apikey** parameter is incorrect or not specified`). The adapter accepts both
  `TWELVEDATA_API` and `TWELVEDATA_API_KEY`.
- Because authentication failed, no free-plan credit count, per-minute/daily limit, timestamp
  alignment, completeness, or WebSocket entitlement could be verified. WebSocket access is
  **not** assumed.
- Classification: **BLOCKED**; owner must replace the secret value with a valid Twelve Data
  API key.

## 3. XAU/USD timeframe availability

| Timeframe | Twelve Data | Yahoo (`GC=F` proxy) | CNBC (`@GC.1` proxy) | Dukascopy (historical) | Alpha Vantage | OANDA practice |
| --- | --- | --- | --- | --- | --- | --- |
| M1 | BLOCKED (401) | not offered by adapter | not offered | adapter resamples; live unverified | no | blocked (no token) |
| M5 | BLOCKED (401) | not offered | not offered | adapter resamples; live unverified | no | blocked |
| M15 | BLOCKED (401) | not offered | not offered | live unverified (503 runner / 429 sandbox) | no | blocked |
| M30 | BLOCKED (401) | not offered | not offered | adapter resamples; live unverified | no | blocked |
| H1 | BLOCKED (401) | STALE (GC=F) | STALE | live unverified | no | blocked |
| H4 | BLOCKED (401) | not offered | not offered | adapter resamples; live unverified | no | blocked |
| D1 | BLOCKED (401) | DELAYED (GC=F) | not offered | live unverified | planned/untested (price-only history) | blocked |

No fresh spot XAU/USD feed was verified in this audit. Market closure from 2026-12-31 also
contributed to stale intraday bars from keyless sources.

## 4. Provider latency and freshness (audit run `53324169288`)

| Provider / series | State | Bars | Latency | Age / freshness |
| --- | --- | --- | --- | --- |
| Binance BTCUSD H1 | REALTIME | 300 | 696 ms | 1,426 s |
| Binance BTCUSD D1 | REALTIME | 300 | 667 ms | 59,027 s |
| Yahoo XAUUSD H1 (`GC=F`) | STALE | 1,446 | 260 ms | 156,225 s |
| Yahoo XAUUSD D1 (`GC=F`) | DELAYED | 251 | 159 ms | 213,825 s |
| Yahoo BTCUSD H1 | DELAYED | 2,210 | 172 ms | 5 s |
| Yahoo BTCUSD D1 | DELAYED | 366 | 162 ms | 59,025 s |
| CNBC XAUUSD H1 (`@GC.1`) | STALE | 128 | 634 ms | 145,428 s |
| Dukascopy XAUUSD M15/H1 | PROVIDER_ERROR | — | — | HTTP 503 on runner |
| Twelve Data XAU/USD M1..D1 | PROVIDER_ERROR | — | — | HTTP 401, auth rejected |
| Stooq XAUUSD D1 | PROVIDER_ERROR | — | — | bot challenge |
| FRED VIXCLS | MISSING (not OHLC) | — | — | macro reference only |

## 5. Gann swing detection and calculation tests

- Dedicated modules: `engine/gann.py` (pivots, ATR, analysis, confirmation), `engine/gann_shadow.py`
  (snapshots), `engine/gann_backtest.py` (chronological out-of-sample evaluation).
- Confirmed pivots only, configurable left/right confirmation, ATR prominence filter, minimum
  separation, multiple timeframes, historical/as-of pivots (`pivots_asof`), manual override.
  The last `right` bars cannot confirm a pivot, so confirmed swings do not repaint.
- Angle formulas implemented literally: BUY `180*(sqrt(P)-sqrt(L))`, SELL `180*(sqrt(H)-sqrt(P))`.
  Domain errors (price outside the swing range) are flagged as invalid, not clamped.
- Supplied projections implemented literally and separately: BUY `(sqrt(H)-T/180)^2`,
  SELL `(sqrt(L)+T/180)^2`. Because these formulas land on the opposite side of the swing
  (BUY below H, SELL above L), they are flagged as **direction mismatch** and kept out of valid
  levels. A separately labelled `angle_equation_reference` set (`BUY (sqrt(L)+T/180)^2`,
  `SELL (sqrt(H)-T/180)^2`) is shown; no formula convention is silently substituted.
- Angles 22.5, 45, 90, 135, 180, 225, 270, 360 supported; nearest angle, degree distance and
  next-level distance exposed.
- Gann remains separate from trading signals: shadow actions require independent ICC trend,
  volatility, momentum and support/resistance agreement; mode is shadow/paper only with
  `execution_enabled=false`.
- Unit tests: `tests/test_gann.py`, `tests/test_gann_backtest.py`, `tests/test_providers.py`
  (45 new tests). Full ICC suite passed on 2026-01-02: `Ran 178 tests ... OK` before PR #43 merge;
  targeted provider tests passed (22 tests) after the error-detail change in PR #44.
- Real-data snapshot `data/health/gann.json` (from engine cache, XAUUSD M15/H1/D1): all three
  timeframes `STALE`, confirmation `confirmed`, confidence 50/50/40 (low/medium), shadow actions
  `NONE` because ICC context disagreed (M15 trend/momentum/S&R; H1 and D1 S&R). This is an honest
  stale-data snapshot, not an actionable signal.

## 6. Backtest results and limitations

Real-data run on verified Binance BTCUSD D1 candles (1,000 bars fetched directly, public
data-only klines), chronological split:

- Symbol/timeframe/source: BTCUSD D1, Binance, 1,000 candles.
- Out-of-sample window: 2025-11-29 to 2027-01-02 (400 bars, chronological, no lookahead).
- Costs: spread 0.30 total (0.15 per side) + slippage 0.05 per side, commission 0; synthetic=false.
- Baseline (approximates existing ICC independent confirmation): 0 trades, total R 0.0.
- Gann-assisted: 0 trades, total R 0.0.
- Evidence strength: **insufficient** (< 100 trades); `profitability_claim=false`.
- An earlier real Binance BTCUSD H1 run (300 bars, 120 out-of-sample) produced 1 baseline trade
  (-1.0026R) and 0 Gann-assisted trades; also insufficient.

Limitations: no verified XAU/USD historical sample (Dukascopy live fetch failed, Twelve Data 401);
zero-trade BTCUSD D1 sample means no comparative conclusion; the baseline is an approximation of
the production memory engine; results are research records, not a performance claim. Mechanics
(repainting prevention, confirmation delay, gaps, missing bars, multiple timeframes, ATR filtering,
angle/projection math, costs) are covered by deterministic unit tests with synthetic fixtures.

## 7. Convex deployment findings

Full findings and cutover plan: `docs/CONVEX_RECOVERY_PLAN.md` in `ParadisLabs/opshub`.

- Development `amiable-fennec-720`: live; `/version` returns HTTP 200
  (`20261230T220128Z-bfd889e14894`); HTTP routes `/ai-usage/reserve` and `/ingest` exist and
  reject unsigned calls (401 bad signature); `/report`, `/digest`, `/telegram` return 403;
  `/` returns 404 no matching route. Preserved; not deployed to or reset.
- Production `majestic-cormorant-905` (project `opshub-dev`): `/version` returns HTTP 200, but
  `.convex.site` reports HTTP actions are not enabled on the deployment. Empty, separate from
  Fennec.
- `woozy-dodo-471`: separate project Production deployment; HTTP actions not enabled.
- Schema inspection: 12 tables, 65 internal functions, 0 public functions, 6 HTTP routes; env
  variable names recorded without values in the plan.
- Worker does not call Convex; Convex cron calls Worker endpoints. Studio/engine clients call
  Worker `/ingest` and `/ai-usage/reserve` via `HUB_URL`.
- Convex deploy run `53297206373` failed: `CONVEX_DEPLOY_KEY is malformed; expected a production
  deployment key or project deploy key.` No production deploy, secret change or Worker rewiring
  was made. Data migration from Fennec must be explicit (export/import); deploying source alone
  will not restore data. Classification: **BLOCKED** / **REQUIRES OWNER ACTION** (valid project or
  production deploy key targeting `majestic-cormorant-905`).

## 8. Dashboard integration evidence

- `ParadisLabs/opshub`: new read-only snapshot loader `worker/icc_market.js`; route
  `GET /dashboard/icc/market-health`; dashboard panel in `worker/dashboard.js` (provider health and
  freshness, active source per symbol/timeframe, failover history, Gann swings/levels/confidence/
  limitations, shadow/backtest records); test file `test/icc_market.test.mjs`.
- Read-only: loads JSON snapshots from `ParadisLabs/icc-engine` `main` branch
  (`data/health/providers.json`, `data/health/gann.json`, `data/research/gann_shadow.json`,
  `data/research/gann_backtest.json`). No trading controls or global stop behavior were changed.
- Local verification: `node --test test/icc_market.test.mjs test/dashboard.test.mjs` passed 30/30;
  full `npm test` passed 561/561; `npm run check:repo-registry --prefix opshub` passed.
- PR #164 in `ParadisLabs/opshub`; merge commit and production endpoint evidence are recorded in
  the final hand-off (the deploy workflow runs on merge to `main`).

## 9. Exact PRs, commits, and workflow runs

- `ParadisLabs/icc-engine` PR #43 — unified provider adapters, Gann analysis, Gann shadow/backtest,
  tests, audit workflow — merged to `main` at
  `7b2f5fbdfacab14c73a55e0e5f64179e7f780a61` (feature commit `94fb108`).
- `ParadisLabs/icc-engine` PR #44 — audit workflow upload option fix, safe provider error detail,
  real-data Gann backtest on verified Binance BTCUSD — merged at
  `e655472072609a7dce2a24658b7f5b0b000e8793`.
- `ParadisLabs/icc-engine` audit workflow runs:
  - `53323543708` — first real audit; all probe steps succeeded, job marked failure only because
    `if-no-files-found: warning` is invalid (artifact still uploaded, ID `18476575506`).
  - `53324169288` — successful re-run (both jobs success); artifacts `icc-provider-audit` ID
    `18476317709` and `icc-gann-research` ID `18475299276`.
- `ParadisLabs/icc-engine` PR for report/data snapshots (this file, `data/health/providers.json`,
  `data/health/gann.json`, `data/research/*`).
- `ParadisLabs/opshub` PR #164 — dashboard integration and `docs/CONVEX_RECOVERY_PLAN.md`.
- `ParadisLabs/opshub` deploy workflow on `main` runs after PR #164 merge; production route
  `/dashboard/icc/market-health` is authenticated with the existing operator Basic auth.

## 10. Outstanding owner actions

1. Replace the organization secret `TWELVEDATA_API` with a valid Twelve Data API key (current
   value is rejected with HTTP 401), then re-run `ICC market-data audit (read-only)`.
2. Provide `OANDA_PRACTICE_TOKEN` only if the practice adapter should be re-tested.
3. Provide `ALPHAVANTAGE_API_KEY` if free gold spot/history should be tested; do not expect free
   intraday FX/full OHLC.
4. For Convex: save a valid Production or project deploy key as `CONVEX_DEPLOY_KEY` (project
   settings → Secrets) that targets `majestic-cormorant-905`; recreate required environment
   variables in the Convex dashboard for that deployment; perform an explicit export/import of
   Fennec data into production; then run the controlled validation and cutover steps in
   `docs/CONVEX_RECOVERY_PLAN.md`. No canonical secret or live Worker change was made.
5. XAU/USD live trading remains dependent on a verified fresh feed; until then, provider health
   should show STALE/BLOCKED and Gann snapshots stay research-only with `NONE` shadow actions.
6. Dukascopy historical ingestion needs a network route that is not blocked/rate-limited; keep it
   out of live priority.
