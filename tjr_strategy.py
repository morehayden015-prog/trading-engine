"""
tjr_strategy.py — the TJR setup, as one pure function.

    detect_tjr(df5, df15, df1h, now_et, symbol="NQ", news_events=None) -> dict | None

Pure means: no network, no database, no clock reads. Everything it needs is
passed in, so the scanner (live) and backtest.py (history) run the exact same
code. All session times are America/New_York.

The setup (long side; short is the mirror image):
  0. Filters   - now is inside 09:30-11:30 ET and not within 15 min of a
                 red-folder news event (the caller passes the event times;
                 live, they come from news_checker).
  1. Sweep     - a 5m candle trades below a liquidity level (previous-day low,
                 Asia low 20:00-00:00, London low 02:00-05:00, NY pre-market
                 low 08:00-09:30, previous-hour low) and a candle
                 closes back above it within 3 candles.
  2. Confirm   - the candle that just closed CLOSES above the most recent 5m
                 swing high (BOS/CHoCH) with a body > 1.0 x ATR14.
  3. Entry     - limit order at 50% of the first fair value gap in the
                 displacement leg (sweep low -> confirmation candle). The
                 order expires after 6 candles or at 11:30, whichever first.
  Bias         - 1H: long only if the last 1H break of structure was bullish
                 or price is below the 1H range midpoint (discount).
  Stop         - beyond the sweep wick + 2 ticks.
  Targets      - TP1 = nearest untouched opposing liquidity level, TP2 = the
                 next one. Skip if TP1 < 2R. Stop goes to breakeven at TP1.

Risk rules that need state (1% per trade, 1 open trade across NQ+ES, max 2
trades/day, done after 2 losses) live in position_size() and
can_open_new_trade() below so the executor and the backtest share them.
"""
from __future__ import annotations

import math
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

ET = ZoneInfo("America/New_York")

# ── Every tunable number lives here ──────────────────────────────────────────
TJR_CONFIG = {
    # Sessions (ET, "HH:MM")
    "trade_window_start": "09:30",
    "trade_window_end": "11:30",
    "asia_session": ("20:00", "00:00"),
    "london_session": ("02:00", "05:00"),
    "premarket_session": ("08:00", "09:30"),   # NY pre-market high/low
    # Which liquidity levels count (for sweeps and for targets):
    #   PD = previous day, ASIA, LONDON, PREMARKET = NY 08:00-09:30,
    #   PREV_HOUR = the last fully finished clock hour before the current one
    "liquidity_levels": ["PD", "ASIA", "LONDON", "PREMARKET", "PREV_HOUR"],
    # Which of those levels may be *swept* to start a setup (targets still use all of the above).
    # None = same list. ["PD"] = previous-day high/low sweeps only.
    "sweep_level_groups": None,
    "futures_day_start": "18:00",      # "previous day" = previous 18:00->17:00 Globex session
    "news_buffer_min": 15,             # no entries within +/- this many minutes of red news

    # Step 1 — sweep
    "sweep_reclaim_candles": 3,        # close back inside within this many 5m candles (sweep candle counts as 1)
    "sweep_lookback_candles": 12,      # sweep must be at most this many candles before the confirmation candle
    "require_fresh_level": True,       # level must not have been traded through earlier (applies to sweeps and targets)

    # Step 2 — confirmation
    "swing_pivot_bars": 2,             # 5m swing = high/low with this many lower/higher bars on each side
    "atr_period": 14,
    "displacement_atr_mult": 1.0,      # displacement candle body must be > this x ATR
    "displacement_lookback_candles": 1,  # 1 = the break candle itself must be the big candle

    # Bias (1H)
    "bias_pivot_bars": 2,
    "bias_lookback_1h": 120,

    # Step 3 — entry
    "fvg_entry_pct": 0.5,              # 0.5 = middle of the FVG
    "limit_expiry_candles": 6,
    "fill_requires_trade_through": False,  # backtest: True = price must trade 1 tick through the limit
    "cancel_if_tp1_before_fill": True,     # cancel the limit if TP1 prints before it fills

    # Stop / targets
    "stop_buffer_ticks": 2,
    "stop_mode": "sweep",              # "sweep" = beyond the sweep wick; "fvg" = beyond the low/high of the FVG's first candle (tighter)
    "min_rr_tp1": 2.0,
    "move_stop_to_be_at_tp1": True,
    "tp1_close_fraction": 0.5,         # share of contracts closed at TP1 (rest runs to TP2)
    "flatten_time": "15:55",           # anything still open is closed here

    # Risk
    "risk_pct": 1.0,                   # % of equity risked per trade (incl. costs)
    "max_open_trades": 1,              # across NQ + ES combined (pending limits count)
    "max_trades_per_day": 2,
    "max_losses_per_day": 2,

    # Instruments / costs
    "symbols": ["NQ", "ES"],
    "tick_size": {"NQ": 0.25, "ES": 0.25},
    "point_value": {
        "mini":  {"NQ": 20.0, "ES": 50.0},
        "micro": {"NQ": 2.0,  "ES": 5.0},   # MNQ / MES
    },
    "contract_type": "micro",
    "slippage_ticks_per_side": 1,
    "commission_rt_per_contract": 4.50,

    # When the entry candles are 1-minute (df passed in is 1m), these replace the
    # candle-count settings above so the time spans stay similar.
    "one_minute_overrides": {
        "sweep_reclaim_candles": 15,       # 15 min to close back inside
        "sweep_lookback_candles": 180,     # sweep within the last 3 hours
        "limit_expiry_candles": 30,        # limit order lives 30 min
        "displacement_lookback_candles": 3,
        "swing_pivot_bars": 3,
    },
}

BAR_MIN = 5
SWEEP_GROUP_LABEL = {"PD": "PDH/PDL", "ASIA": "Asia", "LONDON": "London",
                     "PREMARKET": "NY Pre-market", "PREV_HOUR": "Prev Hour"}


# ── Small helpers ────────────────────────────────────────────────────────────

def _t(hhmm: str) -> time:
    h, m = hhmm.split(":")
    return time(int(h), int(m))


def _as_et(ts) -> datetime:
    ts = pd.Timestamp(ts)
    if ts.tzinfo is None:
        ts = ts.tz_localize(ET)
    return ts.tz_convert(ET).to_pydatetime()


def to_et(df: pd.DataFrame) -> pd.DataFrame:
    """Lower-case OHLCV columns, flatten yfinance MultiIndex, index in ET.
    A tz-naive index is assumed to be UTC."""
    d = df.copy()
    if isinstance(d.columns, pd.MultiIndex):
        d.columns = [c[0] for c in d.columns]
    d.columns = [str(c).lower() for c in d.columns]
    idx = pd.DatetimeIndex(d.index)
    if idx.tz is None:
        idx = idx.tz_localize("UTC")
    d.index = idx.tz_convert(ET)
    return d[~d.index.duplicated(keep="last")].sort_index()


def closed_bars(df: pd.DataFrame, now, minutes: int) -> pd.DataFrame:
    """Only bars that have fully closed by `now` (index = bar open time).
    This is the no-lookahead guard: yfinance returns the still-forming bar."""
    now = pd.Timestamp(_as_et(now))
    return df[df.index + pd.Timedelta(minutes=minutes) <= now]


def atr(df: pd.DataFrame, period: int) -> pd.Series:
    h, l, c = df["high"], df["low"], df["close"]
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / period, adjust=False).mean()


def _pivots(h: np.ndarray, l: np.ndarray, k: int):
    """Swing highs/lows. A pivot at p is only *known* once bar p+k has closed."""
    n = len(h)
    ph = np.zeros(n, dtype=bool)
    pl = np.zeros(n, dtype=bool)
    if n < 2 * k + 1:
        return ph, pl
    from numpy.lib.stride_tricks import sliding_window_view as sw
    hw, lw = sw(h, 2 * k + 1), sw(l, 2 * k + 1)      # row r = bars r .. r+2k, centre r+k
    c_h, c_l = hw[:, k], lw[:, k]
    ph[k:n - k] = (c_h > hw[:, :k].max(axis=1)) & (c_h >= hw[:, k + 1:].max(axis=1))
    pl[k:n - k] = (c_l < lw[:, :k].min(axis=1)) & (c_l <= lw[:, k + 1:].min(axis=1))
    return ph, pl


def _bar_minutes(df: pd.DataFrame) -> int:
    """Candle size in minutes, from the most common gap between candles."""
    if df is None or len(df) < 3:
        return BAR_MIN
    gaps = np.diff(df.index.values[-200:]).astype("timedelta64[s]").astype(int)
    gaps = gaps[gaps > 0]
    return max(1, int(round(np.median(gaps) / 60))) if len(gaps) else BAR_MIN


def _floor_tick(x: float, tick: float) -> float:
    return math.floor(round(x / tick, 9)) * tick


def _in_session(t: time, start: time, end: time) -> bool:
    if start < end:
        return start <= t < end
    return t >= start or t < end          # wraps midnight (end 00:00 => t >= start)


def _near_news(now: datetime, events, buffer_min: int) -> bool:
    for ev in events or []:
        try:
            ev_dt = _as_et(ev)
        except Exception:
            continue
        if abs((ev_dt - now).total_seconds()) <= buffer_min * 60:
            return True
    return False


# ── Liquidity levels ─────────────────────────────────────────────────────────

def session_levels(d5: pd.DataFrame, now, cfg: dict = None, bar_min: int = None) -> list[dict]:
    """Liquidity levels for the current futures day: previous day, Asia,
    London, NY pre-market and previous-hour highs/lows (whichever are enabled
    in cfg["liquidity_levels"]). Only levels whose session has finished by
    `now` are returned."""
    cfg = cfg or TJR_CONFIG
    now = _as_et(now)
    bar_min = bar_min or _bar_minutes(d5)
    start_h = _t(cfg["futures_day_start"])
    shift = timedelta(hours=24 - start_h.hour, minutes=-start_h.minute) if start_h.hour else timedelta(0)
    trade_dates = np.asarray((d5.index + shift).date)
    cur = (now + shift).date()

    levels = []

    prev_dates = trade_dates[trade_dates < cur]
    if len(prev_dates):
        prev = prev_dates.max()
        pdb = d5[trade_dates == prev]
        formed = (pdb.index[-1] + pd.Timedelta(minutes=bar_min)).to_pydatetime()
        levels.append(dict(name="PDH", group="PD", side="high", price=float(pdb["high"].max()), formed_at=formed))
        levels.append(dict(name="PDL", group="PD", side="low", price=float(pdb["low"].min()), formed_at=formed))

    today = d5[trade_dates == cur]
    times = np.asarray(today.index.time)
    for group, key, hi_name, lo_name in (("ASIA", "asia_session", "ASIA_H", "ASIA_L"),
                                         ("LONDON", "london_session", "LONDON_H", "LONDON_L"),
                                         ("PREMARKET", "premarket_session", "PM_H", "PM_L")):
        s, e = _t(cfg[key][0]), _t(cfg[key][1])
        mask = np.array([_in_session(t, s, e) for t in times], dtype=bool)
        if not mask.any():
            continue
        sess = today[mask]
        end_dt = datetime.combine(cur, e, tzinfo=ET)          # Asia ends 00:00 / London 05:00 on the trade date
        if now < end_dt:
            continue
        levels.append(dict(name=hi_name, group=group, side="high", price=float(sess["high"].max()), formed_at=end_dt))
        levels.append(dict(name=lo_name, group=group, side="low", price=float(sess["low"].min()), formed_at=end_dt))

    # Previous hour: the clock hour before the one the last closed candle is in,
    # so the setup's own candles are never part of it.
    if len(d5):
        last_open = d5.index[-1]
        cur_hour = last_open.floor("h")
        ph_bars = d5[(d5.index >= cur_hour - pd.Timedelta(hours=1)) & (d5.index < cur_hour)]
        if len(ph_bars):
            formed = cur_hour.to_pydatetime()
            levels.append(dict(name="PREV_HOUR_H", group="PREV_HOUR", side="high", price=float(ph_bars["high"].max()), formed_at=formed))
            levels.append(dict(name="PREV_HOUR_L", group="PREV_HOUR", side="low", price=float(ph_bars["low"].min()), formed_at=formed))

    enabled = set(cfg.get("liquidity_levels", SWEEP_GROUP_LABEL.keys()))
    return [L for L in levels if L["group"] in enabled]


# ── 1H bias ──────────────────────────────────────────────────────────────────

def htf_bias(df1h: pd.DataFrame, price: float, cfg: dict = None) -> dict:
    """Last 1H break of structure + where price sits in the 1H dealing range."""
    cfg = cfg or TJR_CONFIG
    d = df1h.tail(cfg["bias_lookback_1h"])
    if len(d) < 2 * cfg["bias_pivot_bars"] + 2:
        return dict(bos=None, range_high=None, range_low=None, mid=None, long_ok=False, short_ok=False)
    h, l, c = d["high"].values, d["low"].values, d["close"].values
    k = cfg["bias_pivot_bars"]
    ph, pl = _pivots(h, l, k)
    last_sh = last_sl = None
    sh_used = sl_used = True
    bos = None
    for j in range(len(d)):
        p = j - k
        if p >= 0 and ph[p]:
            last_sh, sh_used = h[p], False
        if p >= 0 and pl[p]:
            last_sl, sl_used = l[p], False
        if last_sh is not None and not sh_used and c[j] > last_sh:
            bos, sh_used = "bull", True
        if last_sl is not None and not sl_used and c[j] < last_sl:
            bos, sl_used = "bear", True
    rh = last_sh if last_sh is not None else float(h.max())
    rl = last_sl if last_sl is not None else float(l.min())
    mid = (rh + rl) / 2.0
    return dict(bos=bos, range_high=float(rh), range_low=float(rl), mid=float(mid),
                long_ok=(bos == "bull") or price < mid,
                short_ok=(bos == "bear") or price > mid)


# ── Core setup logic (written once for longs; shorts are run on mirrored prices) ──

def _long_setup(o, h, l, c, times, levels, i, cfg, tick):
    k = cfg["swing_pivot_bars"]
    ph, _ = _pivots(h, l, k)

    # Step 2 first (cheap): this candle must be the one that breaks the last swing high.
    swings = [p for p in np.nonzero(ph)[0] if p + k <= i - 1]
    if not swings:
        return None, "no_swing_point"
    bos_level = h[swings[-1]]
    if not (c[i] > bos_level and c[i - 1] <= bos_level):
        return None, "no_bos"

    # Step 1: most recent fresh sweep of a low-side level, reclaimed within N candles.
    sweep_groups = cfg.get("sweep_level_groups") or None
    lows = [L for L in levels if L["side"] == "low" and (sweep_groups is None or L["group"] in sweep_groups)]
    n_rec = cfg["sweep_reclaim_candles"]
    best = None
    for L in lows:
        price = L["price"]
        start = int(np.searchsorted(times, np.datetime64(L["formed_at"]), side="left"))
        for j in range(max(start, i - cfg["sweep_lookback_candles"]), i):
            if l[j] >= price:
                continue
            if cfg["require_fresh_level"] and j > start and (l[start:j] < price).any():
                break                                     # already taken earlier — not fresh liquidity
            if (c[j:min(j + n_rec, i + 1)] > price).any():
                if best is None or j > best[1] or (j == best[1] and price < best[0]["price"]):
                    best = (L, j)
            break                                         # only the first candle through the level counts
    if best is None:
        return None, "no_sweep"
    level, j = best
    s = j + int(np.argmin(l[j:i + 1]))                    # the sweep wick (lowest point of the leg)
    sweep_low = float(l[s])

    # Step 3: first FVG in the displacement leg (sweep low -> now).
    fvg = None
    for kk in range(s + 2, i + 1):
        if l[kk] > h[kk - 2]:
            fvg = (float(h[kk - 2]), float(l[kk]), kk)
            break
    if fvg is None:
        return None, "no_fvg"
    bottom, top, kk = fvg
    entry = _floor_tick(bottom + cfg["fvg_entry_pct"] * (top - bottom), tick)
    if kk < i and (l[kk + 1:i + 1] <= entry).any():
        return None, "fvg_already_filled"

    if cfg.get("stop_mode", "sweep") == "fvg":
        stop = float(l[kk - 2]) - cfg["stop_buffer_ticks"] * tick   # beyond the FVG's first candle
    else:
        stop = sweep_low - cfg["stop_buffer_ticks"] * tick
    risk = entry - stop
    if risk <= 0:
        return None, "bad_risk"

    # Targets: untouched high-side liquidity above the current close.
    tgts = []
    for L in levels:
        if L["side"] != "high" or L["price"] <= c[i]:
            continue
        if cfg["require_fresh_level"]:
            st = int(np.searchsorted(times, np.datetime64(L["formed_at"]), side="left"))
            if (h[st:i + 1] >= L["price"]).any():
                continue
        tgts.append(L)
    tgts.sort(key=lambda L: L["price"])
    if not tgts:
        return None, "no_target"
    tp1 = tgts[0]["price"]
    rr = (tp1 - entry) / risk
    if rr < cfg["min_rr_tp1"]:
        return None, "rr_below_min"
    tp2 = tgts[1]["price"] if len(tgts) > 1 else None

    return dict(entry=entry, stop=stop, tp1=tp1, tp2=tp2, rr_tp1=rr, risk_points=risk,
                sweep_level=level["name"], sweep_group=level["group"], sweep_price=level["price"],
                sweep_extreme=sweep_low, bos_level=float(bos_level),
                fvg_bottom=bottom, fvg_top=top,
                tp1_level=tgts[0]["name"], tp2_level=tgts[1]["name"] if len(tgts) > 1 else None), "ok"


def _mirror_levels(levels):
    out = []
    for L in levels:
        m = dict(L)
        m["price"] = -L["price"]
        m["side"] = "low" if L["side"] == "high" else "high"
        out.append(m)
    return out


# ── Public API ───────────────────────────────────────────────────────────────

def detect_tjr_verbose(df5, df15, df1h, now_et, symbol: str = "NQ",
                       news_events=None, config: dict = None):
    """Same as detect_tjr but returns (signal_or_None, reason). The reason
    string says why nothing fired — the backtest tallies these."""
    cfg = {**TJR_CONFIG, **(config or {})}
    now = _as_et(now_et)
    tick = cfg["tick_size"].get(symbol, 0.25)

    w_start, w_end = _t(cfg["trade_window_start"]), _t(cfg["trade_window_end"])
    if not (w_start <= now.time() < w_end):
        return None, "outside_window"
    if news_events and _near_news(now, news_events, cfg["news_buffer_min"]):
        return None, "news_blackout"
    if df5 is None or df1h is None or len(df5) == 0 or len(df1h) == 0:
        return None, "no_data"

    d5 = to_et(df5)
    bar_min = _bar_minutes(d5)
    if bar_min == 1:
        cfg = {**cfg, **cfg.get("one_minute_overrides", {}), **(config or {})}
    d5 = closed_bars(d5, now, bar_min)
    d1h = closed_bars(to_et(df1h), now, 60)
    if len(d5) < cfg["atr_period"] + 10:
        return None, "not_enough_data"
    last_close_time = d5.index[-1] + pd.Timedelta(minutes=bar_min)
    if pd.Timestamp(now) - last_close_time > pd.Timedelta(minutes=max(2 * bar_min, 10)):
        return None, "stale_data"

    o, h, l, c = (d5[col].values.astype(float) for col in ("open", "high", "low", "close"))
    i = len(d5) - 1
    # Displacement: a candle with body > mult x ATR (ATR measured *before* that candle).
    # With displacement_lookback_candles = 1 it must be the break candle itself; larger
    # values let the break of structure close up to N-1 candles after the big candle.
    atr_s = atr(d5, cfg["atr_period"]).values
    disp = {}                                            # direction -> (body, atr)
    for m in range(max(1, i - cfg["displacement_lookback_candles"] + 1), i + 1):
        body_m = abs(c[m] - o[m])
        if body_m > cfg["displacement_atr_mult"] * atr_s[m - 1]:
            disp[1 if c[m] > o[m] else -1] = (float(body_m), float(atr_s[m - 1]))
    if not disp:
        return None, "no_displacement"

    levels = session_levels(d5, now, cfg, bar_min)
    if not levels:
        return None, "no_levels"
    bias = htf_bias(d1h, float(c[i]), cfg)
    times = d5.index.tz_convert("UTC").tz_localize(None).values.astype("datetime64[ns]")
    lv = [dict(L, formed_at=pd.Timestamp(L["formed_at"]).tz_convert("UTC").tz_localize(None)) for L in levels]

    res, reason, direction = None, "bias_against", None
    for d in sorted(disp, reverse=True):                 # long first, then short
        if (d == 1 and not bias["long_ok"]) or (d == -1 and not bias["short_ok"]):
            continue
        if d == 1:
            res, reason = _long_setup(o, h, l, c, times, lv, i, cfg, tick)
        else:
            res, reason = _long_setup(-o, -l, -h, -c, times, _mirror_levels(lv), i, cfg, tick)
            if res:
                for key in ("entry", "stop", "tp1", "sweep_price", "sweep_extreme", "bos_level"):
                    res[key] = -res[key]
                if res["tp2"] is not None:
                    res["tp2"] = -res["tp2"]
                res["fvg_bottom"], res["fvg_top"] = -res["fvg_top"], -res["fvg_bottom"]
        if res:
            direction = d
            break
    if res is None:
        return None, reason
    body, a = disp[direction]

    window_end_dt = datetime.combine(now.date(), w_end, tzinfo=ET)
    expires = min(now + timedelta(minutes=bar_min * cfg["limit_expiry_candles"]), window_end_dt)
    signal = {
        "strategy": "tjr",
        "symbol": symbol,
        "direction": "long" if direction == 1 else "short",
        "order_type": "limit",
        "entry_timeframe": f"{bar_min}m",
        "entry": round(res["entry"], 4),
        "stop": round(res["stop"], 4),
        "tp1": round(res["tp1"], 4),
        "tp2": round(res["tp2"], 4) if res["tp2"] is not None else None,
        "rr_tp1": round(res["rr_tp1"], 2),
        "risk_points": round(res["risk_points"], 4),
        "sweep_type": SWEEP_GROUP_LABEL[res["sweep_group"]],
        "sweep_level": res["sweep_level"],
        "sweep_price": res["sweep_price"],
        "sweep_extreme": res["sweep_extreme"],
        "bos_level": res["bos_level"],
        "fvg": [res["fvg_bottom"], res["fvg_top"]],
        "tp1_level": res["tp1_level"],
        "tp2_level": res["tp2_level"],
        "displacement_body": round(float(body), 4),
        "atr": round(float(a), 4),
        "bias": bias,
        "signal_time": now.isoformat(),
        "expires_at": expires.isoformat(),
    }
    return signal, "ok"


def detect_tjr(df5, df15, df1h, now_et, symbol: str = "NQ", news_events=None, config: dict = None):
    """Return a TJR limit-order signal dict, or None.

    df5   5-minute OHLCV (index = bar open time; tz-naive means UTC)
    df15  15-minute OHLCV — accepted for interface stability, not used by the current rules
    df1h  1-hour OHLCV for bias
    now_et  the decision time; only bars that have closed by then are used
    news_events  iterable of red-folder event datetimes (from news_checker)
    """
    sig, _ = detect_tjr_verbose(df5, df15, df1h, now_et, symbol, news_events, config)
    return sig


# ── Risk helpers (shared by paper_executor and backtest) ─────────────────────

def position_size(equity: float, entry: float, stop: float, symbol: str, config: dict = None) -> int:
    """Contracts so that a full stop-out (incl. slippage + commission) costs
    about risk_pct of equity. 0 means the trade is too big for the account."""
    cfg = {**TJR_CONFIG, **(config or {})}
    pv = cfg["point_value"][cfg["contract_type"]][symbol]
    tick = cfg["tick_size"][symbol]
    per_contract = (abs(entry - stop) + 2 * cfg["slippage_ticks_per_side"] * tick) * pv \
        + cfg["commission_rt_per_contract"]
    if per_contract <= 0:
        return 0
    return int(math.floor(equity * cfg["risk_pct"] / 100.0 / per_contract))


def can_open_new_trade(open_or_pending: int, trades_today: int, losses_today: int,
                       config: dict = None) -> tuple[bool, str]:
    cfg = {**TJR_CONFIG, **(config or {})}
    if open_or_pending >= cfg["max_open_trades"]:
        return False, "max_open_trades"
    if losses_today >= cfg["max_losses_per_day"]:
        return False, "daily_loss_limit"
    if trades_today >= cfg["max_trades_per_day"]:
        return False, "max_trades_per_day"
    return True, "ok"
