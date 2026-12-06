"""
strategy_lab.py — research-only strategy library for backtest.py.

    python backtest.py --data-dir data_3y --strategy orb5 --fractional

Nothing here is wired into the live bot. Each strategy is a small object:
    name, cfg (TJR_CONFIG overrides), active(now) -> bool,
    detect(sym, i, now, df5, df15, df1h, cfg) -> (signal | None, reason)
    optional prepare(d5, d15, d1h) for precomputed arrays, trail(sym, pos, i) -> new stop

`i` is the index (in the full 5m frame) of the candle that just closed at `now`;
detectors only use candles 0..i. Signals are market orders filled at the next
candle's open unless order_type == "limit".

Old strategies (sweep_bos_fvg, supply_demand, orb_scalp, ict_5step, mamba_scalp,
rp_profits) are ported line-for-line from scanner.py, including their UTC time
windows, with the live bot's fixed levels.py stops/targets (half off at TP1,
runner to TP2, stop to breakeven).
"""
from __future__ import annotations

from datetime import time, timedelta, timezone

import numpy as np
import pandas as pd

from tjr_strategy import ET

# levels.py distances the live bot used (points)
LEVELS = {"NQ": {"SL": 20.0, "TP1": 15.0, "TP2": 30.0}, "ES": {"SL": 6.0, "TP1": 5.0, "TP2": 10.0}}


def _fixed(sym, direction, setup):
    L = LEVELS[sym]
    return {"direction": direction, "order_type": "market", "stop_dist": L["SL"],
            "tp1_dist": L["TP1"], "tp2_dist": L["TP2"], "setup": setup}


# ── indicator helpers, same formulas as scanner.py ──────────────────────────

def ema(x, n):
    return x.ewm(span=n, adjust=False).mean()


def rsi_sma(x, n=14):
    d = x.diff()
    g = d.clip(lower=0).rolling(n).mean()
    l_ = (-d.clip(upper=0)).rolling(n).mean()
    return 100 - 100 / (1 + g / l_.replace(0, np.nan))


def atr_sma(df, n=14):
    tr = pd.concat([df["high"] - df["low"], (df["high"] - df["close"].shift()).abs(),
                    (df["low"] - df["close"].shift()).abs()], axis=1).max(axis=1)
    return tr.rolling(n).mean()


def _pivot_last(series: pd.Series, kind: str, left=2, right=2):
    v = series.values
    for i in range(len(v) - right - 1, left - 1, -1):
        w = v[i - left:i + right + 1]
        if (kind == "high" and v[i] == w.max()) or (kind == "low" and v[i] == w.min()):
            return v[i]
    return None


def swing_highs_lows(df, lookback=10):
    recent = df.tail(lookback * 3)
    sh = _pivot_last(recent["high"], "high")
    sl = _pivot_last(recent["low"], "low")
    if sh is None:
        sh = df["high"].tail(lookback).max()
    if sl is None:
        sl = df["low"].tail(lookback).min()
    return sh, sl


def _utc_minutes(now):
    u = now.astimezone(timezone.utc)
    return u.hour * 60 + u.minute


def is_killzone(now):
    t = _utc_minutes(now)
    return (2 * 60 <= t <= 5 * 60) or (13 * 60 <= t <= 16 * 60)


def market_open_minutes(now):
    """scanner.py measured from 14:30 UTC (9:30 ET in winter, 10:30 ET in summer)."""
    t = _utc_minutes(now)
    return -1 if t < 14 * 60 + 30 else t - (14 * 60 + 30)


class Base:
    name = "base"
    cfg: dict = {}

    def active(self, now):
        return True


# ── Your 6 old strategies ───────────────────────────────────────────────────

class SweepBosFvg(Base):
    name = "sweep_bos_fvg"

    def active(self, now):
        return is_killzone(now)

    def detect(self, sym, i, now, df5, df15, df1h, cfg):
        if len(df5) < 30 or len(df15) < 20:
            return None, "not_enough_data"
        d = df5.tail(60)
        c, c1, c2 = d.iloc[-1], d.iloc[-2], d.iloc[-3]
        bull_fvg, bear_fvg = c2["high"] < c["low"], c2["low"] > c["high"]
        sh, sl = swing_highs_lows(d, 15)
        if c1["low"] < sl and c1["close"] > sl and c1["close"] > sh and c["close"] > sh and bull_fvg:
            return _fixed(sym, "long", self.name), "ok"
        if c1["high"] > sh and c1["close"] < sh and c1["close"] < sl and c["close"] < sl and bear_fvg:
            return _fixed(sym, "short", self.name), "ok"
        return None, "no_setup"


class SupplyDemand(Base):
    name = "supply_demand"

    def detect(self, sym, i, now, df5, df15, df1h, cfg):
        if len(df15) < 40 or now.minute % 15 != 0:       # evaluate on 15m closes only
            return None, "wait"
        d = df15.tail(120)
        c = d.iloc[-1]
        a = atr_sma(d).iloc[-1]
        body = (d["close"] - d["open"]).abs()
        imp = body > a * 1.5
        for _, z in d[imp & (d["close"] > d["open"])].tail(5).iterrows():
            if z["low"] <= c["low"] <= z["open"] and c["close"] > c["open"]:
                return _fixed(sym, "long", self.name), "ok"
        for _, z in d[imp & (d["close"] < d["open"])].tail(5).iterrows():
            if z["open"] <= c["high"] <= z["high"] and c["close"] < c["open"]:
                return _fixed(sym, "short", self.name), "ok"
        return None, "no_setup"


class OrbScalp(Base):
    name = "orb_scalp"

    def active(self, now):
        m = market_open_minutes(now)
        return 0 <= m <= 90

    def detect(self, sym, i, now, df5, df15, df1h, cfg):
        if len(df15) < 5 or now.minute % 15 != 0:
            return None, "wait"
        d = df15.tail(30)
        orh, orl = d["high"].iloc[-3:-1].max(), d["low"].iloc[-3:-1].min()
        c = d.iloc[-1]
        av = d["volume"].tail(20).mean()
        if c["close"] > orh and c["volume"] > av * 1.2:
            return _fixed(sym, "long", self.name), "ok"
        if c["close"] < orl and c["volume"] > av * 1.2:
            return _fixed(sym, "short", self.name), "ok"
        return None, "no_setup"


class Ict5Step(Base):
    name = "ict_5step"

    def active(self, now):
        return is_killzone(now)

    def detect(self, sym, i, now, df5, df15, df1h, cfg):
        if len(df5) < 50:
            return None, "not_enough_data"
        d = df5.tail(80)
        c, c1, c2 = d.iloc[-1], d.iloc[-2], d.iloc[-3]
        a = atr_sma(d).iloc[-1]
        sh, sl = swing_highs_lows(d, 20)
        if c1["close"] > sh and (c1["close"] - c1["open"]) > a * 0.5 and c2["high"] < c["low"]:
            return _fixed(sym, "long", self.name), "ok"
        if c1["close"] < sl and (c1["open"] - c1["close"]) > a * 0.5 and c2["low"] > c["high"]:
            return _fixed(sym, "short", self.name), "ok"
        return None, "no_setup"


class MambaScalp(Base):
    name = "mamba_scalp"

    def active(self, now):
        m = market_open_minutes(now)
        return 0 <= m <= 60

    def detect(self, sym, i, now, df5, df15, df1h, cfg):
        if len(df5) < 30:
            return None, "not_enough_data"
        d = df5.tail(150)
        c = d.iloc[-1]
        e8, e21 = ema(d["close"], 8), ema(d["close"], 21)
        r = rsi_sma(d["close"]).iloc[-1]
        if e8.iloc[-1] > e21.iloc[-1] and e8.iloc[-2] > e21.iloc[-2] and c["close"] > c["open"] and r > 55:
            return _fixed(sym, "long", self.name), "ok"
        if e8.iloc[-1] < e21.iloc[-1] and e8.iloc[-2] < e21.iloc[-2] and c["close"] < c["open"] and r < 45:
            return _fixed(sym, "short", self.name), "ok"
        return None, "no_setup"


class RpProfits(Base):
    name = "rp_profits"

    def active(self, now):
        u = now.astimezone(timezone.utc)
        return (u.hour == 13 and u.minute <= 30) or (u.hour == 14 and u.minute <= 30)

    def detect(self, sym, i, now, df5, df15, df1h, cfg):
        if len(df5) < 20:
            return None, "not_enough_data"
        d = df5.tail(40)
        c = d.iloc[-1]
        hh, ll = d["high"].tail(20).max(), d["low"].tail(20).min()
        rng = hh - ll
        a = atr_sma(d).iloc[-1]
        if c["low"] <= ll + rng * 0.15 and c["close"] > c["open"] and (c["close"] - c["low"]) > a * 0.3:
            return _fixed(sym, "long", self.name), "ok"
        if c["high"] >= hh - rng * 0.15 and c["close"] < c["open"] and (c["high"] - c["close"]) > a * 0.3:
            return _fixed(sym, "short", self.name), "ok"
        return None, "no_setup"


# ── Researched strategies ───────────────────────────────────────────────────

class _RTH(Base):
    """Shared per-day RTH bookkeeping (open, prior close, VWAP from 9:30)."""

    def prepare(self, d5, d15, d1h):
        self.d5 = d5
        self.vwap, self.day_open, self.prev_close, self.day_key = {}, {}, {}, {}
        for s, df in d5.items():
            t = df.index
            rth = (t.time >= time(9, 30)) & (t.time < time(16, 0))
            dates = np.asarray(t.date)
            tp = (df["high"] + df["low"] + df["close"]) / 3
            vol = df["volume"].where(rth, 0.0)
            g = pd.Series(dates, index=t)
            cum_pv = (tp * vol).groupby(g.values).cumsum()
            cum_v = vol.groupby(g.values).cumsum()
            self.vwap[s] = (cum_pv / cum_v.replace(0, np.nan)).values
            opens = df[(t.time == time(9, 30))]["open"]
            self.day_open[s] = dict(zip(np.asarray(opens.index.date), opens.values))
            closes = df[(t.time == time(15, 55))]["close"]
            cd = list(zip(np.asarray(closes.index.date), closes.values))
            self.prev_close[s] = {cd[k][0]: cd[k - 1][1] for k in range(1, len(cd))}
        self.fired = set()

    def once_per_day(self, sym, now):
        key = (sym, now.date())
        if key in self.fired:
            return False
        self.fired.add(key)
        return True


class Orb5(_RTH):
    """Zarattini & Aziz 5-minute ORB: direction of the 9:30 candle, enter at 9:35 open,
    stop at the other end of the first candle, target 10R, else out at 16:00."""
    name = "orb5"
    cfg = {"flatten_time": "16:00"}

    def active(self, now):
        return now.time() == time(9, 35)

    def detect(self, sym, i, now, df5, df15, df1h, cfg):
        b = df5.iloc[-1]
        if b.name.time() != time(9, 30):
            return None, "no_open_candle"
        tick = cfg["tick_size"][sym]
        if abs(b["close"] - b["open"]) < tick:
            return None, "doji"
        if b["close"] > b["open"]:
            return {"direction": "long", "order_type": "market", "stop": b["low"] - tick, "tp1_r": 10.0, "setup": "orb5"}, "ok"
        return {"direction": "short", "order_type": "market", "stop": b["high"] + tick, "tp1_r": 10.0, "setup": "orb5"}, "ok"


class Orb15(_RTH):
    """Classic 15-minute opening range breakout: first 5m close beyond the 9:30-9:45 range
    (until 11:00), stop at the range midpoint, target 2R, one trade per symbol per day."""
    name = "orb15"
    cfg = {"flatten_time": "16:00"}

    def active(self, now):
        return time(9, 50) <= now.time() <= time(11, 0)

    def detect(self, sym, i, now, df5, df15, df1h, cfg):
        today = df5[df5.index.date == now.date()]
        rng = today[(today.index.time >= time(9, 30)) & (today.index.time < time(9, 45))]
        if len(rng) < 3:
            return None, "no_range"
        hi, lo = rng["high"].max(), rng["low"].min()
        after = today[today.index.time >= time(9, 45)]
        if len(after) < 1:
            return None, "wait"
        c = after["close"].values
        prev_hi = (c[:-1] > hi).any() if len(c) > 1 else False
        prev_lo = (c[:-1] < lo).any() if len(c) > 1 else False
        mid = (hi + lo) / 2
        if c[-1] > hi and not prev_hi and not prev_lo and self.once_per_day(sym, now):
            return {"direction": "long", "order_type": "market", "stop": mid, "tp1_r": 2.0, "setup": "orb15"}, "ok"
        if c[-1] < lo and not prev_lo and not prev_hi and self.once_per_day(sym, now):
            return {"direction": "short", "order_type": "market", "stop": mid, "tp1_r": 2.0, "setup": "orb15"}, "ok"
        return None, "no_break"


class NoiseMomentum(_RTH):
    """Zarattini, Aziz & Barbon 'Beat the Market' noise-area momentum, on 5m futures:
    at each half hour 10:00-15:30, long if close > upper noise band and > VWAP (short
    mirror); trailing stop = max(band, VWAP) re-checked at each half hour; out at 16:00."""
    name = "noise_momentum"
    cfg = {"flatten_time": "16:00", "max_trades_per_day": 3, "max_losses_per_day": 3}
    LOOKBACK = 14

    def prepare(self, d5, d15, d1h):
        super().prepare(d5, d15, d1h)
        self.sigma = {}
        marks = [time(10 + k // 2, 30 * (k % 2)) for k in range(12)]   # 10:00 .. 15:30
        for s, df in d5.items():
            closes_at = {}                                               # (date, mark) -> close of candle ending at mark
            for m in marks:
                bt = (pd.Timestamp("2000-01-01 " + m.strftime("%H:%M")) - pd.Timedelta(minutes=5)).time()
                sel = df[df.index.time == bt]["close"]
                for d, v in zip(np.asarray(sel.index.date), sel.values):
                    closes_at[(d, m)] = v
            days = sorted(self.day_open[s])
            sig = {}
            for k, d in enumerate(days):
                past = days[max(0, k - self.LOOKBACK):k]
                if len(past) < self.LOOKBACK:
                    continue
                for m in marks:
                    mv = [abs(closes_at[(p, m)] / self.day_open[s][p] - 1) for p in past if (p, m) in closes_at]
                    if len(mv) >= self.LOOKBACK - 2:
                        sig[(d, m)] = float(np.mean(mv))
            self.sigma[s] = sig

    def _bands(self, s, d, m):
        sg = self.sigma[s].get((d, m))
        o = self.day_open[s].get(d)
        pc = self.prev_close[s].get(d, o)
        if sg is None or o is None:
            return None
        return max(o, pc) * (1 + sg), min(o, pc) * (1 - sg), sg * o

    def active(self, now):
        t = now.time()
        return time(10, 0) <= t <= time(15, 30) and t.minute in (0, 30)

    def detect(self, sym, i, now, df5, df15, df1h, cfg):
        b = self._bands(sym, now.date(), now.time())
        if b is None:
            return None, "no_bands"
        ub, lb, width = b
        c = float(df5["close"].iloc[-1])
        vw = self.vwap[sym][i]
        if np.isnan(vw):
            return None, "no_vwap"
        if c > ub and c > vw:
            stop = min(max(ub, vw), c - 0.5 * width)
            return {"direction": "long", "order_type": "market", "stop": stop, "setup": "noise_momentum"}, "ok"
        if c < lb and c < vw:
            stop = max(min(lb, vw), c + 0.5 * width)
            return {"direction": "short", "order_type": "market", "stop": stop, "setup": "noise_momentum"}, "ok"
        return None, "inside_noise"

    def trail(self, sym, pos, i):
        # Use the candle that closed at a half-hour mark (i-1 closes at bar i's open).
        df = self.d5[sym]
        mark = df.index[i]
        if mark.minute not in (0, 30) or not (time(10, 0) <= mark.time() <= time(15, 30)):
            return None
        b = self._bands(sym, mark.date(), mark.time())
        vw = self.vwap[sym][i - 1]
        if b is None or np.isnan(vw):
            return None
        ub, lb, _ = b
        return max(ub, vw) if pos["dir"] == 1 else min(lb, vw)


class HalfHourMomentum(_RTH):
    """Gao, Han, Li & Zhou: sign of (prior close -> 10:00) return; trade 15:30 -> 16:00.
    Protective stop = 3 x ATR(14, 5m) so sizing has a defined risk."""
    name = "halfhour_momentum"
    cfg = {"flatten_time": "16:00"}

    def active(self, now):
        return now.time() == time(15, 30)

    def detect(self, sym, i, now, df5, df15, df1h, cfg):
        d = now.date()
        pc = self.prev_close[sym].get(d)
        sel = df5[(df5.index.date == d) & (df5.index.time == time(9, 55))]
        if pc is None or sel.empty:
            return None, "no_data"
        r = sel["close"].iloc[0] / pc - 1
        a = atr_sma(df5.tail(40)).iloc[-1]
        if r > 0:
            return {"direction": "long", "order_type": "market", "stop_dist": 3 * a, "setup": self.name}, "ok"
        if r < 0:
            return {"direction": "short", "order_type": "market", "stop_dist": 3 * a, "setup": self.name}, "ok"
        return None, "flat"


class VwapPullback(_RTH):
    """Trend day pullback: 10:00-12:00, price above VWAP with EMA20 > EMA50; a candle dips
    to VWAP and closes back above (first touch in 3 candles) -> long, stop under that
    candle, target 2R. Short is the mirror. One per symbol per day."""
    name = "vwap_pullback"
    cfg = {"flatten_time": "16:00"}

    def active(self, now):
        return time(10, 0) <= now.time() <= time(12, 0)

    def detect(self, sym, i, now, df5, df15, df1h, cfg):
        d = df5.tail(120)
        if len(d) < 60:
            return None, "not_enough_data"
        e20, e50 = ema(d["close"], 20).iloc[-1], ema(d["close"], 50).iloc[-1]
        vw = self.vwap[sym][i - 3:i + 1]
        if np.isnan(vw).any():
            return None, "no_vwap"
        c = d.iloc[-1]
        prev = d.iloc[-4:-1]
        tick = cfg["tick_size"][sym]
        if e20 > e50 and c["low"] <= vw[-1] < c["close"] and c["close"] > c["open"] and (prev["low"].values > vw[:-1]).all():
            if self.once_per_day(sym, now):
                return {"direction": "long", "order_type": "market", "stop": c["low"] - 2 * tick, "tp1_r": 2.0, "setup": self.name}, "ok"
        if e20 < e50 and c["high"] >= vw[-1] > c["close"] and c["close"] < c["open"] and (prev["high"].values < vw[:-1]).all():
            if self.once_per_day(sym, now):
                return {"direction": "short", "order_type": "market", "stop": c["high"] + 2 * tick, "tp1_r": 2.0, "setup": self.name}, "ok"
        return None, "no_setup"


STRATEGIES = {cls.name: cls for cls in (SweepBosFvg, SupplyDemand, OrbScalp, Ict5Step, MambaScalp, RpProfits,
                                        Orb5, Orb15, NoiseMomentum, HalfHourMomentum, VwapPullback)}


def get_strategy(name: str):
    if name not in STRATEGIES:
        raise SystemExit(f"unknown strategy {name!r}; choose from: tjr, {', '.join(STRATEGIES)}")
    return STRATEGIES[name]()
