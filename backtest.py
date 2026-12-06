"""
backtest.py — bar-by-bar backtest of tjr_strategy.detect_tjr on NQ and ES.

    python backtest.py                         # last 60 days of 5m NQ=F / ES=F from yfinance
    python backtest.py --csv NQ=nq.csv --csv ES=es.csv   # your own 5m data (datetime,open,high,low,close[,volume])
    python backtest.py --synthetic             # random-walk data: plumbing check only, results mean nothing
    options: --account 10000 --contract micro|mini --oos-days 20 --out backtest_out

How it avoids fooling itself:
  * No lookahead: at each 5m close the strategy only sees candles that have
    closed by then (detect_tjr enforces it; 1H/15M bars come from resampling
    the 5m data and are cut to fully-closed bars too).
  * A limit only fills if a later candle trades back to the entry price
    (TJR_CONFIG["fill_requires_trade_through"]=True demands 1 tick through).
  * Fill candle: only the stop is checked, never a target (unknowable order).
  * Stop and target in the same candle = stop (loss). After TP1, runner stop
    at breakeven and TP2 in the same candle = breakeven.
  * Costs: 1 tick slippage per side on every fill + $4.50 round trip per contract.
  * Risk: 1% of current equity per trade, sized with costs included;
    1 open/pending trade across NQ+ES, max 2 trades/day, done after 2 losses.
  * In-sample = first trading days, out-of-sample = last --oos-days days.
    TJR_CONFIG is never tuned here; the split is reported, not optimized.
"""
from __future__ import annotations

import argparse
import math
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from tjr_strategy import (ET, TJR_CONFIG, _t, can_open_new_trade, detect_tjr_verbose,
                          position_size, to_et)

YF_TICKERS = {"NQ": "NQ=F", "ES": "ES=F"}
HISTORY = pd.Timedelta(days=4)   # how much past data the detector sees at each step (covers weekends)


# ── Data ─────────────────────────────────────────────────────────────────────

def load_yfinance(symbol: str) -> pd.DataFrame:
    import yfinance as yf
    df = yf.download(YF_TICKERS[symbol], period="60d", interval="5m",
                     progress=False, auto_adjust=False, prepost=True)
    if df is None or df.empty:
        raise SystemExit(f"yfinance returned no data for {YF_TICKERS[symbol]}")
    return to_et(df)[["open", "high", "low", "close", "volume"]].dropna(subset=["open", "high", "low", "close"])


def load_csv(path: str) -> pd.DataFrame:
    df = pd.read_csv(path)
    tcol = next(c for c in df.columns if c.lower() in ("datetime", "date", "time", "timestamp"))
    df.index = pd.to_datetime(df[tcol], utc=True)    # handles -04:00/-05:00 across DST; naive = UTC
    df = df.drop(columns=[tcol])
    df = to_et(df)
    if "volume" not in df:
        df["volume"] = 0
    return df[["open", "high", "low", "close", "volume"]].dropna()


def synthetic(symbol: str, days: int = 60, seed: int = 7) -> pd.DataFrame:
    """Random walk with a daily volatility smile. NOT market data."""
    rng = np.random.default_rng(seed + (0 if symbol == "NQ" else 1))
    px = 21000.0 if symbol == "NQ" else 6000.0
    vol = 6.0 if symbol == "NQ" else 1.6
    end = pd.Timestamp.now(tz=ET).normalize()
    start = end - pd.Timedelta(days=int(days * 1.45))
    idx = pd.date_range(start, end, freq="5min", tz=ET)
    keep = [(ts.weekday() < 4 or (ts.weekday() == 4 and ts.hour < 17) or (ts.weekday() == 6 and ts.hour >= 18))
            and not (ts.hour == 17) for ts in idx]
    idx = idx[keep]
    rows = []
    drift = 0.0
    for ts in idx:
        hr = ts.hour + ts.minute / 60
        v = vol * (2.2 if 9.5 <= hr < 11.5 else 1.4 if 2 <= hr < 5 else 0.8)
        drift = 0.97 * drift + rng.normal(0, 0.15 * v)
        o = px
        c = o + drift + rng.normal(0, v)
        h = max(o, c) + abs(rng.normal(0, v * 0.6))
        l = min(o, c) - abs(rng.normal(0, v * 0.6))
        r = lambda x: round(x * 4) / 4
        rows.append((r(o), r(h), r(l), r(c), 1000))
        px = c
    return pd.DataFrame(rows, index=idx, columns=["open", "high", "low", "close", "volume"])


def resample(df5: pd.DataFrame, rule: str) -> pd.DataFrame:
    return df5.resample(rule, label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna()


# ── Simulation ───────────────────────────────────────────────────────────────

def run_backtest(data: dict, cfg: dict, start_equity: float, strategy=None, fractional: bool = False):
    """strategy=None runs TJR. Otherwise any object from strategy_lab.STRATEGIES:
    .name, .cfg (overrides), .active(now) -> bool, .detect(sym, i, now, df5, df15, df1h, cfg)
    -> (signal|None, reason), optional .prepare(d5, d15, d1h) and .trail(sym, pos, i) -> stop|None.
    fractional=True sizes in fractional contracts so results are clean R-multiples
    (no trades skipped because 1 contract is too big for the account)."""
    user_cfg = dict(cfg)                     # only the overrides go to the detector, so 1m defaults can apply
    cfg = {**TJR_CONFIG, **(strategy.cfg if strategy else {}), **cfg}
    syms = list(data)
    d5 = {s: data[s] for s in syms}
    d1h = {s: resample(d5[s], "1h") for s in syms}
    d15 = {s: resample(d5[s], "15min") for s in syms}
    pos_of = {s: {ts: i for i, ts in enumerate(d5[s].index)} for s in syms}
    h_close = {s: d1h[s].index + pd.Timedelta(hours=1) for s in syms}
    q_close = {s: d15[s].index + pd.Timedelta(minutes=15) for s in syms}

    tick = cfg["tick_size"]
    pv_tbl = cfg["point_value"][cfg["contract_type"]]
    slip_ticks = cfg["slippage_ticks_per_side"]
    comm = cfg["commission_rt_per_contract"]
    w_start, w_end = _t(cfg["trade_window_start"]), _t(cfg["trade_window_end"])
    flatten_t = _t(cfg["flatten_time"])
    if strategy is not None and hasattr(strategy, "prepare"):
        strategy.prepare(d5, d15, d1h)

    def size(eq, entry, stop, s):
        if not fractional:
            return position_size(eq, entry, stop, s, cfg)
        pv = pv_tbl[s]
        per = (abs(entry - stop) + 2 * slip_ticks * tick[s]) * pv + comm
        return round(eq * cfg["risk_pct"] / 100.0 / per, 4) if per > 0 else 0

    def flatten_at(fill_ts):
        d = fill_ts.date()
        cand = pd.Timestamp(datetime.combine(d, flatten_t), tz=ET)
        return cand if fill_ts < cand else cand + pd.Timedelta(days=1)

    def open_position(s, dirn, entry_raw, stop, tp1, tp2, sig, ts, rr):
        nonlocal position
        n = size(equity, entry_raw, stop, s)
        if n <= 0 or (not fractional and n < 1):
            order_log["skipped_size_zero"] += 1
            return False
        frac = cfg["tp1_close_fraction"]
        if tp2 is None:
            n1 = n
        elif fractional:
            n1 = round(n * frac, 6)
        else:
            n1 = max(1, min(n, math.ceil(n * frac)))
        position = dict(
            symbol=s, dir=dirn, entry=entry_raw, entry_fill=entry_raw + dirn * slip_ticks * tick[s],
            stop=stop, stop0=stop, tp1=tp1, tp2=tp2, rr_tp1=rr, risk_points=abs(entry_raw - stop),
            contracts=n, n1=n1, remaining=n, tp1_done=False, legs=[], pv=pv_tbl[s],
            sweep_type=sig["sweep_type"], sweep_level=sig["sweep_level"],
            signal_time=sig["signal_time"], fill_time=ts, flatten_at=flatten_at(ts), info=sig.get("info", {}))
        day[sig["signal_time"].date()]["trades"] += 1
        order_log["filled"] += 1
        return True

    equity = start_equity
    pending = None
    position = None
    day = defaultdict(lambda: {"trades": 0, "losses": 0})
    trades, reasons, order_log = [], Counter(), Counter()

    def close_position(px_raw, ts, reason):
        nonlocal position, equity
        p = position
        dirn = p["dir"]
        slip = slip_ticks * tick[p["symbol"]]
        fill = px_raw - dirn * slip
        p["legs"].append((p["remaining"], fill, reason))
        p["remaining"] = 0
        gross = sum(q * (f - p["entry_fill"]) * dirn * p["pv"] for q, f, _ in p["legs"])
        commission = comm * p["contracts"]
        net = gross - commission
        risk_usd = p["contracts"] * p["risk_points"] * p["pv"]
        equity += net
        d = p["signal_time"].date()
        if net < 0:
            day[d]["losses"] += 1
        trades.append({
            "symbol": p["symbol"], "direction": "long" if dirn == 1 else "short",
            "sweep_type": p["sweep_type"], "sweep_level": p["sweep_level"],
            "signal_time": p["signal_time"], "fill_time": p["fill_time"], "exit_time": ts,
            "entry": p["entry"], "entry_fill": round(p["entry_fill"], 4), "stop": p["stop0"],
            "tp1": p["tp1"], "tp2": p["tp2"], "rr_tp1_planned": p["rr_tp1"],
            "contracts": p["contracts"], "tp1_hit": p["tp1_done"],
            "exits": "; ".join(f"{q}@{round(f, 2)} {r}" for q, f, r in p["legs"]),
            "exit_reason": reason, "gross_usd": round(gross, 2), "commission_usd": round(commission, 2),
            "net_usd": round(net, 2), "r_multiple": round(net / risk_usd, 3) if risk_usd else 0.0,
            "equity_after": round(equity, 2),
        })
        position = None

    def partial(qty, px_raw, reason):
        p = position
        slip = slip_ticks * tick[p["symbol"]]
        p["legs"].append((qty, px_raw - p["dir"] * slip, reason))
        p["remaining"] -= qty

    def adverse(bar, level, dirn):
        return bar["low"] <= level if dirn == 1 else bar["high"] >= level

    def favorable(bar, level, dirn):
        return bar["high"] >= level if dirn == 1 else bar["low"] <= level

    timeline = sorted(set().union(*[set(d5[s].index) for s in syms]))
    gaps = np.diff(d5[syms[0]].index[:500].as_unit("s").asi8)
    BAR = pd.Timedelta(seconds=int(np.median(gaps[gaps > 0])))
    last_bar = {}

    for ts in timeline:
        here = [s for s in syms if ts in pos_of[s]]
        for s in here:
            bar = d5[s].iloc[pos_of[s][ts]]
            last_bar[s] = (ts, bar)

            # 1a) pending market order: fills at this candle's open
            if pending and pending["symbol"] == s and ts > pending["signal_bar"] and pending["order_type"] == "market":
                sig, dirn = pending, pending["dir"]
                pending = None
                e = float(bar["open"])
                stop = sig["stop"] if sig.get("stop") is not None else e - dirn * sig["stop_dist"]
                risk = (e - stop) * dirn
                if risk <= 0:
                    order_log["skipped_gap_through_stop"] += 1
                    continue
                def tgt(k):
                    if sig.get(k) is not None:
                        return sig[k]
                    if sig.get(k + "_dist") is not None:
                        return e + dirn * sig[k + "_dist"]
                    if sig.get(k + "_r") is not None:
                        return e + dirn * sig[k + "_r"] * risk
                    return None
                tp1, tp2 = tgt("tp1"), tgt("tp2")
                rr = round((tp1 - e) * dirn / risk, 2) if tp1 is not None else None
                if open_position(s, dirn, e, stop, tp1, tp2, sig, ts, rr) and adverse(bar, position["stop"], dirn):
                    close_position(position["stop"], ts, "stop")
                continue

            # 1b) pending limit order
            if pending and pending["symbol"] == s and ts > pending["signal_bar"]:
                dirn = pending["dir"]
                touch_px = pending["entry"] - dirn * (tick[s] if cfg["fill_requires_trade_through"] else 0)
                touched = adverse(bar, touch_px, dirn)
                if ts >= pending["expires"]:
                    order_log["expired"] += 1
                    pending = None
                elif not touched and cfg["cancel_if_tp1_before_fill"] and favorable(bar, pending["tp1"], dirn):
                    order_log["cancelled_tp1_first"] += 1
                    pending = None
                elif touched:
                    sig = pending
                    pending = None
                    if open_position(s, dirn, sig["entry"], sig["stop"], sig["tp1"], sig["tp2"], sig, ts, sig["rr_tp1"]) \
                            and adverse(bar, position["stop"], dirn):          # fill candle: stop only
                        close_position(position["stop"], ts, "stop")
                    continue

            # 2) open position (candles after the fill candle)
            if position and position["symbol"] == s and ts > position["fill_time"]:
                p, dirn = position, position["dir"]
                if strategy is not None and hasattr(strategy, "trail"):
                    new = strategy.trail(s, p, pos_of[s][ts])
                    if new is not None and (new - p["stop"]) * dirn > 0:
                        p["stop"] = new
                if ts >= p["flatten_at"]:
                    close_position(bar["open"], ts, "flatten")
                elif adverse(bar, p["stop"], dirn):
                    reason = "breakeven" if p["tp1_done"] else ("trail" if p["stop"] != p["stop0"] else "stop")
                    close_position(p["stop"], ts, reason)
                elif p["tp1"] is not None:
                    if not p["tp1_done"] and favorable(bar, p["tp1"], dirn):
                        p["tp1_done"] = True
                        if p["n1"] >= p["remaining"]:
                            close_position(p["tp1"], ts, "tp1")
                        else:
                            partial(p["n1"], p["tp1"], "tp1")
                            if cfg["move_stop_to_be_at_tp1"]:
                                p["stop"] = p["entry"]
                            if adverse(bar, p["stop"], dirn):
                                close_position(p["stop"], ts, "breakeven")
                            elif favorable(bar, p["tp2"], dirn):
                                close_position(p["tp2"], ts, "tp2")
                    elif p["tp1_done"] and favorable(bar, p["tp2"], dirn):
                        close_position(p["tp2"], ts, "tp2")

        # 3) look for a new signal at this candle's close
        now = ts + BAR
        if strategy is None:
            if not (w_start <= now.time() < w_end):
                continue
        elif not strategy.active(now):
            continue
        busy = (1 if position else 0) + (1 if pending else 0)
        dstat = day[now.date()]
        ok, why = can_open_new_trade(busy, dstat["trades"], dstat["losses"], cfg)
        if not ok:
            reasons[f"blocked:{why}"] += 1
            continue
        for s in here:
            i = pos_of[s][ts]
            j0 = int(np.searchsorted(d5[s].index, now - HISTORY, side="left"))
            df5 = d5[s].iloc[j0:i + 1]
            hi = int(np.searchsorted(h_close[s], now, side="right"))
            qi = int(np.searchsorted(q_close[s], now, side="right"))
            if strategy is None:
                sig, why = detect_tjr_verbose(df5, d15[s].iloc[max(0, qi - 200):qi],
                                              d1h[s].iloc[max(0, hi - 200):hi], now, symbol=s, config=user_cfg)
            else:
                sig, why = strategy.detect(s, i, now, df5, d15[s].iloc[max(0, qi - 200):qi],
                                           d1h[s].iloc[max(0, hi - 200):hi], cfg)
            reasons[why] += 1
            if sig:
                pending = dict(sig)
                pending.update(symbol=s, dir=1 if sig["direction"] == "long" else -1,
                               order_type=sig.get("order_type", "limit"),
                               sweep_type=sig.get("sweep_type") or sig.get("setup") or (strategy.name if strategy else "tjr"),
                               sweep_level=sig.get("sweep_level", ""), signal_time=now, signal_bar=ts,
                               expires=pd.Timestamp(sig["expires_at"]) if sig.get("expires_at") else None,
                               rr_tp1=sig.get("rr_tp1"))
                order_log["signals"] += 1
                break

    if position:
        ts, bar = last_bar[position["symbol"]]
        close_position(bar["close"], ts, "end_of_data")

    tdf = pd.DataFrame(trades)
    ds, de = (w_start, w_end) if strategy is None else (_t("09:30"), _t("16:00"))
    days = sorted({ts.date() for s in syms for ts in d5[s].index
                   if ds <= ts.time() < de and ts.weekday() < 5})
    return tdf, days, reasons, order_log, equity


# ── Metrics ──────────────────────────────────────────────────────────────────

def metrics(tdf: pd.DataFrame, days: list, start_equity: float) -> dict:
    out = {"trading_days": len(days), "trades": int(len(tdf))}
    if tdf.empty:
        return {**out, "win_rate": None, "avg_r": None, "expectancy_usd": None, "net_pnl": 0.0,
                "sharpe": None, "max_dd_usd": 0.0, "max_dd_pct": 0.0}
    wins = tdf["net_usd"] > 0
    eq = start_equity + tdf["net_usd"].cumsum()
    peak = np.maximum.accumulate(np.concatenate([[start_equity], eq.values]))
    curve = np.concatenate([[start_equity], eq.values])
    dd = curve - peak
    i = int(np.argmin(dd))
    daily = tdf.groupby(tdf["signal_time"].map(lambda t: t.date()))["net_usd"].sum()
    rets, e = [], start_equity
    for d in days:
        pnl = float(daily.get(d, 0.0))
        rets.append(pnl / e if e else 0.0)
        e += pnl
    rets = np.array(rets)
    sharpe = float(rets.mean() / rets.std(ddof=1) * math.sqrt(252)) if len(rets) > 1 and rets.std(ddof=1) > 0 else None
    return {**out,
            "win_rate": round(float(wins.mean()) * 100, 1),
            "avg_r": round(float(tdf["r_multiple"].mean()), 3),
            "expectancy_usd": round(float(tdf["net_usd"].mean()), 2),
            "net_pnl": round(float(tdf["net_usd"].sum()), 2),
            "sharpe": round(sharpe, 2) if sharpe is not None else None,
            "max_dd_usd": round(float(-dd.min()), 2),
            "max_dd_pct": round(float(-dd.min() / peak[i] * 100), 2) if peak[i] else 0.0}


def breakdown(tdf: pd.DataFrame, col: str) -> pd.DataFrame:
    if tdf.empty:
        return pd.DataFrame()
    g = tdf.groupby(col)
    return pd.DataFrame({
        "trades": g.size(),
        "win_rate_%": (g["net_usd"].apply(lambda x: (x > 0).mean() * 100)).round(1),
        "avg_r": g["r_multiple"].mean().round(3),
        "net_usd": g["net_usd"].sum().round(2),
    })


def fmt(m: dict) -> str:
    keys = [("trades", "Trades"), ("win_rate", "Win rate %"), ("avg_r", "Avg R (net)"),
            ("expectancy_usd", "Expectancy $/trade"), ("net_pnl", "Net P&L $"), ("sharpe", "Sharpe (daily, ann.)"),
            ("max_dd_usd", "Max drawdown $"), ("max_dd_pct", "Max drawdown %"), ("trading_days", "Trading days")]
    return "\n".join(f"  {label:<22}{m.get(k)}" for k, label in keys)


# ── CLI ──────────────────────────────────────────────────────────────────────

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--csv", action="append", default=[], help="SYMBOL=path.csv (repeatable)")
    ap.add_argument("--synthetic", action="store_true")
    ap.add_argument("--account", type=float, default=float(os.getenv("ACCOUNT_SIZE", "10000")))
    ap.add_argument("--contract", choices=["micro", "mini"], default=TJR_CONFIG["contract_type"])
    ap.add_argument("--oos-days", type=int, default=20)
    ap.add_argument("--symbols", default="NQ,ES")
    ap.add_argument("--out", default="backtest_out")
    ap.add_argument("--save-data", metavar="DIR", help="also save the downloaded candles as DIR/NQ.csv, DIR/ES.csv")
    ap.add_argument("--data-dir", metavar="DIR", help="load DIR/NQ.csv, DIR/ES.csv instead of downloading")
    ap.add_argument("--in-sample-only", action="store_true",
                    help="drop the last --oos-days days entirely (use this while tuning)")
    ap.add_argument("--strategy", default="tjr", help="tjr (default) or a name from strategy_lab.STRATEGIES")
    ap.add_argument("--fractional", action="store_true",
                    help="size in fractional contracts (clean R results, no 'too big for the account' skips)")
    ap.add_argument("--start", help="only use data from this date (YYYY-MM-DD)")
    ap.add_argument("--end", help="only use data before this date (YYYY-MM-DD)")
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                    help="override a TJR_CONFIG number for this run, e.g. --set displacement_atr_mult=0.7")
    a = ap.parse_args(argv)

    syms = [s.strip().upper() for s in a.symbols.split(",") if s.strip()]
    csvs = dict(x.split("=", 1) for x in a.csv)
    if a.data_dir:
        for s in syms:
            csvs.setdefault(s, os.path.join(a.data_dir, f"{s}.csv"))
    data, source = {}, {}
    for s in syms:
        if a.synthetic:
            data[s], source[s] = synthetic(s), "SYNTHETIC random walk"
        elif s in csvs:
            data[s], source[s] = load_csv(csvs[s]), csvs[s]
        else:
            data[s], source[s] = load_yfinance(s), f"yfinance {YF_TICKERS[s]} 5m"
        if a.save_data:
            os.makedirs(a.save_data, exist_ok=True)
            data[s].rename_axis("datetime").to_csv(os.path.join(a.save_data, f"{s}.csv"))

    if a.start or a.end:
        lo = pd.Timestamp(a.start, tz=ET) if a.start else None
        hi = pd.Timestamp(a.end, tz=ET) if a.end else None
        for s in syms:
            d = data[s]
            if lo is not None:
                d = d[d.index >= lo - pd.Timedelta(days=5)]   # a few days of lead-in for levels / bias
            if hi is not None:
                d = d[d.index < hi]
            data[s] = d
        print(f"DATE RANGE: {a.start or 'start'} -> {a.end or 'end'} (5 days lead-in before start)")

    cfg = {"contract_type": a.contract}
    for kv in a.set:
        k, v = kv.split("=", 1)
        if k not in TJR_CONFIG:
            raise SystemExit(f"unknown TJR_CONFIG key: {k}")
        base = TJR_CONFIG[k]
        if isinstance(base, bool):
            cfg[k] = v.lower() in ("1", "true", "yes")
        elif base is None or isinstance(base, (list, tuple)):
            cfg[k] = [x.strip() for x in v.split(",") if x.strip()]
        else:
            cfg[k] = type(base)(v)
    if cfg.keys() - {"contract_type"}:
        print("Overrides:", {k: v for k, v in cfg.items() if k != "contract_type"})

    if a.in_sample_only:
        ws, we = _t(TJR_CONFIG["trade_window_start"]), _t(TJR_CONFIG["trade_window_end"])
        all_days = sorted({ts.date() for s in syms for ts in data[s].index
                           if ws <= ts.time() < we and ts.weekday() < 5})
        cut = all_days[-a.oos_days] if len(all_days) > a.oos_days else None
        if cut:
            for s in syms:
                data[s] = data[s][data[s].index.map(lambda t: t.date() < cut)]
            print(f"IN-SAMPLE ONLY: data cut before {cut}")
            a.oos_days = 0

    strat = None
    if a.strategy != "tjr":
        from strategy_lab import get_strategy
        strat = get_strategy(a.strategy)
    tdf, days, reasons, orders, end_eq = run_backtest(data, cfg, a.account, strategy=strat, fractional=a.fractional)
    if a.start:                                   # drop anything from the lead-in days
        start_d = pd.Timestamp(a.start).date()
        days = [d for d in days if d >= start_d]
        if not tdf.empty:
            tdf = tdf[tdf["signal_time"].map(lambda t: t.date() >= start_d)].reset_index(drop=True)

    n_oos = min(a.oos_days, max(0, len(days) - 1))
    is_days, oos_days = days[:len(days) - n_oos], days[len(days) - n_oos:]
    if not tdf.empty:
        tdf["segment"] = tdf["signal_time"].map(lambda t: "in_sample" if t.date() in set(is_days) else "out_of_sample")
    is_t = tdf[tdf["segment"] == "in_sample"] if not tdf.empty else tdf
    oos_t = tdf[tdf["segment"] == "out_of_sample"] if not tdf.empty else tdf
    oos_start_eq = a.account + (float(is_t["net_usd"].sum()) if not is_t.empty else 0.0)

    lines = []
    banner = "*** SYNTHETIC DATA — PLUMBING CHECK ONLY, NOT A RESULT ***" if a.synthetic else f"{a.strategy} backtest"
    lines += [banner, "=" * len(banner)]
    for s in syms:
        d = data[s]
        lines.append(f"{s}: {source[s]}  {d.index[0]:%Y-%m-%d} -> {d.index[-1]:%Y-%m-%d}  ({len(d)} candles)")
    lines.append(f"Account ${a.account:,.0f}, {TJR_CONFIG['risk_pct']}% risk, {a.contract} contracts, "
                 f"{TJR_CONFIG['slippage_ticks_per_side']} tick slip/side, ${TJR_CONFIG['commission_rt_per_contract']} RT")
    if days:
        lines.append(f"In-sample {is_days[0] if is_days else '-'} -> {is_days[-1] if is_days else '-'} ({len(is_days)} days) | "
                     f"Out-of-sample {oos_days[0] if oos_days else '-'} -> {oos_days[-1] if oos_days else '-'} ({len(oos_days)} days)")
    lines += ["", "ALL", fmt(metrics(tdf, days, a.account)),
              "", "IN-SAMPLE", fmt(metrics(is_t, is_days, a.account)),
              "", "OUT-OF-SAMPLE", fmt(metrics(oos_t, oos_days, oos_start_eq))]
    for col, title in (("symbol", "BY SYMBOL"), ("sweep_type", "BY SWEEP TYPE"), ("exit_reason", "BY EXIT")):
        b = breakdown(tdf, col)
        lines += ["", title, b.to_string() if not b.empty else "  (no trades)"]
    lines += ["", "ORDERS", "  " + (", ".join(f"{k}={v}" for k, v in sorted(orders.items())) or "none"),
              "", "WHY NO SIGNAL (candle closes checked in the 09:30-11:30 window)"]
    lines += [f"  {k:<26}{v}" for k, v in reasons.most_common()]
    report = "\n".join(lines)
    print(report)

    os.makedirs(a.out, exist_ok=True)
    tdf.to_csv(os.path.join(a.out, "tjr_trades.csv"), index=False)
    with open(os.path.join(a.out, "tjr_report.txt"), "w") as f:
        f.write(report + "\n")
    print(f"\nWrote {a.out}/tjr_trades.csv and {a.out}/tjr_report.txt")
    return tdf


if __name__ == "__main__":
    main()
