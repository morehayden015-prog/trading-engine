"""Job Hunter — FastAPI app: scheduler + log dashboard."""
import asyncio
import hashlib
import hmac
import html
import logging
from contextlib import asynccontextmanager

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import config
import db
import hunter

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
scheduler = AsyncIOScheduler()


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()
    scheduler.add_job(hunter.run_cycle, "interval", hours=config.SCAN_EVERY_HOURS, id="scan",
                      max_instances=1, coalesce=True)
    scheduler.start()
    if config.RUN_ON_STARTUP:
        asyncio.create_task(hunter.run_cycle())
    yield
    scheduler.shutdown(wait=False)


app = FastAPI(title="Job Hunter", lifespan=lifespan, docs_url=None, redoc_url=None)

# ---------- auth (plain stdlib, no extra packages) ----------
COOKIE = "jh_session"


def _token() -> str:
    return hmac.new(config.SESSION_SECRET.encode(), config.DASHBOARD_PASSCODE.encode(), hashlib.sha256).hexdigest()


def authed(request: Request) -> bool:
    if not config.DASHBOARD_PASSCODE:
        return True
    return hmac.compare_digest(request.cookies.get(COOKIE, ""), _token())


def login_redirect():
    return RedirectResponse("/login", status_code=303)


# ---------- styling: black / grey / white / chrome ----------
CSS = """
*{box-sizing:border-box}body{margin:0;background:#0b0b0c;color:#e8e8e8;font:14px/1.45 -apple-system,Segoe UI,Roboto,sans-serif}
a{color:#fff}header{padding:18px 24px;border-bottom:1px solid #2a2a2d;display:flex;align-items:center;gap:16px;flex-wrap:wrap;
background:linear-gradient(180deg,#1b1b1e,#0b0b0c)}h1{margin:0;font-size:20px;letter-spacing:.08em;text-transform:uppercase;
background:linear-gradient(90deg,#9a9a9f,#f4f4f6,#8c8c91,#e6e6ea);-webkit-background-clip:text;color:transparent}
main{padding:20px 24px;max-width:1400px;margin:auto}.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px;margin-bottom:18px}
.card{background:#151517;border:1px solid #2a2a2d;border-radius:10px;padding:12px 14px}.card b{display:block;font-size:24px;color:#fff}
.card span{color:#8d8d93;font-size:12px;text-transform:uppercase;letter-spacing:.06em}
.btn{background:linear-gradient(180deg,#e9e9ec,#a9a9ae);color:#0b0b0c;border:0;border-radius:8px;padding:8px 14px;font-weight:600;cursor:pointer;text-decoration:none;display:inline-block}
.btn.ghost{background:#1c1c1f;color:#ddd;border:1px solid #333}input,select{background:#121214;color:#eee;border:1px solid #333;border-radius:8px;padding:7px 9px}
table{width:100%;border-collapse:collapse;background:#111113;border:1px solid #2a2a2d;border-radius:10px;overflow:hidden}
th,td{padding:9px 10px;border-bottom:1px solid #1f1f22;text-align:left;vertical-align:top}th{color:#9a9aa0;font-size:12px;text-transform:uppercase;letter-spacing:.05em;background:#151517}
tr:hover td{background:#17171a}.muted{color:#8d8d93;font-size:12px}.pill{display:inline-block;padding:2px 8px;border-radius:99px;font-size:12px;background:#222;border:1px solid #3a3a3e}
.pill.emailed,.pill.applied{background:#e9e9ec;color:#000}.pill.needs_portal{background:#2b2b2f;color:#fff;border-color:#777}
.pill.interview,.pill.offer{background:#fff;color:#000;font-weight:700}.pill.skipped,.pill.rejected{color:#666}
.banner{background:#1a1a1c;border:1px dashed #777;padding:10px 14px;border-radius:8px;margin-bottom:16px}
.tabs a{margin-right:10px;color:#aaa;text-decoration:none}.tabs a.on{color:#fff;border-bottom:2px solid #ccc}
pre{white-space:pre-wrap;background:#121214;border:1px solid #2a2a2d;border-radius:8px;padding:10px}
"""


def page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(f"<!doctype html><html><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
                        f"<title>{html.escape(title)}</title><style>{CSS}</style></head><body>{body}</body></html>")


e = lambda s: html.escape(str(s or ""))  # noqa: E731


# ---------- routes ----------
@app.get("/health")
def health():
    return {"ok": True, "dry_run": config.DRY_RUN}


@app.get("/login")
def login_form():
    return page("Login", "<main style='max-width:360px;margin-top:12vh'><h1>Job Hunter</h1><form method=post style='margin-top:18px;display:flex;gap:8px'>"
                         "<input type=password name=passcode placeholder=Passcode autofocus><button class=btn>Enter</button></form></main>")


@app.post("/login")
def login(passcode: str = Form(...)):
    if not hmac.compare_digest(passcode, config.DASHBOARD_PASSCODE):
        return login_redirect()
    r = RedirectResponse("/", status_code=303)
    r.set_cookie(COOKIE, _token(), httponly=True, samesite="lax", max_age=60 * 60 * 24 * 30)
    return r


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, status: str = ""):
    if not authed(request):
        return login_redirect()
    c = db.status_counts()
    jobs = db.list_jobs(status or None)
    runs = db.recent_runs(5)
    banner = ("<div class=banner><b>DRY RUN is on.</b> The bot finds jobs and writes emails but sends nothing. "
              "Set <code>DRY_RUN=false</code> in Railway when you're ready.</div>") if config.DRY_RUN else ""
    cards = "".join(f"<div class=card><b>{c.get(k, 0)}</b><span>{label}</span></div>" for k, label in [
        ("total", "Found"), ("emailed", "Emailed"), ("needs_portal", "Apply online"), ("hiring_event", "Hiring events"),
        ("applied", "Applied"), ("interview", "Interviews"), ("offer", "Offers")])
    tabs = "".join(f"<a class='{'on' if status == s else ''}' href='/?status={s}'>{s.replace('_', ' ') or 'all'}</a>"
                   for s in ["", "needs_portal", "hiring_event", "emailed", "would_email", "applied", "interview", "skipped"])
    options = lambda cur: "".join(f"<option {'selected' if s == cur else ''}>{s}</option>" for s in db.STATUSES)  # noqa: E731
    rows = "".join(f"""<tr>
      <td><a href='/job/{j['id']}'>{e(j['title'])}</a><div class=muted>{e(j['company'])}</div></td>
      <td>{e(j['location'])}</td><td>{e(j['pay'])}<div class=muted>{e(j['rotation'])}</div></td>
      <td>{e(j['apply_method'])}{'<div class=muted>' + e(j['apply_email']) + '</div>' if j['apply_email'] else ''}</td>
      <td>{j['score']}</td>
      <td><form method=post action='/job/{j['id']}/status' style='display:flex;gap:6px'>
          <select name=status onchange='this.form.submit()'>{options(j['status'])}</select></form></td>
      <td class=muted>{e(j['found_at'])[:16]}</td>
      <td>{f"<a class='btn ghost' target=_blank href='{e(j['url'])}'>Open</a>" if j['url'] else ''}</td></tr>""" for j in jobs)
    run_rows = "".join(f"<tr><td>{e(r['started_at'])}</td><td>{r['found']}</td><td>{r['new']}</td><td>{r['emailed']}</td>"
                       f"<td>{r['queued']}</td><td class=muted>{e(r['errors'])[:300]}</td></tr>" for r in runs)
    body = f"""<header><h1>Job Hunter</h1><span class=muted>scans every {config.SCAN_EVERY_HOURS:g}h · cap {config.MAX_EMAILS_PER_DAY} emails/day</span>
      <form method=post action='/run' style='margin-left:auto'><button class=btn>Scan now</button></form>
      <form method=post action='/add' style='display:flex;gap:6px'><input name=url placeholder='Paste a job link' size=34><button class='btn ghost'>Add</button></form></header>
      <main>{banner}<div class=cards>{cards}</div><p class=tabs>{tabs}</p>
      <table><tr><th>Job</th><th>Location</th><th>Pay</th><th>Apply</th><th>Score</th><th>Status</th><th>Found (UTC)</th><th></th></tr>{rows or '<tr><td colspan=8 class=muted>Nothing yet — hit Scan now.</td></tr>'}</table>
      <h3 style='margin-top:26px'>Recent scans</h3><table><tr><th>Started (UTC)</th><th>Listings</th><th>New</th><th>Emailed</th><th>Queued</th><th>Errors</th></tr>{run_rows}</table></main>"""
    return page("Job Hunter", body)


@app.get("/job/{job_id}", response_class=HTMLResponse)
def job_detail(request: Request, job_id: int):
    if not authed(request):
        return login_redirect()
    j = db.get_job(job_id)
    if not j:
        return RedirectResponse("/", status_code=303)
    evs = "".join(f"<tr><td class=muted>{e(x['at'])}</td><td><span class=pill>{e(x['kind'])}</span></td><td><pre>{e(x['detail'])}</pre></td></tr>"
                  for x in db.job_events(job_id))
    body = f"""<header><h1>Job Hunter</h1><a class='btn ghost' href='/'>← Back</a></header><main>
      <h2>{e(j['title'])}</h2><p>{e(j['company'])} · {e(j['location'])} · {e(j['pay'])} · {e(j['rotation'])}</p>
      <p><span class='pill {e(j['status'])}'>{e(j['status'])}</span> score {j['score']} — <span class=muted>{e(j['match_reason'])}</span></p>
      <p>{f"<a class=btn target=_blank href='{e(j['url'])}'>Open posting</a>" if j['url'] else ''}</p>
      <h3>Log</h3><table>{evs}</table></main>"""
    return page(j["title"] or "Job", body)


@app.post("/job/{job_id}/status")
def set_status(request: Request, job_id: int, status: str = Form(...)):
    if not authed(request):
        return login_redirect()
    if status in db.STATUSES:
        db.update_job(job_id, status=status)
        db.log_event(job_id, "status", f"set to {status} by you")
    return RedirectResponse(request.headers.get("referer") or "/", status_code=303)


@app.post("/run")
async def run_now(request: Request):
    if not authed(request):
        return login_redirect()
    asyncio.create_task(hunter.run_cycle())
    return RedirectResponse("/", status_code=303)


@app.post("/add")
async def add(request: Request, url: str = Form(...)):
    if not authed(request):
        return login_redirect()
    if url.startswith("http"):
        asyncio.create_task(hunter.add_manual(url.strip()))
    return RedirectResponse("/", status_code=303)


@app.get("/api/jobs")
def api_jobs(request: Request, status: str = ""):
    if not authed(request):
        return JSONResponse({"error": "login"}, status_code=401)
    return {"counts": db.status_counts(), "jobs": db.list_jobs(status or None)}
