# ICC Telegram and risk controls

## Bot-token separation

OpsHub is the sole inbound Telegram webhook owner for the shared bot. The ICC engine workflow sets `TELEGRAM_POLLING_ENABLED=false` for all event types; the engine sends outbound notifications but does not call `getUpdates`. This avoids Telegram's webhook/polling conflict and keeps commands and callbacks on the OpsHub control plane.

The ICC workflow uses `TELEGRAM_BOT_TOKEN` only for outbound messages. It sends its research/status events to the canonical OpsHub Worker using `HUB_URL` and `HUB_WEBHOOK_SECRET`. Do not enable polling or register a second webhook for the same bot while OpsHub owns it. Never paste bot tokens into chat or commit them to the repository.

## Inbound command authorization

Inbound commands and callbacks are authorized by the OpsHub webhook/control plane. `TELEGRAM_CHAT_ID` and `TELEGRAM_ALLOWED_USER_ID` remain relevant to the legacy standalone polling mode only; that mode is disabled in the current GitHub Actions workflow. If standalone mode is ever deliberately restored, a private chat must match the configured chat ID, and a group/supergroup also requires an explicit `TELEGRAM_ALLOWED_USER_ID` allowlist. Unauthorized updates are ignored and their offsets advanced.

## Risk commands

| Command | Effect |
|---|---|
| `/kill` | Activates the ICC state kill switch. New engine-generated setups are blocked; tracked positions continue to be managed. |
| `/resume` | Clears the state kill switch only. A committed `data/KILL` file still blocks new setups. Daily-loss, loss-streak, feed-quality and position limits continue to apply. |
| `/risk` | Reports current risk locks, daily PnL, loss streak, open positions and engine opens. |
| `/taken SYMBOL BUY ENTRY STOP TARGET` | Records an already-open, owner-reported position for tracking. It does not place an order and does not consume an engine-open slot. |

Manual position tracking is deliberately allowed while automated entry gates are active; the position already exists and must not be left unmanaged. Structural entry/stop validation and duplicate tracking still apply.

## Scheduled engine state

The main workflow `.github/workflows/engine.yml` declares a 10-minute schedule trigger, manual dispatch, and OpsHub repository dispatch. The scan job is explicitly gated to `workflow_dispatch` and `repository_dispatch`; scheduled events are skipped. The obsolete `vars.ICC_SCAN_ENABLED == 'true'` gate was removed, so no `ICC_SCAN_ENABLED` or `ENGINE_ENABLED` repository variable is required. This is intentionally manual/OpsHub-operator triggered, not an always-on scanner. Before a permitted run, the offline test suite and fail-closed market-data health check run before pressure analysis, OpsHub sync, or memory commits. A scan with zero usable symbols fails closed; do not weaken that gate or substitute fabricated market data.

When the existing `OANDA_PRACTICE_TOKEN` secret is available, the legacy scanner can fall back to the OANDA **practice** candle endpoint for XAUUSD (`XAU_USD`) and GBPUSD (`GBP_USD`) after Yahoo fails or rate-limits. This is a read-only `GET /v3/instruments/{instrument}/candles` request; no account, order or position endpoints are used. The scanner consumes OHLC only and never treats OANDA price-update counts as traded volume. If the secret is absent, rejected, or an instrument is unavailable, the provider chain continues and the market-data health gate remains fail-closed. No new token is created by this workflow.

The legacy scan is research/alerting and state management only; it does not place broker orders. ICC V2 execution remains a separate research/demo boundary and must stay disabled or paper/demo-only unless separately authorized and reviewed.

The one-time historical backfill is separate and manual-only. Its workflow requires the operator to type `BACKFILL` and writes to `data/memory.db`; it must not be run as part of routine deployment.
