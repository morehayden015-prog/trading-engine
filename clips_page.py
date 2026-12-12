"""HTML for the /clips page (Vault Clips tracker). Same black / grey / chrome look as /dashboard."""
from __future__ import annotations

from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def _fmt_ts(ts: str | None) -> str:
    if not ts:
        return "—"
    try:
        d = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if d.tzinfo is None:
            return escape(ts[:16])
        return d.astimezone(ET).strftime("%b %d %I:%M %p")
    except ValueError:
        return escape(ts[:16])


def _num(n) -> str:
    if n is None:
        return "—"
    n = int(n)
    if n >= 1_000_000:
        return f"{n/1_000_000:.1f}M"
    if n >= 10_000:
        return f"{n/1_000:.1f}K"
    return f"{n:,}"


def _chart(snaps: list) -> str:
    pts = [(s["ts"], s["total_views"] or 0) for s in snaps if s.get("total_views") is not None]
    W, H, L, R, T, B = 1000, 220, 70, 20, 20, 34
    if len(pts) < 2:
        return ('<div class="empty">THE VIEWS CHART FILLS IN AFTER THE BOT\'S SECOND CHECK-IN</div>')
    vmax = max(v for _, v in pts) or 1
    n = len(pts)
    X = lambda i: L + (W - L - R) * i / (n - 1)
    Y = lambda v: T + (H - T - B) * (1 - v / vmax)
    path = " ".join(f"{'M' if i == 0 else 'L'}{X(i):.1f},{Y(v):.1f}" for i, (_, v) in enumerate(pts))
    area = path + f" L{X(n-1):.1f},{H-B} L{L},{H-B} Z"
    grid = "".join(
        f'<line x1="{L}" x2="{W-R}" y1="{Y(vmax*f):.1f}" y2="{Y(vmax*f):.1f}" stroke="#2E2E2E"/>'
        f'<text x="{L-8}" y="{Y(vmax*f)+4:.1f}" text-anchor="end" class="ax">{_num(vmax*f)}</text>'
        for f in (0, .5, 1))
    xl = "".join(
        f'<text x="{X(i):.1f}" y="{H-10}" text-anchor="{"start" if i == 0 else "end" if i == n - 1 else "middle"}" class="ax">{_fmt_ts(pts[i][0])}</text>'
        for i in sorted({0, n // 2, n - 1}))
    return (f'<svg viewBox="0 0 {W} {H}" class="chart" role="img" aria-label="Total views over time">'
            f'<defs><linearGradient id="g" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#D9DCE1" stop-opacity=".25"/>'
            f'<stop offset="1" stop-color="#D9DCE1" stop-opacity="0"/></linearGradient></defs>'
            f'{grid}<path d="{area}" fill="url(#g)"/><path d="{path}" fill="none" stroke="#E6E6E6" stroke-width="2"/>'
            f'{xl}</svg>')


def render(data: dict) -> str:
    t = data["totals"]
    cards = [
        ("Est. earned", f"${t['est_earned']:,.2f}", "views ÷ 1K × campaign rate"),
        ("Total views", _num(t["views"]), "all tracked clips"),
        ("Live posts", str(t["posts_live"]), f"{t['queued']} queued / scheduled"),
        ("Submitted", str(t["submitted"]), "to clipping campaigns"),
        ("Followers", _num(t["followers"]), "@vaultclips.live"),
        ("Paid out", f"${t['paid']:,.2f}", "confirmed payouts"),
    ]
    cards_html = "".join(
        f'<div class="card"><div class="lbl">{escape(a)}</div><div class="val">{b}</div><div class="sub">{escape(c)}</div></div>'
        for a, b, c in cards)

    rows = []
    for cl in data["clips"]:
        if cl.get("status") == "removed":
            continue
        title = escape((cl.get("title") or cl["video_id"])[:70])
        link = f'<a href="{escape(cl["url"])}" target="_blank" rel="noopener">{title}</a>' if cl.get("url") else title
        status = escape((cl.get("status") or "—").upper())
        when = _fmt_ts(cl.get("posted_at") or cl.get("scheduled_at"))
        sub = '<span class="ok">✓</span>' if cl.get("submitted") else '<span class="no">—</span>'
        rows.append(
            f'<tr><td>{link}<div class="camp">{escape(cl.get("campaign") or "")}</div></td>'
            f'<td><span class="pill">{status}</span></td><td class="mono">{when}</td>'
            f'<td class="mono r">{_num(cl.get("views"))}</td><td class="mono r">{_num(cl.get("likes"))}</td>'
            f'<td class="c">{sub}</td><td class="mono r">${cl["est"]:,.2f}</td></tr>')
    table = ("<table><thead><tr><th>Clip</th><th>Status</th><th>Posted (ET)</th><th class=r>Views</th>"
             "<th class=r>Likes</th><th class=c>Submitted</th><th class=r>Est. $</th></tr></thead><tbody>"
             + "".join(rows) + "</tbody></table>") if rows else \
        '<div class="empty">NO CLIPS REPORTED YET — THE BOT ADDS THEM ON ITS NEXT CHECK-IN</div>'

    log_html = "".join(f'<div class="logrow"><span class="mono dim">{_fmt_ts(e["ts"])}</span> {escape(e["msg"])}</div>'
                       for e in data["log"]) or '<div class="empty">NO BOT ACTIVITY YET</div>'

    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="60"><title>VAULT CLIPS // SNUTS</title>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Syncopate:wght@700&family=Chakra+Petch:wght@400;600&family=Space+Mono&display=swap">
<style>
:root {{ --bg:#050505; --bg2:#0D0D0D; --border:#2E2E2E; --dim:#8C8C8C; --text:#E6E6E6; --chrome:#D9DCE1; }}
* {{ box-sizing:border-box; margin:0; padding:0; }}
body {{ background:var(--bg); color:var(--text); font-family:'Chakra Petch',sans-serif; }}
.wrap {{ max-width:1200px; margin:0 auto; padding:24px 20px 60px; }}
header {{ display:flex; justify-content:space-between; align-items:center; border-bottom:1px solid var(--border); padding-bottom:18px; margin-bottom:28px; gap:12px; flex-wrap:wrap; }}
h1 {{ font-family:'Syncopate',sans-serif; letter-spacing:6px; font-size:1.3rem; text-shadow:0 0 24px rgba(205,208,214,.6); }}
.tag {{ font-family:'Space Mono',monospace; font-size:.62rem; letter-spacing:4px; color:var(--dim); margin-top:4px; }}
.nav a {{ font-family:'Space Mono',monospace; font-size:.72rem; letter-spacing:2px; color:var(--text); text-decoration:none; border:1px solid var(--border); padding:8px 14px; margin-left:6px; display:inline-block; }}
.nav a:hover {{ border-color:var(--chrome); box-shadow:0 0 10px rgba(205,208,214,.25); }}
.section {{ font-family:'Space Mono',monospace; font-size:.66rem; letter-spacing:4px; color:var(--dim); margin:30px 0 12px; }}
.grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:12px; }}
.card {{ background:var(--bg2); border:1px solid var(--border); padding:16px; }}
.lbl {{ font-size:.66rem; letter-spacing:2px; color:var(--dim); text-transform:uppercase; }}
.val {{ font-family:'Space Mono',monospace; font-size:1.6rem; margin:6px 0 2px; color:#fff; text-shadow:0 0 12px rgba(255,255,255,.3); }}
.sub {{ font-size:.66rem; color:var(--dim); }}
.panel {{ background:var(--bg2); border:1px solid var(--border); padding:16px; overflow-x:auto; }}
.chart {{ width:100%; height:auto; display:block; }}
.ax {{ fill:#8C8C8C; font-family:'Space Mono',monospace; font-size:11px; }}
table {{ width:100%; border-collapse:collapse; font-size:.82rem; }}
th {{ text-align:left; font-family:'Space Mono',monospace; font-size:.62rem; letter-spacing:2px; color:var(--dim); font-weight:400; padding:8px; border-bottom:1px solid var(--border); }}
td {{ padding:10px 8px; border-bottom:1px solid #1a1a1a; vertical-align:top; }}
td a {{ color:var(--text); }} .camp {{ font-size:.66rem; color:var(--dim); margin-top:3px; }}
.mono {{ font-family:'Space Mono',monospace; }} .r {{ text-align:right; }} .c {{ text-align:center; }} .dim {{ color:var(--dim); font-size:.72rem; }}
.pill {{ font-family:'Space Mono',monospace; font-size:.62rem; letter-spacing:1px; border:1px solid var(--border); padding:2px 8px; }}
.ok {{ color:#fff; }} .no {{ color:#4A4A4A; }}
.logrow {{ padding:7px 0; border-bottom:1px solid #1a1a1a; font-size:.8rem; }}
.empty {{ color:var(--dim); font-family:'Space Mono',monospace; font-size:.7rem; letter-spacing:2px; padding:14px 0; }}
.foot {{ margin-top:16px; font-size:.66rem; color:var(--dim); font-family:'Space Mono',monospace; }}
</style></head><body><div class="wrap">
<header><div><h1>VAULT CLIPS</h1><div class="tag">@VAULTCLIPS.LIVE // CLIPPING TRACKER</div></div>
<div class="nav"><a href="/dashboard">← TRADING</a><a href="/clips">⟳ REFRESH</a></div></header>
<div class="grid">{cards_html}</div>
<div class="section">TOTAL VIEWS OVER TIME</div><div class="panel">{_chart(data["snapshots"])}</div>
<div class="section">CLIPS</div><div class="panel">{table}</div>
<div class="section">BOT ACTIVITY</div><div class="panel">{log_html}</div>
<div class="foot">LAST BOT CHECK-IN: {_fmt_ts(t["last_report"])} ET · AUTO-REFRESHES EVERY MINUTE · ESTIMATES ONLY — CAMPAIGNS PAY AFTER REVIEW, $10 MINIMUM PER PLATFORM</div>
</div></body></html>"""
