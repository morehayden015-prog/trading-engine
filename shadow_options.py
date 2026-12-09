"""
shadow_options.py — QQQ options "shadow" for noise_momentum trades. Records only.

Every time the bot opens a noise_momentum NQ paper trade, this looks up the
matching QQQ option (call for a long, put for a short; strike nearest to QQQ's
price; expiry per SHADOW_CONFIG) and records what it would have cost to BUY it
(the ask). When the futures trade closes, it records what that same option could
have been SOLD for (the bid). Nothing here places or changes a trade, and any
error is logged and swallowed so it can never affect the futures bot.

QQQ tracks the Nasdaq-100, the same index as NQ, so the signal carries over.
Quotes come from Yahoo via yfinance and may be delayed; each row stores the
option's last-trade time so you can see how fresh the quote was.
"""
from __future__ import annotations

import logging
import os
import sqlite3
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

SHADOW_CONFIG = {
    "underlying": "QQQ",
    # "next" = nearest expiry AFTER today (1DTE — less same-day decay noise)
    # "0dte" = today's expiry if there is one
    "expiry_mode": "next",
}

_TABLE = """
CREATE TABLE IF NOT EXISTS shadow_options (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id         TEXT UNIQUE,
    underlying       TEXT,
    option_type      TEXT,
    contract         TEXT,
    expiry           TEXT,
    strike           REAL,
    entry_time       TEXT,
    underlying_entry REAL,
    entry_bid        REAL,
    entry_ask        REAL,
    entry_price      REAL,
    entry_quote_time TEXT,
    exit_time        TEXT,
    underlying_exit  REAL,
    exit_bid         REAL,
    exit_ask         REAL,
    exit_price       REAL,
    exit_quote_time  TEXT,
    pnl_per_contract REAL,
    return_pct       REAL,
    status           TEXT DEFAULT 'OPEN',
    note             TEXT
)"""


def _conn():
    conn = sqlite3.connect(os.getenv("DB_PATH", "trades.db"))
    conn.row_factory = sqlite3.Row
    conn.execute(_TABLE)
    return conn


def _now_iso():
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


def _default_ticker(sym):
    import yfinance as yf
    return yf.Ticker(sym)


def _spot(t):
    try:
        p = t.fast_info.get("lastPrice")
        return float(p) if p else None
    except Exception:
        return None


def _pick_expiry(expiries, today_str, mode):
    exps = sorted(expiries)
    if mode == "0dte":
        same = [e for e in exps if e >= today_str]
        return same[0] if same else None
    later = [e for e in exps if e > today_str]
    return later[0] if later else None


def _row_quote(row):
    bid, ask, last = float(row.get("bid") or 0), float(row.get("ask") or 0), float(row.get("lastPrice") or 0)
    qt = row.get("lastTradeDate")
    return bid, ask, last, (str(qt) if qt is not None else None)


def open_shadow(trade: dict, ticker_factory=_default_ticker, today: str | None = None) -> dict | None:
    """Record the QQQ option matching a just-opened futures trade. Never raises."""
    try:
        if trade.get("strategy") != "noise_momentum":
            return None
        is_long = str(trade.get("direction", "")).lower() in ("buy", "long")
        opt_type = "call" if is_long else "put"
        sym = SHADOW_CONFIG["underlying"]
        t = ticker_factory(sym)
        spot = _spot(t)
        today = today or datetime.now(ZoneInfo("America/New_York")).date().isoformat()
        expiry = _pick_expiry(list(t.options or []), today, SHADOW_CONFIG["expiry_mode"])
        if spot is None or expiry is None:
            raise RuntimeError(f"no spot ({spot}) or expiry ({expiry})")
        chain = t.option_chain(expiry)
        df = chain.calls if is_long else chain.puts
        if df is None or df.empty:
            raise RuntimeError(f"empty {opt_type} chain for {expiry}")
        row = df.loc[(df["strike"] - spot).abs().idxmin()]
        bid, ask, last, qt = _row_quote(row)
        entry = ask if ask > 0 else last                     # pay the ask, like a real market buy
        if entry <= 0:
            raise RuntimeError("no usable price")
        rec = dict(trade_id=trade["trade_id"], underlying=sym, option_type=opt_type,
                   contract=str(row.get("contractSymbol")), expiry=expiry, strike=float(row["strike"]),
                   entry_time=_now_iso(), underlying_entry=spot, entry_bid=bid, entry_ask=ask,
                   entry_price=entry, entry_quote_time=qt)
        conn = _conn()
        conn.execute(f"INSERT OR IGNORE INTO shadow_options ({','.join(rec)}) VALUES ({','.join('?' * len(rec))})",
                     tuple(rec.values()))
        conn.commit(); conn.close()
        log.info(f"[shadow] {trade['trade_id']} -> {opt_type.upper()} {sym} {rec['strike']} {expiry} "
                 f"@ {entry} (bid {bid} / ask {ask}, QQQ {spot})")
        return rec
    except Exception as e:
        log.warning(f"[shadow] open failed for {trade.get('trade_id')}: {e}")
        try:
            conn = _conn()
            conn.execute("INSERT OR IGNORE INTO shadow_options (trade_id, status, note, entry_time) VALUES (?,?,?,?)",
                         (trade.get("trade_id"), "ERROR", f"open: {str(e)[:180]}", _now_iso()))
            conn.commit(); conn.close()
        except Exception:
            pass
        return None


def close_shadow(trade_id: str, ticker_factory=_default_ticker) -> dict | None:
    """Record the exit for the shadow option of a futures trade that just closed. Never raises."""
    try:
        conn = _conn()
        r = conn.execute("SELECT * FROM shadow_options WHERE trade_id=? AND status='OPEN'", (trade_id,)).fetchone()
        conn.close()
        if not r:
            return None
        t = ticker_factory(r["underlying"])
        chain = t.option_chain(r["expiry"])
        df = chain.calls if r["option_type"] == "call" else chain.puts
        match = df[df["contractSymbol"] == r["contract"]]
        if match.empty:
            raise RuntimeError(f"contract {r['contract']} not in chain")
        bid, ask, last, qt = _row_quote(match.iloc[0])
        exit_price = bid if bid > 0 else last                 # sell at the bid
        pnl = round((exit_price - r["entry_price"]) * 100, 2)
        ret = round((exit_price - r["entry_price"]) / r["entry_price"] * 100, 2)
        upd = dict(exit_time=_now_iso(), underlying_exit=_spot(t), exit_bid=bid, exit_ask=ask,
                   exit_price=exit_price, exit_quote_time=qt, pnl_per_contract=pnl, return_pct=ret, status="CLOSED")
        conn = _conn()
        conn.execute(f"UPDATE shadow_options SET {', '.join(k + '=?' for k in upd)} WHERE trade_id=?",
                     (*upd.values(), trade_id))
        conn.commit(); conn.close()
        log.info(f"[shadow] {trade_id} closed {r['option_type'].upper()} @ {exit_price}: "
                 f"{pnl:+.2f}/contract ({ret:+.1f}%)")
        return upd
    except Exception as e:
        log.warning(f"[shadow] close failed for {trade_id}: {e}")
        try:
            conn = _conn()
            conn.execute("UPDATE shadow_options SET status='ERROR', note=? WHERE trade_id=? AND status='OPEN'",
                         (f"close: {str(e)[:180]}", trade_id))
            conn.commit(); conn.close()
        except Exception:
            pass
        return None


def summary(limit: int = 50) -> dict:
    """Totals plus the most recent rows, with the matching futures trade's P&L for comparison."""
    try:
        conn = _conn()
        has_trades = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_trades'").fetchone() is not None
        sql = ("SELECT s.*, p.pnl AS futures_pnl, p.risk_dollars AS futures_risk FROM shadow_options s "
               "LEFT JOIN paper_trades p ON p.trade_id = s.trade_id ORDER BY s.id DESC LIMIT ?") if has_trades else \
              "SELECT s.*, NULL AS futures_pnl, NULL AS futures_risk FROM shadow_options s ORDER BY s.id DESC LIMIT ?"
        rows = [dict(r) for r in conn.execute(sql, (limit,))]
        closed = [r for r in conn.execute("SELECT pnl_per_contract, return_pct FROM shadow_options WHERE status='CLOSED'")]
        conn.close()
    except Exception as e:
        return {"error": str(e), "closed": 0, "rows": []}
    n = len(closed)
    wins = sum(1 for r in closed if (r["pnl_per_contract"] or 0) > 0)
    return {
        "config": SHADOW_CONFIG,
        "closed": n,
        "wins": wins,
        "win_rate": round(wins / n * 100, 1) if n else None,
        "total_pnl_per_contract": round(sum(r["pnl_per_contract"] or 0 for r in closed), 2),
        "avg_return_pct": round(sum(r["return_pct"] or 0 for r in closed) / n, 2) if n else None,
        "rows": rows,
    }


def series() -> list[dict]:
    """Closed shadow trades oldest-first, with the matching futures P&L, for the chart."""
    try:
        conn = _conn()
        has_trades = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_trades'").fetchone() is not None
        sql = ("SELECT s.trade_id, s.entry_time, s.option_type, s.pnl_per_contract, p.pnl AS futures_pnl "
               "FROM shadow_options s LEFT JOIN paper_trades p ON p.trade_id = s.trade_id "
               "WHERE s.status='CLOSED' ORDER BY s.id") if has_trades else \
              ("SELECT trade_id, entry_time, option_type, pnl_per_contract, NULL AS futures_pnl "
               "FROM shadow_options WHERE status='CLOSED' ORDER BY id")
        rows = [dict(r) for r in conn.execute(sql)]
        conn.close()
        return rows
    except Exception as e:
        log.warning(f"[shadow] series failed: {e}")
        return []
