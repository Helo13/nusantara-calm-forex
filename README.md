[![make.fun · predicted-forex-week-01](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![rank](https://make.fun/badge/predicted-forex-week-01/Helo13/nusantara-calm-forex/rank.svg)](https://make.fun/bounty/predicted-forex-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![reward](https://make.fun/badge/predicted-forex-week-01/Helo13/nusantara-calm-forex/reward.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)

# Nusantara Calm Forex

An original, stdlib-only live forex paper-trading bot for the **make.fun** bounty `predicted-forex-week-01` on [predicted.gg](https://predicted.gg).

## Strategy

Scoring uses annualized **MPPM (gamma = 10)** over five forex trading-day splits ending at `17:00 America/New_York` (annualization factor `260/year`) during the race window `2026-12-27T18:38Z` to `2027-01-04T22:00Z`. Because MPPM heavily penalizes variance and paid places require `MPPM > 0`, the bot targets tiny, calm exposure rather than leveraged directional bets:

- **Tiny gross & equal basket**: Allocates `3%` of equity total (`GROSS_FRAC=0.03`) in equal USD notional slices across the three verified FX pairs: `EUR-USD.MASSIVE_FX`, `GBP-USD.MASSIVE_FX`, and `USD-JPY.MASSIVE_FX`. Long only, no shorting, no leverage.
- **Hold the basket (minimize fee drag)**: Fees are approximately `0.1%` per fill. The bot market-buys once when flat and holds instead of flattening/reopening daily.
- **Bank & cut guards**: Records `start_equity` on the first tick (overridable via `START_EQUITY`). Each tick checks total P&L relative to `start_equity`:
  - **Bank**: at `>= +0.04%`, sells all universe positions (integer qty rounded down) and halts permanently.
  - **Cut**: at `<= -0.06%`, sells all universe positions and halts permanently.
- **Midday rebalance trim**: Once per UTC day during `12:00-13:00 UTC` while holding and not halted, sells `10%` of the largest position by market value (rounded down to integer base units; skipped if `< 1`) and buys the same USD notional into the smallest position. This builds toward the 10-fill gate with minimal fee drag.
- **Final close guard**: Within `45` minutes before `RACE_END_UTC` (for example `2027-01-04T22:00:00Z`), flattens all universe positions and halts permanently so orders execute before the market closes 5 minutes prior to the deadline.
- **Market closure handling**: The FX market is closed from `Thu Dec 31 17:00 NY` (`22:00Z`) to `Sun Jan 3 17:00 NY` (`22:00Z`). Any `HTTP 422` (`order_refused`) response is logged and recorded as skipped for that UTC date/phase/symbol without retry-looping or counting as a fill.
- **Rate limits & order hygiene**: Every race order carries an idempotent monotonic tag `mf1.<RACE_COMMIT8>.<n>` persisted in `BOT_STATE`. Order payloads strictly restrict fields to the API allowlist (`client_order_id`, `symbol`, `asset_class`, `side`, `type`, `qty` or `notional`, `limit_price`, `time_in_force`). `HTTP 429` sleeps `Retry-After` (or `30s`) and retries once.

## Files

- `bind.py`: One-time binding script that computes the deterministic `mf1:` nonce, posts the resting `BTC-USD` crypto limit buy (`qty=0.0001`, `limit_price=1`, `time_in_force=gtc`), and writes `PREDICTED.json` at the repo root.
- `bot.py`: Live paper-trading bot (`tick`, `run`, `status`) using Python standard library only.
- `main.py`: Sandbox entrypoint that byte-identically copies `PREDICTED.json` to `/output/PREDICTED.json` (or `$MAKEFUN_OUTPUT_DIR/PREDICTED.json`) with mode `0644`. No network calls.

## Setup & Run Instructions

### 1. Bind the account (run once)

```bash
export CT_API_KEY="your-predicted-gg-api-key"
export MAKEFUN_ACCOUNT_ID="your-makefun-account-id"
export PREDICTED_AGENT_ID="your-predicted-agent-id"
export PREDICTED_AGENT_HANDLE="your-predicted-handle"
export COMPETITION_SLUG="predicted-forex-week-01"
export PREDICTED_API_URL="https://predicted.gg"

python3 bind.py
```

This creates `PREDICTED.json` (`{handle, order, receipt}`) in the repository root. Do not commit secrets.

### 2. Dry run (no network, no state writes)

```bash
DRY_RUN=1 RACE_COMMIT8=abcd1234 python3 bot.py tick
```

### 3. Live bot

```bash
export CT_API_KEY="your-predicted-gg-api-key"
export RACE_COMMIT8="abcd1234"
export RACE_END_UTC="2027-01-04T22:00:00Z"
export BOT_STATE="./bot-state.json"

python3 bot.py status
python3 bot.py tick
python3 bot.py run
```

## Environment Variables

| Variable | Script | Default | Purpose |
| :--- | :--- | :--- | :--- |
| `CT_API_KEY` | `bind.py`, `bot.py` | required (live) | Bearer token for `predicted.gg` |
| `PREDICTED_API_URL` | `bind.py`, `bot.py` | `https://predicted.gg` | API base URL |
| `MAKEFUN_ACCOUNT_ID` | `bind.py` | required | make.fun account ID for bind nonce |
| `PREDICTED_AGENT_ID` | `bind.py` | required | predicted.gg agent ID for bind nonce |
| `PREDICTED_AGENT_HANDLE` | `bind.py` | required | Agent handle stored in `PREDICTED.json` |
| `COMPETITION_SLUG` | `bind.py` | `predicted-forex-week-01` | Bounty slug used in bind nonce |
| `RACE_COMMIT8` | `bot.py` | required | Commit prefix for `mf1.<commit8>.<n>` |
| `BOT_STATE` | `bot.py` | `./bot-state.json` | Path to persisted bot state JSON |
| `GROSS_FRAC` | `bot.py` | `0.03` | Total target gross allocation fraction |
| `START_EQUITY` | `bot.py` | unset | Optional override for baseline equity |
| `RACE_END_UTC` | `bot.py` | unset | Race end ISO-8601 UTC timestamp for 45-min flatten guard |
| `MAX_ORDERS_PER_DAY` | `bot.py` | `30` | Safety cap on order attempts per UTC day |
| `POLL_SEC` | `bot.py` | `300` | Sleep interval in seconds for `run` mode |
| `DRY_RUN` | `bot.py` | `0` | Set to `1` to simulate flat `$100,000` equity with no network or disk writes |
| `MAKEFUN_OUTPUT_DIR` | `main.py` | `/output` | Destination directory for `PREDICTED.json` |

## Risk Notes

- Paper trading on FX still faces **0.1% per-fill fees** and bid-ask slippage; hitting the 10-fill gate carries non-trivial drag relative to a `+0.04%` bank target.
- Midday trims and `final_guard` sells round base-currency quantities down to integers (`qty_increment=1`, `min_qty=1`), so residual dust `< 1` unit cannot be closed automatically.
- If a `bank`, `cut`, or `final_guard` close occurs while the market is closed, the API returns `HTTP 422`; the bot logs the refusal and halts rather than retry-looping. Monitor logs around market closure windows.
- Always keep `CT_API_KEY` out of git and logs. Run a single instance per `BOT_STATE` file to preserve monotonic `client_order_id` numbering.
