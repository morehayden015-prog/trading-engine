"""
test_webhook.py — send one fake noise_momentum signal to a running bot.

    uvicorn main:app --port 8000          (in one window)
    python test_webhook.py                (in another)
    python test_webhook.py --url https://<your-railway-app>/webhook

The price/stop below are placeholders; the bot opens a PAPER trade at that price.
Sends WEBHOOK_SECRET from your environment/.env (default matches main.py).
"""
import argparse
import json
import os
import urllib.request

from dotenv import load_dotenv

load_dotenv()

ap = argparse.ArgumentParser()
ap.add_argument("--url", default="http://localhost:8000/webhook")
ap.add_argument("--price", type=float, default=21500.00)
ap.add_argument("--direction", default="long", choices=["long", "short"])
ap.add_argument("--strategy", default="noise_momentum")
ap.add_argument("--symbol", default="NQ")
a = ap.parse_args()

stop = a.price - 40 if a.direction == "long" else a.price + 40
payload = {
    "secret": os.getenv("WEBHOOK_SECRET", "hayden_private_key"),
    "strategy": a.strategy,
    "symbol": a.symbol,
    "direction": a.direction,
    "price": a.price,
    "stop": stop,
    "upper": a.price - 20, "lower": a.price - 120, "vwap": a.price - 25,
    "source": "test_webhook.py",
}
req = urllib.request.Request(a.url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
with urllib.request.urlopen(req, timeout=30) as resp:
    print(resp.status, json.dumps(json.loads(resp.read()), indent=2))
