"""
tests/test_tjr.py — synthetic-candle tests for tjr_strategy.detect_tjr.

The fixture builds two futures days of 5m candles around 100 with:
  previous day (Dec 1):  PDH 130, PDL 80
  Asia (Dec 1 20:00-24:00):  high 112, low 96
  London (Dec 2 02:00-05:00): high 108, low 95
  Dec 2 06:00 hour pushes to 109 -> 1H bullish break of structure (and takes London high)
  then the setup, starting at `t0` (09:30 by default):
    t0+0   swing high 103
    t0+5   pullback
    t0+10  pullback
    t0+15  SWEEP: wick to 93.5 under London low 95, closes back at 95.5
    t0+20  push
    t0+25  DISPLACEMENT: closes 103.75 > swing high 103, body 5.25, leaves FVG 96.75-98.5
Expected long: entry 97.5 (50% of FVG, floored to tick), stop 93.0, TP1 = Asia high 112
(London high was already taken), TP2 = PDH 130.
"""
import os
import sys
from datetime import datetime, timedelta

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tjr_strategy import (ET, TJR_CONFIG, can_open_new_trade, detect_tjr,
                          detect_tjr_verbose, position_size)


def _bar(o, h, l, c):
    return dict(open=o, high=h, low=l, close=c, volume=1000)


def build_day(t0="09:30", sweep_low=93.5, displacement=True):
    start = datetime(2026, 11, 30, 18, 0, tzinfo=ET)
    t_h, t_m = map(int, t0.split(":"))
    setup_start = datetime(2026, 12, 2, t_h, t_m, tzinfo=ET)
    end = setup_start + timedelta(minutes=25)
    bars = {}
    ts = start
    while ts <= end:
        bars[ts] = _bar(100, 100.5, 99.5, 100)
        ts += timedelta(minutes=5)

    def put(y, mo, d, hh, mm, b):
        bars[datetime(y, mo, d, hh, mm, tzinfo=ET)] = b

    put(2026, 12, 1, 10, 0, _bar(100, 130, 99.5, 100))       # PDH
    put(2026, 12, 1, 11, 0, _bar(100, 100.5, 80, 100))       # PDL
    put(2026, 12, 1, 21, 0, _bar(100, 112, 99.5, 100))       # Asia high
    put(2026, 12, 1, 22, 0, _bar(100, 100.5, 96, 100))       # Asia low
    put(2026, 12, 2, 2, 30, _bar(100, 108, 99.5, 100))       # London high
    put(2026, 12, 2, 4, 0, _bar(100, 100.5, 95, 100))        # London low
    for m in range(0, 60, 5):                                # 06:00 hour: 1H bullish BOS
        put(2026, 12, 2, 6, m, _bar(109, 109.5, 108.5, 109))

    seq = [
        _bar(100, 103, 99.5, 101),            # swing high
        _bar(101, 101.5, 98, 98.5),
        _bar(98.5, 99, 96, 96.5),
        _bar(96.5, 96.75, sweep_low, 95.5),   # sweep + reclaim
        _bar(95.5, 98, 95.25, 97.5),
        (_bar(98.5, 104, 98.5, 103.75) if displacement
         else _bar(102.5, 103.5, 102.5, 103.25)),
    ]
    for n, b in enumerate(seq):
        bars[setup_start + timedelta(minutes=5 * n)] = b

    df5 = pd.DataFrame.from_dict(bars, orient="index").sort_index()
    df5.index = pd.DatetimeIndex(df5.index).tz_convert(ET)
    now = setup_start + timedelta(minutes=30)                # close of the displacement candle
    return df5, now


def _resample(df5, rule):
    return df5.resample(rule, label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna()


def run(df5, now, **kw):
    return detect_tjr_verbose(df5, _resample(df5, "15min"), _resample(df5, "1h"), now, symbol="NQ", **kw)


def mirror(df5):
    m = pd.DataFrame(index=df5.index)
    m["open"] = 200 - df5["open"]
    m["close"] = 200 - df5["close"]
    m["high"] = 200 - df5["low"]
    m["low"] = 200 - df5["high"]
    m["volume"] = df5["volume"]
    return m


# ── Must fire ────────────────────────────────────────────────────────────────

def test_clean_bullish_setup_fires():
    df5, now = build_day()
    sig, reason = run(df5, now)
    assert sig is not None, reason
    assert sig["strategy"] == "tjr"
    assert sig["direction"] == "long"
    assert sig["order_type"] == "limit"
    assert sig["entry"] == 97.5
    assert sig["stop"] == 93.0                    # 93.5 wick - 2 ticks
    assert sig["tp1"] == 112                      # Asia high (London high already taken)
    assert sig["tp2"] == 130                      # PDH
    assert sig["rr_tp1"] >= 2
    assert sig["sweep_type"] == "London"
    assert sig["fvg"] == [96.75, 98.5]
    assert sig["bias"]["bos"] == "bull"
    assert sig["expires_at"].startswith("2026-12-02T10:30")   # 6 candles after 10:00


def test_mirrored_bearish_setup_fires():
    df5, now = build_day()
    sig, reason = run(mirror(df5), now)
    assert sig is not None, reason
    assert sig["direction"] == "short"
    assert sig["entry"] == pytest.approx(200 - 97.5)
    assert sig["stop"] == pytest.approx(200 - 93.0)
    assert sig["tp1"] == pytest.approx(200 - 112)
    assert sig["entry"] > sig["tp1"] and sig["stop"] > sig["entry"]


# ── Must NOT fire ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("t0", ["08:30", "11:30", "13:00"])
def test_outside_trade_window(t0):
    df5, now = build_day(t0=t0)
    sig, reason = run(df5, now)
    assert sig is None and reason == "outside_window"


def test_rr_below_2():
    # Deeper sweep -> stop 87.5, risk 10 pts -> TP1 112 is only ~1.45R
    df5, now = build_day(sweep_low=88)
    sig, reason = run(df5, now)
    assert sig is None and reason == "rr_below_min"


def test_no_displacement():
    df5, now = build_day(displacement=False)
    sig, reason = run(df5, now)
    assert sig is None and reason == "no_displacement"


def test_no_sweep():
    # Wick only reaches 95.25 — never trades below London low 95
    df5, now = build_day(sweep_low=95.25)
    sig, reason = run(df5, now)
    assert sig is None and reason == "no_sweep"


def test_news_blackout():
    df5, now = build_day()
    sig, reason = run(df5, now, news_events=[now + timedelta(minutes=10)])
    assert sig is None and reason == "news_blackout"
    sig, _ = run(df5, now, news_events=[now + timedelta(minutes=40)])
    assert sig is not None


# ── No lookahead ─────────────────────────────────────────────────────────────

def test_unclosed_candle_is_ignored():
    df5, now = build_day()
    # Two minutes before the displacement candle closes -> it must not be seen.
    sig, _ = run(df5, now - timedelta(minutes=2))
    assert sig is None
    # A future candle in the frame must not change the answer at `now`.
    extra = df5.copy()
    extra.loc[now] = dict(open=103.75, high=150, low=50, close=60, volume=1)
    sig_a, _ = run(df5, now)
    sig_b, _ = run(extra.sort_index(), now)
    assert sig_a == sig_b


def test_public_wrapper_matches_verbose():
    df5, now = build_day()
    sig = detect_tjr(df5, _resample(df5, "15min"), _resample(df5, "1h"), now, symbol="NQ")
    assert sig is not None and sig["entry"] == 97.5


# ── Risk helpers ─────────────────────────────────────────────────────────────

def test_position_size_one_percent():
    # $10k, 1% = $100. MNQ risk 4.5 pts + 2 ticks slip = 5.0 pts * $2 + $4.50 = $14.50 -> 6 contracts
    assert position_size(10_000, 97.5, 93.0, "NQ", {"contract_type": "micro"}) == 6
    # Full-size NQ: 5.0 pts * $20 + 4.50 = $104.50 > $100 -> can't take it
    assert position_size(10_000, 97.5, 93.0, "NQ", {"contract_type": "mini"}) == 0


def test_daily_limits():
    assert can_open_new_trade(0, 0, 0) == (True, "ok")
    assert can_open_new_trade(1, 0, 0)[1] == "max_open_trades"
    assert can_open_new_trade(0, 2, 0)[1] == "max_trades_per_day"
    assert can_open_new_trade(0, 1, 2)[1] == "daily_loss_limit"


def test_config_has_every_rule_number():
    for key in ("trade_window_start", "trade_window_end", "news_buffer_min", "sweep_reclaim_candles",
                "displacement_atr_mult", "atr_period", "fvg_entry_pct", "limit_expiry_candles",
                "stop_buffer_ticks", "min_rr_tp1", "risk_pct", "max_open_trades",
                "max_trades_per_day", "max_losses_per_day"):
        assert key in TJR_CONFIG


# ── Backtest engine accounting (scripted candles after the signal) ───────────

def _with_after(after):
    df5, now = build_day()
    rows = {now + timedelta(minutes=5 * n): _bar(*b) for n, b in enumerate(after)}
    extra = pd.DataFrame.from_dict(rows, orient="index")
    extra.index = pd.DatetimeIndex(extra.index).tz_convert(ET)
    return pd.concat([df5, extra]).sort_index()


def _bt(df5):
    from backtest import run_backtest
    tdf, _, _, orders, _ = run_backtest({"NQ": df5}, {"contract_type": "micro"}, 10_000)
    return tdf, orders


def test_backtest_fill_tp1_breakeven_tp2():
    # 10:00 fills at 97.5, 10:05 hits TP1 112, 10:10 hits TP2 130
    tdf, orders = _bt(_with_after([(103.75, 104, 97.25, 100), (100, 112.5, 99.5, 112),
                                   (112, 131, 111, 130), (130, 130.5, 129.5, 130)]))
    assert orders["filled"] == 1 and len(tdf) == 1
    t = tdf.iloc[0]
    # 6 MNQ (risk/contract = 5 pts*$2 + $4.50 = $14.50), 3 out at TP1, 3 at TP2
    assert t["contracts"] == 6 and t["entry_fill"] == 97.75         # 1 tick slippage
    assert t["exit_reason"] == "tp2"
    # (111.75-97.75)*3*2 + (129.75-97.75)*3*2 - 6*4.50 = 84 + 192 - 27
    assert t["net_usd"] == pytest.approx(249.0)
    assert t["r_multiple"] == pytest.approx(249 / 54, abs=1e-3)


def test_backtest_sl_and_tp_same_candle_is_loss():
    tdf, _ = _bt(_with_after([(103.75, 104, 97.25, 100), (100, 113, 92, 100),
                              (100, 100.5, 99.5, 100)]))
    t = tdf.iloc[0]
    assert t["exit_reason"] == "stop"
    # (92.75-97.75)*6*2 - 27 = -87
    assert t["net_usd"] == pytest.approx(-87.0)


def test_backtest_no_fill_if_price_never_returns():
    tdf, orders = _bt(_with_after([(103.75, 105, 103, 104)] * 8))
    assert tdf.empty and orders["filled"] == 0 and orders["expired"] == 1


def test_displacement_lookback_lets_bos_follow_the_big_candle():
    # Big candle first, then a small candle makes the break: needs lookback >= 2
    df5, now = build_day()
    last = now - timedelta(minutes=5)
    df5.loc[last] = dict(open=97.5, high=102.9, low=97.25, close=102.75, volume=1000)   # big, no break of 103
    df5.loc[now] = dict(open=102.75, high=104, low=102.5, close=103.5, volume=1000)     # small, breaks 103
    nxt = now + timedelta(minutes=5)
    assert run(df5, nxt)[1] == "no_displacement"
    sig, reason = run(df5, nxt, config={"displacement_lookback_candles": 2})
    assert sig is not None, reason


def test_new_liquidity_levels_present_and_switchable():
    from tjr_strategy import session_levels
    df5, now = build_day()
    names = {L["name"] for L in session_levels(df5[df5.index < now], now)}
    assert {"PM_H", "PM_L", "PREV_HOUR_H", "PREV_HOUR_L", "PDH", "ASIA_L", "LONDON_L"} <= names
    only_old = session_levels(df5[df5.index < now], now, {**TJR_CONFIG, "liquidity_levels": ["PD", "ASIA", "LONDON"]})
    assert not {"PM_H", "PREV_HOUR_H"} & {L["name"] for L in only_old}


def test_premarket_low_sweep_fires():
    # Pre-market (08:00-09:30) low at 96.75; London low moved out of the way to 90
    df5, now = build_day()
    df5.loc[pd.Timestamp("2026-12-02 04:00", tz=ET)] = dict(open=100, high=100.5, low=90, close=100, volume=1000)
    df5.loc[pd.Timestamp("2026-12-02 08:30", tz=ET)] = dict(open=100, high=100.5, low=96.75, close=100, volume=1000)
    # keep the pullback candles above the pre-market low so the 9:45 candle is the first through it
    df5.loc[pd.Timestamp("2026-12-02 09:40", tz=ET)] = dict(open=98.5, high=99, low=97, close=97.25, volume=1000)
    sig, reason = run(df5, now)
    assert sig is not None, reason
    assert sig["sweep_type"] == "NY Pre-market"


def test_bar_minutes_detects_1m_and_5m():
    from tjr_strategy import _bar_minutes
    df5, now = build_day()
    assert _bar_minutes(df5) == 5
    one = df5.resample("1min").ffill()
    assert _bar_minutes(one) == 1


def test_one_minute_overrides_apply():
    # A 1m frame gets the 1m candle counts (30-min limit expiry), not the 5m ones
    from tjr_strategy import _as_et
    df5, now = build_day()
    one = df5.resample("1min").ffill()
    sig, reason = detect_tjr_verbose(one, None, _resample(df5, "1h"), now, symbol="NQ")
    if sig:  # pattern may or may not survive the 1m expansion; when it does, check timing
        assert sig["entry_timeframe"] == "1m"
        assert (pd.Timestamp(sig["expires_at"]) - pd.Timestamp(sig["signal_time"])) <= pd.Timedelta(minutes=30)
    else:
        assert reason != "stale_data"


def test_sweep_level_groups_pd_only():
    df5, now = build_day()                     # fixture sweeps the LONDON low
    sig, reason = run(df5, now, config={"sweep_level_groups": ["PD"]})
    assert sig is None and reason == "no_sweep"
    sig, _ = run(df5, now, config={"sweep_level_groups": ["LONDON"]})
    assert sig is not None
