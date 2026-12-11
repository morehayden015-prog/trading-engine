"""
main.py — Hayden Multi-Market Trading Bot
Webhook server entry point for XAUUSD, ES, NQ, CL, EURUSD, GBPUSD, USDJPY, AUDUSD
MODE=paper | PHASE=2
"""
import os
import json
import time
import asyncio
import logging
import hmac
import hashlib
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse, HTMLResponse, RedirectResponse, FileResponse
from dotenv import load_dotenv
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

from alerts import send_trade_alert
from paper_executor import PaperExecutor, DB_PATH as PAPER_DB_PATH
import migrations
from db_backup import daily_backup_loop, list_backups, resolve_backup, restore_if_requested
from news_checker import is_news_blackout
from scanner import start_scanner
from noise_strategy import NOISE_CONFIG, STRATEGY_NAME
import shadow_options
import clips
import clips_page
# trade_monitor_agent_loop is the single owner of trade closing: it covers all
# 8 traded symbols and handles BE-moves and partial TP1 exits. auto_labeler.py
# used to duplicate that job for XAUUSD/ES/NQ/CL with different TP/SL logic and
# no coordination; it was left un-started to stop the two racing, and has now
# been deleted so it can't be switched back on by accident.
from market_hours import is_market_open
from trade_monitor_agent import trade_monitor_agent_loop
from dedupe_lib import (
    backup_db as dupe_backup_db,
    find_duplicate_groups,
    delete_duplicates,
    build_preview,
)

load_dotenv()

LOG_DIR = "logs"
os.makedirs(LOG_DIR, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.FileHandler(f"{LOG_DIR}/bot.log"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger(__name__)

MODE            = os.getenv("MODE", "paper").lower()
PHASE           = int(os.getenv("PHASE", "2"))
# The bot trades one strategy on one market. Anything else sent to /webhook is rejected.
ALLOWED_SYMBOLS    = set(NOISE_CONFIG["symbols"])
ALLOWED_STRATEGIES = {STRATEGY_NAME}
MAX_CONCURRENT     = int(NOISE_CONFIG["max_open_trades"])
# Dashboard colours: wins are white, losses are black with a white glow.
WIN_CLR  = "#FFFFFF"
LOSS_CLR = "#000;text-shadow:0 0 1px #fff,0 0 1px #fff,0 0 2px #fff,0 0 3px rgba(255,255,255,.85),0 0 10px rgba(255,255,255,.4)"
NO_CIRCUIT_BREAKER = {"status": "green", "reason": "fee_tracker circuit breaker removed; daily limits enforced in /webhook"}
WEBHOOK_SECRET  = os.getenv("WEBHOOK_SECRET", "hayden_private_key")
ADMIN_SECRET    = os.getenv("ADMIN_SECRET", "")

# ── Webhook dedupe (TradingView sometimes double-fires the same alert) ──
DEDUPE_WINDOW_SECONDS = 10
_recent_signals: dict = {}   # fingerprint -> unix timestamp of last accepted signal

# Guards the "check MAX_CONCURRENT, then open_trade" sequence below so two
# webhook requests arriving close together (TradingView bursts, or the
# scanner + a manual alert overlapping) can't both pass the count check
# before either has inserted its row and end up opening more than
# MAX_CONCURRENT positions.
_open_trade_lock = asyncio.Lock()


def _signal_fingerprint(symbol: str, strategy: str, direction: str, price: float) -> str:
    return f"{symbol}|{strategy}|{direction}|{price}"


def _is_duplicate_signal(fingerprint: str) -> bool:
    """
    Returns True (and does NOT register the signal) if a signal with this
    fingerprint was already accepted within DEDUPE_WINDOW_SECONDS. Otherwise
    registers the fingerprint and returns False. Cleans out stale entries
    on every call so the dict never grows unbounded.
    """
    now = time.time()
    stale = [fp for fp, ts in _recent_signals.items() if now - ts > DEDUPE_WINDOW_SECONDS]
    for fp in stale:
        del _recent_signals[fp]

    if fingerprint in _recent_signals:
        return True

    _recent_signals[fingerprint] = now
    return False


def _check_admin_auth(request: Request):
    token = request.headers.get("X-Admin-Token", "")
    if not ADMIN_SECRET or token != ADMIN_SECRET:
        raise HTTPException(status_code=401, detail="Unauthorized")

# ── Dashboard passcode auth ──
# No fallback: the old hardcoded passcode sat in a public repo, so if the env
# var is missing (or still set to that leaked value) the dashboard refuses to
# load rather than quietly accepting it.
_LEAKED_PASSCODE_SHA256 = "07c903ce633842c12f7430406521a6d57fd72de978b2c667a5bf8ec2cc7f9a9c"

def _resolve_passcode(value: str) -> tuple:
    """Returns (passcode, problem). passcode is "" whenever the dashboard must stay shut."""
    value = (value or "").strip()
    if not value:
        return "", "DASHBOARD_PASSCODE is not set."
    if hashlib.sha256(value.encode()).hexdigest() == _LEAKED_PASSCODE_SHA256:
        return "", "DASHBOARD_PASSCODE is still the old leaked value. Choose a new one."
    return value, ""


DASHBOARD_PASSCODE, _PASSCODE_PROBLEM = _resolve_passcode(os.getenv("DASHBOARD_PASSCODE", ""))

# Session-cookie signing key. The old default was also public, which let anyone
# forge a logged-in cookie. If unset, use a random per-process key instead
# (logins then simply expire on each redeploy).
DASHBOARD_SECRET_KEY = os.getenv("DASHBOARD_SECRET_KEY", "").strip()
_SECRET_KEY_IS_EPHEMERAL = DASHBOARD_SECRET_KEY in ("", "bot-secret-key")
if _SECRET_KEY_IS_EPHEMERAL:
    DASHBOARD_SECRET_KEY = secrets.token_hex(32)
SESSION_COOKIE_NAME  = "dashboard_session"
SESSION_MAX_AGE      = 60 * 60 * 24 * 7  # 7 days
_serializer = URLSafeTimedSerializer(DASHBOARD_SECRET_KEY)


def _make_session_token() -> str:
    return _serializer.dumps({"auth": True})


def _dashboard_disabled_response() -> HTMLResponse:
    return HTMLResponse(
        status_code=503,
        content=(
            "<html><body style='background:#0a0a0a;color:#ddd;font-family:monospace;padding:40px'>"
            "<h2>DASHBOARD DISABLED</h2>"
            f"<p>{_PASSCODE_PROBLEM}</p>"
            "<p>Set a new DASHBOARD_PASSCODE in Railway &rarr; service &rarr; Variables, then redeploy.</p>"
            "</body></html>"
        ),
    )


def _has_valid_session(request: Request) -> bool:
    if not DASHBOARD_PASSCODE:
        return False
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return False
    try:
        data = _serializer.loads(token, max_age=SESSION_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return False
    return bool(data.get("auth"))


LOGIN_PAGE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SNUTS // LOGIN</title>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Syncopate:wght@400;700&family=Chakra+Petch:wght@400;500;600;700&family=Space+Mono:wght@400;700&display=swap">
<style>
* {{ box-sizing:border-box; margin:0; padding:0; }}
body {{
  background:#050505; color:#E6E6E6; font-family:'Space Mono',monospace;
  min-height:100vh; display:flex; align-items:center; justify-content:center;
}}
.login-box {{
  background:#0D0D0D; border:1px solid rgba(200,203,209,0.35);
  padding:40px 36px; width:100%; max-width:340px; text-align:center;
}}
.login-title {{
  font-family:'Syncopate',sans-serif; font-weight:700; font-size:1.3rem; letter-spacing:8px; color:#fff; margin-bottom:6px;
  text-shadow:0 0 20px rgba(200,203,209,0.7);
}}
.login-sub {{
  font-size:.65rem; letter-spacing:2px; color:#C9CDD3; margin-bottom:28px;
}}
input[type="password"] {{
  width:100%; background:#161616; border:1px solid rgba(200,203,209,0.4);
  color:#E6E6E6; font-family:'Space Mono',monospace; font-size:1.1rem;
  letter-spacing:6px; text-align:center; padding:12px; margin-bottom:18px;
  outline:none;
}}
input[type="password"]:focus {{ border-color:#C9CDD3; box-shadow:0 0 10px rgba(200,203,209,0.4); }}
button {{
  width:100%; background:#C9CDD3; color:#050505; border:none; padding:12px;
  font-family:'Syncopate',sans-serif; font-size:.72rem; letter-spacing:3px;
  font-weight:bold; cursor:pointer;
}}
button:hover {{ background:#BFC3CA; }}
.error {{ color:#E0464E; font-size:.7rem; letter-spacing:1px; margin-bottom:16px; }}
</style>
</head>
<body>
<div class="login-box">
  <div class="login-title">SNUTS</div>
  <div class="login-sub">ENTER PASSCODE</div>
  {error_html}
  <form method="post" action="/login">
    <input type="password" name="passcode" autofocus autocomplete="off">
    <button type="submit">UNLOCK</button>
  </form>
</div>
</body>
</html>"""


# Backup + baseline + pending migrations run here, before anything below
# opens the DB. Raises (and aborts startup) if history would be altered.
restore_if_requested(PAPER_DB_PATH)   # only acts if RESTORE_FROM is set (see docs/BACKUP_RESTORE.md)
MIGRATION_REPORT = migrations.run_migrations(PAPER_DB_PATH)

executor = PaperExecutor()


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info(
        f"Starting Hayden Bot | MODE={MODE.upper()} | PHASE={PHASE} "
        f"| strategy={STRATEGY_NAME} | symbols={sorted(ALLOWED_SYMBOLS)} | Port=8000"
    )
    if _SECRET_KEY_IS_EPHEMERAL:
        log.warning(
            "DASHBOARD_SECRET_KEY is not set — using a random key for this process. "
            "Dashboard logins will reset on every redeploy until you set it."
        )
    if _PASSCODE_PROBLEM:
        log.error(f"Dashboard is DISABLED: {_PASSCODE_PROBLEM}")
    log.info(
        f"DB migrations | applied_now={MIGRATION_REPORT['applied_now']} "
        f"| backup={MIGRATION_REPORT['backup']} "
        f"| closed_trades={MIGRATION_REPORT['after']['closed_trades']} "
        f"| net_pnl={MIGRATION_REPORT['after']['net_pnl']}"
    )
    asyncio.create_task(trade_monitor_agent_loop())
    asyncio.create_task(start_scanner())
    asyncio.create_task(daily_backup_loop())
    # trade_monitor_agent_loop (started above) is the sole owner of closing.
    yield
    executor.close()
    log.info("Bot shutdown complete.")


app = FastAPI(lifespan=lifespan)


@app.post("/webhook")
async def webhook(request: Request):
    """Signals from scanner.py (or a manual alert). Only noise_momentum on NQ is accepted.
    Checks: secret, strategy/symbol, price + stop sanity, duplicate, market hours,
    news blackout, max 1 open trade, daily trade/loss limits -> paper trade."""
    body = await request.body()
    try:
        signal = json.loads(body)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    if signal.get("secret") != WEBHOOK_SECRET:
        log.warning("Webhook rejected: invalid secret")
        raise HTTPException(status_code=401, detail="Unauthorized")

    symbol    = str(signal.get("symbol", "")).upper()
    strategy  = str(signal.get("strategy", "")).lower()
    direction = str(signal.get("direction", signal.get("action", ""))).lower()
    direction = {"long": "buy", "short": "sell"}.get(direction, direction)

    if strategy not in ALLOWED_STRATEGIES or symbol not in ALLOWED_SYMBOLS:
        log.warning(f"WEBHOOK REJECTED: strategy={strategy!r} symbol={symbol!r} — this bot only trades "
                    f"{sorted(ALLOWED_STRATEGIES)} on {sorted(ALLOWED_SYMBOLS)}")
        return JSONResponse({"status": "rejected",
                             "reason": f"only {STRATEGY_NAME} on {','.join(sorted(ALLOWED_SYMBOLS))} is accepted"})
    if direction not in ("buy", "sell"):
        log.warning(f"WEBHOOK REJECTED: bad direction {direction!r}")
        return JSONResponse({"status": "rejected", "reason": "direction must be buy/sell (or long/short)"})

    try:
        price = float(signal.get("price", 0))
        stop  = float(signal.get("stop", 0))
    except (TypeError, ValueError):
        price, stop = 0.0, 0.0
    if price <= 0:
        log.warning(f"Webhook rejected: invalid/missing price for {symbol} ({signal.get('price')!r})")
        return JSONResponse({"status": "ignored", "reason": "invalid or missing price"})
    if stop <= 0 or (direction == "buy" and stop >= price) or (direction == "sell" and stop <= price):
        log.warning(f"Webhook rejected: stop {signal.get('stop')!r} is not on the losing side of {price}")
        return JSONResponse({"status": "ignored", "reason": "invalid or missing stop"})

    fingerprint = _signal_fingerprint(symbol, strategy, direction, price)
    if _is_duplicate_signal(fingerprint):
        log.warning(f"DUPLICATE SIGNAL REJECTED: {symbol} {direction} {strategy} @ {price}")
        return JSONResponse({"status": "duplicate_ignored"})

    if not is_market_open():
        return JSONResponse({"status": "ignored", "reason": "weekend — markets closed"})

    # is_news_blackout() can block up to 8s on a cache miss — keep it off the event loop.
    if await asyncio.to_thread(is_news_blackout, symbol):
        log.info(f"Trade blocked for {symbol}: news blackout active")
        return JSONResponse({"status": "ignored", "reason": "news blackout"})

    day = executor.get_strategy_day_counts(strategy)
    if day["losses"] >= NOISE_CONFIG["max_losses_per_day"]:
        log.info(f"Trade blocked: {day['losses']} losses today (limit {NOISE_CONFIG['max_losses_per_day']})")
        return JSONResponse({"status": "ignored", "reason": "daily loss limit reached"})
    if day["trades"] >= NOISE_CONFIG["max_trades_per_day"]:
        log.info(f"Trade blocked: {day['trades']} trades today (limit {NOISE_CONFIG['max_trades_per_day']})")
        return JSONResponse({"status": "ignored", "reason": "daily trade limit reached"})

    async with _open_trade_lock:
        if executor.get_open_count() >= MAX_CONCURRENT:
            log.info(f"Trade blocked: {executor.get_open_count()}/{MAX_CONCURRENT} positions open")
            return JSONResponse({"status": "ignored", "reason": f"max open trades ({MAX_CONCURRENT}) reached"})
        reasoning = (f"{STRATEGY_NAME}: close {price} beyond the noise band "
                     f"({signal.get('lower')}–{signal.get('upper')}) and VWAP {signal.get('vwap')}. "
                     f"Stop {stop}, trails every half hour, flat at 16:00 ET.")
        try:
            trade = executor.open_trade(symbol=symbol, direction=direction, price=price, strategy=strategy,
                                        score=0.0, ai_reasoning=reasoning, timeframe="5m", stop=stop)
        except Exception as e:
            log.error(f"Trade execution failed: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    try:
        await send_trade_alert(
            trade=trade,
            score={"total": 0.0, "session_name": "NY RTH"},
            ai_result={"confidence": 0.0, "regime": "rule-based", "reasoning": reasoning,
                       "key_risk": "No AI scoring — rules only. Stop trails at each half hour; flat at 16:00 ET."},
        )
    except Exception as e:
        log.error(f"Discord alert failed: {e}")
    log.info(f"Trade opened: {trade}")
    # QQQ options shadow: records what the matching option would have done. Never trades,
    # runs in the background so a slow/failed quote can't delay or block the futures trade.
    asyncio.create_task(asyncio.to_thread(shadow_options.open_shadow, trade))
    return JSONResponse({"status": "executed", "trade": trade})


@app.post("/outcome")
async def outcome(request: Request):
    """Label a trade WIN / LOSS / BE after the fact."""
    body = await request.body()
    try:
        data = json.loads(body)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    trade_id = data.get("trade_id")
    result   = data.get("result", "").upper()
    pnl      = float(data.get("pnl", 0))

    if not trade_id or result not in ("WIN", "LOSS", "BE"):
        raise HTTPException(status_code=400, detail="trade_id and result (WIN/LOSS/BE) required")

    try:
        executor.close_trade(trade_id=trade_id, result=result,
                             exit_price=float(data["exit_price"]) if data.get("exit_price") is not None else None)
        return JSONResponse({"status": "labelled", "trade_id": trade_id, "result": result})
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/health")
async def health():
    cb = NO_CIRCUIT_BREAKER
    return JSONResponse({
        "status":          "ok",
        "strategy":        STRATEGY_NAME,
        "symbols":         sorted(ALLOWED_SYMBOLS),
        "mode":            MODE,
        "phase":           PHASE,
        "open_trades":     executor.get_open_count(),
        "circuit_breaker": cb["status"],
        "cb_reason":       cb["reason"],
        "market_open":     is_market_open(),
        "db_path":         PAPER_DB_PATH,
        "db_dir_is_mount": os.path.ismount(os.path.dirname(os.path.abspath(PAPER_DB_PATH))),
        "migrations":      len(MIGRATION_REPORT["already_applied"]) + len(MIGRATION_REPORT["applied_now"]),
        "dashboard":       "disabled" if _PASSCODE_PROBLEM else "enabled",
    })


@app.get("/shadow-options")
async def shadow_options_endpoint():
    """QQQ options shadow results (record only), next to each futures trade's P&L."""
    return JSONResponse(await asyncio.to_thread(shadow_options.summary))


# ── Vault Clips tracker (TikTok clipping side hustle; separate from trading) ──
def _clips_authed(request: Request) -> bool:
    token = request.headers.get("X-Admin-Token", "")
    if ADMIN_SECRET and token and hmac.compare_digest(token.encode(), ADMIN_SECRET.encode()):
        return True
    return bool(DASHBOARD_PASSCODE) and _has_valid_session(request)


@app.post("/clips/report")
async def clips_report(request: Request):
    """The clipping bot posts what it found. Needs a dashboard login or X-Admin-Token.
    JSON-only, so a plain cross-site form can't post here with the session cookie."""
    if not _clips_authed(request):
        raise HTTPException(status_code=401, detail="Unauthorized")
    if "application/json" not in request.headers.get("content-type", ""):
        raise HTTPException(status_code=415, detail="Send JSON")
    payload = await request.json()
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Expected a JSON object")
    return JSONResponse(await asyncio.to_thread(clips.record_report, payload))


@app.get("/clips/data")
async def clips_data(request: Request):
    if not _clips_authed(request):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return JSONResponse(await asyncio.to_thread(clips.summary))


@app.get("/clips")
async def clips_dashboard(request: Request):
    if not DASHBOARD_PASSCODE:
        return _dashboard_disabled_response()
    if not _has_valid_session(request):
        return RedirectResponse(url="/login", status_code=303)
    try:
        data = await asyncio.to_thread(clips.summary)
    except Exception as e:
        log.warning(f"clips summary failed: {e}")
        data = {"totals": {"posts_live": 0, "queued": 0, "views": 0, "submitted": 0, "est_earned": 0.0,
                           "paid": 0.0, "followers": None, "last_report": None},
                "clips": [], "snapshots": [], "log": [{"ts": None, "msg": f"Clips data unavailable: {str(e)[:80]}"}]}
    return HTMLResponse(content=clips_page.render(data))


@app.get("/trades")
async def trades():
    return JSONResponse(executor.get_open_trades())


@app.get("/stats")
async def stats():
    """
    Session-level stats plus TODAY / THIS WEEK / THIS MONTH performance
    (day boundaries computed in America/New_York — the account's trading timezone).
    """
    try:
        session_stats = executor.get_session_stats()
        performance   = executor.get_performance_summary()
        return JSONResponse({**session_stats, **performance})
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/chat")
async def chat(request: Request):
    """The dashboard's chat box used the Claude API; that was removed with the AI layer."""
    if not _has_valid_session(request):
        raise HTTPException(status_code=401, detail="Not authenticated")
    return JSONResponse({"reply": "Chat was removed along with the AI layer — the bot no longer calls the Anthropic API."})


# ── Admin: live-DB duplicate trade cleanup ──
# Protected by ADMIN_SECRET env var, sent as the X-Admin-Token header.
# Runs the same backup + preview + confirm flow as cleanup_dupes.py, but
# in-process so it operates on the actual Railway persistent volume DB.

@app.post("/admin/cleanup-dupes/preview")
async def admin_cleanup_preview(request: Request):
    """Step 1: backs up trades.db and returns a preview of duplicates. Deletes nothing."""
    _check_admin_auth(request)
    backup_path = dupe_backup_db()
    groups  = find_duplicate_groups()
    preview = build_preview(groups)
    total_pnl_at_risk = round(sum((p["pnl"] or 0) for p in preview), 2)
    log.info(f"Admin cleanup preview: {len(preview)} duplicate trade(s) found | backup={backup_path}")
    return JSONResponse({
        "status":             "preview",
        "backup_path":        backup_path,
        "duplicate_count":    len(preview),
        "trades_to_delete":   preview,
        "total_pnl_at_risk":  total_pnl_at_risk,
        "next_step":          'POST /admin/cleanup-dupes/confirm with body {"confirm": "DELETE"} to proceed',
    })


@app.post("/admin/cleanup-dupes/confirm")
async def admin_cleanup_confirm(request: Request):
    """Step 2: actually deletes the duplicates found by /preview. Requires {"confirm": "DELETE"}."""
    _check_admin_auth(request)
    body = await request.body()
    try:
        data = json.loads(body) if body else {}
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    if data.get("confirm") != "DELETE":
        raise HTTPException(status_code=400, detail='Must include {"confirm": "DELETE"} in the request body')

    groups  = find_duplicate_groups()
    preview = build_preview(groups)
    if not preview:
        return JSONResponse({"status": "no_duplicates_found"})

    trade_ids = [p["trade_id"] for p in preview]
    total_pnl_removed = delete_duplicates(trade_ids)
    log.warning(
        f"ADMIN CLEANUP: deleted {len(trade_ids)} duplicate trade(s) | "
        f"P&L removed={total_pnl_removed:+.2f}"
    )

    strategy_summary = {"skipped": "strategy auto-management removed (single strategy bot)"}

    return JSONResponse({
        "status":             "deleted",
        "deleted_count":      len(trade_ids),
        "total_pnl_removed":  total_pnl_removed,
        "strategy_refresh":   strategy_summary,
    })


@app.get("/admin/download-backup")
async def admin_download_backup(request: Request, path: str):
    """Retrieve a trades_backup_*.db file created by the cleanup endpoints above."""
    _check_admin_auth(request)
    backup_dir = os.path.dirname(os.getenv("DB_PATH", "trades.db")) or "."
    filename = os.path.basename(path)
    if not filename.startswith("trades_backup_") or not filename.endswith(".db"):
        raise HTTPException(status_code=400, detail="Invalid backup filename")
    full_path = os.path.join(backup_dir, filename)
    if not os.path.exists(full_path):
        raise HTTPException(status_code=404, detail="Backup not found")
    return FileResponse(full_path, filename=filename, media_type="application/octet-stream")


# ── Admin: DB status, baselines and backups (read-only) ──
# Protected by ADMIN_SECRET env var, sent as the X-Admin-Token header.

@app.get("/admin/db-status")
async def admin_db_status(request: Request):
    """DB path / volume / migrations / current baseline / stored-baseline check / backups."""
    _check_admin_auth(request)
    st = migrations.status(PAPER_DB_PATH)
    checks = migrations.verify_stored_baselines(PAPER_DB_PATH)
    return JSONResponse({
        **st,
        "last_startup": {
            "applied_now": MIGRATION_REPORT["applied_now"],
            "backup":      MIGRATION_REPORT["backup"],
            "before":      MIGRATION_REPORT["before"],
            "after":       MIGRATION_REPORT["after"],
        },
        "history_intact":   all(c["ok"] for c in checks),
        "baseline_checks":  checks[-20:],
        "backups":          list_backups(PAPER_DB_PATH),
    })


@app.get("/admin/backups/{name}")
async def admin_download_any_backup(request: Request, name: str):
    """Download a daily / pre-migration / pre-dedupe backup listed by /admin/db-status."""
    _check_admin_auth(request)
    full_path = resolve_backup(name, PAPER_DB_PATH)
    if not full_path:
        raise HTTPException(status_code=404, detail="Backup not found")
    return FileResponse(full_path, filename=os.path.basename(full_path), media_type="application/octet-stream")


# ── Admin: read-only per-strategy/symbol performance breakdown ──
# Protected by ADMIN_SECRET env var, sent as the {secret} path segment.
# Read-only: never writes to the DB. Mirrors the day-boundary convention
# /stats uses (exit_time compared in America/New_York) so the two agree.

_STRATEGY_BREAKDOWN_TZ = ZoneInfo("America/New_York")


def _compute_strategy_breakdown(days: int | None = 1) -> dict:
    """
    Read-only per-strategy + per-symbol performance breakdown over the
    trailing `days` days (default 1 = today only, in America/New_York —
    the same trading-day boundary /stats uses). Pass days=None for
    all-time (no lower bound). Only CLOSED trades are counted; open
    positions are excluded.

    Also returns `by_strategy`: the same trades rolled up per strategy
    only (summed across every symbol it trades), since "how is strategy X
    doing overall" is a different question than "how is strategy X doing
    on symbol Y" — the per-(strategy,symbol) `breakdown` list answers the
    latter but silently fragments the former across N rows.

    Shared by GET /admin/strategy-breakdown/{secret} (raw JSON, secret-gated)
    and the /dashboard page (rendered server-side for an already-authenticated
    session, so it never needs the admin secret client-side).
    """
    db_path = os.getenv("DB_PATH", "trades.db")
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    # Detect whether an R-multiple column exists on this DB before
    # selecting it — schemas can drift between environments and this
    # endpoint must not hard-fail if the column is absent.
    cols = {row[1] for row in conn.execute("PRAGMA table_info(paper_trades)").fetchall()}
    r_col = "rr" if "rr" in cols else None

    select_cols = "strategy, symbol, result, pnl, exit_time"
    if r_col:
        select_cols += f", {r_col}"

    rows = conn.execute(
        f"SELECT {select_cols} FROM paper_trades "
        f"WHERE status='CLOSED' AND exit_time IS NOT NULL"
    ).fetchall()
    conn.close()

    now_local   = datetime.now(timezone.utc).astimezone(_STRATEGY_BREAKDOWN_TZ)
    today_start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    since       = None if days is None else today_start - timedelta(days=max(days, 1) - 1)

    def _parse_exit_time(ts: str) -> datetime:
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(_STRATEGY_BREAKDOWN_TZ)

    matched = rows if since is None else [r for r in rows if _parse_exit_time(r["exit_time"]) >= since]

    groups = {}
    strategy_groups = {}
    for r in matched:
        key = (r["strategy"] or "UNKNOWN", r["symbol"] or "UNKNOWN")
        g = groups.setdefault(key, {"trades": 0, "wins": 0, "losses": 0, "net_pnl": 0.0, "r_values": []})
        sg = strategy_groups.setdefault(r["strategy"] or "UNKNOWN", {"trades": 0, "wins": 0, "losses": 0, "net_pnl": 0.0, "r_values": []})
        g["trades"] += 1
        sg["trades"] += 1
        if r["result"] == "WIN":
            g["wins"] += 1
            sg["wins"] += 1
        elif r["result"] == "LOSS":
            g["losses"] += 1
            sg["losses"] += 1
        g["net_pnl"] += r["pnl"] or 0
        sg["net_pnl"] += r["pnl"] or 0
        if r_col:
            r_val = r[r_col]
            if r_val is not None:
                g["r_values"].append(r_val)
                sg["r_values"].append(r_val)

    def _build_entry(g: dict, strategy: str = None, symbol: str = None) -> dict:
        trades = g["trades"]
        entry = {}
        if strategy is not None:
            entry["strategy"] = strategy
        if symbol is not None:
            entry["symbol"] = symbol
        entry.update({
            "trades":    trades,
            "wins":      g["wins"],
            "losses":    g["losses"],
            "win_rate":  round((g["wins"] / trades) * 100, 1) if trades else 0.0,
            "net_pnl":   round(g["net_pnl"], 2),
        })
        if r_col:
            entry["avg_r"] = round(sum(g["r_values"]) / len(g["r_values"]), 2) if g["r_values"] else None
        return entry

    breakdown = [
        _build_entry(g, strategy=strategy, symbol=symbol)
        for (strategy, symbol), g in groups.items()
    ]
    breakdown.sort(key=lambda e: e["net_pnl"])

    by_strategy = [
        _build_entry(sg, strategy=strategy)
        for strategy, sg in strategy_groups.items()
    ]
    by_strategy.sort(key=lambda e: e["net_pnl"], reverse=True)

    totals_group = {
        "trades":   sum(g["trades"] for g in groups.values()),
        "wins":     sum(g["wins"] for g in groups.values()),
        "losses":   sum(g["losses"] for g in groups.values()),
        "net_pnl":  sum(g["net_pnl"] for g in groups.values()),
        "r_values": [v for g in groups.values() for v in g["r_values"]],
    }
    totals = _build_entry(totals_group)

    return {
        "days":        days,
        "since":       since.isoformat() if since is not None else None,
        "timezone":    "America/New_York",
        "breakdown":   breakdown,
        "by_strategy": by_strategy,
        "totals":      totals,
    }


@app.get("/admin/strategy-breakdown/{secret}")
async def admin_strategy_breakdown(secret: str, days: int = 1):
    if not ADMIN_SECRET or secret != ADMIN_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden")
    try:
        # days=0 (or any non-positive value) means "all time" — matches
        # the ?days=0 convention used by the /dashboard "ALL" range link.
        return JSONResponse(_compute_strategy_breakdown(days if days > 0 else None))
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


def _filter_breakdown(data: dict, strategy: str) -> dict:
    """Keep one strategy's rows and recompute the TOTAL line from them."""
    rows = [e for e in data["breakdown"] if e["strategy"] == strategy]
    by_strat = [e for e in data["by_strategy"] if e["strategy"] == strategy]
    trades = sum(e["trades"] for e in by_strat)
    wins = sum(e["wins"] for e in by_strat)
    losses = sum(e["losses"] for e in by_strat)
    net = round(sum(e["net_pnl"] for e in by_strat), 2)
    totals = {**data["totals"], "trades": trades, "wins": wins, "losses": losses, "net_pnl": net,
              "win_rate": round(wins / (wins + losses) * 100, 1) if wins + losses else 0.0,
              "avg_r": by_strat[0].get("avg_r") if len(by_strat) == 1 else None}
    return {**data, "breakdown": rows, "by_strategy": by_strat, "totals": totals}


def _shadow_chart_svg(rows: list) -> str:
    """Cumulative P&L line chart: QQQ option (per contract) vs the matching futures trades."""
    W, H, L, R, T, B = 1000, 260, 70, 20, 30, 40
    frame = ('<div class="chart-wrap" style="padding:14px 16px;margin-bottom:14px;display:block">'
             '<div style="display:flex;justify-content:space-between;font-family:Space Mono,monospace;'
             'font-size:.62rem;letter-spacing:2px;color:var(--dim);margin-bottom:6px">'
             '<span>CUMULATIVE P&amp;L BY TRADE</span><span>'
             '<span style="color:#fff">━ QQQ OPTION (PER CONTRACT)</span> &nbsp; '
             '<span style="color:#9E9E9E">┅ NQ FUTURES (PAPER)</span></span></div>{svg}</div>')
    if not rows:
        svg = (f'<svg viewBox="0 0 {W} {H}" style="width:100%;height:auto;display:block">'
               f'<line x1="{L}" y1="{H/2}" x2="{W-R}" y2="{H/2}" stroke="rgba(255,255,255,0.25)" stroke-dasharray="4 6"/>'
               f'<text x="{W/2}" y="{H/2-14}" text-anchor="middle" fill="#8C8C8C" font-family="Space Mono,monospace" '
               f'font-size="13" letter-spacing="3">WAITING FOR THE FIRST SHADOW TRADE</text></svg>')
        return frame.format(svg=svg)
    opt, fut, a, b = [0.0], [0.0], 0.0, 0.0
    for r in rows:
        a += float(r.get("pnl_per_contract") or 0); b += float(r.get("futures_pnl") or 0)
        opt.append(round(a, 2)); fut.append(round(b, 2))
    lo, hi = min(opt + fut + [0.0]), max(opt + fut + [0.0])
    if hi - lo < 1:
        hi, lo = hi + 1, lo - 1
    pad = (hi - lo) * 0.12; lo -= pad; hi += pad
    n = len(opt) - 1
    X = lambda i: L + (W - L - R) * (i / n if n else 0.5)
    Y = lambda v: T + (H - T - B) * (1 - (v - lo) / (hi - lo))
    pts = lambda vals: " ".join(f"{X(i):.1f},{Y(v):.1f}" for i, v in enumerate(vals))
    grid = ""
    for k in range(5):
        v = lo + (hi - lo) * k / 4
        grid += (f'<line x1="{L}" y1="{Y(v):.1f}" x2="{W-R}" y2="{Y(v):.1f}" stroke="rgba(255,255,255,0.06)"/>'
                 f'<text x="{L-8}" y="{Y(v)+4:.1f}" text-anchor="end" fill="#8C8C8C" font-family="Space Mono,monospace" font-size="11">${v:,.0f}</text>')
    zero = f'<line x1="{L}" y1="{Y(0):.1f}" x2="{W-R}" y2="{Y(0):.1f}" stroke="rgba(255,255,255,0.35)"/>'
    step = max(1, n // 10)
    xt = "".join(f'<text x="{X(i):.1f}" y="{H-B+18}" text-anchor="middle" fill="#8C8C8C" font-family="Space Mono,monospace" font-size="11">{i}</text>'
                 for i in range(0, n + 1, step))
    dots = "".join(
        f'<circle cx="{X(i):.1f}" cy="{Y(v):.1f}" r="3.2" fill="{"#fff" if (opt[i]-opt[i-1]) >= 0 else "#000"}" '
        f'stroke="#fff" stroke-width="1.2"><title>Trade {i}: option {opt[i]-opt[i-1]:+.2f} (total {v:+.2f}) | '
        f'futures {fut[i]-fut[i-1]:+.2f} (total {fut[i]:+.2f})</title></circle>'
        for i, v in enumerate(opt) if i > 0)
    svg = (f'<svg viewBox="0 0 {W} {H}" style="width:100%;height:auto;display:block">'
           f'<defs><filter id="lineglow"><feGaussianBlur stdDeviation="2.2" result="b"/>'
           f'<feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter></defs>'
           f'{grid}{zero}'
           f'<polyline points="{pts(fut)}" fill="none" stroke="#9E9E9E" stroke-width="2" stroke-dasharray="6 5"/>'
           f'<polyline points="{pts(opt)}" fill="none" stroke="#fff" stroke-width="2.4" filter="url(#lineglow)"/>'
           f'{dots}{xt}'
           f'<text x="{(L + W - R) / 2}" y="{H-4}" text-anchor="middle" fill="#6B6B6B" font-family="Space Mono,monospace" font-size="10" letter-spacing="2">TRADE #</text>'
           f'</svg>')
    return frame.format(svg=svg)


@app.get("/login")
async def login_form(request: Request):
    if not DASHBOARD_PASSCODE:
        return _dashboard_disabled_response()
    return HTMLResponse(content=LOGIN_PAGE_HTML.format(error_html=""))


@app.post("/login")
async def login_submit(request: Request):
    if not DASHBOARD_PASSCODE:
        return _dashboard_disabled_response()
    try:
        form = await request.form()
        passcode = str(form.get("passcode", ""))

        if not hmac.compare_digest(passcode.encode(), DASHBOARD_PASSCODE.encode()):
            error_html = '<div class="error">INCORRECT PASSCODE</div>'
            return HTMLResponse(
                content=LOGIN_PAGE_HTML.format(error_html=error_html),
                status_code=401,
            )

        response = RedirectResponse(url="/dashboard", status_code=303)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=_make_session_token(),
            max_age=SESSION_MAX_AGE,
            httponly=True,
            samesite="lax",
        )
        return response
    except Exception:
        log.exception("Login handler failed")
        error_html = '<div class="error">LOGIN ERROR &mdash; TRY AGAIN</div>'
        return HTMLResponse(
            content=LOGIN_PAGE_HTML.format(error_html=error_html),
            status_code=500,
        )


@app.get("/logout")
async def logout():
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE_NAME)
    return response


@app.get("/dashboard", response_class=None)
async def dashboard(request: Request, days: int = 7, strategy: str = ""):
    if not DASHBOARD_PASSCODE:
        return _dashboard_disabled_response()
    if not _has_valid_session(request):
        return RedirectResponse(url="/login", status_code=303)
    # days=0 means "all time" (see _compute_strategy_breakdown docstring).
    breakdown_days = days if days > 0 else None
    cb          = NO_CIRCUIT_BREAKER
    stats       = executor.get_session_stats()
    today_stats = executor.get_today_stats()
    margin      = executor.get_margin_status()
    ctx         = {}          # AI agent context removed
    trades_open = executor.get_open_trades()

    regime      = ctx.get("regime", "UNKNOWN")
    bias        = ctx.get("trade_bias", "NEUTRAL")
    vix         = ctx.get("vix", "—")
    vix_regime  = ctx.get("vix_regime", "—")
    fear_greed  = ctx.get("fear_greed", "—")
    fg_label    = ctx.get("fear_greed_label", "—")
    dxy         = ctx.get("dxy_trend", "—")
    sizing      = ctx.get("sizing_multiplier", 1.0)
    win_rate    = f"{stats['win_rate']:.0%}" if stats.get("win_rate") is not None else "---"
    total_pnl   = stats.get("total_pnl", 0.0)
    wins        = stats.get("wins", 0)
    losses      = stats.get("losses", 0)
    total_trades= stats.get("total", 0)
    market_open = is_market_open()

    regime_clr  = {"TRENDING_BULL":"#FFFFFF","TRENDING_BEAR":"#8C8C8C","RANGING":"#B8BCC4","VOLATILE":"#9E9E9E","TRANSITIONING":"#D9DCE1","UNKNOWN":"#4A4A4A"}.get(regime,"#4A4A4A")
    cb_clr      = {"green":"#FFFFFF","yellow":"#D9DCE1","red":LOSS_CLR}.get(cb["status"],"#4A4A4A")
    pnl_clr     = WIN_CLR if total_pnl >= 0 else LOSS_CLR
    mkt_clr     = "#FFFFFF" if market_open else "#6B6B6B"
    mkt_txt     = "ONLINE" if market_open else "WEEKEND"

    # Margin usage
    margin_used     = margin["margin_used"]
    margin_avail    = margin["margin_available"]
    margin_pct      = margin["margin_used_pct"]
    account_size    = margin["account_size"]
    margin_clr      = "#FFFFFF" if margin_pct >= 60 else ("#D9DCE1" if margin_pct >= 30 else "#9E9E9E")

    # Today's win/loss bar chart
    t_wins   = today_stats.get("wins", 0)
    t_losses = today_stats.get("losses", 0)
    t_be     = today_stats.get("be", 0)
    t_total  = today_stats.get("total", 0)
    t_pnl    = today_stats.get("total_pnl", 0.0)
    t_pnl_clr = WIN_CLR if t_pnl >= 0 else LOSS_CLR
    t_win_rate_str = f"{today_stats['win_rate']:.0%}" if today_stats.get("win_rate") is not None else "---"
    bar_max   = max(t_wins, t_losses, 1)
    win_bar_h  = round((t_wins / bar_max) * 100)
    loss_bar_h = round((t_losses / bar_max) * 100)

    # Win/loss bars for Today / Week / Month / Year, side by side in that
    # chronological (shortest-to-longest window) order.
    performance = executor.get_performance_summary()

    def _period_panel(period_label: str, wins: int, losses: int, net_pnl: float) -> str:
        p_max    = max(wins, losses, 1)
        w_h      = round((wins / p_max) * 100)
        l_h      = round((losses / p_max) * 100)
        total    = wins + losses
        wr_str   = f"{round((wins / total) * 100)}%" if total > 0 else "---"
        pnl_clr_ = WIN_CLR if net_pnl >= 0 else LOSS_CLR
        return f"""<div class="period-card">
          <div class="period-card-label">{period_label}</div>
          <div class="period-bars">
            <div class="period-col">
              <div class="period-bar-count" style="color:#FFFFFF">{wins}</div>
              <div class="period-bar" style="height:{w_h}%;background:#FFFFFF;color:#FFFFFF"></div>
              <div class="period-bar-label">W</div>
            </div>
            <div class="period-col">
              <div class="period-bar-count" style="color:#000;text-shadow:0 0 1px #fff,0 0 1px #fff,0 0 2px #fff,0 0 3px rgba(255,255,255,.85),0 0 10px rgba(255,255,255,.4)">{losses}</div>
              <div class="period-bar" style="height:{l_h}%;background:#000;color:#000;border:1px solid rgba(255,255,255,.75);box-shadow:0 0 10px rgba(255,255,255,.65),0 0 22px rgba(255,255,255,.3)"></div>
              <div class="period-bar-label">L</div>
            </div>
          </div>
          <div class="period-card-foot">
            <span>{wr_str} WR</span>
            <span style="color:{pnl_clr_}">${net_pnl:+.2f}</span>
          </div>
        </div>"""

    period_grid_html = (
        _period_panel("TODAY", performance["today"]["wins"], performance["today"]["losses"], performance["today"]["net_pnl"])
        + _period_panel("THIS WEEK", performance["this_week"]["wins"], performance["this_week"]["losses"], performance["this_week"]["net_pnl"])
        + _period_panel("THIS MONTH", performance["this_month"]["wins"], performance["this_month"]["losses"], performance["this_month"]["net_pnl"])
        + _period_panel("THIS YEAR", performance["this_year"]["wins"], performance["this_year"]["losses"], performance["this_year"]["net_pnl"])
    )

    open_rows = ""
    for t in trades_open:
        d      = t["direction"].upper()
        d_clr  = "#FFFFFF" if d in ("BUY","LONG") else "#8C8C8C"
        d_icon = "▲" if d in ("BUY","LONG") else "▼"
        sl_val  = t.get("sl")
        tp1_val = t.get("tp1")
        tp2_val = t.get("tp2")
        tp3_val = t.get("tp3")
        sl_cell  = f'{sl_val}' if sl_val is not None else "—"
        tp_cell  = (
            f'{tp1_val} / {tp2_val} / {tp3_val}'
            if tp1_val is not None else "—"
        )
        open_rows += f"""<tr>
          <td class="mono accent">{t['trade_id']}</td>
          <td class="mono">{t['symbol']}</td>
          <td class="mono" style="color:{d_clr}">{d_icon} {d}</td>
          <td class="mono dim">{t['strategy'].replace('_',' ').upper()}</td>
          <td class="mono">{t['entry_price']}</td>
          <td class="mono" style="color:#000;text-shadow:0 0 1px #fff,0 0 1px #fff,0 0 2px #fff,0 0 3px rgba(255,255,255,.85),0 0 10px rgba(255,255,255,.4)">{sl_cell}</td>
          <td class="mono" style="color:#FFFFFF">{tp_cell}</td>
          <td class="mono" style="color:#FFFFFF">{t['score']:.1f}</td>
          <td class="mono dim">{t['entry_time'][:16].replace('T',' ')}</td>
        </tr>"""

    sym_bias_html = ""
    for sym, b in ctx.get("symbol_bias", {}).items():
        bc = "#FFFFFF" if b=="BULL" else "#8C8C8C" if b=="BEAR" else "#4A4A4A"
        sym_bias_html += f'<div class="sym-node"><span class="sym-name">{sym}</span><span class="sym-val" style="color:{bc}">{b}</span></div>'

    # Strategy breakdown (range selectable via ?days=, America/New_York) —
    # same read-only query that powers GET /admin/strategy-breakdown/{secret},
    # rendered here server-side so the dashboard never has to expose
    # ADMIN_SECRET client-side.
    range_label = {1: "TODAY", 7: "7D", 30: "30D"}.get(days, "ALL" if breakdown_days is None else f"{days}D")
    range_links = ""
    for lbl, d in (("1D", 1), ("7D", 7), ("30D", 30), ("ALL", 0)):
        active = "accent" if d == days else "dim"
        range_links += f'<a href="/dashboard?days={d}&strategy={strategy}" class="mono {active}" style="margin-right:14px;text-decoration:none">{lbl}</a>'
    # Strategy filter: all strategies (old trades keep their names) or the live one only.
    range_links += '<span class="mono dim" style="margin:0 14px">|</span>'
    for lbl, st in (("ALL STRATEGIES", ""), (STRATEGY_NAME.replace("_", " ").upper() + " ONLY", STRATEGY_NAME)):
        active = "accent" if st == strategy else "dim"
        range_links += f'<a href="/dashboard?days={days}&strategy={st}" class="mono {active}" style="margin-right:14px;text-decoration:none">{lbl}</a>'

    def _render_breakdown_table(rows_data: list, headers: list, row_builder, totals: dict, no_data_label: str) -> str:
        if not rows_data:
            return f'<div style="color:var(--dim);font-size:.73rem;letter-spacing:2px;padding:16px 0;font-family:Space Mono,monospace">{no_data_label}</div>'
        body_rows = "".join(row_builder(e) for e in rows_data)
        head_html = "".join(f"<th>{h}</th>" for h in headers)
        t_pnl_c = WIN_CLR if totals["net_pnl"] >= 0 else LOSS_CLR
        avg_r_total = totals.get("avg_r")
        avg_r_cell = f'{avg_r_total}' if avg_r_total is not None else "—"
        colspan = 2 if "SYMBOL" in headers else 1
        return (
            '<div class="table-wrap"><table>'
            f'<thead><tr>{head_html}</tr></thead>'
            f'<tbody>{body_rows}'
            f'<tr style="border-top:2px solid var(--border)"><td class="mono accent" colspan="{colspan}">TOTAL</td>'
            f'<td class="mono">{totals["trades"]}</td><td class="mono" style="color:#FFFFFF">{totals["wins"]}</td>'
            f'<td class="mono" style="color:#000;text-shadow:0 0 1px #fff,0 0 1px #fff,0 0 2px #fff,0 0 3px rgba(255,255,255,.85),0 0 10px rgba(255,255,255,.4)">{totals["losses"]}</td><td class="mono">{totals["win_rate"]}%</td>'
            f'<td class="mono" style="color:{t_pnl_c}">${totals["net_pnl"]:+.2f}</td>'
            f'<td class="mono dim">{avg_r_cell}</td></tr>'
            '</tbody></table></div>'
        )

    try:
        breakdown_data = _compute_strategy_breakdown(days=breakdown_days)
        if strategy:
            breakdown_data = _filter_breakdown(breakdown_data, strategy)

        def _per_symbol_row(e: dict) -> str:
            pnl_c = WIN_CLR if e["net_pnl"] >= 0 else LOSS_CLR
            avg_r_cell = f'{e["avg_r"]}' if "avg_r" in e and e["avg_r"] is not None else "—"
            return f"""<tr>
              <td class="mono dim">{e['strategy'].replace('_',' ').upper()}</td>
              <td class="mono">{e['symbol']}</td>
              <td class="mono">{e['trades']}</td>
              <td class="mono" style="color:#FFFFFF">{e['wins']}</td>
              <td class="mono" style="color:#000;text-shadow:0 0 1px #fff,0 0 1px #fff,0 0 2px #fff,0 0 3px rgba(255,255,255,.85),0 0 10px rgba(255,255,255,.4)">{e['losses']}</td>
              <td class="mono">{e['win_rate']}%</td>
              <td class="mono" style="color:{pnl_c}">${e['net_pnl']:+.2f}</td>
              <td class="mono dim">{avg_r_cell}</td>
            </tr>"""

        def _per_strategy_row(e: dict) -> str:
            pnl_c = WIN_CLR if e["net_pnl"] >= 0 else LOSS_CLR
            avg_r_cell = f'{e["avg_r"]}' if "avg_r" in e and e["avg_r"] is not None else "—"
            return f"""<tr>
              <td class="mono dim">{e['strategy'].replace('_',' ').upper()}</td>
              <td class="mono">{e['trades']}</td>
              <td class="mono" style="color:#FFFFFF">{e['wins']}</td>
              <td class="mono" style="color:#000;text-shadow:0 0 1px #fff,0 0 1px #fff,0 0 2px #fff,0 0 3px rgba(255,255,255,.85),0 0 10px rgba(255,255,255,.4)">{e['losses']}</td>
              <td class="mono">{e['win_rate']}%</td>
              <td class="mono" style="color:{pnl_c}">${e['net_pnl']:+.2f}</td>
              <td class="mono dim">{avg_r_cell}</td>
            </tr>"""

        breakdown_html = _render_breakdown_table(
            breakdown_data["breakdown"],
            ["STRATEGY", "SYMBOL", "TRADES", "W", "L", "WIN%", "NET P&amp;L", "AVG R"],
            _per_symbol_row,
            breakdown_data["totals"],
            f"NO CLOSED TRADES ({range_label})",
        )
        by_strategy_html = _render_breakdown_table(
            breakdown_data["by_strategy"],
            ["STRATEGY", "TRADES", "W", "L", "WIN%", "NET P&amp;L", "AVG R"],
            _per_strategy_row,
            breakdown_data["totals"],
            f"NO CLOSED TRADES ({range_label})",
        )
    except Exception as e:
        err_html = f'<div style="color:var(--red);font-size:.73rem;letter-spacing:1px;padding:16px 0;font-family:Space Mono,monospace">STRATEGY BREAKDOWN UNAVAILABLE: {str(e)[:80]}</div>'
        breakdown_html = err_html
        by_strategy_html = err_html

    # QQQ options shadow panel (record only)
    try:
        sh = shadow_options.summary(limit=15)
        if not sh.get("rows"):
            shadow_html = ('<div style="color:var(--dim);font-size:.73rem;letter-spacing:2px;padding:16px 0;'
                           'font-family:Space Mono,monospace">NO SHADOW TRADES YET — EVERY NOISE MOMENTUM ENTRY WILL BE MIRRORED HERE</div>')
        else:
            def _p2(v):
                return "—" if v is None else f"{v:.2f}"

            def _pc(v):
                if v is None:
                    return '<span class="dim">—</span>'
                return f'<span style="color:{WIN_CLR if v >= 0 else LOSS_CLR}">${v:+.2f}</span>'
            body = ""
            for r in sh["rows"]:
                ret = r.get("return_pct")
                ret_cell = (f'<span style="color:{WIN_CLR if ret >= 0 else LOSS_CLR}">{ret:+.1f}%</span>'
                            if ret is not None else '<span class="dim">—</span>')
                body += (f'<tr><td class="mono dim">{(r.get("entry_time") or "")[:16].replace("T", " ")}</td>'
                         f'<td class="mono">{(r.get("option_type") or "—").upper()} {r.get("strike") or ""}</td>'
                         f'<td class="mono dim">{r.get("expiry") or "—"}</td>'
                         f'<td class="mono">{_p2(r.get("entry_price"))}</td>'
                         f'<td class="mono">{_p2(r.get("exit_price"))}</td>'
                         f'<td class="mono">{_pc(r.get("pnl_per_contract"))}</td><td class="mono">{ret_cell}</td>'
                         f'<td class="mono">{_pc(r.get("futures_pnl"))}</td><td class="mono dim">{r.get("status")}</td></tr>')
            heads = "".join(f"<th>{h}</th>" for h in ["ENTRY (UTC)", "OPTION", "EXPIRY", "BUY (ASK)", "SELL (BID)",
                                                       "OPTION P&amp;L / CONTRACT", "RETURN", "FUTURES P&amp;L", "STATUS"])
            wr = f'{sh["win_rate"]}%' if sh.get("win_rate") is not None else "—"
            avg = f'{sh["avg_return_pct"]:+.1f}%' if sh.get("avg_return_pct") is not None else "—"
            shadow_html = (f'<div style="margin-bottom:6px;color:var(--dim);font-size:.68rem;letter-spacing:1px;'
                           f'font-family:Space Mono,monospace">CLOSED {sh["closed"]} · WIN {wr} · '
                           f'TOTAL ${sh["total_pnl_per_contract"]:+.2f} PER CONTRACT · AVG RETURN {avg}</div>'
                           f'<div class="table-wrap"><table><thead><tr>{heads}</tr></thead><tbody>{body}</tbody></table></div>')
    except Exception as e:
        shadow_html = f'<div style="color:var(--dim);font-size:.73rem;padding:16px 0">SHADOW UNAVAILABLE: {str(e)[:80]}</div>'

    try:
        shadow_html = _shadow_chart_svg(shadow_options.series()) + shadow_html
    except Exception as e:
        log.warning(f"shadow chart failed: {e}")

    now_str = datetime.utcnow().strftime("%Y.%m.%d  %H:%M:%S UTC")

    # Pre-compute conditional HTML blocks (can't use backslash escapes inside f-string {})
    if not trades_open:
        positions_html = '<div style="color:var(--dim);font-size:.73rem;letter-spacing:2px;padding:16px 0;font-family:Space Mono,monospace">NO ACTIVE POSITIONS</div>'
    else:
        positions_html = (
            '<div class="table-wrap"><table>'
            '<thead><tr><th>ID</th><th>SYMBOL</th><th>DIRECTION</th><th>STRATEGY</th><th>ENTRY</th><th>SL</th><th>TP1/TP2/TP3</th><th>SCORE</th><th>OPENED</th></tr></thead>'
            f'<tbody>{open_rows}</tbody>'
            '</table></div>'
        )

    if market_open:
        countdown_html = ""
    else:
        countdown_html = """
<div class="section-label">MARKETS REOPEN IN</div>
<div class="countdown-wrap">
  <div class="countdown-num" id="countdown">--:--:--</div>
  <div class="countdown-label">UNTIL SUNDAY 23:00 UTC<br>ALL AGENTS STANDING BY<br>CREDITS CONSERVED</div>
</div>
<script>
function getSecsUntilOpen() {
  var now = new Date(); var day = now.getUTCDay();
  var target = new Date(now);
  if (day === 6) { target.setUTCDate(target.getUTCDate() + 1); }
  target.setUTCHours(23, 0, 0, 0);
  return Math.max(0, Math.floor((target - now) / 1000));
}
function fmt(s) {
  var h = Math.floor(s/3600), m = Math.floor((s%3600)/60), sec = s%60;
  return [h,m,sec].map(function(x) { return String(x).padStart(2,'0'); }).join(':');
}
function tick() { var el = document.getElementById('countdown'); if(el) el.textContent = fmt(getSecsUntilOpen()); }
tick(); setInterval(tick, 1000);
</script>"""

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<!-- auto-refresh removed: it was wiping the live chat every 30s. Use the manual REFRESH button in the header instead. -->
<title>SNUTS // TRADING ENGINE</title>
<style>
@import url('https://fonts.googleapis.com/css2?family=Syncopate:wght@400;700&family=Chakra+Petch:wght@400;500;600;700&family=Space+Mono:wght@400;700&display=swap');
/* ── NEW PURPLE/GOLD DASHBOARD ── */

:root {{
  --purple:  #D9DCE1;
  --purple2: #B8BCC4;
  --gold:    #FFFFFF;
  --red:     #E0464E;
  --bg:      #050505;
  --bg2:     #0D0D0D;
  --bg3:     #161616;
  --border:  #2E2E2E;
  --borderb: rgba(205,208,214,0.25);
  --dim:     #8C8C8C;
  --text:    #E6E6E6;
}}

* {{ box-sizing:border-box; margin:0; padding:0; }}

body {{
  background: var(--bg);
  color: var(--text);
  font-family: 'Chakra Petch', 'Space Mono', sans-serif;
  min-height: 100vh;
  overflow-x: hidden;
}}

#bg-canvas {{
  position:fixed; top:0; left:0; width:100%; height:100%;
  pointer-events:none; z-index:0;
}}

body::after {{
  content:''; position:fixed; top:0; left:0; right:0; bottom:0;
  background: repeating-linear-gradient(0deg,transparent,transparent 3px,rgba(205,208,214,0.011) 3px,rgba(205,208,214,0.011) 4px);
  pointer-events:none; z-index:9999;
}}

.wrap {{ position:relative; z-index:1; max-width:1400px; margin:0 auto; padding:24px 20px; }}

/* HEADER */
header {{
  display:flex; align-items:center; justify-content:space-between;
  border-bottom:1px solid var(--border); padding-bottom:20px; margin-bottom:32px; position:relative;
}}
header::after {{
  content:''; position:absolute; bottom:-1px; left:0; width:55%; height:1px;
  background:linear-gradient(90deg,var(--purple),transparent);
}}
.logo {{ display:flex; align-items:center; gap:16px; }}
.logo-diamond {{ width:78px; height:52px; flex-shrink:0; }}
.logo-diamond svg {{ width:100%; height:100%; filter:drop-shadow(0 0 14px rgba(205,208,214,0.9)); }}
.logo-text {{ line-height:1.25; }}
.logo-title {{
  font-family:'Syncopate',sans-serif; font-size:1.55rem; font-weight:700; color:#fff;
  letter-spacing:6px; text-shadow:0 0 30px rgba(205,208,214,0.85),0 0 60px rgba(205,208,214,0.3);
}}
.logo-title {{ background:linear-gradient(180deg,#ffffff 0%,#d7dae0 38%,#8f949c 52%,#e9ebee 70%,#ffffff 100%); -webkit-background-clip:text; background-clip:text; color:transparent; }}
.logo-sub {{ font-size:.6rem; color:var(--gold); letter-spacing:5px; font-family:'Space Mono',monospace; }}
.header-right {{ text-align:right; }}
.clock {{ font-family:'Space Mono',monospace; font-size:.78rem; color:var(--purple2); letter-spacing:2px; }}
.mode-badge {{
  display:inline-block; margin-top:6px; font-size:.58rem; letter-spacing:3px;
  border:1px solid var(--gold); color:var(--gold); padding:3px 10px;
  font-family:'Space Mono',monospace; box-shadow:0 0 8px rgba(255,255,255,0.2);
}}
.refresh-btn {{
  display:inline-block; margin-top:8px; margin-left:8px; font-size:.58rem; letter-spacing:3px;
  border:1px solid var(--purple2); color:var(--purple2); padding:3px 10px; background:transparent;
  font-family:'Space Mono',monospace; cursor:pointer; box-shadow:0 0 8px rgba(205,208,214,0.2);
}}
.refresh-btn:hover {{ background:rgba(205,208,214,0.12); }}

/* SECTION LABEL */
.section-label {{
  font-family:'Syncopate',sans-serif; font-weight:700; font-size:.67rem; letter-spacing:5px;
  color:var(--gold); margin-bottom:14px; display:flex; align-items:center; gap:12px;
  text-shadow:0 0 10px rgba(255,255,255,0.5);
}}
.section-label::before {{ content:'◈'; color:var(--purple); font-size:.9rem; }}
.section-label::after {{ content:''; flex:1; height:1px; background:linear-gradient(90deg,var(--border),transparent); }}

/* CARDS */
.grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:10px; margin-bottom:32px; }}
.card {{
  background:var(--bg2); border:1px solid var(--borderb); padding:16px; position:relative;
  clip-path:polygon(0 0,calc(100% - 14px) 0,100% 14px,100% 100%,14px 100%,0 calc(100% - 14px));
  transition:border-color .3s,box-shadow .3s;
}}
.card:hover {{ border-color:rgba(205,208,214,0.55); box-shadow:0 0 20px rgba(205,208,214,0.12) inset; }}
.card::before {{
  content:''; position:absolute; top:-1px; right:-1px; width:17px; height:17px;
  border-top:2px solid var(--gold); border-right:2px solid var(--gold);
}}
.card::after {{
  content:''; position:absolute; bottom:-1px; left:-1px; width:17px; height:17px;
  border-bottom:2px solid var(--purple); border-left:2px solid var(--purple);
}}
.card-label {{ font-size:.63rem; letter-spacing:2px; color:var(--dim); text-transform:uppercase; margin-bottom:10px; font-family:'Space Mono',monospace; }}
.card-value {{ font-family:'Chakra Petch',sans-serif; font-size:1.2rem; font-weight:700; line-height:1; }}
.card-sub {{ font-size:.65rem; color:var(--dim); margin-top:8px; letter-spacing:1px; font-family:'Space Mono',monospace; }}

/* MARGIN METER */
.margin-meter-wrap {{ margin-bottom:32px; }}
.margin-meter-track {{
  width:100%; height:10px; background:var(--bg2); border:1px solid var(--borderb);
  overflow:hidden; position:relative;
}}
.margin-meter-fill {{
  height:100%; transition:width .4s ease; box-shadow:0 0 12px currentColor;
}}
.margin-meter-label {{ font-size:.6rem; letter-spacing:2px; margin-top:8px; text-align:right; }}

/* WIN/LOSS BAR CHART */
.chart-wrap {{
  background:var(--bg2); border:1px solid var(--borderb); padding:24px; margin-bottom:32px;
  display:flex; align-items:flex-end; gap:0; position:relative;
  clip-path:polygon(0 0,calc(100% - 16px) 0,100% 16px,100% 100%,0 100%);
}}
.chart-wrap::before {{
  content:''; position:absolute; top:-1px; right:-1px; width:22px; height:22px;
  border-top:2px solid var(--gold); border-right:2px solid var(--gold);
}}
.chart-bars {{ display:flex; align-items:flex-end; gap:36px; height:180px; flex:1; padding-left:8px; }}
.chart-col {{ display:flex; flex-direction:column; align-items:center; justify-content:flex-end; height:100%; width:80px; }}
.chart-bar {{
  width:100%; border-radius:2px 2px 0 0; position:relative;
  transition:height .5s ease; min-height:3px;
  box-shadow:0 0 16px currentColor;
}}
.chart-bar-count {{
  font-family:'Chakra Petch',sans-serif; font-weight:900; font-size:1.1rem;
  margin-bottom:8px; text-shadow:0 0 10px currentColor;
}}
.chart-bar-label {{
  font-family:'Space Mono',monospace; font-size:.63rem; letter-spacing:2px;
  color:var(--dim); margin-top:10px;
}}
.chart-side {{
  display:flex; flex-direction:column; gap:14px; padding-left:28px; margin-left:24px;
  border-left:1px solid var(--border); min-width:150px;
}}
.chart-side-label {{ font-size:.6rem; letter-spacing:2px; color:var(--dim); font-family:'Space Mono',monospace; }}
.chart-side-val {{ font-family:'Chakra Petch',sans-serif; font-size:1.05rem; font-weight:700; }}

/* WIN/LOSS BY PERIOD (Today / Week / Month / Year, side by side) */
.period-grid {{
  display:grid; grid-template-columns:repeat(4,1fr); gap:14px; margin-bottom:32px;
}}
.period-card {{
  background:var(--bg2); border:1px solid var(--borderb); padding:16px;
  display:flex; flex-direction:column; align-items:center;
}}
.period-card-label {{
  font-family:'Space Mono',monospace; font-size:.63rem; letter-spacing:2px;
  color:var(--dim); margin-bottom:12px;
}}
.period-bars {{ display:flex; align-items:flex-end; gap:16px; height:90px; }}
.period-col {{ display:flex; flex-direction:column; align-items:center; justify-content:flex-end; height:100%; width:36px; }}
.period-bar {{
  width:100%; border-radius:2px 2px 0 0; min-height:3px;
  box-shadow:0 0 12px currentColor; transition:height .5s ease;
}}
.period-bar-count {{
  font-family:'Chakra Petch',sans-serif; font-weight:900; font-size:.85rem;
  margin-bottom:6px; text-shadow:0 0 8px currentColor;
}}
.period-bar-label {{
  font-family:'Space Mono',monospace; font-size:.58rem; letter-spacing:2px;
  color:var(--dim); margin-top:8px;
}}
.period-card-foot {{
  display:flex; justify-content:space-between; width:100%; margin-top:14px;
  padding-top:10px; border-top:1px solid var(--border);
  font-family:'Chakra Petch',sans-serif; font-size:.72rem; font-weight:700; color:var(--text);
}}

/* SYMBOL BIAS */
.sym-row {{ display:flex; gap:10px; flex-wrap:wrap; margin-bottom:32px; }}
.sym-node {{
  background:var(--bg2); border:1px solid var(--borderb); padding:10px 18px;
  display:flex; flex-direction:column; align-items:center; gap:4px; min-width:90px; position:relative;
  clip-path:polygon(10px 0,100% 0,100% calc(100% - 10px),calc(100% - 10px) 100%,0 100%,0 10px);
}}
.sym-node::before {{
  content:''; position:absolute; top:-1px; right:-1px; width:13px; height:13px;
  border-top:1px solid var(--gold); border-right:1px solid var(--gold);
}}
.sym-name {{ font-family:'Space Mono',monospace; font-size:.68rem; letter-spacing:3px; color:var(--dim); }}
.sym-val  {{ font-family:'Chakra Petch',sans-serif; font-size:.82rem; font-weight:700; letter-spacing:2px; }}

/* TABLE */
.table-wrap {{
  background:var(--bg2); border:1px solid var(--borderb); overflow:hidden; margin-bottom:32px;
  clip-path:polygon(0 0,calc(100% - 20px) 0,100% 20px,100% 100%,0 100%); position:relative;
}}
.table-wrap::before {{
  content:''; position:absolute; top:-1px; right:-1px; width:26px; height:26px;
  border-top:2px solid var(--gold); border-right:2px solid var(--gold);
}}
table {{ width:100%; border-collapse:collapse; }}
th {{
  font-family:'Space Mono',monospace; font-size:.63rem; letter-spacing:2px; text-transform:uppercase;
  color:var(--gold); padding:12px 16px; text-align:left; border-bottom:1px solid var(--border); background:var(--bg3);
}}
td {{ padding:11px 16px; border-bottom:1px solid rgba(58,58,60,0.45); font-family:'Space Mono',monospace; font-size:.83rem; }}
tr:last-child td {{ border-bottom:none; }}
tr:hover td {{ background:rgba(205,208,214,0.05); }}
.mono {{ font-family:'Space Mono',monospace; }}
.accent {{ color:var(--purple2); }}
.dim {{ color:var(--dim); }}

/* AGENT MAP */
.agent-map {{ display:grid; grid-template-columns:repeat(4,1fr); gap:12px; margin-bottom:32px; }}
.agent-node {{
  background:var(--bg2); border:1px solid var(--borderb); padding:18px 14px 14px;
  position:relative; display:flex; flex-direction:column; align-items:center;
  text-align:center; gap:8px; transition:all .3s; cursor:default;
  clip-path:polygon(14px 0,calc(100% - 14px) 0,100% 14px,100% calc(100% - 14px),calc(100% - 14px) 100%,14px 100%,0 calc(100% - 14px),0 14px);
}}
.agent-node:hover {{ border-color:rgba(205,208,214,0.65); box-shadow:0 0 28px rgba(205,208,214,0.18) inset,0 0 20px rgba(205,208,214,0.12); transform:translateY(-2px); }}
.agent-node::before {{
  content:''; position:absolute; top:-1px; right:-1px; width:15px; height:15px;
  border-top:2px solid var(--gold); border-right:2px solid var(--gold);
}}
.agent-node::after {{
  content:''; position:absolute; bottom:-1px; left:-1px; width:15px; height:15px;
  border-bottom:2px solid var(--purple); border-left:2px solid var(--purple);
}}
.agent-ping {{
  position:absolute; top:8px; left:50%; transform:translateX(-50%);
  width:36px; height:2px; background:linear-gradient(90deg,transparent,var(--purple),transparent);
  animation:ping-line 2s ease-in-out infinite;
}}
@keyframes ping-line {{
  0%,100% {{ opacity:1; box-shadow:0 0 8px var(--purple); }}
  50% {{ opacity:.15; box-shadow:none; }}
}}
.agent-icon {{
  width:44px; height:44px; border:1px solid rgba(205,208,214,0.45); background:var(--bg3);
  display:flex; align-items:center; justify-content:center; font-size:1.1rem; color:var(--purple2);
  box-shadow:0 0 14px rgba(205,208,214,0.2) inset; transition:all .3s;
  clip-path:polygon(6px 0,calc(100% - 6px) 0,100% 6px,100% calc(100% - 6px),calc(100% - 6px) 100%,6px 100%,0 calc(100% - 6px),0 6px);
}}
.agent-node:hover .agent-icon {{ color:var(--gold); border-color:var(--gold); box-shadow:0 0 20px rgba(255,255,255,0.3) inset; }}
.agent-name {{ font-family:'Chakra Petch',sans-serif; font-size:.7rem; font-weight:700; letter-spacing:3px; color:#fff; text-shadow:0 0 10px rgba(205,208,214,0.5); }}
.agent-status {{ font-size:.62rem; color:var(--dim); line-height:1.55; font-family:'Space Mono',monospace; }}
.agent-freq {{ font-family:'Space Mono',monospace; font-size:.57rem; letter-spacing:2px; color:var(--purple2); opacity:.85; border-top:1px solid rgba(58,58,60,0.55); padding-top:8px; width:100%; text-align:center; }}

/* COUNTDOWN */
.countdown-wrap {{
  background:var(--bg2); border:1px solid var(--borderb); border-left:3px solid var(--gold);
  padding:20px 24px; margin-bottom:32px; display:flex; align-items:center; gap:24px;
  clip-path:polygon(0 0,calc(100% - 16px) 0,100% 16px,100% 100%,0 100%); position:relative;
}}
.countdown-wrap::before {{
  content:''; position:absolute; top:-1px; right:-1px; width:22px; height:22px;
  border-top:2px solid var(--gold); border-right:2px solid var(--gold);
}}
.countdown-num {{
  font-family:'Syncopate',sans-serif; font-size:2.5rem; font-weight:700; color:var(--gold);
  text-shadow:0 0 30px rgba(255,255,255,0.65),0 0 60px rgba(255,255,255,0.2); letter-spacing:4px;
}}
.countdown-label {{ font-family:'Space Mono',monospace; font-size:.63rem; letter-spacing:2px; color:var(--dim); line-height:1.85; }}

/* FOOTER */
footer {{
  border-top:1px solid var(--border); padding-top:14px;
  display:flex; justify-content:space-between; align-items:center; position:relative;
}}
footer::before {{
  content:''; position:absolute; top:-1px; left:0; width:40%; height:1px;
  background:linear-gradient(90deg,var(--gold),transparent);
}}
.footer-txt {{ font-family:'Space Mono',monospace; font-size:.58rem; color:var(--dim); letter-spacing:2px; }}
.live-dot {{
  display:inline-block; width:6px; height:6px; border-radius:50%; background:var(--purple);
  margin-right:6px; box-shadow:0 0 10px var(--purple); animation:pulse 1.5s infinite; vertical-align:middle;
}}
.glow-purple {{ text-shadow:0 0 14px rgba(205,208,214,.75); }}
.glow-gold   {{ text-shadow:0 0 14px rgba(255,255,255,.75); }}
.glow-red    {{ color:#000 !important; text-shadow:0 0 1px #fff,0 0 1px #fff,0 0 2px #fff,0 0 3px rgba(255,255,255,.85),0 0 10px rgba(255,255,255,.4); }}
@keyframes pulse {{ 0%,100% {{ opacity:1; }} 50% {{ opacity:.25; }} }}
@media (max-width:700px) {{
  .agent-map {{ grid-template-columns:repeat(2,1fr); }}
  .grid {{ grid-template-columns:repeat(2,1fr); }}
  .period-grid {{ grid-template-columns:repeat(2,1fr); }}
  .logo-title {{ font-size:1rem; letter-spacing:3px; }}
  .countdown-num {{ font-size:1.8rem; }}
}}

/* CHAT */
.chat-wrap {{
  background:var(--bg2); border:1px solid var(--borderb); border-left:3px solid var(--purple);
  padding:18px 20px; margin-bottom:32px;
  clip-path:polygon(0 0,calc(100% - 16px) 0,100% 16px,100% 100%,0 100%); position:relative;
}}
.chat-log {{
  height:260px; overflow-y:auto; margin-bottom:12px; padding-right:6px;
  font-family:'Space Mono',monospace; font-size:.78rem; line-height:1.6;
}}
.chat-msg {{ margin-bottom:10px; }}
.chat-msg .who {{ letter-spacing:2px; font-size:.65rem; opacity:.75; display:block; }}
.chat-msg.user .who {{ color:var(--gold); }}
.chat-msg.bot .who {{ color:var(--purple2); }}
.chat-msg .body {{ color:#ECECEC; white-space:pre-wrap; }}
.chat-input-row {{ display:flex; gap:10px; }}
.chat-input-row input {{
  flex:1; background:var(--bg3); border:1px solid var(--border); color:#fff;
  font-family:'Space Mono',monospace; font-size:.8rem; padding:10px 12px; outline:none;
}}
.chat-input-row input:focus {{ border-color:var(--purple); }}
.chat-input-row button {{
  background:var(--purple); border:none; color:#fff; font-family:'Chakra Petch',sans-serif;
  font-size:.7rem; letter-spacing:2px; padding:0 20px; cursor:pointer;
}}
.chat-input-row button:disabled {{ opacity:.5; cursor:default; }}
.chat-hint {{ color:var(--dim); font-size:.6rem; letter-spacing:1px; margin-top:8px; }}

/* ── Frame glow (chrome) ── */
.card, .chart-wrap, .period-card, .sym-node, .table-wrap, .agent-node, .countdown-wrap, .chat-wrap, .margin-meter-track {{
  border-color: rgba(228,232,238,0.6) !important;
  box-shadow: 0 0 0 1px rgba(255,255,255,0.05), 0 0 16px rgba(228,232,238,0.34),
              0 0 42px rgba(225,229,235,0.15), inset 0 0 18px rgba(255,255,255,0.04);
  animation: frameGlow 6s ease-in-out infinite;
}}
@keyframes frameGlow {{
  0%,100% {{ box-shadow: 0 0 0 1px rgba(255,255,255,0.05), 0 0 16px rgba(228,232,238,0.34),
                        0 0 42px rgba(225,229,235,0.15), inset 0 0 18px rgba(255,255,255,0.04); }}
  50%     {{ box-shadow: 0 0 0 1px rgba(255,255,255,0.09), 0 0 26px rgba(240,243,247,0.5),
                        0 0 64px rgba(225,229,235,0.22), inset 0 0 22px rgba(255,255,255,0.06); }}
}}
.card:hover, .chart-wrap:hover, .period-card:hover, .sym-node:hover, .table-wrap:hover, .agent-node:hover, .countdown-wrap:hover {{
  border-color: rgba(245,247,250,0.8) !important;
  box-shadow: 0 0 0 1px rgba(255,255,255,0.12), 0 0 22px rgba(240,243,247,0.45),
              0 0 60px rgba(225,229,235,0.18), inset 0 0 26px rgba(255,255,255,0.07);
  animation: none;
}}
/* glowing chrome corner brackets */
.card::before, .chart-wrap::before, .sym-node::before, .table-wrap::before, .agent-node::before, .countdown-wrap::before {{
  filter: drop-shadow(0 0 3px rgba(255,255,255,0.95)) drop-shadow(0 0 9px rgba(255,255,255,0.5));
}}
</style>
</head>
<body>
<canvas id="bg-canvas"></canvas>
<div class="wrap">

<!-- HEADER -->
<header>
  <div class="logo">
    <div class="logo-diamond">
      <svg viewBox="0 0 120 80" xmlns="http://www.w3.org/2000/svg" xmlns:c2pa="http://c2pa.org/manifest">
        <defs>
          <linearGradient id="fc" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#f7f8fa"/><stop offset="0.38" stop-color="#c9cdd3"/><stop offset="0.58" stop-color="#6a7079"/><stop offset="0.8" stop-color="#e8eaee"/><stop offset="1" stop-color="#a3a9b1"/></linearGradient>
          <linearGradient id="fs" x1="0" y1="0" x2="1" y2="0"><stop offset="0" stop-color="rgba(0,0,0,0.5)"/><stop offset="0.28" stop-color="rgba(255,255,255,0.45)"/><stop offset="0.5" stop-color="rgba(255,255,255,0)"/><stop offset="1" stop-color="rgba(0,0,0,0.55)"/></linearGradient>
        </defs>
        <path d="M34.9 11.7 C34.6 18.9 36.5 24.7 40.5 24.7 C44.5 24.7 46.4 18.9 46.1 11.7 Q40.5 9.7 34.9 11.7 Z" fill="url(#fc)"/><path d="M34.9 11.7 C34.6 18.9 36.5 24.7 40.5 24.7 C44.5 24.7 46.4 18.9 46.1 11.7 Q40.5 9.7 34.9 11.7 Z" fill="url(#fs)"/><path d="M34.9 11.7 C34.6 18.9 36.5 24.7 40.5 24.7 C44.5 24.7 46.4 18.9 46.1 11.7 Q40.5 9.7 34.9 11.7 Z" fill="none" stroke="rgba(255,255,255,0.55)" stroke-width="0.5"/>
        <path d="M47.9 10.2 C47.6 18.2 49.5 24.7 53.5 24.7 C57.5 24.7 59.4 18.2 59.1 10.2 Q53.5 8.2 47.9 10.2 Z" fill="url(#fc)"/><path d="M47.9 10.2 C47.6 18.2 49.5 24.7 53.5 24.7 C57.5 24.7 59.4 18.2 59.1 10.2 Q53.5 8.2 47.9 10.2 Z" fill="url(#fs)"/><path d="M47.9 10.2 C47.6 18.2 49.5 24.7 53.5 24.7 C57.5 24.7 59.4 18.2 59.1 10.2 Q53.5 8.2 47.9 10.2 Z" fill="none" stroke="rgba(255,255,255,0.55)" stroke-width="0.5"/>
        <path d="M60.9 10.2 C60.6 18.2 62.5 24.7 66.5 24.7 C70.5 24.7 72.4 18.2 72.1 10.2 Q66.5 8.2 60.9 10.2 Z" fill="url(#fc)"/><path d="M60.9 10.2 C60.6 18.2 62.5 24.7 66.5 24.7 C70.5 24.7 72.4 18.2 72.1 10.2 Q66.5 8.2 60.9 10.2 Z" fill="url(#fs)"/><path d="M60.9 10.2 C60.6 18.2 62.5 24.7 66.5 24.7 C70.5 24.7 72.4 18.2 72.1 10.2 Q66.5 8.2 60.9 10.2 Z" fill="none" stroke="rgba(255,255,255,0.55)" stroke-width="0.5"/>
        <path d="M73.9 11.7 C73.6 18.9 75.5 24.7 79.5 24.7 C83.5 24.7 85.4 18.9 85.1 11.7 Q79.5 9.7 73.9 11.7 Z" fill="url(#fc)"/><path d="M73.9 11.7 C73.6 18.9 75.5 24.7 79.5 24.7 C83.5 24.7 85.4 18.9 85.1 11.7 Q79.5 9.7 73.9 11.7 Z" fill="url(#fs)"/><path d="M73.9 11.7 C73.6 18.9 75.5 24.7 79.5 24.7 C83.5 24.7 85.4 18.9 85.1 11.7 Q79.5 9.7 73.9 11.7 Z" fill="none" stroke="rgba(255,255,255,0.55)" stroke-width="0.5"/>
        <path d="M36.8 68.7 C36.5 62.4 38.3 57.2 42.0 57.2 C45.7 57.2 47.5 62.4 47.2 68.7 Q42.0 70.7 36.8 68.7 Z" fill="url(#fc)"/><path d="M36.8 68.7 C36.5 62.4 38.3 57.2 42.0 57.2 C45.7 57.2 47.5 62.4 47.2 68.7 Q42.0 70.7 36.8 68.7 Z" fill="url(#fs)"/><path d="M36.8 68.7 C36.5 62.4 38.3 57.2 42.0 57.2 C45.7 57.2 47.5 62.4 47.2 68.7 Q42.0 70.7 36.8 68.7 Z" fill="none" stroke="rgba(255,255,255,0.55)" stroke-width="0.5"/>
        <path d="M48.8 69.9 C48.5 63.0 50.3 57.4 54.0 57.4 C57.7 57.4 59.5 63.0 59.2 69.9 Q54.0 71.9 48.8 69.9 Z" fill="url(#fc)"/><path d="M48.8 69.9 C48.5 63.0 50.3 57.4 54.0 57.4 C57.7 57.4 59.5 63.0 59.2 69.9 Q54.0 71.9 48.8 69.9 Z" fill="url(#fs)"/><path d="M48.8 69.9 C48.5 63.0 50.3 57.4 54.0 57.4 C57.7 57.4 59.5 63.0 59.2 69.9 Q54.0 71.9 48.8 69.9 Z" fill="none" stroke="rgba(255,255,255,0.55)" stroke-width="0.5"/>
        <path d="M60.8 69.9 C60.5 63.0 62.3 57.4 66.0 57.4 C69.7 57.4 71.5 63.0 71.2 69.9 Q66.0 71.9 60.8 69.9 Z" fill="url(#fc)"/><path d="M60.8 69.9 C60.5 63.0 62.3 57.4 66.0 57.4 C69.7 57.4 71.5 63.0 71.2 69.9 Q66.0 71.9 60.8 69.9 Z" fill="url(#fs)"/><path d="M60.8 69.9 C60.5 63.0 62.3 57.4 66.0 57.4 C69.7 57.4 71.5 63.0 71.2 69.9 Q66.0 71.9 60.8 69.9 Z" fill="none" stroke="rgba(255,255,255,0.55)" stroke-width="0.5"/>
        <path d="M72.8 68.7 C72.5 62.4 74.3 57.2 78.0 57.2 C81.7 57.2 83.5 62.4 83.2 68.7 Q78.0 70.7 72.8 68.7 Z" fill="url(#fc)"/><path d="M72.8 68.7 C72.5 62.4 74.3 57.2 78.0 57.2 C81.7 57.2 83.5 62.4 83.2 68.7 Q78.0 70.7 72.8 68.7 Z" fill="url(#fs)"/><path d="M72.8 68.7 C72.5 62.4 74.3 57.2 78.0 57.2 C81.7 57.2 83.5 62.4 83.2 68.7 Q78.0 70.7 72.8 68.7 Z" fill="none" stroke="rgba(255,255,255,0.55)" stroke-width="0.5"/>
        <path d="M17.5 15.8 C15.0 28.9 25.5 40.5 29.5 44.8 C29.2 33.2 30.8 26.0 30.5 15.3 Q24.0 13.3 17.5 15.8 Z" fill="url(#fc)"/><path d="M17.5 15.8 C15.0 28.9 25.5 40.5 29.5 44.8 C29.2 33.2 30.8 26.0 30.5 15.3 Q24.0 13.3 17.5 15.8 Z" fill="url(#fs)"/><path d="M17.5 15.8 C15.0 28.9 25.5 40.5 29.5 44.8 C29.2 33.2 30.8 26.0 30.5 15.3 Q24.0 13.3 17.5 15.8 Z" fill="none" stroke="rgba(255,255,255,0.55)" stroke-width="0.5"/>
        <path d="M102.5 15.8 C105.0 28.9 94.5 40.5 90.5 44.8 C90.8 33.2 89.2 26.0 89.5 15.3 Q96.0 13.3 102.5 15.8 Z" fill="url(#fc)"/><path d="M102.5 15.8 C105.0 28.9 94.5 40.5 90.5 44.8 C90.8 33.2 89.2 26.0 89.5 15.3 Q96.0 13.3 102.5 15.8 Z" fill="url(#fs)"/><path d="M102.5 15.8 C105.0 28.9 94.5 40.5 90.5 44.8 C90.8 33.2 89.2 26.0 89.5 15.3 Q96.0 13.3 102.5 15.8 Z" fill="none" stroke="rgba(255,255,255,0.55)" stroke-width="0.5"/>
        <path d="M20.2 65.4 C17.7 55.5 27.5 46.7 31.5 43.4 C31.2 52.2 32.1 57.7 31.8 65.9 Q26.0 67.9 20.2 65.4 Z" fill="url(#fc)"/><path d="M20.2 65.4 C17.7 55.5 27.5 46.7 31.5 43.4 C31.2 52.2 32.1 57.7 31.8 65.9 Q26.0 67.9 20.2 65.4 Z" fill="url(#fs)"/><path d="M20.2 65.4 C17.7 55.5 27.5 46.7 31.5 43.4 C31.2 52.2 32.1 57.7 31.8 65.9 Q26.0 67.9 20.2 65.4 Z" fill="none" stroke="rgba(255,255,255,0.55)" stroke-width="0.5"/>
        <path d="M99.8 65.4 C102.3 55.5 92.5 46.7 88.5 43.4 C88.8 52.2 87.9 57.7 88.2 65.9 Q94.0 67.9 99.8 65.4 Z" fill="url(#fc)"/><path d="M99.8 65.4 C102.3 55.5 92.5 46.7 88.5 43.4 C88.8 52.2 87.9 57.7 88.2 65.9 Q94.0 67.9 99.8 65.4 Z" fill="url(#fs)"/><path d="M99.8 65.4 C102.3 55.5 92.5 46.7 88.5 43.4 C88.8 52.2 87.9 57.7 88.2 65.9 Q94.0 67.9 99.8 65.4 Z" fill="none" stroke="rgba(255,255,255,0.55)" stroke-width="0.5"/>
      <metadata><c2pa:manifest>AAAWgmp1bWIAAAAeanVtZGMycGEAEQAQgAAAqgA4m3EDYzJwYQAAABZcanVtYgAAAEdqdW1kYzJtYQARABCAAACqADibcQN1cm46YzJwYTowYTU2M2M3MC04MGVkLTQ4ZDEtYmU2NS1iZWE0OTgxMDhmNTkAAAADl2p1bWIAAAApanVtZGMyYXMAEQAQgAAAqgA4m3EDYzJwYS5hc3NlcnRpb25zAAAAALxqdW1iAAAARGp1bWRjYm9yABEAEIAAAKoAOJtxE2MycGEuaW5ncmVkaWVudC52MwAAAAAYYzJzaAICxStNJgReTgR6VRxR/18AAABwY2JvcqNpZGM6Zm9ybWF0bWltYWdlL3N2Zyt4bWxqaW5zdGFuY2VJRHgseG1wOmlpZDo4MjI4OWMxZS0xMTk1LTQ1YjYtYWQzYS1iZTUxZDVjZjZlNGRscmVsYXRpb25zaGlwaHBhcmVudE9mAAAB4mp1bWIAAABBanVtZGNib3IAEQAQgAAAqgA4m3ETYzJwYS5hY3Rpb25zLnYyAAAAABhjMnNohlMeQzIkOkQBAVqn6HAS5QAAAZljYm9yomdhY3Rpb25zgqJmYWN0aW9ua2MycGEub3BlbmVkanBhcmFtZXRlcnOha2luZ3JlZGllbnRzgaJjdXJseC1zZWxmI2p1bWJmPWMycGEuYXNzZXJ0aW9ucy9jMnBhLmluZ3JlZGllbnQudjNkaGFzaFggaDGDmpSPMBKH9ZmxLjRFivGd6kWOOKWLLSRwHtij0LWkZmFjdGlvbngdY29tLmFudGhyb3BpYy5jbGF1ZGUucHJvdmlkZWRqcGFyYW1ldGVyc6F4H2NvbS5hbnRocm9waWMub3JpZ2luLWNvbmZpZGVuY2VndW5rbm93bmtkZXNjcmlwdGlvbnhmQ2xhdWRlIHByb3ZpZGVkIHRoaXMgZmlsZSBhdCB0aGUgcmVxdWVzdCBvZiBhIHVzZXIgYW5kIG1heSBoYXZlIGNyZWF0ZWQgb3IgbW9kaWZpZWQgdGhlIGZpbGUgY29udGVudHMubXNvZnR3YXJlQWdlbnShZG5hbWVmQ2xhdWRlcmFsbEFjdGlvbnNJbmNsdWRlZPUAAADIanVtYgAAAEBqdW1kY2JvcgARABCAAACqADibcRNjMnBhLmhhc2guZGF0YQAAAAAYYzJzaKPOFfZpoQoYcTGyKwpCqA4AAACAY2JvcqVjYWxnZnNoYTI1NmNwYWRMAAAAAAAAAAAAAAAAZGhhc2hYIImOUS3zIQd7oDmgk4lH3gQj84M9wH+6xg59Xc06LM68ZG5hbWVuanVtYmYgbWFuaWZlc3RqZXhjbHVzaW9uc4GiZXN0YXJ0GRbGZmxlbmd0aBkeBAAAAj5qdW1iAAAAJ2p1bWRjMmNsABEAEIAAAKoAOJtxA2MycGEuY2xhaW0udjIAAAACD2Nib3KlY2FsZ2ZzaGEyNTZpc2lnbmF0dXJleE1zZWxmI2p1bWJmPS9jMnBhL3VybjpjMnBhOjBhNTYzYzcwLTgwZWQtNDhkMS1iZTY1LWJlYTQ5ODEwOGY1OS9jMnBhLnNpZ25hdHVyZWppbnN0YW5jZUlEeCx4bXA6aWlkOmFiMDA2MTg2LWE0NTgtNDY4MC1hMzM0LTE3NWM0NTBlYjU5N3JjcmVhdGVkX2Fzc2VydGlvbnODomN1cmx4LXNlbGYjanVtYmY9YzJwYS5hc3NlcnRpb25zL2MycGEuaW5ncmVkaWVudC52M2RoYXNoWCBoMYOalI8wEof1mbEuNEWK8Z3qRY44pYstJHAe2KPQtaJjdXJseCpzZWxmI2p1bWJmPWMycGEuYXNzZXJ0aW9ucy9jMnBhLmFjdGlvbnMudjJkaGFzaFggIwYOEonTOE9/G+Cy8IM/H2q5KY8N7uJUOcH8Hp+BP+qiY3VybHgpc2VsZiNqdW1iZj1jMnBhLmFzc2VydGlvbnMvYzJwYS5oYXNoLmRhdGFkaGFzaFggRdMxMSEpOk7CDuXLivBDL2J2bGn8YjLQD2zW2jnmm0t0Y2xhaW1fZ2VuZXJhdG9yX2luZm+jZG5hbWVvQW50aHJvcGljIEZpbGVzZ3ZlcnNpb25lMS4wLjBrc3BlY1ZlcnNpb25lMi40LjAAABA4anVtYgAAAChqdW1kYzJjcwARABCAAACqADibcQNjMnBhLnNpZ25hdHVyZQAAABAIY2JvctKEWQISogEmGCFZAgowggIGMIIBjaADAgECAhRA5aAK7sI50L64g/oGQgU9Z1UTADAKBggqhkjOPQQDAzBJMRcwFQYDVQQKEw5BbnRocm9waWMsIFBCQzEuMCwGA1UEAxMlQW50aHJvcGljIENvbnRlbnQgQ3JlZGVudGlhbHMgUm9vdCBDQTAeFw0yNjA4MDcxODQzNTZaFw0yODA4MDYxOTQzNTZaMEQxFzAVBgNVBAoTDkFudGhyb3BpYywgUEJDMSkwJwYDVQQDEyBBbnRocm9waWMgQ2xhdWRlIENvbnRlbnQgU2lnbmluZzBZMBMGByqGSM49AgEGCCqGSM49AwEHA0IABJh6CmvLUBgFFNU0vUKlOVtE6djd17L5SuwX0LemFisBM3dkd/3cyjxFA3Qo5S46fX0/ihY0VZ7mfb9KF703t5OjWDBWMA4GA1UdDwEB/wQEAwIHgDAVBgNVHSUEDjAMBgorBgEEAYPoXgIBMAwGA1UdEwEB/wQCMAAwHwYDVR0jBBgwFoAUzlHiBIFOZFsj+OPEz5o+nMHXXMIwCgYIKoZIzj0EAwMDZwAwZAIwMXMdFJ4BetLLVY7ORuE9noqbbAZOZn/aArXyTwFAZfKrPzxF2vPoJNf1+UCdg1XGAjBwX1zd9WGqYkqmL5SFqw1QySjr1zJfpJM9+1rdDwSPLMOPOjKuiXjoU/pUUeG9RwmhY3BhZFkNngAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAPZYQBxDyrb2gJxqaG+EYowWcHmBYgHVfkxhgCtJz5dK4lUUjr6eh3QCdInuPy67mwC9rVzr8WgI73JrP5NZLxrmcqY=</c2pa:manifest></metadata></svg>
    </div>
    <div class="logo-text">
      <div class="logo-title">SNUTS</div>
      <div class="logo-sub">TRADING ENGINE // HAYDEN CORP</div>
    </div>
  </div>
  <div class="header-right">
    <div class="clock">{now_str}</div>
    <div class="mode-badge">{MODE.upper()} MODE // PHASE {PHASE}</div>
    <button class="refresh-btn" onclick="location.href='/clips'" title="Vault Clips tracker">▶ CLIPS</button>
    <button class="refresh-btn" onclick="location.reload()" title="Reload dashboard data">⟳ REFRESH</button>
  </div>
</header>

<!-- STATUS CARDS -->
<div class="section-label">SYSTEM STATUS</div>
<div class="grid">
  <div class="card">
    <div class="card-label">System</div>
    <div class="card-value glow-purple" style="color:var(--purple2);font-size:.92rem">● {mkt_txt}</div>
    <div class="card-sub" style="color:{mkt_clr}">MARKETS {"OPEN" if market_open else "CLOSED"}</div>
  </div>
  <div class="card">
    <div class="card-label">Circuit Breaker</div>
    <div class="card-value" style="color:{cb_clr}">{cb['status'].upper()}</div>
    <div class="card-sub">{cb['reason'][:35]}</div>
  </div>
  <div class="card">
    <div class="card-label">Regime</div>
    <div class="card-value" style="color:{regime_clr};font-size:.78rem">{regime.replace('_',' ')}</div>
    <div class="card-sub">BIAS: {bias}</div>
  </div>
  <div class="card">
    <div class="card-label">Open Positions</div>
    <div class="card-value glow-purple" style="color:var(--purple2)">{len(trades_open)}</div>
    <div class="card-sub">MAX: {MAX_CONCURRENT}</div>
  </div>
  <div class="card">
    <div class="card-label">Win Rate</div>
    <div class="card-value glow-gold" style="color:var(--gold)">{win_rate}</div>
    <div class="card-sub">{wins}W · {losses}L · {total_trades}</div>
  </div>
  <div class="card">
    <div class="card-label">Total P&amp;L</div>
    <div class="card-value" style="color:{pnl_clr}">${total_pnl:+.2f}</div>
    <div class="card-sub">PAPER ACCOUNT</div>
  </div>
  <div class="card">
    <div class="card-label">VIX Index</div>
    <div class="card-value" style="color:var(--text)">{vix}</div>
    <div class="card-sub">{vix_regime}</div>
  </div>
  <div class="card">
    <div class="card-label">Fear &amp; Greed</div>
    <div class="card-value glow-gold" style="color:var(--gold)">{fear_greed}</div>
    <div class="card-sub">{fg_label.upper()}</div>
  </div>
  <div class="card">
    <div class="card-label">DXY Trend</div>
    <div class="card-value" style="color:var(--text);font-size:.82rem">{dxy}</div>
    <div class="card-sub">DOLLAR STRENGTH</div>
  </div>
  <div class="card">
    <div class="card-label">Size Multiplier</div>
    <div class="card-value glow-gold" style="color:var(--gold)">{sizing}×</div>
    <div class="card-sub">DYNAMIC RISK</div>
  </div>
  <div class="card">
    <div class="card-label">Margin Used</div>
    <div class="card-value" style="color:{margin_clr}">${margin_used:,.2f}</div>
    <div class="card-sub">{margin_pct:.1f}% OF ${account_size:,.0f}</div>
  </div>
  <div class="card">
    <div class="card-label">Margin Available</div>
    <div class="card-value" style="color:var(--text)">${margin_avail:,.2f}</div>
    <div class="card-sub">{margin['open_positions']} POSITION(S) OPEN</div>
  </div>
</div>

<!-- MARGIN METER -->
<div class="margin-meter-wrap">
  <div class="margin-meter-track">
    <div class="margin-meter-fill" style="width:{min(margin_pct,100)}%;background:{margin_clr}"></div>
  </div>
  <div class="margin-meter-label mono dim">MARGIN UTILIZATION — {margin_pct:.1f}%</div>
</div>

<!-- TODAY'S PERFORMANCE -->
<div class="section-label">TODAY'S WIN / LOSS</div>
<div class="chart-wrap">
  <div class="chart-bars">
    <div class="chart-col">
      <div class="chart-bar-count" style="color:#FFFFFF">{t_wins}</div>
      <div class="chart-bar" style="height:{win_bar_h}%;background:#FFFFFF;color:#FFFFFF"></div>
      <div class="chart-bar-label">WINS</div>
    </div>
    <div class="chart-col">
      <div class="chart-bar-count" style="color:#000;text-shadow:0 0 1px #fff,0 0 1px #fff,0 0 2px #fff,0 0 3px rgba(255,255,255,.85),0 0 10px rgba(255,255,255,.4)">{t_losses}</div>
      <div class="chart-bar" style="height:{loss_bar_h}%;background:#000;color:#000;border:1px solid rgba(255,255,255,.75);box-shadow:0 0 10px rgba(255,255,255,.65),0 0 22px rgba(255,255,255,.3)"></div>
      <div class="chart-bar-label">LOSSES</div>
    </div>
  </div>
  <div class="chart-side">
    <div><div class="chart-side-label">TRADES TODAY</div><div class="chart-side-val" style="color:var(--text)">{t_total}</div></div>
    <div><div class="chart-side-label">BREAKEVEN</div><div class="chart-side-val" style="color:var(--dim)">{t_be}</div></div>
    <div><div class="chart-side-label">WIN RATE</div><div class="chart-side-val glow-gold" style="color:var(--gold)">{t_win_rate_str}</div></div>
    <div><div class="chart-side-label">TODAY P&amp;L</div><div class="chart-side-val" style="color:{t_pnl_clr}">${t_pnl:+.2f}</div></div>
  </div>
</div>

<!-- WIN/LOSS BY PERIOD -->
<div class="section-label">WIN / LOSS BY PERIOD</div>
<div class="period-grid">
{period_grid_html}
</div>

<!-- OPEN POSITIONS -->
<div class="section-label">OPEN POSITIONS</div>
{positions_html}

<!-- SYMBOL INTELLIGENCE -->
<div class="section-label">SYMBOL INTELLIGENCE</div>
<div class="sym-row">
{sym_bias_html if sym_bias_html else '<span style="color:var(--dim);font-size:.73rem;font-family:Space Mono,monospace;letter-spacing:2px">AWAITING REGIME CLASSIFICATION...</span>'}
</div>

<!-- STRATEGY BREAKDOWN -->
<div class="section-label">STRATEGY PERFORMANCE ({range_label}) &nbsp; {range_links}</div>
<div style="margin-bottom:6px;color:var(--dim);font-size:.68rem;letter-spacing:1px;font-family:'Space Mono',monospace">BY STRATEGY (ALL SYMBOLS COMBINED)</div>
{by_strategy_html}
<div style="margin:14px 0 6px;color:var(--dim);font-size:.68rem;letter-spacing:1px;font-family:'Space Mono',monospace">BY STRATEGY + SYMBOL</div>
{breakdown_html}

<!-- QQQ OPTIONS SHADOW -->
<div class="section-label">QQQ OPTIONS SHADOW (RECORD ONLY)</div>
{shadow_html}

<!-- CHAT -->
<div class="section-label">ASK HAYDEN</div>
<div class="chat-wrap">
  <div class="chat-log" id="chat-log">
    <div class="chat-msg bot"><span class="who">HAYDEN</span><span class="body">Ask me about open trades, strategy performance, margin, or today's P&amp;L.</span></div>
  </div>
  <div class="chat-input-row">
    <input type="text" id="chat-input" placeholder="e.g. how is ict_5step doing this week?" autocomplete="off">
    <button id="chat-send">SEND</button>
  </div>
  <div class="chat-hint">Answers are generated live from the current account/trade data.</div>
</div>

<!-- AGENT MAP -->
<div class="section-label">ACTIVE AGENTS</div>
<div class="agent-map">
  <div class="agent-node">
    <div class="agent-ping"></div>
    <div class="agent-icon">◈</div>
    <div class="agent-name">INTEL</div>
    <div class="agent-status">VIX · DXY<br>FEAR &amp; GREED</div>
    <div class="agent-freq">↻ 15 MIN</div>
  </div>
  <div class="agent-node">
    <div class="agent-ping"></div>
    <div class="agent-icon">⬡</div>
    <div class="agent-name">REGIME</div>
    <div class="agent-status">CLAUDE AI<br>WEB SEARCH</div>
    <div class="agent-freq">↻ 30 MIN</div>
  </div>
  <div class="agent-node">
    <div class="agent-ping"></div>
    <div class="agent-icon">⚠</div>
    <div class="agent-name">RISK</div>
    <div class="agent-status">DRAWDOWN<br>SIZING SCALE</div>
    <div class="agent-freq">↻ 60 SEC</div>
  </div>
  <div class="agent-node">
    <div class="agent-ping"></div>
    <div class="agent-icon">◎</div>
    <div class="agent-name">MONITOR</div>
    <div class="agent-status">BE · PARTIAL<br>TP / SL</div>
    <div class="agent-freq">↻ 30 SEC</div>
  </div>
  <div class="agent-node">
    <div class="agent-ping"></div>
    <div class="agent-icon">⊞</div>
    <div class="agent-name">SCANNER</div>
    <div class="agent-status">6 STRATEGIES<br>8 MARKETS</div>
    <div class="agent-freq">↻ 5 MIN</div>
  </div>
  <div class="agent-node">
    <div class="agent-ping"></div>
    <div class="agent-icon">∿</div>
    <div class="agent-name">CALIBRATE</div>
    <div class="agent-status">SELF-LEARNING<br>WEIGHT ADJ</div>
    <div class="agent-freq">↻ 25 TRADES</div>
  </div>
  <div class="agent-node">
    <div class="agent-ping"></div>
    <div class="agent-icon">☀</div>
    <div class="agent-name">BRIEFING</div>
    <div class="agent-status">DAILY INTEL<br>MARKET SUMMARY</div>
    <div class="agent-freq">↻ 08:00 EST</div>
  </div>
  <div class="agent-node" style="border-color:rgba(58,58,60,0.3);opacity:.4;border-style:dashed">
    <div class="agent-icon" style="border-color:var(--dim);color:var(--dim)">+</div>
    <div class="agent-name" style="color:var(--dim)">EXPAND</div>
    <div class="agent-status">SLOT AVAILABLE</div>
    <div class="agent-freq">OFFLINE</div>
  </div>
</div>

{countdown_html}

<!-- FOOTER -->
<footer>
  <div class="footer-txt"><span class="live-dot"></span>LIVE · AUTO-REFRESH 30S</div>
  <div class="footer-txt">SNUTS ENGINE v2.0 // {now_str}</div>
</footer>

</div>

<script>
// CANVAS BACKGROUND — grid + light beams + rising chrome spheres + falling diamonds
var canvas = document.getElementById('bg-canvas');
var c = canvas.getContext('2d');
var W, H;
function resize() {{ W = canvas.width = window.innerWidth; H = canvas.height = window.innerHeight; }}
resize();
window.addEventListener('resize', resize);

// ── REALISTIC ROUND BRILLIANT DIAMONDS (3D, 57 facets, studio-lit) ──
// Ideal-cut proportions: table 57% of diameter, crown 16%, pavilion 43%.
// Each facet's brightness comes from the light it reflects toward the viewer,
// so facets flash black/white as the stone turns — the way real diamonds do.
var FIRE = 0.3;   // rainbow "fire" flashes: 0 = pure black/white, 1 = strong

var DIAMOND_MESH = (function() {{
  var rt = 0.57, hc = 0.32, pd = 0.86, rs = 0.79, rl = 0.48, gt = 0.025;
  function crownH(r) {{ return hc * (1 - r) / (1 - rt); }}
  function pavH(r) {{ return -gt - pd * (1 - r); }}
  function P(r, deg, h) {{ var a = deg * Math.PI / 180; return [r * Math.cos(a), h, r * Math.sin(a)]; }}
  var F = [], k, a;
  var tab = []; for (k = 0; k < 8; k++) tab.push(P(rt, k * 45, hc));
  F.push({{ v: tab, kind: 'table' }});
  for (k = 0; k < 8; k++) {{
    a = k * 45;
    var T0 = P(rt, a, hc), T1 = P(rt, a + 45, hc);
    var S = P(rs, a + 22.5, crownH(rs)), Sp = P(rs, a - 22.5, crownH(rs));
    var G0 = P(1, a, 0), Gh = P(1, a + 22.5, 0), G1 = P(1, a + 45, 0);
    var B0 = P(1, a, -gt), Bh = P(1, a + 22.5, -gt), B1 = P(1, a + 45, -gt);
    var L = P(rl, a + 22.5, pavH(rl)), Lp = P(rl, a - 22.5, pavH(rl)), C = [0, -gt - pd, 0];
    F.push({{ v: [T0, T1, S], kind: 'star' }});
    F.push({{ v: [T0, Sp, G0, S], kind: 'bezel' }});
    F.push({{ v: [S, G0, Gh], kind: 'ugirdle' }});
    F.push({{ v: [S, Gh, G1], kind: 'ugirdle' }});
    F.push({{ v: [G0, B0, Bh, Gh], kind: 'girdle' }});
    F.push({{ v: [Gh, Bh, B1, G1], kind: 'girdle' }});
    F.push({{ v: [B0, Lp, C, L], kind: 'main' }});
    F.push({{ v: [B0, Bh, L], kind: 'lgirdle' }});
    F.push({{ v: [Bh, B1, L], kind: 'lgirdle' }});
  }}
  // outward unit normals (origin is inside the stone)
  F.forEach(function(f) {{
    var v = f.v, a0 = v[0], a1 = v[1], a2 = v[2];
    var u = [a1[0] - a0[0], a1[1] - a0[1], a1[2] - a0[2]], w = [a2[0] - a0[0], a2[1] - a0[1], a2[2] - a0[2]];
    var n = [u[1] * w[2] - u[2] * w[1], u[2] * w[0] - u[0] * w[2], u[0] * w[1] - u[1] * w[0]];
    var cx = 0, cy = 0, cz = 0;
    v.forEach(function(p) {{ cx += p[0]; cy += p[1]; cz += p[2]; }});
    if (n[0] * cx + n[1] * cy + n[2] * cz < 0) {{ n = [-n[0], -n[1], -n[2]]; }}
    var len = Math.sqrt(n[0] * n[0] + n[1] * n[1] + n[2] * n[2]) || 1;
    f.n = [n[0] / len, n[1] / len, n[2] / len];
  }});
  return F;
}})();

// Studio environment: overhead softbox, a key light, a rim light and strip lights.
function diamondEnv(R) {{
  var up = Math.max(0, R[1]);
  var az = Math.atan2(R[0], R[2]);
  var key = Math.pow(Math.max(0, R[0] * 0.5 + R[1] * 0.7 + R[2] * 0.5), 14);
  var rim = Math.pow(Math.max(0, -R[0] * 0.62 + R[1] * 0.3 + R[2] * 0.72), 20) * 0.85;
  var strips = Math.pow(0.5 + 0.5 * Math.sin(az * 5 + 1.3), 8) * up * 0.55;
  return Math.min(1, 0.03 + 0.45 * Math.pow(up, 3) + key * 1.25 + rim + strips);
}}

function Diamond(spread) {{ this.reset(spread); }}
Diamond.prototype.reset = function(spread) {{
  this.x = Math.random() * W;
  this.y = spread ? Math.random() * H : -90 - Math.random() * 300;
  this.s = 14 + Math.random() * 30;                       // radius in px
  this.vy = 0.15 + Math.random() * 0.38;
  this.vx = (Math.random() - 0.5) * 0.18;
  this.theta = Math.random() * Math.PI * 2;               // spin around the vertical axis
  this.w = (0.003 + Math.random() * 0.009) * (Math.random() < 0.5 ? -1 : 1);
  this.psi0 = 0.32 + Math.random() * 0.42;                // tilt toward the viewer (see the table)
  this.roll = (Math.random() - 0.5) * 0.7;
  this.phase = Math.random() * Math.PI * 2;
  this.op = 0.45 + Math.random() * 0.45;
}};
Diamond.prototype.update = function(t) {{
  this.y += this.vy; this.x += this.vx; this.theta += this.w;
  this.psi = this.psi0 + 0.12 * Math.sin((t || 0) * 0.0006 + this.phase);
  if (this.y > H + 90) this.reset(false);
}};
Diamond.prototype.draw = function(cx, t) {{
  var s = this.s, ct = Math.cos(this.theta), st = Math.sin(this.theta);
  var psi = this.psi || this.psi0, cp = Math.cos(psi), sp = Math.sin(psi);
  function xf(p) {{                                        // yaw, then pitch
    var x1 = p[0] * ct + p[2] * st, z1 = -p[0] * st + p[2] * ct, y1 = p[1];
    return [x1, y1 * cp - z1 * sp, y1 * sp + z1 * cp];
  }}
  cx.save();
  cx.translate(this.x, this.y);
  cx.rotate(this.roll);
  cx.globalAlpha = this.op;

  // faint halo behind the stone
  var halo = cx.createRadialGradient(0, 0, 0, 0, 0, s * 1.6);
  halo.addColorStop(0, 'rgba(255,255,255,0.07)'); halo.addColorStop(1, 'rgba(255,255,255,0)');
  cx.fillStyle = halo; cx.beginPath(); cx.arc(0, 0, s * 1.6, 0, Math.PI * 2); cx.fill();

  var best = null, bestB = 0, self = this;
  function poly(f) {{
    var pts = f.v.map(function(p) {{ var q = xf(p); return [q[0] * s, -q[1] * s]; }});
    cx.beginPath(); cx.moveTo(pts[0][0], pts[0][1]);
    for (var j = 1; j < pts.length; j++) cx.lineTo(pts[j][0], pts[j][1]);
    cx.closePath();
    return pts;
  }}
  function tone(b) {{ b = Math.pow(Math.min(1, b), 1.45); var g = Math.round(4 + 251 * b); return 'rgb(' + g + ',' + g + ',' + Math.min(255, g + 5) + ')'; }}

  // Pass 1 — the back of the pavilion, seen THROUGH the crown (internal reflections)
  for (var i = 0; i < DIAMOND_MESH.length; i++) {{
    var f = DIAMOND_MESH[i];
    if (f.kind !== 'main' && f.kind !== 'lgirdle') continue;
    var n = xf(f.n);
    if (n[2] >= 0) continue;
    var d = -n[2];
    var R = [-2 * d * n[0], -2 * d * n[1], -2 * d * n[2] - 1];
    var b = diamondEnv([R[0], Math.abs(R[1]), R[2]]) * 0.95;
    poly(f);
    cx.globalAlpha = self.op;
    cx.fillStyle = tone(b); cx.fill();
  }}

  // Pass 2 — the facets facing us; crown/table are glass, so partly see-through
  for (var i2 = 0; i2 < DIAMOND_MESH.length; i2++) {{
    var f2 = DIAMOND_MESH[i2], n2 = xf(f2.n);
    if (n2[2] <= 0.015) continue;
    var d2 = n2[2];
    var R2 = [2 * d2 * n2[0], 2 * d2 * n2[1], 2 * d2 * n2[2] - 1];
    var b2 = diamondEnv(R2);
    if (f2.kind === 'girdle') b2 = 0.22 + b2 * 0.45;
    if (f2.kind === 'main' || f2.kind === 'lgirdle') b2 = 0.16 + b2 * 0.84;
    var alpha = f2.kind === 'table' ? 0.5 : ((f2.kind === 'star' || f2.kind === 'bezel' || f2.kind === 'ugirdle') ? 0.78 : 1.0);
    var pts = poly(f2);
    cx.globalAlpha = self.op * alpha;
    cx.fillStyle = tone(b2); cx.fill();
    if (FIRE > 0 && b2 > 0.5 && ((i2 * 7 + Math.floor(self.theta * 6)) % 11 === 0)) {{
      var hue = (i2 * 47 + self.theta * 90) % 360;
      cx.fillStyle = 'hsla(' + hue + ',95%,62%,' + (FIRE * 0.45 * b2) + ')';
      cx.fill();
    }}
    cx.globalAlpha = self.op;
    cx.strokeStyle = 'rgba(255,255,255,' + (0.08 + 0.3 * b2) + ')';
    cx.lineWidth = 0.5; cx.stroke();
    if (b2 > bestB) {{
      bestB = b2;
      var mx = 0, my = 0; pts.forEach(function(p) {{ mx += p[0]; my += p[1]; }});
      best = [mx / pts.length, my / pts.length];
    }}
  }}
  cx.globalAlpha = self.op;

  // star glint where a facet catches the light
  var tw = 0.55 + 0.45 * Math.sin(t * 0.004 + this.phase);
  var glint = Math.max(0, (bestB - 0.82) / 0.18) * tw;
  if (best && glint > 0.02) {{
    cx.globalAlpha = this.op * glint;
    var gr = cx.createRadialGradient(best[0], best[1], 0, best[0], best[1], s * 0.45);
    gr.addColorStop(0, 'rgba(255,255,255,0.95)'); gr.addColorStop(1, 'rgba(255,255,255,0)');
    cx.fillStyle = gr; cx.beginPath(); cx.arc(best[0], best[1], s * 0.45, 0, Math.PI * 2); cx.fill();
    var L = s * (0.9 + 0.5 * glint);
    [[1, 0, 1], [0, 1, 1], [0.7, 0.7, 0.45], [0.7, -0.7, 0.45]].forEach(function(r) {{
      var len = L * r[2];
      var lg = cx.createLinearGradient(best[0] - r[0] * len, best[1] - r[1] * len, best[0] + r[0] * len, best[1] + r[1] * len);
      lg.addColorStop(0, 'rgba(255,255,255,0)'); lg.addColorStop(0.5, 'rgba(255,255,255,0.95)'); lg.addColorStop(1, 'rgba(255,255,255,0)');
      cx.strokeStyle = lg; cx.lineWidth = r[2] > 0.5 ? 1.2 : 0.7;
      cx.beginPath(); cx.moveTo(best[0] - r[0] * len, best[1] - r[1] * len); cx.lineTo(best[0] + r[0] * len, best[1] + r[1] * len); cx.stroke();
    }});
  }}
  cx.restore();
}};

// ── CHROME SPHERES (liquid-metal balls that drift upward) ──
// Classic chrome look: bright sky above a sharp horizon, dark floor below it,
// a floor bounce at the bottom edge, moving strip-light reflections, a hot
// specular highlight and a dark rim.
function ChromeOrb(spread) {{ this.reset(spread); }}
ChromeOrb.prototype.reset = function(spread) {{
  this.r = 14 + Math.random() * 34;
  this.x = Math.random() * W;
  this.y = spread ? Math.random() * H : H + this.r + 40 + Math.random() * 200;
  this.vy = -(0.08 + Math.random() * 0.22);
  this.sway = 0.25 + Math.random() * 0.6;
  this.phase = Math.random() * Math.PI * 2;
  this.spin = 0.0004 + Math.random() * 0.0008;
  this.op = 0.6 + Math.random() * 0.35;
}};
ChromeOrb.prototype.update = function(t) {{
  this.y += this.vy;
  this.x += Math.sin((t || 0) * 0.0004 + this.phase) * this.sway * 0.25;
  if (this.y < -this.r - 60) this.reset(false);
}};
ChromeOrb.prototype.draw = function(cx, t) {{
  var r = this.r, a = (t || 0) * this.spin + this.phase;
  cx.save();
  cx.translate(this.x, this.y);
  cx.globalAlpha = this.op;

  // soft halo
  var halo = cx.createRadialGradient(0, 0, r * 0.9, 0, 0, r * 1.8);
  halo.addColorStop(0, 'rgba(220,224,230,0.10)'); halo.addColorStop(1, 'rgba(220,224,230,0)');
  cx.fillStyle = halo; cx.beginPath(); cx.arc(0, 0, r * 1.8, 0, Math.PI * 2); cx.fill();

  cx.beginPath(); cx.arc(0, 0, r, 0, Math.PI * 2); cx.clip();

  // sky -> curved horizon -> floor (the horizon bends with the ball, edges higher)
  var hz = r * (0.2 + 0.05 * Math.sin(a * 0.7)), bend = r * 0.26;
  var sky = cx.createLinearGradient(0, -r, 0, hz);
  sky.addColorStop(0, '#fbfcfd'); sky.addColorStop(0.5, '#cfd3d9'); sky.addColorStop(0.9, '#737a83'); sky.addColorStop(1, '#3a3f46');
  cx.fillStyle = sky; cx.fillRect(-r, -r, 2 * r, 2 * r);
  cx.beginPath();
  cx.moveTo(-r, hz - bend); cx.quadraticCurveTo(0, hz + bend * 0.9, r, hz - bend);
  cx.lineTo(r, r); cx.lineTo(-r, r); cx.closePath();
  var floor = cx.createLinearGradient(0, hz - bend, 0, r);
  floor.addColorStop(0, '#08090b'); floor.addColorStop(0.45, '#262a30'); floor.addColorStop(0.8, '#6a717a'); floor.addColorStop(1, '#c4c9d0');
  cx.fillStyle = floor; cx.fill();

  // sharp bright horizon line along the same curve
  cx.beginPath();
  cx.moveTo(-r, hz - bend); cx.quadraticCurveTo(0, hz + bend * 0.9, r, hz - bend);
  cx.strokeStyle = 'rgba(255,255,255,0.9)'; cx.lineWidth = Math.max(1, r * 0.035); cx.stroke();
  cx.strokeStyle = 'rgba(255,255,255,0.25)'; cx.lineWidth = Math.max(2, r * 0.12); cx.stroke();

  // strip-light reflections, bowed by the curvature, sliding as the ball turns
  for (var k = 0; k < 3; k++) {{
    var u = Math.sin(a + k * 2.1);
    var x0 = u * r * 0.85, w = r * (0.04 + 0.05 * (1 - Math.abs(u)));
    var top = -r * Math.sqrt(Math.max(0, 1 - u * u)) * 0.92, bot = hz - bend * (0.2 + 0.8 * u * u);
    var bow = -u * r * 0.18;
    cx.beginPath();
    cx.moveTo(x0 - w, top + w); cx.quadraticCurveTo(x0 - w + bow, (top + bot) / 2, x0 - w * 0.5, bot);
    cx.lineTo(x0 + w * 0.5, bot); cx.quadraticCurveTo(x0 + w + bow, (top + bot) / 2, x0 + w, top + w);
    cx.closePath();
    cx.fillStyle = 'rgba(255,255,255,' + (0.4 * (1 - Math.abs(u) * 0.55)) + ')';
    cx.fill();
  }}

  // dark reflection of the room in the lower half
  cx.fillStyle = 'rgba(0,0,0,0.35)';
  cx.beginPath(); cx.ellipse(-r * 0.15, r * 0.45, r * 0.55, r * 0.22, -0.2, 0, Math.PI * 2); cx.fill();

  // specular hotspot
  var hs = cx.createRadialGradient(-r * 0.36, -r * 0.42, 0, -r * 0.36, -r * 0.42, r * 0.42);
  hs.addColorStop(0, 'rgba(255,255,255,1)'); hs.addColorStop(0.25, 'rgba(255,255,255,0.75)'); hs.addColorStop(1, 'rgba(255,255,255,0)');
  cx.fillStyle = hs; cx.fillRect(-r, -r, 2 * r, 2 * r);

  // rim darkening (Fresnel edge) + thin bright rim on the lit side
  var rim = cx.createRadialGradient(0, 0, r * 0.62, 0, 0, r);
  rim.addColorStop(0, 'rgba(0,0,0,0)'); rim.addColorStop(0.85, 'rgba(0,0,0,0.25)'); rim.addColorStop(1, 'rgba(0,0,0,0.7)');
  cx.fillStyle = rim; cx.fillRect(-r, -r, 2 * r, 2 * r);
  cx.restore();

  cx.save();
  cx.translate(this.x, this.y);
  cx.globalAlpha = this.op * 0.6;
  cx.strokeStyle = 'rgba(255,255,255,0.55)'; cx.lineWidth = 0.8;
  cx.beginPath(); cx.arc(0, 0, r - 0.5, Math.PI * 1.05, Math.PI * 1.6); cx.stroke();
  cx.restore();
}};

var orbs = [];
for (var oi = 0; oi < 5; oi++) {{ orbs.push(new ChromeOrb(true)); }}

var gems = [];
for (var i = 0; i < 22; i++) {{ gems.push(new Diamond(true)); }}

function drawGrid(t) {{
  var cols = 24, rows = 16, cw = W/cols, ch = H/rows;
  c.strokeStyle = 'rgba(58,58,60,0.3)'; c.lineWidth = 0.5;
  for (var r = 0; r <= rows; r++) {{ c.beginPath(); c.moveTo(0,r*ch); c.lineTo(W,r*ch); c.stroke(); }}
  for (var col = 0; col <= cols; col++) {{ c.beginPath(); c.moveTo(col*cw,0); c.lineTo(col*cw,H); c.stroke(); }}
  for (var nr = 2; nr < rows; nr += 4) {{
    for (var nc = 2; nc < cols; nc += 5) {{
      var g = (Math.sin(t*0.0008 + nr*1.3 + nc*0.7) + 1) / 2;
      var useG = (nr + nc) % 3 === 0;
      c.fillStyle = useG ? 'rgba(255,255,255,' + (g*0.32) + ')' : 'rgba(205,208,214,' + (g*0.38) + ')';
      c.beginPath(); c.arc(nc*cw, nr*ch, 1.4 + g*0.6, 0, Math.PI*2); c.fill();
    }}
  }}
}}

var beams = [
  {{ sx:0.22, sp:0.00015, w:110, gold:false }},
  {{ sx:0.62, sp:0.00009, w:150, gold:true  }},
  {{ sx:0.88, sp:0.00022, w:80,  gold:false }},
];
function drawBeams(t) {{
  beams.forEach(function(b, i) {{
    var ox = Math.sin(t*b.sp + i*2.1) * W * 0.11;
    var bx = W*b.sx + ox;
    c.save(); c.translate(bx, 0);
    var g = c.createLinearGradient(0,0,0,H);
    if (b.gold) {{ g.addColorStop(0,'rgba(255,255,255,0.05)'); g.addColorStop(0.45,'rgba(255,255,255,0.02)'); }}
    else {{ g.addColorStop(0,'rgba(205,208,214,0.055)'); g.addColorStop(0.45,'rgba(205,208,214,0.02)'); }}
    g.addColorStop(1,'rgba(0,0,0,0)');
    c.fillStyle = g;
    var bw = b.w;
    c.beginPath(); c.moveTo(-bw*0.25,0); c.lineTo(bw*0.25,0); c.lineTo(bw*1.3,H); c.lineTo(-bw*1.3,H); c.fill();
    c.restore();
  }});
}}

function drawCenterGlow() {{
  var g = c.createRadialGradient(W/2,H*0.4,0,W/2,H*0.4,W*0.55);
  g.addColorStop(0,'rgba(205,208,214,0.045)'); g.addColorStop(0.5,'rgba(205,208,214,0.018)'); g.addColorStop(1,'rgba(0,0,0,0)');
  c.fillStyle = g; c.fillRect(0,0,W,H);
}}

function animate(t) {{
  c.clearRect(0,0,W,H);
  drawCenterGlow(); drawGrid(t); drawBeams(t);
  orbs.forEach(function(o) {{ o.update(t); o.draw(c, t); }});
  gems.forEach(function(d) {{ d.update(t); d.draw(c, t); }});
  requestAnimationFrame(animate);
}}
requestAnimationFrame(animate);

// ── CHAT ──
(function() {{
  var log_   = document.getElementById('chat-log');
  var input  = document.getElementById('chat-input');
  var send   = document.getElementById('chat-send');

  function addMsg(who, text, cls) {{
    var div = document.createElement('div');
    div.className = 'chat-msg ' + cls;
    var whoSpan = document.createElement('span');
    whoSpan.className = 'who'; whoSpan.textContent = who;
    var bodySpan = document.createElement('span');
    bodySpan.className = 'body'; bodySpan.textContent = text;
    div.appendChild(whoSpan); div.appendChild(bodySpan);
    log_.appendChild(div);
    log_.scrollTop = log_.scrollHeight;
  }}

  async function sendMsg() {{
    var text = input.value.trim();
    if (!text) return;
    addMsg('YOU', text, 'user');
    input.value = '';
    input.disabled = true; send.disabled = true;
    addMsg('HAYDEN', '...', 'bot');
    var thinking = log_.lastChild;
    try {{
      var res = await fetch('/chat', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify({{ message: text }})
      }});
      var data = await res.json();
      thinking.querySelector('.body').textContent = data.reply || data.error || 'No response.';
    }} catch (e) {{
      thinking.querySelector('.body').textContent = 'Chat request failed: ' + e;
    }} finally {{
      input.disabled = false; send.disabled = false; input.focus();
    }}
  }}

  send.addEventListener('click', sendMsg);
  input.addEventListener('keydown', function(e) {{ if (e.key === 'Enter') sendMsg(); }});
}})();
</script>

</body>
</html>"""
    return HTMLResponse(content=html)
