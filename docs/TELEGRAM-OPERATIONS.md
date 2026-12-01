# ICC Telegram and risk controls

## Bot-token separation

OpsHub receives Telegram updates through a registered webhook. The legacy ICC engine uses Telegram long polling (`getUpdates`). Telegram does not allow a bot token to use a webhook and `getUpdates` polling at the same time.

Use a dedicated ICC bot token in the `TELEGRAM_BOT_TOKEN` GitHub secret. Do not reuse OpsHub's `HUB_TELEGRAM_BOT_TOKEN`. The engine can still send messages through a webhook-configured token, but it cannot reliably receive commands through polling.

## Inbound command authorization

- `TELEGRAM_CHAT_ID` is required and acts as the inbound chat allowlist.
- For a private chat, the chat ID is the owner's user ID and is sufficient.
- For a group/supergroup, also configure `TELEGRAM_ALLOWED_USER_ID`; without it, inbound commands and callbacks from the group are ignored.
- The bot advances its update offset even when an unauthorized update is ignored, so it will not replay rejected messages later.
- Never paste bot tokens into chat or commit them to the repository.

## Risk commands

| Command | Effect |
|---|---|
| `/kill` | Activates the ICC state kill switch. New engine-generated setups are blocked; tracked positions continue to be managed. |
| `/resume` | Clears the state kill switch only. A committed `data/KILL` file still blocks new setups. Daily-loss, loss-streak, feed-quality and position limits continue to apply. |
| `/risk` | Reports current risk locks, daily PnL, loss streak, open positions and engine opens. |
| `/taken SYMBOL BUY ENTRY STOP TARGET` | Records an already-open, owner-reported position for tracking. It does not place an order and does not consume an engine-open slot. |

Manual position tracking is deliberately allowed while automated entry gates are active; the position already exists and must not be left unmanaged. Structural entry/stop validation and duplicate tracking still apply.

## Scheduled engine state

The legacy scheduled scan remains behind the repository variable `ENGINE_ENABLED=true`. It is not enabled by this code change. When enabled, the workflow runs the offline test suite and validates the scan summary before committing state.

The one-time historical backfill is separate and manual-only. Its workflow requires the operator to type `BACKFILL` and writes to `data/memory.db`; it must not be run as part of routine deployment.
