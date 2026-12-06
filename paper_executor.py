"""
paper_executor.py — Paper trade executor
Fixed 1% risk per trade (RISK_PCT, from noise_strategy.NOISE_CONFIG).
Tracks open positions, session stats, and P&L in SQLite.
"""
import os
import uuid
import sqlite3
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from levels import stop_distances as _stop_distances

log = logging.getLogger(__name__)

DB_PATH      = os.getenv("DB_PATH", "trades.db")
# Starting balance only — NOT the current account value. Use
# get_current_equity() everywhere risk sizing, margin, or circuit breakers
# need "how much money is actually in the account right now", so that
# realized P&L compounds into position sizing and loss-limit thresholds
# instead of every calculation silently pinning to day-one's $10k forever.
ACCOUNT_SIZE = float(os.getenv("ACCOUNT_SIZE", "10000"))


def get_current_equity(db_path: str = None) -> float:
    """
    Current paper-account equity = starting balance + realized P&L from
    every CLOSED trade. This is the number that should back risk sizing,
    margin display, and circuit-breaker thresholds — previously all three
    used the static ACCOUNT_SIZE constant directly, so a winning trade
    never actually grew the account: risk-per-trade stayed pinned to the
    original $10k forever, and the dashboard's margin card never reflected
    accumulated profit either.
    """
    path = db_path or DB_PATH
    conn = sqlite3.connect(path)
    try:
        row = conn.execute(
            "SELECT COALESCE(SUM(pnl), 0) FROM paper_trades WHERE status='CLOSED'"
        ).fetchone()
        realized_pnl = row[0] or 0.0
    finally:
        conn.close()
    return round(ACCOUNT_SIZE + realized_pnl, 2)




def _realized_pnl(row, result: str, exit_price: float | None) -> float:
    """
    P&L from the price the trade actually exited at, not from its planned RR.

    The old logic booked `risk_dollars * rr` for any WIN and `-risk_dollars`
    for any LOSS, so the exit price was recorded and then discarded. That
    made every result resolve to an exact +target R or -1.00R regardless of
    where price really went — which is why 96 of the first 183 closed trades
    sat at precisely -1.0000R and no trade ever gapped past its stop on
    paper. It also silently overstated wins: trade_monitor_agent._choose_tp
    targets TP1 while a strategy's win rate is under 45%, and TP1 is well
    inside 1R on most symbols (NQ: 15pt TP1 vs 20pt SL = 0.75R), yet the
    trade was booked at its full planned rr of up to 3.0R.

    Realized R = (signed price move) / SL distance. If TP1 already partialed
    out, half the position was banked at the TP1 distance and only half rode
    to the exit.

    Falls back to the planned-RR figure ONLY when there is no exit price or
    no known stop distance for the symbol, and logs loudly when it does, so
    synthetic numbers can never re-enter the book silently.
    """
    risk_usd = row["risk_dollars"]
    rr       = row["rr"]

    if result == "BE":
        return 0.0

    sl_dist, tp1_dist = _stop_distances(row["symbol"])
    # Trades opened with their own stop (noise_momentum) measure R from that stop.
    try:
        initial_sl = row["initial_sl"]
    except (IndexError, KeyError):
        initial_sl = None
    if initial_sl:
        sl_dist, tp1_dist = abs(row["entry_price"] - initial_sl), None

    if exit_price is None or not sl_dist:
        fallback = round(risk_usd * rr, 2) if result == "WIN" else round(-risk_usd, 2)
        log.warning(
            f"{row['trade_id']}: no exit price or unknown stop distance for "
            f"{row['symbol']} — falling back to planned-RR P&L {fallback:+.2f}. "
            f"This figure is synthetic; add {row['symbol']} to TP_DISTANCES."
        )
        return fallback

    sign   = 1 if str(row["direction"]).upper() in ("BUY", "LONG") else -1
    r_real = ((exit_price - row["entry_price"]) * sign) / sl_dist

    try:
        tp1_hit = bool(row["tp1_hit"])
    except (IndexError, KeyError):
        tp1_hit = False

    if tp1_hit and tp1_dist:
        # Half banked at TP1, half rode to the exit.
        return round((risk_usd / 2) * (tp1_dist / sl_dist) + (risk_usd / 2) * r_real, 2)
    return round(risk_usd * r_real, 2)

# Trading timezone for day/week/month boundaries — handles EST/EDT automatically.
TRADING_TZ = ZoneInfo("America/New_York")

# Risk config — fixed % of current equity per trade
from noise_strategy import NOISE_CONFIG as _NOISE_CONFIG  # noqa: E402
RISK_PCT      = float(_NOISE_CONFIG["risk_pct"])
BASE_RISK_PCT = RISK_PCT
MIN_RISK_PCT  = 0.25
MAX_RISK_PCT  = 3.0

# RR defaults by symbol
DEFAULT_RR = {
    "XAUUSD": 2.0,
    "ES":     2.5,
    "NQ":     3.0,
    "CL":     2.0,
    # Forex majors — tighter scalp RR
    "EURUSD": 1.5,
    "GBPUSD": 1.5,
    "USDJPY": 1.5,
    "AUDUSD": 1.5,
}


class PaperExecutor:
    def __init__(self):
        self.conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self):
        self.conn.execute("""
        CREATE TABLE IF NOT EXISTS paper_trades (
            trade_id     TEXT PRIMARY KEY,
            symbol       TEXT,
            direction    TEXT,
            strategy     TEXT,
            entry_price  REAL,
            entry_time   TEXT,
            exit_price   REAL,
            exit_time    TEXT,
            result       TEXT,
            risk_pct     REAL,
            risk_dollars REAL,
            rr           REAL,
            pnl          REAL,
            score        REAL,
            ai_reasoning TEXT,
            status       TEXT DEFAULT 'OPEN'
        )
        """)
        # Additive columns for per-trade stops (same ones trade_monitor_agent adds).
        for col in ("be_moved INTEGER DEFAULT 0", "tp1_hit INTEGER DEFAULT 0", "current_sl REAL",
                    "partial_pnl_banked REAL DEFAULT 0", "initial_sl REAL"):
            try:
                self.conn.execute(f"ALTER TABLE paper_trades ADD COLUMN {col}")
            except Exception:
                pass  # already there
        self.conn.commit()

    def _calc_risk(self, score: float = 0.0) -> float:
        """Fixed risk: RISK_PCT (1%) of current equity on every trade."""
        return RISK_PCT

    def open_trade(
        self,
        symbol: str,
        direction: str,
        price: float,
        strategy: str,
        score: float,
        ai_reasoning: str = "",
        timeframe: str = "5m",
        sizing_multiplier: float = 1.0,
        stop: float | None = None,
    ) -> dict:
        trade_id   = str(uuid.uuid4())[:8].upper()
        risk_pct   = self._calc_risk(score)
        # Compounding: risk dollars scale with current equity (starting
        # balance + realized P&L), not a fixed $10k forever.
        equity     = get_current_equity(DB_PATH)
        risk_usd   = round(equity * (risk_pct / 100), 2)
        rr         = 0.0 if stop else DEFAULT_RR.get(symbol, 2.0)   # trailing-stop trades have no fixed target
        entry_time = datetime.utcnow().isoformat()

        self.conn.execute(
            """INSERT INTO paper_trades
               (trade_id, symbol, direction, strategy, entry_price, entry_time,
                risk_pct, risk_dollars, rr, score, ai_reasoning, status)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (trade_id, symbol, direction, strategy, price, entry_time,
             risk_pct, risk_usd, rr, score, ai_reasoning[:500], "OPEN"),
        )
        if stop:
            self.conn.execute("UPDATE paper_trades SET initial_sl=?, current_sl=? WHERE trade_id=?",
                              (stop, stop, trade_id))
        self.conn.commit()

        trade = {
            "trade_id":    trade_id,
            "symbol":      symbol,
            "direction":   direction,
            "strategy":    strategy,
            "entry_price": price,
            "entry_time":  entry_time,
            "risk_pct":    risk_pct,
            "risk_usd":    risk_usd,
            "rr":          rr if rr else "trail",
            "score":       score,
            "stop":        stop,
        }
        log.info(f"Paper trade opened | {trade_id} | {symbol} {direction} @ {price} | risk={risk_pct}%")
        return trade

    def close_trade(self, trade_id: str, result: str, exit_price: float = None):
        row = self.conn.execute(
            "SELECT * FROM paper_trades WHERE trade_id=?", (trade_id,)
        ).fetchone()

        if not row:
            log.error(f"Trade not found: {trade_id}")
            return

        pnl = _realized_pnl(row, result, exit_price)

        self.conn.execute(
            "UPDATE paper_trades SET result=?, exit_price=?, exit_time=?, pnl=?, status='CLOSED' WHERE trade_id=?",
            (result, exit_price, datetime.utcnow().isoformat(), pnl, trade_id),
        )
        self.conn.commit()
        log.info(f"Paper trade closed | {trade_id} | {result} | P&L={pnl:+.2f}")

    def get_recent_or_open_trade(self, symbol: str, strategy: str, cooldown_minutes: int = 20) -> dict | None:
        """
        Returns the most recent paper_trades row for this symbol+strategy if
        it's still OPEN/PARTIAL, or was CLOSED within the last
        `cooldown_minutes` — otherwise None.

        Used to block a fresh entry into a structure we already just traded.
        This exists because the signal-level dedupe (main.py's
        _is_duplicate_signal, and scanner.py's own in-memory _fired_signals
        cooldown) both key on exact price within a short window, or live only
        in process memory. A re-scan minutes later at a moved price sails
        through both — and an in-memory cooldown is silently wiped by any
        process restart (deploy, crash) regardless of price. This check reads
        the durable DB directly so it survives both gaps.
        """
        row = self.conn.execute(
            "SELECT trade_id, status, exit_time FROM paper_trades "
            "WHERE symbol=? AND strategy=? ORDER BY entry_time DESC LIMIT 1",
            (symbol, strategy),
        ).fetchone()
        if not row:
            return None

        if row["status"] in ("OPEN", "PARTIAL"):
            return dict(row)

        if row["status"] == "CLOSED" and row["exit_time"]:
            exit_dt = self._parse_exit_time(row["exit_time"])
            if datetime.now(timezone.utc) - exit_dt < timedelta(minutes=cooldown_minutes):
                return dict(row)

        return None

    def get_open_trades(self) -> list:
        # PARTIAL trades still carry real exposure (the runner leg from a
        # TP1 scale-out hasn't hit TP2/TP3/SL yet) — they belong here, not
        # just plain 'OPEN' rows, or that exposure silently disappears from
        # every view that calls this (dashboard, /trades, position sizing).
        # be_moved/tp1_hit/current_sl are added by trade_monitor_agent's
        # _ensure_management_columns() the first time it runs, so a brand
        # new DB won't have them yet — probe for them instead of assuming.
        cols = {row[1] for row in self.conn.execute("PRAGMA table_info(paper_trades)").fetchall()}
        mgmt_select = ""
        if "be_moved" in cols:
            mgmt_select += ", COALESCE(be_moved, 0) as be_moved"
        if "current_sl" in cols:
            mgmt_select += ", current_sl"
        if "initial_sl" in cols:
            mgmt_select += ", initial_sl"
        rows = self.conn.execute(
            "SELECT trade_id, symbol, direction, strategy, entry_price, entry_time, "
            f"risk_pct, score{mgmt_select} "
            "FROM paper_trades WHERE status IN ('OPEN', 'PARTIAL')"
        ).fetchall()
        trades = [dict(r) for r in rows]

        # Attach live SL/TP1/TP2/TP3 price levels so callers (dashboard, /trades)
        # don't need to duplicate trade_monitor_agent's distance table.
        try:
            from trade_monitor_agent import compute_trade_levels
            for t in trades:
                if t.get("initial_sl"):
                    # Own-stop trades (noise_momentum): show the live trailing stop, no fixed targets.
                    t.update({"sl": t.get("current_sl") or t["initial_sl"], "tp1": None, "tp2": None, "tp3": None})
                    continue
                levels = compute_trade_levels(
                    symbol=t["symbol"],
                    direction=t["direction"],
                    entry_price=t["entry_price"],
                    current_sl=t.get("current_sl"),
                    be_moved=bool(t.get("be_moved", 0)),
                )
                t.update(levels)
        except Exception:
            log.warning("Could not compute TP/SL levels for open trades", exc_info=True)

        return trades

    def get_strategy_day_counts(self, strategy: str) -> dict:
        """Trades opened and losses closed today (America/New_York) for one strategy."""
        start = datetime.now(timezone.utc).astimezone(TRADING_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
        start_utc = start.astimezone(timezone.utc).replace(tzinfo=None).isoformat()
        opened = self.conn.execute(
            "SELECT COUNT(*) AS n FROM paper_trades WHERE strategy=? AND entry_time >= ?",
            (strategy, start_utc)).fetchone()["n"]
        losses = self.conn.execute(
            "SELECT COUNT(*) AS n FROM paper_trades WHERE strategy=? AND status='CLOSED' "
            "AND pnl < 0 AND exit_time >= ?", (strategy, start_utc)).fetchone()["n"]
        return {"trades": opened, "losses": losses}

    def get_open_count(self) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) as n FROM paper_trades WHERE status IN ('OPEN', 'PARTIAL')"
        ).fetchone()
        return row["n"] if row else 0

    def get_session_stats(self) -> dict:
        # All closed trades. (This used to be capped at the most recent 50,
        # which made the /stats and dashboard "totals" wrong past 50 trades.)
        rows = self.conn.execute(
            "SELECT result, pnl FROM paper_trades WHERE status='CLOSED'"
        ).fetchall()
        total    = len(rows)
        wins     = sum(1 for r in rows if r["result"] == "WIN")
        losses   = sum(1 for r in rows if r["result"] == "LOSS")
        total_pl = round(sum(r["pnl"] or 0 for r in rows), 2)
        win_rate = round(wins / total, 3) if total > 0 else None
        return {
            "total": total, "wins": wins, "losses": losses,
            "win_rate": win_rate, "total_pnl": total_pl,
        }

    def get_today_stats(self) -> dict:
        """
        Wins/losses/BE + P&L for trades closed today, using the same
        America/New_York day boundary as get_performance_summary() — this
        previously used a UTC calendar-date boundary instead, so the
        dashboard's "Today" card and the "TODAY'S WIN/LOSS" panel could
        disagree by several hours' worth of trades (UTC midnight is
        7-8pm NY, mid-session).
        """
        now_local   = datetime.now(timezone.utc).astimezone(TRADING_TZ)
        today_start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        rows = self.conn.execute(
            "SELECT result, pnl, exit_time FROM paper_trades WHERE status='CLOSED' AND exit_time IS NOT NULL"
        ).fetchall()
        rows = [r for r in rows if self._parse_exit_time(r["exit_time"]).astimezone(TRADING_TZ) >= today_start]
        total    = len(rows)
        wins     = sum(1 for r in rows if r["result"] == "WIN")
        losses   = sum(1 for r in rows if r["result"] == "LOSS")
        be       = sum(1 for r in rows if r["result"] == "BE")
        total_pl = round(sum(r["pnl"] or 0 for r in rows), 2)
        win_rate = round(wins / total, 3) if total > 0 else None
        return {
            "total": total, "wins": wins, "losses": losses, "be": be,
            "win_rate": win_rate, "total_pnl": total_pl,
        }

    @staticmethod
    def _parse_exit_time(ts: str) -> datetime:
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt

    def get_performance_summary(self) -> dict:
        """
        TODAY / THIS WEEK (Mon-Sun) / THIS MONTH / THIS YEAR performance,
        computed from closed trades, with day boundaries in America/New_York
        (EST/EDT) — the account's trading timezone.
        """
        rows = self.conn.execute(
            "SELECT result, pnl, exit_time FROM paper_trades WHERE status='CLOSED' AND exit_time IS NOT NULL"
        ).fetchall()

        now_local   = datetime.now(timezone.utc).astimezone(TRADING_TZ)
        today_start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        week_start  = today_start - timedelta(days=today_start.weekday())  # Monday
        month_start = today_start.replace(day=1)
        year_start  = today_start.replace(month=1, day=1)

        def bucket(since: datetime) -> dict:
            matched = [r for r in rows if self._parse_exit_time(r["exit_time"]).astimezone(TRADING_TZ) >= since]
            wins    = sum(1 for r in matched if r["result"] == "WIN")
            losses  = sum(1 for r in matched if r["result"] == "LOSS")
            total   = len(matched)
            net_pnl = round(sum(r["pnl"] or 0 for r in matched), 2)
            return {
                "wins": wins, "losses": losses, "total": total,
                "net_pnl": net_pnl,
                "win_rate": round(wins / total, 3) if total > 0 else None,
                "label": "GREEN" if net_pnl >= 0 else "RED",
            }

        today = bucket(today_start)
        week  = bucket(week_start)
        month = bucket(month_start)
        year  = bucket(year_start)

        return {
            "today": {
                "wins": today["wins"], "losses": today["losses"],
                "net_pnl": today["net_pnl"], "win_rate": today["win_rate"],
            },
            "this_week": {
                "net_pnl": week["net_pnl"], "label": week["label"],
                "wins": week["wins"], "losses": week["losses"],
            },
            "this_month": {
                "net_pnl": month["net_pnl"], "label": month["label"],
                "wins": month["wins"], "losses": month["losses"],
            },
            "this_year": {
                "net_pnl": year["net_pnl"], "label": year["label"],
                "wins": year["wins"], "losses": year["losses"],
            },
            "timezone":    "America/New_York",
            "generated_at": now_local.isoformat(),
        }

    def get_margin_status(self) -> dict:
        """
        Margin committed to currently OPEN positions, analogous to a
        broker's 'margin used' readout on a paper trading account.
        Uses each open trade's risk_dollars (capital allocated) as its
        margin footprint since this is a fixed-R paper model rather than
        a live-priced margin account.
        """
        # A PARTIAL trade has already scaled half its size out at TP1, so
        # only half its original risk_dollars is still committed as margin
        # for the runner leg.
        row = self.conn.execute(
            "SELECT COALESCE(SUM(CASE WHEN status='PARTIAL' THEN risk_dollars / 2.0 ELSE risk_dollars END), 0) as used, "
            "COUNT(*) as n "
            "FROM paper_trades WHERE status IN ('OPEN', 'PARTIAL')"
        ).fetchone()
        # Current equity (starting balance + realized P&L), not the static
        # starting-balance constant — so the dashboard's margin card actually
        # reflects accumulated profit/loss instead of always showing day one.
        equity    = get_current_equity(DB_PATH)
        used      = round(row["used"] or 0.0, 2)
        available = round(max(equity - used, 0.0), 2)
        used_pct  = round((used / equity) * 100, 2) if equity else 0.0
        return {
            "account_size":   equity,
            "margin_used":    used,
            "margin_available": available,
            "margin_used_pct": used_pct,
            "open_positions": row["n"] or 0,
        }

    def close(self):
        self.conn.close()
