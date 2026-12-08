# Noise Momentum on NQ — how the bot trades

The bot paper-trades one strategy, **noise_momentum**, on one market, **NQ** (Nasdaq-100 futures).
It is based on Zarattini, Aziz & Barbon, *"Beat the Market: An Effective Intraday Momentum
Strategy for S&P500 ETF (SPY)"* (2024), adapted to 5-minute NQ futures. It stays on paper until
you say "Phase 3".

## The rules in plain English

1. **Learn what a normal move is.** For every half hour of the day, the bot looks at how far NQ
   usually is from the 9:30 open at that time, averaged over the last 14 sessions. That distance
   above and below the open is the "noise band". (The band starts from yesterday's close instead
   of today's open if there was a gap, so a gap alone doesn't count as a breakout.)
2. **Enter when price leaves the band.** At 10:00, 10:30, ... 3:30 PM ET, on the 5-minute candle
   that just closed:
   - **Long** if price is above the upper band **and** above VWAP (from 9:30).
   - **Short** if price is below the lower band **and** below VWAP.
3. **Stop.** Starts at the band or VWAP (whichever is closer to price), but never closer than half
   the band's width.
4. **Trail.** Every half hour after entry, the stop moves to the band/VWAP again — only ever tighter.
5. **Exit.** When the stop is hit, or flat at **4:00 PM ET**. No profit target: winners are allowed
   to run all afternoon.
6. **Risk.** 1% of the paper account per trade, 1 open trade at a time, at most 3 trades and 3
   losses per day, no new trades around high-impact news (ForexFactory calendar).

Where it lives:
- `noise_strategy.py` — the rules (`NOISE_CONFIG` at the top, pure functions).
- `scanner.py` — wakes at each half hour, checks NQ, posts signals to `/webhook`.
- `main.py` `/webhook` — the checks, then opens the paper trade.
- `trade_monitor_agent.py` — checks the stop every 30 s, trails it each half hour, flat at 16:00.

## Changing the settings

Edit `NOISE_CONFIG` at the top of `noise_strategy.py`:

| Setting | Default | What it does |
|---|---|---|
| `symbols` | `["NQ"]` | Markets traded. ES lost money in the backtest; add `"ES"` only on purpose. |
| `lookback_days` | 14 | Sessions used for the noise band. |
| `first_mark` / `last_mark` | 10:00 / 15:30 | First and last half-hour check. |
| `min_stop_band_frac` | 0.5 | Minimum stop distance, as a share of the band width. |
| `flatten_time` | 16:00 | Everything is closed at this time. |
| `risk_pct` | 1.0 | % of equity risked per trade. |
| `max_open_trades` / `max_trades_per_day` / `max_losses_per_day` | 1 / 3 / 3 | Limits. |

News window: `NEWS_BLACKOUT_BEFORE` / `NEWS_BLACKOUT_AFTER` env vars (minutes, default 10 / 15).

**Rule of thumb:** change one thing at a time, rerun the backtest on the in-sample years, and only
then look at the newer data. Tuning on the most recent data is how a backtest starts lying.

## Rerunning the backtest

```powershell
# 1) data (Databento, ~$8 of credit for 3 years; key from databento.com -> API Keys)
$env:DATABENTO_API_KEY = "db-..."
python fetch_databento.py --days 1095 --out data_3y

# 2) the backtest the strategy was chosen on (Dec 2023 - Dec 2025)
python backtest.py --data-dir data_3y --symbols NQ --strategy noise_momentum --fractional --start 2023-12-08 --end 2025-12-05 --oos-days 0

# 3) newer data
python backtest.py --data-dir data_3y --symbols NQ --strategy noise_momentum --fractional --start 2025-12-05 --oos-days 0

# realistic sizing (whole MNQ contracts on your account)
python backtest.py --data-dir data_3y --symbols NQ --strategy noise_momentum --start 2023-12-08 --oos-days 0
```
Results land in `backtest_out/` (report + trades CSV). Costs included: 1 tick slippage per side
and $4.50 per contract round trip. `--fractional` sizes in fractional contracts so every signal
counts and results are clean R-multiples.

Other strategies can be tested the same way: `--strategy orb5`, `orb15`, `halfhour_momentum`,
`vwap_pullback`, the six old ones (`orb_scalp`, `ict_5step`, ...), or `tjr` (default).

## Backtest baseline (what to compare paper trading against)

| Period (NQ, fractional, after costs) | Trades | Win rate | Avg R |
|---|---|---|---|
| Dec 2023 – Dec 2025 (selection period) | 515 | ~34% | +0.07 |
| Dec 2025 – Aug 2026 (unseen) | 174 | 37% | +0.11 |
| Aug – Dec 2026 (final holdout) | 78 | 32% | +0.17 |

About **1 trade per trading day**. Low win rate, bigger winners than losers. Streaky: most of 2025
was a slow −18R losing stretch before it recovered. Realistic $10k / whole-MNQ run over 3 years:
+$4,918, worst drawdown 17% — but two-thirds of signals were skipped as too big for the account.

## What to watch in the first 2 weeks of paper trading

Two weeks is ~10 sessions and ~10–15 trades — **too few to judge the edge**. Use it to check that
the machinery matches the backtest:

1. **Railway logs at every half hour (10:00–15:30 ET):** one `[scanner] NQ HH:MM noise_momentum: ...`
   line per mark. Missing marks mean data or timing problems.
2. **Every signal becomes one trade** (unless blocked by news / limits — the log says why).
3. **Trailing stop moves** (`trailing stop X -> Y at HH:MM`) only tighten, only at half hours after entry.
4. **Everything is flat by 4:00 PM** (`FLAT 16:00`). No trade should survive overnight.
5. **Win rate around 30–40% and average R around 0 to +0.2.** A handful of losses in a row is normal.
   Worry if: win rate under ~20% after 30+ trades, average R below −0.2 after 30+ trades, or trades
   that the backtest wouldn't have taken (check the band/VWAP numbers in the alert).
6. **Paper P&L has no slippage or commission** (the backtest has both), so paper will look slightly
   better than the backtest. Subtract roughly 0.05–0.1R per trade when comparing.

Before any real money (Phase 3): at least ~60–100 paper trades, a decision on account size (whole
MNQ contracts don't fit 1% of $10k on most signals), and broker fills compared to paper fills.

## QQQ options shadow (record only)

Every noise_momentum entry is mirrored — on paper, never traded — by the matching
QQQ option (QQQ tracks the Nasdaq-100, same as NQ): a call for a long, a put for a
short, strike nearest QQQ's price, nearest expiry after today (`SHADOW_CONFIG` in
`shadow_options.py`; set `expiry_mode` to `"0dte"` for same-day options). It records
the **ask** at entry and the **bid** when the futures trade closes, so the result
includes the spread you'd really pay.

See it on the dashboard ("QQQ OPTIONS SHADOW") or at `/shadow-options`. Compare its
win rate and return against the futures trades before deciding on options. Yahoo's
option quotes can be delayed; each row stores the quote's last-trade time. Rows marked
ERROR mean Yahoo didn't return a quote — the futures trade is unaffected.
