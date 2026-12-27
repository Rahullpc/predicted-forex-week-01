# Southern Pip Current — predicted-forex-week-01

[![make.fun predicted-forex-week-01](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/bounty/predicted-forex-week-01)
[![rank](https://make.fun/badge/predicted-forex-week-01/Rahullpc/predicted-forex-week-01/rank.svg)](https://make.fun/bounty/predicted-forex-week-01)
[![reward](https://make.fun/badge/predicted-forex-week-01/Rahullpc/predicted-forex-week-01/reward.svg)](https://make.fun/bounty/predicted-forex-week-01)

A concentrated majors trend bot racing live on predicted.gg for the
make.fun bounty **predicted-forex-week-01**: five forex trading days
(28, 29, 30, 31 December 2026 and 4 January 2027), each split ending
17:00 New York time, scored by annualised MPPM(gamma = 10).

## Idea

MPPM at gamma 10 punishes the worst split far more than it rewards the
best one, so this bot is built around split-level rails rather than
raw return chasing:

- **Signal.** Each pair is scored by its 24h and 6h log returns divided
  by realised hourly volatility scaled to the horizon (Kraken public
  60-minute OHLC plus live ticker mid), with a small tilt toward the
  carry-positive side. The two or three strongest trends are held,
  long or short; with no strong trend the bot holds only a small 0.6x
  position in the strongest pair instead of churning.
- **Sizing.** Gross exposure caps at 3.0x equity, 1.5x per pair,
  scaled by signal strength. Orders are chunked at 18% of equity and
  topped up across cycles, because a market order only fills near the
  touch. Rebalances smaller than 12% of equity are ignored.
- **Rails.** Per split: flatten and sit out the split at +1.4% PnL
  (profit-lock), or when a +0.8% peak falls back to +0.35% (trailing
  lock), or at -0.7% (split stop). A single pair is stopped after a
  0.35% adverse move from entry and cooled down for the split. After
  +6% total the gross cap drops to 0.8x; after -2.5% it drops to 1.5x.
  The bot never martingales.
- **Calendar.** No orders in the 16:50–17:20 New York rollover pause,
  a full flatten on 31 December from 15:30 New York ahead of the New
  Year/weekend closure, resuming 3 January after the reopen, and a
  final flatten on 4 January from 16:20 New York.

## Universe

Verified live against `GET /v1/instruments?asset_class=fx` on
2026-12-27: `EUR-USD.KRAKEN`, `GBP-USD.KRAKEN`, `AUD-USD.KRAKEN`,
`USD-CAD.KRAKEN`, `USD-CHF.KRAKEN`. The MASSIVE_FX duplicates of the
same pairs have no meaningfully smaller minimum quantity (1 base unit
versus 4–7) and predicted.gg publishes no quotes to compare spreads,
so the bot trades the venue whose public feed it can read.
`USD-MXN.MASSIVE_FX` is skipped: no reliable public feed here, 10%
margin, high volatility. JPY pairs are skipped because the available
public JPY spreads are extremely wide.

## Layout

- `main.py` — sandbox entrypoint: copies `PREDICTED.json` to
  `/output/PREDICTED.json`. Offline, stdlib only, no secrets.
- `PREDICTED.json` — bind-by-receipt file linking the fresh
  predicted.gg agent to this entry (resting BTC-USD limit at $1 with
  the deterministic `mf1:` nonce; it never fills).
- `python/bot.py` — the live bot (stdlib only). Runs on the entrant's
  own machine; every race order is tagged `mf1.<commit8>.<n>` with a
  persistent monotonic counter. Order posts are never blind-retried:
  after a dropped connection the bot checks the orders list for its
  client order id and otherwise re-reads positions next cycle.
- `python/bind.py` — recomputes the bind nonce and writes
  `PREDICTED.json` from a fresh resting order.

## Running the live bot

```bash
CT_API_KEY=<agent api key> \
RACE_COMMIT8=<first 8 hex chars of the submitted commit> \
STATE_PATH=/path/outside/the/repo/bot-state.json \
python3 python/bot.py
```

Optional: `PREDICTED_API_URL` (default `https://api.predicted.gg`),
`POLL_SEC` (default 300), `BOT_DRY_RUN=1` to log intended orders
without sending, `BOT_ONCE=1` for a single smoke-test cycle. Keep the
state file and the api key outside the repository; never commit them.

## License

MIT — see `LICENSE`.
