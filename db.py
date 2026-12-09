"""SQLite log of every job found, every email sent, and every scan run."""
import datetime as dt
import hashlib
import os
import re
import sqlite3

import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint TEXT UNIQUE,
    title TEXT, company TEXT, location TEXT, state TEXT,
    pay TEXT, rotation TEXT, url TEXT, source TEXT,
    apply_method TEXT, apply_email TEXT,
    entry_level INTEGER, score INTEGER DEFAULT 0, match_reason TEXT,
    status TEXT DEFAULT 'new',
    found_at TEXT, updated_at TEXT, notes TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS events(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER, at TEXT, kind TEXT, detail TEXT
);
CREATE TABLE IF NOT EXISTS runs(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT, finished_at TEXT,
    sources INTEGER DEFAULT 0, found INTEGER DEFAULT 0, new INTEGER DEFAULT 0,
    emailed INTEGER DEFAULT 0, queued INTEGER DEFAULT 0, errors TEXT DEFAULT ''
);
"""

STATUSES = [
    "new", "emailed", "would_email", "needs_portal", "hiring_event",
    "applied", "interview", "offer", "rejected", "skipped",
]


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def connect() -> sqlite3.Connection:
    d = os.path.dirname(config.DB_PATH)
    if d:
        os.makedirs(d, exist_ok=True)
    con = sqlite3.connect(config.DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init() -> None:
    with connect() as con:
        con.executescript(SCHEMA)


def _norm(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def fingerprint(job: dict) -> str:
    url = (job.get("url") or "").split("#")[0].rstrip("/")
    key = url.lower() if url else "|".join(_norm(job.get(k)) for k in ("company", "title", "location"))
    return hashlib.sha1(key.encode()).hexdigest()


def upsert_job(job: dict, source: str) -> tuple[int, bool]:
    """Insert a job if unseen. Returns (id, is_new)."""
    fp = fingerprint(job)
    with connect() as con:
        row = con.execute("SELECT id FROM jobs WHERE fingerprint=?", (fp,)).fetchone()
        if row:
            return row["id"], False
        cur = con.execute(
            """INSERT INTO jobs(fingerprint,title,company,location,state,pay,rotation,url,source,
               apply_method,apply_email,entry_level,score,match_reason,status,found_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                fp, job.get("title"), job.get("company"), job.get("location"), job.get("state"),
                job.get("pay"), job.get("rotation"), job.get("url"), source,
                job.get("apply_method"), job.get("apply_email"),
                None if job.get("entry_level") is None else int(bool(job.get("entry_level"))),
                job.get("score", 0), job.get("match_reason", ""), "new", now(), now(),
            ),
        )
        return cur.lastrowid, True


def update_job(job_id: int, **fields) -> None:
    if not fields:
        return
    fields["updated_at"] = now()
    cols = ", ".join(f"{k}=?" for k in fields)
    with connect() as con:
        con.execute(f"UPDATE jobs SET {cols} WHERE id=?", (*fields.values(), job_id))


def log_event(job_id: int | None, kind: str, detail: str = "") -> None:
    with connect() as con:
        con.execute("INSERT INTO events(job_id,at,kind,detail) VALUES(?,?,?,?)", (job_id, now(), kind, detail[:2000]))


def get_job(job_id: int) -> dict | None:
    with connect() as con:
        r = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(r) if r else None


def list_jobs(status: str | None = None, limit: int = 300) -> list[dict]:
    with connect() as con:
        if status:
            rows = con.execute("SELECT * FROM jobs WHERE status=? ORDER BY id DESC LIMIT ?", (status, limit))
        else:
            rows = con.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]


def job_events(job_id: int) -> list[dict]:
    with connect() as con:
        return [dict(r) for r in con.execute("SELECT * FROM events WHERE job_id=? ORDER BY id", (job_id,))]


def status_counts() -> dict:
    with connect() as con:
        rows = con.execute("SELECT status, COUNT(*) n FROM jobs GROUP BY status").fetchall()
    counts = {s: 0 for s in STATUSES}
    counts.update({r["status"]: r["n"] for r in rows})
    counts["total"] = sum(r["n"] for r in rows)
    return counts


def emails_sent_today() -> int:
    today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    with connect() as con:
        return con.execute(
            "SELECT COUNT(*) FROM events WHERE kind='email_sent' AND at LIKE ?", (today + "%",)
        ).fetchone()[0]


def company_emailed_recently(company: str, days: int) -> bool:
    if not company:
        return False
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    with connect() as con:
        rows = con.execute(
            """SELECT j.company FROM events e JOIN jobs j ON j.id=e.job_id
               WHERE e.kind='email_sent' AND e.at>=?""", (since,)
        ).fetchall()
    target = _norm(company)
    return any(_norm(r["company"]) == target for r in rows)


def start_run() -> int:
    with connect() as con:
        return con.execute("INSERT INTO runs(started_at) VALUES(?)", (now(),)).lastrowid


def finish_run(run_id: int, **counts) -> None:
    counts["finished_at"] = now()
    cols = ", ".join(f"{k}=?" for k in counts)
    with connect() as con:
        con.execute(f"UPDATE runs SET {cols} WHERE id=?", (*counts.values(), run_id))


def recent_runs(limit: int = 10) -> list[dict]:
    with connect() as con:
        return [dict(r) for r in con.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))]
