"""
scanner.py
----------
Live scanner for the one strategy the bot trades: noise_momentum on NQ.

At every half-hour mark from 10:00 to 15:30 ET (weekdays) it pulls 60 days of
5-minute NQ=F candles from yfinance, waits until the candle ending at the mark
is in, runs noise_strategy.detect_noise_momentum(), and POSTs any signal to
main.py's /webhook — the same path a TradingView alert would take.

Run standalone (one check at the most recent mark):  python scanner.py
Imported:  from scanner import start_scanner  (main.py starts it)
"""

import asyncio
import logging
import os
from datetime import datetime, time, timedelta

import httpx
import pandas as pd
import yfinance as yf

from levels import SYMBOL_MAP
from noise_strategy import NOISE_CONFIG, STRATEGY_NAME, _t, detect_noise_momentum
from tjr_strategy import ET, to_et

logger = logging.getLogger(__name__)

WEBHOOK_URL    = os.getenv("SCANNER_WEBHOOK_URL", "http://localhost:8000/webhook")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "hayden_private_key")
DATA_DELAY_SEC = 30          # first look 30s after the half hour
DATA_WAIT_MAX  = 15 * 60     # Yahoo delays CME futures ~10 min: keep retrying up to 15 min after the mark
DATA_RETRY_SEC = 30


def _now() -> datetime:
    return datetime.now(ET)


def fetch_5m(symbol: str, period: str = "60d") -> pd.DataFrame | None:
    """5-minute candles for a symbol, ET index, lower-case OHLCV columns."""
    try:
        df = yf.download(SYMBOL_MAP.get(symbol, symbol), period=period, interval="5m",
                         progress=False, auto_adjust=False, prepost=True)
        if df is None or df.empty:
            return None
        return to_et(df)[["open", "high", "low", "close", "volume"]].dropna(subset=["open", "high", "low", "close"])
    except Exception as e:
        logger.error(f"[scanner] fetch_5m {symbol} failed: {e}")
        return None


def marks_for(day) -> list[datetime]:
    first, last = _t(NOISE_CONFIG["first_mark"]), _t(NOISE_CONFIG["last_mark"])
    out, t = [], datetime.combine(day, first, tzinfo=ET)
    while t.time() <= last:
        out.append(t)
        t += timedelta(minutes=30)
    return out


def next_mark(now: datetime) -> datetime:
    day = now.date()
    for _ in range(8):
        if day.weekday() < 5:
            for m in marks_for(day):
                if m > now:
                    return m
        day += timedelta(days=1)
    raise RuntimeError("no upcoming mark found")


async def scan_mark(mark: datetime) -> int:
    """Check every enabled symbol at one half-hour mark. Returns signals sent."""
    sent = 0
    for symbol in NOISE_CONFIG["symbols"]:
        df, have = None, False
        deadline = mark + timedelta(seconds=DATA_WAIT_MAX)
        while True:
            df = await asyncio.to_thread(fetch_5m, symbol)
            have = df is not None and (df.index + pd.Timedelta(minutes=5) == pd.Timestamp(mark)).any()
            if have or _now() >= deadline:
                break
            await asyncio.sleep(DATA_RETRY_SEC)
        if df is None:
            logger.warning(f"[scanner] {symbol} {mark:%H:%M}: no data, skipped")
            continue
        if not have:
            last = df.index[-1] + pd.Timedelta(minutes=5)
            logger.warning(f"[scanner] {symbol} {mark:%H:%M}: candle ending at the mark never arrived "
                           f"(latest data ends {last:%H:%M} ET) — skipped")
            continue
        lag = (_now() - mark).total_seconds() / 60
        logger.info(f"[scanner] {symbol} {mark:%H:%M}: data in after {lag:.1f} min")

        sig, reason = detect_noise_momentum(df, mark, symbol=symbol)
        if not sig:
            logger.info(f"[scanner] {symbol} {mark:%H:%M} {STRATEGY_NAME}: {reason}")
            continue

        logger.info(f"[scanner] SIGNAL {symbol} {sig['direction'].upper()} {STRATEGY_NAME} @ {sig['price']} "
                    f"stop {sig['stop']} (band {sig['lower']}-{sig['upper']}, vwap {sig['vwap']})")
        payload = {**sig, "action": "buy" if sig["direction"] == "long" else "sell",
                   "source": "scanner", "secret": WEBHOOK_SECRET}
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                resp = await client.post(WEBHOOK_URL, json=payload)
            logger.info(f"[scanner] webhook -> {resp.status_code} {resp.text[:200]}")
            sent += resp.status_code == 200
        except Exception as e:
            logger.error(f"[scanner] webhook error: {e}")
    return sent


async def start_scanner():
    logger.info(f"[scanner] starting | strategy={STRATEGY_NAME} | symbols={','.join(NOISE_CONFIG['symbols'])} "
                f"| marks {NOISE_CONFIG['first_mark']}-{NOISE_CONFIG['last_mark']} ET every 30 min")
    while True:
        try:
            now = datetime.now(ET)
            mark = next_mark(now)
            wake = mark + timedelta(seconds=DATA_DELAY_SEC)
            await asyncio.sleep(max(0.0, (wake - datetime.now(ET)).total_seconds()))
            await scan_mark(mark)
        except Exception as e:
            logger.error(f"[scanner] loop error: {e}")
            await asyncio.sleep(60)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    now = datetime.now(ET)
    past = [m for m in marks_for(now.date()) if m <= now]
    if not past:
        print("No half-hour mark yet today (first is 10:00 ET).")
    else:
        asyncio.run(scan_mark(past[-1]))
