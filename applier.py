"""Writes and sends email applications, with guard rails so it can't spam anyone."""
import re
import smtplib
import ssl
from email.message import EmailMessage
from pathlib import Path

import config
import db
import scanner

BLOCKED_LOCAL_PARTS = ("noreply", "no-reply", "donotreply", "privacy", "accommodation", "legal",
                       "compliance", "ethics", "media", "press", "investor", "ir@", "webmaster", "support")
APPLY_WORDS = ("resume", "résumé", "cv", "apply", "application", "send", "email your", "interested")
BAD_CONTEXT = ("accommodation", "disability", "privacy", "reasonable", "eeo", "equal opportunity",
               "investor", "media inquiries", "unsubscribe")


def is_safe_apply_email(email: str, page_text: str) -> tuple[bool, str]:
    """Only send to addresses the posting itself says to send a resume to."""
    email = (email or "").strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", email):
        return False, "not a valid address"
    if any(b in email for b in BLOCKED_LOCAL_PARTS):
        return False, "blocked address type"
    low = page_text.lower()
    idx = low.find(email)
    if idx == -1:
        return False, "address not on the posting"
    # look at the sentence the address sits in (text before it, up to the previous sentence end)
    start = max(low.rfind(ch, 0, idx) for ch in ".!?\n")
    start = max(start + 1, idx - 250)
    context = low[start: idx + len(email)]
    if any(b in context for b in BAD_CONTEXT):
        return False, "address is for accommodations/policy, not applications"
    if not any(w in context for w in APPLY_WORDS):
        return False, "posting doesn't say to send applications there"
    return True, "ok"


def can_send_now(job: dict) -> tuple[bool, str]:
    if not Path(config.RESUME_PATH).exists():
        return False, "resume.pdf missing"
    if not config.DRY_RUN and not (config.SMTP_USER and config.SMTP_PASSWORD):
        return False, "email login not set"
    if db.emails_sent_today() >= config.MAX_EMAILS_PER_DAY:
        return False, f"daily cap ({config.MAX_EMAILS_PER_DAY}) reached"
    if db.company_emailed_recently(job.get("company") or "", config.COMPANY_COOLDOWN_DAYS):
        return False, f"already emailed {job.get('company')} in the last {config.COMPANY_COOLDOWN_DAYS} days"
    return True, "ok"


EMAIL_PROMPT = """Write a short job application email from this applicant. Plain text, 110-160 words, no subject line,
no placeholders, no bracketed fields. Friendly, direct, blue-collar professional tone. Mention the exact role
and company. Use ONLY facts from the applicant profile; never invent experience, certifications, schooling, or dates.
Do not mention education at all unless the profile shows a diploma or GED.
Say the resume is attached, give phone and email, mention availability / willingness to relocate and work
rotations if the profile says so. Sign with the applicant's full name.

APPLICANT PROFILE (JSON):
{profile}

JOB:
Title: {title}
Company: {company}
Location: {location}
Rotation: {rotation}
Requirements: {requirements}

Return only the email body."""


async def write_email(job: dict, profile: dict, requirements: str = "") -> tuple[str, str]:
    import json
    subject = f"Application: {job.get('title')} – {profile.get('name', '')}".strip(" –")
    msg = await scanner.claude().messages.create(
        model=config.CLAUDE_MODEL,
        max_tokens=600,
        messages=[{"role": "user", "content": EMAIL_PROMPT.format(
            profile=json.dumps(profile, indent=1), title=job.get("title"), company=job.get("company"),
            location=job.get("location"), rotation=job.get("rotation") or "not stated",
            requirements=requirements or "not stated")}],
    )
    body = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text").strip()
    return subject, body


def send_email(to: str, subject: str, body: str) -> None:
    profile = config.load_profile()
    m = EmailMessage()
    m["From"] = f"{profile.get('name', '')} <{config.SMTP_USER}>"
    m["To"] = to
    m["Subject"] = subject
    m["Reply-To"] = profile.get("email") or config.SMTP_USER
    m.set_content(body)
    resume = Path(config.RESUME_PATH)
    safe_name = re.sub(r"[^A-Za-z0-9]+", "_", profile.get("name", "Resume")).strip("_") + "_Resume.pdf"
    m.add_attachment(resume.read_bytes(), maintype="application", subtype="pdf", filename=safe_name)
    with smtplib.SMTP_SSL(config.SMTP_HOST, config.SMTP_PORT, context=ssl.create_default_context()) as s:
        s.login(config.SMTP_USER, config.SMTP_PASSWORD)
        s.send_message(m)
