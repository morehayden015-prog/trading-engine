"""Discord pings for jobs that need you to click Apply yourself."""
import httpx

import config

COLORS = {"needs_portal": 0xC0C0C0, "hiring_event": 0xFFFFFF, "emailed": 0x8A8A8A, "would_email": 0x5A5A5A}


async def send(content: str = "", embeds: list | None = None) -> None:
    if not config.DISCORD_JOBS_WEBHOOK:
        return
    async with httpx.AsyncClient(timeout=15) as c:
        await c.post(config.DISCORD_JOBS_WEBHOOK, json={"content": content[:1900], "embeds": (embeds or [])[:10]})


def job_embed(job: dict, headline: str) -> dict:
    fields = [
        {"name": "Location", "value": job.get("location") or "—", "inline": True},
        {"name": "Pay", "value": job.get("pay") or "—", "inline": True},
        {"name": "Rotation", "value": job.get("rotation") or "—", "inline": True},
    ]
    if job.get("match_reason"):
        fields.append({"name": "Why", "value": job["match_reason"][:1000], "inline": False})
    return {
        "title": f"{job.get('title')} — {job.get('company') or ''}"[:250],
        "url": job.get("url") or None,
        "description": headline,
        "color": COLORS.get(job.get("status"), 0xC0C0C0),
        "fields": fields,
    }
