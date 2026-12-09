"""One full scan: read sources → filter → open new matches → email or queue → log."""
import asyncio
import logging
import re

import httpx

import applier
import config
import db
import matcher
import notifier
import scanner

log = logging.getLogger("hunter")
_lock = asyncio.Lock()


async def process_job(client: httpx.AsyncClient, job_id: int, job: dict, counts: dict, digest: list) -> None:
    """Open the posting, decide email vs portal, act, and log it."""
    detail, page_text = {}, ""
    if job.get("url") and not job["url"].startswith("mailto:"):
        try:
            page_text = scanner.page_to_text(await scanner.fetch(client, job["url"]), job["url"])
            detail = await scanner.extract_detail(page_text, job["url"])
        except Exception as e:  # posting page blocked or gone — still keep the listing info
            db.log_event(job_id, "detail_error", repr(e))

    merged = {**job, **{k: v for k, v in detail.items() if v not in (None, "")}}
    keep, score, reason = matcher.evaluate(merged)
    db.update_job(
        job_id,
        title=merged.get("title"), company=merged.get("company"), location=merged.get("location"),
        state=merged.get("state"), pay=merged.get("pay"), rotation=merged.get("rotation"),
        apply_method=merged.get("apply_method") or ("event" if job.get("kind") == "hiring_event" else "portal"),
        apply_email=merged.get("apply_email") or "", score=score, match_reason=reason,
        entry_level=None if merged.get("entry_level") is None else int(bool(merged.get("entry_level"))),
    )
    reqs = (detail.get("requirements") or "").lower()
    if reqs:
        db.log_event(job_id, "requirements", detail["requirements"])
    needs_ged = (not config.HAS_GED and re.search(r"\b(diploma|ged)\b", reqs)
                 and "prefer" not in reqs and "or equivalent experience" not in reqs)
    if needs_ged:
        reason = f"{reason}; ⚠ lists diploma/GED as required"
        db.update_job(job_id, match_reason=reason, score=max(0, score - 30))
    if not keep:
        db.update_job(job_id, status="skipped")
        db.log_event(job_id, "skipped", reason)
        return

    if job.get("kind") == "hiring_event" or merged.get("apply_method") == "event":
        db.update_job(job_id, status="hiring_event")
        db.log_event(job_id, "queued", "hiring event")
        counts["queued"] += 1
        digest.append(db.get_job(job_id))
        return

    email = merged.get("apply_email") or ""
    if email and merged.get("apply_method") == "email" and not needs_ged:
        safe, why = applier.is_safe_apply_email(email, page_text)
        ok, why2 = applier.can_send_now(merged) if safe else (False, why)
        if safe and ok:
            subject, body = await applier.write_email(merged, config.load_profile(), detail.get("requirements", ""))
            if config.DRY_RUN:
                db.update_job(job_id, status="would_email")
                db.log_event(job_id, "dry_run_email", f"To: {email}\nSubject: {subject}\n\n{body}")
            else:
                try:
                    await asyncio.to_thread(applier.send_email, email, subject, body)
                    db.update_job(job_id, status="emailed")
                    db.log_event(job_id, "email_sent", f"To: {email}\nSubject: {subject}\n\n{body}")
                    counts["emailed"] += 1
                except Exception as e:
                    db.log_event(job_id, "email_error", repr(e))
                    db.update_job(job_id, status="needs_portal")
            digest.append(db.get_job(job_id))
            return
        db.log_event(job_id, "email_skipped", why2)

    db.update_job(job_id, status="needs_portal")
    db.log_event(job_id, "queued", f"apply online: {detail.get('apply_url') or job.get('url') or 'see source'}")
    if detail.get("apply_url"):
        db.update_job(job_id, url=detail["apply_url"])
    counts["queued"] += 1
    digest.append(db.get_job(job_id))


async def scan_source(client, source: dict, counts: dict, digest: list, errors: list) -> None:
    try:
        text = scanner.page_to_text(await scanner.fetch(client, source["url"]), source["url"])
        listings = await scanner.extract_listings(text, source)
    except Exception as e:
        errors.append(f"{source['name']}: {e!r}"[:300])
        return
    for job in listings:
        counts["found"] += 1
        keep, score, reason = matcher.evaluate(job)
        if not keep:
            continue
        job.update(score=score, match_reason=reason)
        job_id, is_new = db.upsert_job(job, source["name"])
        if not is_new:
            continue
        counts["new"] += 1
        db.log_event(job_id, "found", f"{source['name']} — {reason}")
        await process_job(client, job_id, job, counts, digest)


async def run_cycle() -> dict:
    if _lock.locked():
        return {"skipped": "scan already running"}
    async with _lock:
        run_id = db.start_run()
        counts = {"found": 0, "new": 0, "emailed": 0, "queued": 0}
        digest, errors = [], []
        sources = config.load_sources()
        async with httpx.AsyncClient() as client:
            for source in sources:
                await scan_source(client, source, counts, digest, errors)
        db.finish_run(run_id, sources=len(sources), errors="\n".join(errors), **counts)
        await send_digest(digest, counts, errors)
        log.info("run %s done: %s errors=%d", run_id, counts, len(errors))
        return {**counts, "errors": errors}


async def add_manual(url: str) -> dict:
    """Paste-a-link: treat one posting URL as a new job."""
    async with httpx.AsyncClient() as client:
        job = {"title": "(reading posting…)", "url": url, "kind": "job"}
        job_id, is_new = db.upsert_job(job, "manual")
        if not is_new:
            return {"id": job_id, "new": False}
        counts = {"found": 1, "new": 1, "emailed": 0, "queued": 0}
        digest: list = []
        db.log_event(job_id, "found", "added by hand")
        await process_job(client, job_id, job, counts, digest)
        await send_digest(digest, counts, [])
        return {"id": job_id, "new": True}


async def send_digest(digest: list, counts: dict, errors: list) -> None:
    digest = [j for j in digest if j]
    if not digest and not errors:
        return
    mode = " (DRY RUN — nothing actually emailed)" if config.DRY_RUN else ""
    header = (f"**Job hunt{mode}:** {counts['new']} new matches · {counts['emailed']} emailed · "
              f"{counts['queued']} need you to apply")
    if errors:
        header += f" · {len(errors)} source errors"
    headlines = {
        "needs_portal": "👉 Apply online — tap the title",
        "hiring_event": "📅 Hiring event",
        "emailed": "✅ Application emailed",
        "would_email": "📝 Would email (dry run)",
    }
    embeds = [notifier.job_embed(j, headlines.get(j["status"], j["status"])) for j in digest[:10]]
    await notifier.send(header, embeds)
    if len(digest) > 10:
        await notifier.send(f"…and {len(digest) - 10} more on the dashboard.")
