"""
noise_strategy.py — the live "noise area" intraday momentum strategy (NQ).

Based on Zarattini, Aziz & Barbon, "Beat the Market: An Effective Intraday
Momentum Strategy for S&P500 ETF (SPY)" (2024), adapted to 5-minute NQ futures.
Backtested in strategy_lab.NoiseMomentum; this module is the same logic as pure
functions the scanner and the trade monitor call. No network, no database.

Rules (all times America/New_York):
  * Noise band at half-hour mark t: for each of the last 14 sessions, how far
    price was from the 9:30 open at t (|close_t / open - 1|); average it = sigma_t.
      upper_t = max(today's open, yesterday's 15:55 close) * (1 + sigma_t)
      lower_t = min(today's open, yesterday's 15:55 close) * (1 - sigma_t)
  * Entries only at the half-hour marks 10:00 ... 15:30, on the candle that just closed:
      long  if close > upper and close > VWAP (VWAP from 9:30)
      short if close < lower and close < VWAP
  * Initial stop: max(upper, VWAP) for a long (min(lower, VWAP) for a short), but
    never closer than half the band width — so the risk is never tiny.
  * Trailing stop: at every later half-hour mark, stop = max(upper, VWAP) (long),
    only ever tightening.
  * Exit: stop hit, or flat at 16:00. No profit target.
  * Risk: 1% per trade, 1 open trade, max 3 trades and 3 losses per day.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta

import numpy as np
import pandas as pd

from tjr_strategy import ET, _as_et, closed_bars, to_et

NOISE_CONFIG = {
    "symbols": ["NQ"],                # ES tested negative in the backtest; add "ES" here to trade it anyway
    "lookback_days": 14,
    "min_lookback_days": 12,          # need at least this many past sessions with data at the mark
    "first_mark": "10:00",
    "last_mark": "15:30",
    "rth_open": "09:30",
    "rth_last_candle": "15:55",
    "flatten_time": "16:00",
    "min_stop_band_frac": 0.5,        # initial stop at least 0.5 x band width away
    "risk_pct": 1.0,
    "max_open_trades": 1,
    "max_trades_per_day": 3,
    "max_losses_per_day": 3,
}
STRATEGY_NAME = "noise_momentum"
BAR = timedelta(minutes=5)


def _t(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def is_mark(now, cfg=None) -> bool:
    cfg = {**NOISE_CONFIG, **(cfg or {})}
    t = _as_et(now).time()
    return t.second == 0 and t.minute in (0, 30) and _t(cfg["first_mark"]) <= t <= _t(cfg["last_mark"])


def noise_levels(df5: pd.DataFrame, now, cfg: dict = None) -> dict | None:
    """Band, VWAP and close for the half-hour mark `now`, from candles closed by `now`.
    Returns None if `now` isn't a mark or the data isn't there."""
    cfg = {**NOISE_CONFIG, **(cfg or {})}
    now = _as_et(now)
    if not is_mark(now, cfg):
        return None
    d = closed_bars(to_et(df5), now, 5)
    if d.empty:
        return None
    t, dates = d.index.time, np.asarray(d.index.date)
    today = now.date()
    last = d.iloc[-1]
    if last.name + BAR != pd.Timestamp(now):
        return None                                        # candle ending at the mark isn't in yet

    open_t, last_t = _t(cfg["rth_open"]), _t(cfg["rth_last_candle"])
    opens = d[t == open_t]["open"]
    open_by_date = dict(zip(np.asarray(opens.index.date), opens.values))
    if today not in open_by_date:
        return None
    day_open = float(open_by_date[today])

    closes = d[(t == last_t) & (dates < today)]["close"]
    prev_close = float(closes.iloc[-1]) if len(closes) else day_open

    mark_candle = (datetime.combine(today, now.time()) - BAR).time()
    past_days = [x for x in sorted(open_by_date) if x < today][-cfg["lookback_days"]:]
    if len(past_days) < cfg["lookback_days"]:
        return None
    mc = d[t == mark_candle]["close"]
    close_by_date = dict(zip(np.asarray(mc.index.date), mc.values))
    moves = [abs(close_by_date[p] / open_by_date[p] - 1) for p in past_days if p in close_by_date]
    if len(moves) < cfg["min_lookback_days"]:
        return None
    sigma = float(np.mean(moves))

    td = d[(dates == today) & (t >= open_t)]
    tp = (td["high"] + td["low"] + td["close"]) / 3
    vol = td["volume"].astype(float)
    if vol.sum() <= 0:
        return None
    vwap = float((tp * vol).sum() / vol.sum())

    upper = max(day_open, prev_close) * (1 + sigma)
    lower = min(day_open, prev_close) * (1 - sigma)
    return dict(day_open=day_open, prev_close=prev_close, sigma=sigma, upper=upper, lower=lower,
                width=sigma * day_open, vwap=vwap, close=float(last["close"]), mark=now)


def detect_noise_momentum(df5: pd.DataFrame, now, symbol: str = "NQ", config: dict = None):
    """Return (signal | None, reason). The signal is a market order to place now."""
    cfg = {**NOISE_CONFIG, **(config or {})}
    if symbol not in cfg["symbols"]:
        return None, "symbol_not_enabled"
    lv = noise_levels(df5, now, cfg)
    if lv is None:
        return None, "no_levels"
    c, ub, lb, vw, w = lv["close"], lv["upper"], lv["lower"], lv["vwap"], lv["width"]
    k = cfg["min_stop_band_frac"]
    if c > ub and c > vw:
        direction, stop = "long", min(max(ub, vw), c - k * w)
    elif c < lb and c < vw:
        direction, stop = "short", max(min(lb, vw), c + k * w)
    else:
        return None, "inside_noise"
    return {
        "strategy": STRATEGY_NAME,
        "symbol": symbol,
        "direction": direction,
        "order_type": "market",
        "price": round(c, 2),
        "stop": round(stop, 2),
        "upper": round(ub, 2),
        "lower": round(lb, 2),
        "vwap": round(vw, 2),
        "signal_time": lv["mark"].isoformat(),
    }, "ok"


def trail_stop(df5: pd.DataFrame, now, direction: str, config: dict = None) -> float | None:
    """New trailing stop at half-hour mark `now` (None if not a mark / no data).
    The caller keeps the tighter of this and the current stop."""
    lv = noise_levels(df5, now, config)
    if lv is None:
        return None
    if direction.lower() in ("long", "buy"):
        return round(max(lv["upper"], lv["vwap"]), 2)
    return round(min(lv["lower"], lv["vwap"]), 2)


def should_flatten(now, config: dict = None) -> bool:
    cfg = {**NOISE_CONFIG, **(config or {})}
    return _as_et(now).time() >= _t(cfg["flatten_time"])
