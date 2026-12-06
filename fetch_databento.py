"""
fetch_databento.py — download NQ and ES futures history from Databento for backtest.py.

Run on your own PC (your API key never leaves it):

    pip install databento
    $env:DATABENTO_API_KEY = "db-..."          # PowerShell; key is on databento.com -> API Keys
    python fetch_databento.py --days 365

Saves data_1y/NQ.csv, data_1y/ES.csv (5-minute candles) and data_1y_1m/NQ.csv,
data_1y_1m/ES.csv (1-minute candles), the format backtest.py reads:
    python backtest.py --data-dir data_1y        (5m entries)
    python backtest.py --data-dir data_1y_1m     (1m entries)

Details:
  * Dataset GLBX.MDP3 (CME Globex), schema ohlcv-1m, resampled to 5m here.
  * Symbols NQ.v.0 / ES.v.0 = continuous front month, rolling to the next
    contract when its volume takes over (the same idea as NQ1! on TradingView).
    Prices are NOT back-adjusted, so there is a small price jump on roll days.
  * Shows the cost first and asks before spending anything over $5 of credit.
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timedelta, timezone

import pandas as pd

SYMBOLS = {"NQ": "NQ.v.0", "ES": "ES.v.0"}
DATASET = "GLBX.MDP3"
SCHEMA = "ohlcv-1m"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=365)
    ap.add_argument("--out", default="data_1y")
    ap.add_argument("--yes", action="store_true", help="don't ask before downloading")
    a = ap.parse_args()

    try:
        import databento as db
    except ImportError:
        sys.exit("Run:  pip install databento")
    key = os.getenv("DATABENTO_API_KEY")
    if not key:
        sys.exit('Set your key first (PowerShell):  $env:DATABENTO_API_KEY = "db-..."')
    client = db.Historical(key)

    end = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
    start = end - timedelta(days=a.days)
    q = dict(dataset=DATASET, symbols=list(SYMBOLS.values()), stype_in="continuous",
             schema=SCHEMA, start=start.isoformat(), end=end.isoformat())

    cost = client.metadata.get_cost(**q)
    print(f"Request: {', '.join(SYMBOLS.values())} {SCHEMA} {start:%Y-%m-%d} -> {end:%Y-%m-%d}")
    print(f"Cost: ${cost:.2f} of your Databento credit")
    if cost > 5 and not a.yes:
        if input("Continue? [y/N] ").strip().lower() != "y":
            sys.exit("Cancelled — nothing downloaded.")

    print("Downloading...")
    df = client.timeseries.get_range(**q).to_df()
    if df.empty:
        sys.exit("Databento returned no rows.")

    os.makedirs(a.out, exist_ok=True)
    for name, sym in SYMBOLS.items():
        m = df[df["symbol"] == sym][["open", "high", "low", "close", "volume"]].astype(float)
        m.index = pd.DatetimeIndex(m.index)
        if m.index.tz is None:
            m.index = m.index.tz_localize("UTC")
        five = m.resample("5min", label="left", closed="left").agg(
            {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna()
        five.index = five.index.tz_convert("America/New_York")
        path = os.path.join(a.out, f"{name}.csv")
        five.rename_axis("datetime").to_csv(path)
        print(f"{name}: {len(five):,} five-minute candles {five.index[0]:%Y-%m-%d} -> {five.index[-1]:%Y-%m-%d}  -> {path}")
        out1 = a.out + "_1m"
        os.makedirs(out1, exist_ok=True)
        one = m.copy()
        one.index = one.index.tz_convert("America/New_York")
        p1 = os.path.join(out1, f"{name}.csv")
        one.rename_axis("datetime").to_csv(p1)
        print(f"{name}: {len(one):,} one-minute candles  -> {p1}")
    print("\nDone. Next:  python backtest.py --data-dir " + a.out)


if __name__ == "__main__":
    main()
