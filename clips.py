"""
clips.py — Vault Clips tracker (TikTok clipping side hustle). Separate from trading.

A scheduled Claude task on Hayden's PC checks the TikTok account and Content
Rewards, then POSTs a report to /clips/report. This module stores the latest
numbers per video, a snapshot per report (for the views chart) and a short
activity log, all in the same SQLite file as the trading bot (own tables only).

Nothing here touches trading tables, and every error is contained.
"""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone

DEFAULT_RATE_PER_1K = 1.0   # Expedia x IShowSpeed pays $1 per 1K views

_TABLES = [
    """CREATE TABLE IF NOT EXISTS clips (
        video_id     TEXT PRIMARY KEY,
        platform     TEXT DEFAULT 'tiktok',
        url          TEXT,
        title        TEXT,
        campaign     TEXT,
        rate_per_1k  REAL,
        status       TEXT,          -- queued / scheduled / live / private / removed
        scheduled_at TEXT,
        posted_at    TEXT,
        views        INTEGER DEFAULT 0,
        likes        INTEGER DEFAULT 0,
        comments     INTEGER DEFAULT 0,
        shares       INTEGER DEFAULT 0,
        submitted    INTEGER DEFAULT 0,
        submitted_at TEXT,
        paid         REAL DEFAULT 0,
        updated_at   TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS clips_snapshots (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        ts          TEXT,
        followers   INTEGER,
        total_views INTEGER,
        est_earned  REAL
    )""",
    """CREATE TABLE IF NOT EXISTS clips_log (
        id   INTEGER PRIMARY KEY AUTOINCREMENT,
        ts   TEXT,
        msg  TEXT
    )""",
]

_FIELDS = ("platform", "url", "title", "campaign", "rate_per_1k", "status",
           "scheduled_at", "posted_at", "views", "likes", "comments", "shares",
           "submitted", "submitted_at", "paid")


def _db_path() -> str:
    return os.getenv("DB_PATH", "trades.db")


def _conn():
    c = sqlite3.connect(_db_path(), timeout=10)
    c.row_factory = sqlite3.Row
    for t in _TABLES:
        c.execute(t)
    return c


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _int(v):
    """Accepts 1234, '1,234', '1.2K', '3.4M'. Returns None if unreadable."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return int(v)
    s = str(v).strip().replace(",", "").upper()
    mult = 1
    if s.endswith("K"):
        mult, s = 1_000, s[:-1]
    elif s.endswith("M"):
        mult, s = 1_000_000, s[:-1]
    try:
        return int(float(s) * mult)
    except ValueError:
        return None


def est(views: int, rate: float | None) -> float:
    return round((views or 0) / 1000 * (rate if rate is not None else DEFAULT_RATE_PER_1K), 2)


def record_report(payload: dict) -> dict:
    """
    payload = {
      "followers": 123,                       # optional
      "clips": [{"video_id": "...", "url": "...", "title": "...", "campaign": "...",
                 "rate_per_1k": 1.0, "status": "live", "posted_at": "...",
                 "views": 1200, "likes": 30, "comments": 2, "shares": 1,
                 "submitted": true, "submitted_at": "..."}],
      "log": ["Submitted video 771... to Expedia campaign", ...]
    }
    Only fields that are present are updated, so a partial report is fine.
    """
    clips_in = payload.get("clips") or []
    logs_in = payload.get("log") or []
    if isinstance(logs_in, str):
        logs_in = [logs_in]
    now = _now()
    saved = 0
    with _conn() as c:
        for raw in clips_in[:200]:
            vid = str(raw.get("video_id") or "").strip()
            if not vid:
                continue
            row = {}
            for f in _FIELDS:
                if f not in raw or raw[f] is None:
                    continue
                v = raw[f]
                if f in ("views", "likes", "comments", "shares"):
                    v = _int(v)
                    if v is None:
                        continue
                elif f == "submitted":
                    v = 1 if v in (True, 1, "1", "true", "yes") else 0
                    if v == 0:
                        continue   # never flip a submitted clip back to "not submitted"
                elif f in ("rate_per_1k", "paid"):
                    try:
                        v = float(v)
                    except (TypeError, ValueError):
                        continue
                else:
                    v = str(v)[:500]
                row[f] = v
            row["updated_at"] = now
            c.execute("INSERT OR IGNORE INTO clips (video_id) VALUES (?)", (vid,))
            sets = ", ".join(f"{k} = ?" for k in row)
            c.execute(f"UPDATE clips SET {sets} WHERE video_id = ?", (*row.values(), vid))
            saved += 1

        for msg in logs_in[:50]:
            c.execute("INSERT INTO clips_log (ts, msg) VALUES (?, ?)", (now, str(msg)[:500]))

        rows = c.execute("SELECT views, rate_per_1k FROM clips WHERE status != 'removed' OR status IS NULL").fetchall()
        total_views = sum(r["views"] or 0 for r in rows)
        est_earned = round(sum(est(r["views"], r["rate_per_1k"]) for r in rows), 2)
        followers = _int(payload.get("followers"))
        if followers is None:
            last = c.execute("SELECT followers FROM clips_snapshots WHERE followers IS NOT NULL "
                             "ORDER BY id DESC LIMIT 1").fetchone()
            followers = last["followers"] if last else None
        c.execute("INSERT INTO clips_snapshots (ts, followers, total_views, est_earned) VALUES (?, ?, ?, ?)",
                  (now, followers, total_views, est_earned))
    return {"ok": True, "clips_saved": saved, "total_views": total_views, "est_earned": est_earned}


def summary() -> dict:
    with _conn() as c:
        clips = [dict(r) for r in c.execute(
            "SELECT * FROM clips ORDER BY COALESCE(posted_at, scheduled_at, updated_at) DESC").fetchall()]
        snaps = [dict(r) for r in c.execute(
            "SELECT ts, followers, total_views, est_earned FROM clips_snapshots ORDER BY id DESC LIMIT 300"
        ).fetchall()][::-1]
        log = [dict(r) for r in c.execute("SELECT ts, msg FROM clips_log ORDER BY id DESC LIMIT 25").fetchall()]
    for cl in clips:
        cl["est"] = est(cl.get("views"), cl.get("rate_per_1k"))
    active = [cl for cl in clips if cl.get("status") != "removed"]
    totals = {
        "posts_live": sum(1 for cl in active if cl.get("status") == "live"),
        "queued": sum(1 for cl in active if cl.get("status") in ("queued", "scheduled")),
        "views": sum(cl.get("views") or 0 for cl in active),
        "submitted": sum(1 for cl in active if cl.get("submitted")),
        "est_earned": round(sum(cl["est"] for cl in active), 2),
        "paid": round(sum(cl.get("paid") or 0 for cl in active), 2),
        "followers": snaps[-1]["followers"] if snaps else None,
        "last_report": snaps[-1]["ts"] if snaps else None,
    }
    return {"totals": totals, "clips": clips, "snapshots": snaps, "log": log}
