"""
tests/test_noise.py — live noise_momentum strategy + the stripped-down bot.

Synthetic NQ candles: 15 quiet past sessions (open 100, every candle closes 100.1,
so the noise band is +/-0.1%), then "today" opening at 100.
"""
import os
import sqlite3
import sys
from datetime import date, datetime, time, timedelta

import pandas as pd
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from noise_strategy import NOISE_CONFIG, detect_noise_momentum, should_flatten, trail_stop  # noqa: E402
from tjr_strategy import ET  # noqa: E402

TODAY = date(2026, 12, 2)


def _day(d, closes):
    """RTH candles 9:30-15:55 for date d; closes maps 'HH:MM' -> close (else 100.1)."""
    rows, t = {}, datetime.combine(d, time(9, 30), tzinfo=ET)
    end = datetime.combine(d, time(15, 55), tzinfo=ET)
    prev = 100.0
    while t <= end:
        c = closes.get(t.strftime("%H:%M"), 100.1 if d != TODAY else prev)
        o = 100.0 if t.time() == time(9, 30) else prev
        rows[t] = dict(open=o, high=max(o, c) + 0.02, low=min(o, c) - 0.02, close=c, volume=1000)
        prev = c
        t += timedelta(minutes=5)
    return rows


def build(today_closes, past_days=15, until="10:00"):
    rows, d, n = {}, TODAY - timedelta(days=1), 0
    while n < past_days:
        if d.weekday() < 5:
            rows.update(_day(d, {}))
            n += 1
        d -= timedelta(days=1)
    today = _day(TODAY, today_closes)
    cut = datetime.combine(TODAY, time(*map(int, until.split(":"))), tzinfo=ET)
    rows.update({k: v for k, v in today.items() if k < cut})
    df = pd.DataFrame.from_dict(rows, orient="index").sort_index()
    df.index = pd.DatetimeIndex(df.index).tz_convert(ET)
    return df


UP = {"09:30": 100.2, "09:35": 100.4, "09:40": 100.6, "09:45": 100.8, "09:50": 100.9, "09:55": 101.0}
DOWN = {k: 200 - v for k, v in UP.items()}
MARK = datetime.combine(TODAY, time(10, 0), tzinfo=ET)


def test_breakout_above_band_and_vwap_goes_long():
    sig, reason = detect_noise_momentum(build(UP), MARK)
    assert sig is not None, reason
    assert sig["strategy"] == "noise_momentum" and sig["symbol"] == "NQ" and sig["direction"] == "long"
    assert sig["price"] == 101.0
    assert sig["upper"] == pytest.approx(100.1 * 1.001, abs=0.01)
    assert sig["upper"] <= sig["stop"] < sig["price"]          # stop at max(band, VWAP)...
    assert sig["price"] - sig["stop"] >= 0.05 - 1e-9          # ...but at least half a band width away


def test_breakdown_goes_short():
    sig, reason = detect_noise_momentum(build(DOWN), MARK)
    assert sig is not None, reason
    assert sig["direction"] == "short" and sig["stop"] > sig["price"]


def test_inside_noise_no_trade():
    quiet = {k: 100.12 for k in UP}
    sig, reason = detect_noise_momentum(build(quiet), MARK)
    assert sig is None and reason == "inside_noise"


def test_only_at_half_hour_marks_and_only_nq():
    df = build(UP, until="10:10")
    assert detect_noise_momentum(df, MARK + timedelta(minutes=5))[1] == "no_levels"
    assert detect_noise_momentum(build(UP), MARK, symbol="ES")[1] == "symbol_not_enabled"
    assert detect_noise_momentum(build(UP), datetime.combine(TODAY, time(9, 30), tzinfo=ET))[1] == "no_levels"


def test_needs_14_days_of_history():
    assert detect_noise_momentum(build(UP, past_days=10), MARK)[1] == "no_levels"


def test_no_lookahead_candle_must_be_closed():
    df = build(UP, until="09:55")                              # 9:55 candle not in yet
    assert detect_noise_momentum(df, MARK)[1] == "no_levels"


def test_trailing_stop_and_flatten():
    later = dict(UP, **{f"{h:02d}:{m:02d}": 101.5 for h in (10,) for m in range(0, 30, 5)})
    df = build(later, until="10:30")
    st = trail_stop(df, MARK + timedelta(minutes=30), "long")
    assert st is not None and st < 101.5
    assert should_flatten(datetime.combine(TODAY, time(16, 0), tzinfo=ET))
    assert not should_flatten(datetime.combine(TODAY, time(15, 59), tzinfo=ET))


# ── the bot ──────────────────────────────────────────────────────────────────

from test_push1 import _load_app, _seed  # noqa: E402


@pytest.fixture
def bot(tmp_path, monkeypatch):
    path = str(tmp_path / "data" / "trades.db")
    os.makedirs(os.path.dirname(path))
    _seed(path)
    monkeypatch.setenv("DB_PATH", path)
    main, client = _load_app(monkeypatch, tmp_path, DASHBOARD_PASSCODE="pc-for-tests")
    monkeypatch.setattr(main, "is_market_open", lambda: True)
    monkeypatch.setattr(main, "is_news_blackout", lambda s: False)
    sent = []

    async def fake_alert(**kw):
        sent.append(kw)
    monkeypatch.setattr(main, "send_trade_alert", fake_alert)
    monkeypatch.setattr(main.shadow_options, "open_shadow", lambda trade, **k: None)   # no network in tests
    # the seeded DB has 3 old OPEN trades; close them so the 1-open-trade limit starts clear
    conn = sqlite3.connect(path)
    conn.execute("UPDATE paper_trades SET status='CLOSED', result='BE', pnl=0 WHERE status='OPEN'")
    conn.commit()
    conn.close()
    return main, client, path, sent


def _sig(**kw):
    s = {"secret": "hayden_private_key", "strategy": "noise_momentum", "symbol": "NQ",
         "direction": "long", "price": 21500.0, "stop": 21460.0}
    s.update(kw)
    return s


def test_webhook_rejects_other_strategies_and_symbols(bot):
    main, client, path, sent = bot
    assert client.post("/webhook", json=_sig(strategy="tjr")).json()["status"] == "rejected"
    assert client.post("/webhook", json=_sig(strategy="orb_scalp")).json()["status"] == "rejected"
    assert client.post("/webhook", json=_sig(symbol="ES")).json()["status"] == "rejected"
    assert client.post("/webhook", json=_sig(stop=21600.0)).json()["reason"] == "invalid or missing stop"
    assert client.post("/webhook", json=_sig(secret="nope")).status_code == 401
    assert sent == []


def test_webhook_opens_paper_trade_with_1pct_risk_and_stop(bot):
    main, client, path, sent = bot
    r = client.post("/webhook", json=_sig()).json()
    assert r["status"] == "executed", r
    t = r["trade"]
    assert t["risk_pct"] == 1.0 and t["stop"] == 21460.0 and t["strategy"] == "noise_momentum"
    row = sqlite3.connect(path).execute(
        "SELECT initial_sl, current_sl, status FROM paper_trades WHERE trade_id=?", (t["trade_id"],)).fetchone()
    assert row == (21460.0, 21460.0, "OPEN")
    assert len(sent) == 1                                     # Discord alert called
    # a second signal is blocked: max 1 open trade
    r2 = client.post("/webhook", json=_sig(price=21510.0, stop=21470.0)).json()
    assert r2["status"] == "ignored" and "max open" in r2["reason"]


def test_pnl_measured_from_the_trades_own_stop(bot):
    main, client, path, sent = bot
    t = client.post("/webhook", json=_sig()).json()["trade"]
    import trade_monitor_agent as tma
    pnl, _, risk_usd = tma._close_trade_in_db(t["trade_id"], "WIN", 21580.0)   # +80 pts on a 40-pt stop = +2R
    assert pnl == pytest.approx(2 * risk_usd, abs=0.02)


def test_dashboard_strategy_filter(bot):
    main, client, path, sent = bot
    ok = client.post("/login", data={"passcode": "pc-for-tests"})
    client.cookies.set(main.SESSION_COOKIE_NAME, ok.cookies[main.SESSION_COOKIE_NAME])
    assert client.get("/dashboard?days=0").status_code == 200
    page = client.get("/dashboard?days=0&strategy=noise_momentum")
    assert page.status_code == 200 and "NOISE MOMENTUM ONLY" in page.text
    assert client.post("/chat", json={"message": "hi"}).json()["reply"].startswith("Chat was removed")


def test_open_trades_show_the_real_stop_not_the_old_fixed_levels(bot):
    main, client, path, sent = bot
    client.post("/webhook", json=_sig())
    t = client.get("/trades").json()[0]
    assert t["sl"] == 21460.0 and t["tp1"] is None


def test_scanner_waits_for_delayed_yahoo_candle(monkeypatch):
    """Yahoo delays CME futures ~10 min: the scanner must keep retrying until the
    candle ending at the mark arrives, then evaluate it (it used to give up after 3 min)."""
    import asyncio
    import scanner
    full = build(UP)                                   # has the 9:55 candle
    late = build(UP, until="09:55")                    # 9:55 candle not published yet
    calls = {"n": 0}

    def fake_fetch(symbol, period="60d"):
        calls["n"] += 1
        return late if calls["n"] < 4 else full        # arrives on the 4th try
    seen = []

    async def fake_sleep(s):
        return None
    monkeypatch.setattr(scanner, "fetch_5m", fake_fetch)
    monkeypatch.setattr(scanner, "_now", lambda: MARK + timedelta(minutes=2))
    monkeypatch.setattr(scanner.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(scanner, "detect_noise_momentum", lambda df, mark, symbol: (seen.append(len(df)) or (None, "inside_noise")))
    asyncio.run(scanner.scan_mark(MARK))
    assert calls["n"] == 4 and seen == [len(full)]



# ── QQQ options shadow (record only) ─────────────────────────────────────────

class _Chain:
    def __init__(self, calls, puts):
        self.calls, self.puts = calls, puts


class FakeQQQ:
    """Minimal yfinance.Ticker stand-in: QQQ at `spot`, strikes 595-605, one quote per strike."""
    def __init__(self, spot=600.0, mid=4.0):
        self.fast_info = {"lastPrice": spot}
        self.options = ("2026-12-02", "2026-12-03", "2026-12-04")
        self.mid = mid

    def option_chain(self, expiry):
        strikes = [595.0, 600.0, 605.0]
        def df(kind):
            return pd.DataFrame({
                "contractSymbol": [f"QQQ{expiry.replace('-', '')}{kind}{int(k)}" for k in strikes],
                "strike": strikes, "bid": [self.mid - 0.05] * 3, "ask": [self.mid + 0.05] * 3,
                "lastPrice": [self.mid] * 3, "lastTradeDate": ["2026-12-02 15:00:00"] * 3})
        return _Chain(df("C"), df("P"))


def test_shadow_open_and_close_records_option_pnl(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    import importlib, shadow_options
    importlib.reload(shadow_options)
    rec = shadow_options.open_shadow({"trade_id": "T1", "strategy": "noise_momentum", "direction": "buy"},
                                     ticker_factory=lambda s: FakeQQQ(mid=4.0), today="2026-12-02")
    assert rec["option_type"] == "call" and rec["strike"] == 600.0
    assert rec["expiry"] == "2026-12-03"                       # "next" = first expiry after today
    assert rec["entry_price"] == pytest.approx(4.05)           # buys at the ask
    up = shadow_options.close_shadow("T1", ticker_factory=lambda s: FakeQQQ(mid=6.0))
    assert up["exit_price"] == pytest.approx(5.95)             # sells at the bid
    assert up["pnl_per_contract"] == pytest.approx(190.0)      # (5.95 - 4.05) * 100
    s = shadow_options.summary()
    assert s["closed"] == 1 and s["wins"] == 1


def test_shadow_short_uses_put_and_failures_never_raise(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    import importlib, shadow_options
    importlib.reload(shadow_options)
    rec = shadow_options.open_shadow({"trade_id": "T2", "strategy": "noise_momentum", "direction": "sell"},
                                     ticker_factory=lambda s: FakeQQQ(), today="2026-12-02")
    assert rec["option_type"] == "put"

    def boom(s):
        raise RuntimeError("yahoo down")
    assert shadow_options.open_shadow({"trade_id": "T3", "strategy": "noise_momentum", "direction": "buy"},
                                      ticker_factory=boom) is None
    assert shadow_options.close_shadow("T2", ticker_factory=boom) is None
    statuses = {r["trade_id"]: r["status"] for r in shadow_options.summary()["rows"]}
    assert statuses == {"T2": "ERROR", "T3": "ERROR"}


def test_shadow_endpoint_and_dashboard_panel(bot):
    main, client, path, sent = bot
    assert client.get("/shadow-options").status_code == 200
    ok = client.post("/login", data={"passcode": "pc-for-tests"})
    client.cookies.set(main.SESSION_COOKIE_NAME, ok.cookies[main.SESSION_COOKIE_NAME])
    page = client.get("/dashboard?days=0")
    assert page.status_code == 200 and "QQQ OPTIONS SHADOW" in page.text


def test_shadow_chart_empty_and_with_trades(bot):
    main, client, path, sent = bot
    empty = main._shadow_chart_svg([])
    assert "WAITING FOR THE FIRST SHADOW TRADE" in empty
    rows = [{"pnl_per_contract": 120.0, "futures_pnl": 80.0}, {"pnl_per_contract": -90.0, "futures_pnl": -100.0},
            {"pnl_per_contract": 250.0, "futures_pnl": 150.0}]
    svg = main._shadow_chart_svg(rows)
    assert svg.count("<polyline") == 2 and svg.count("<circle") == 3
    assert "total +280.00" in svg and "total +130.00" in svg
    ok = client.post("/login", data={"passcode": "pc-for-tests"})
    client.cookies.set(main.SESSION_COOKIE_NAME, ok.cookies[main.SESSION_COOKIE_NAME])
    assert "CUMULATIVE P&amp;L BY TRADE" in client.get("/dashboard").text
