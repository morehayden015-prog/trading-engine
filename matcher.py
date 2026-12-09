"""Decides whether a job is worth Hayden's time."""
import re

import config

STATE_NAMES = {
    "texas": "TX", "new mexico": "NM", "oklahoma": "OK", "louisiana": "LA",
    "north dakota": "ND", "pennsylvania": "PA", "ohio": "OH", "colorado": "CO",
    "wyoming": "WY", "west virginia": "WV", "utah": "UT",
}
PERMIAN_WORDS = ("permian", "midland", "odessa", "west texas")
US_STATES = set(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY "
    "NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY".split()
)


def _has(text: str, words: list[str]) -> str | None:
    for w in words:
        if w.lower() in text:
            return w
    return None


def _states(job: dict) -> set[str]:
    blob = " ".join(str(job.get(k) or "") for k in ("state", "location", "title")).lower()
    raw = " ".join(str(job.get(k) or "") for k in ("state", "location"))
    found = {s for s in re.findall(r"\b([A-Z]{2})\b", raw) if s in US_STATES}
    for name, abbr in STATE_NAMES.items():
        if name in blob:
            found.add(abbr)
    if any(w in blob for w in PERMIAN_WORDS):
        found.add("TX")
    return found


def is_priority_company(job: dict) -> bool:
    company = (job.get("company") or "").lower()
    return any(c.lower() in company for c in config.ALWAYS_INCLUDE_COMPANIES)


def evaluate(job: dict) -> tuple[bool, int, str]:
    """Returns (keep, score 0-100, reason)."""
    title = (job.get("title") or "").lower()
    text = f"{title} {(job.get('summary') or '').lower()}"
    if not title:
        return False, 0, "no title"

    if job.get("kind") == "hiring_event":
        states = _states(job)
        ok = is_priority_company(job) or bool(states & set(config.ALLOWED_STATES)) or not states
        return ok, 90 if ok else 0, "hiring event"

    bad = _has(title, config.EXCLUDE_KEYWORDS)
    if bad:
        return False, 0, f"excluded role ({bad.strip()})"
    if "experienced" in title and "entry" not in title:
        return False, 0, "experienced-only"
    if job.get("entry_level") is False:
        return False, 0, "not entry level"

    states = _states(job)
    priority = is_priority_company(job)
    if states and not (states & set(config.ALLOWED_STATES)) and not priority:
        return False, 0, f"outside {','.join(config.ALLOWED_STATES)} ({','.join(sorted(states))})"

    role = _has(text, config.ROLE_KEYWORDS)
    if not role and job.get("entry_level") is not True:
        return False, 0, "not an entry-level field role"

    score = 50
    reasons = []
    if priority:
        score += 25
        reasons.append("priority company")
    if role:
        score += 10
        reasons.append(f"role: {role}")
    if job.get("entry_level") is True:
        score += 10
        reasons.append("entry level")
    if states & set(config.ALLOWED_STATES):
        score += 5
        reasons.append("in target state")
    if any(w in text for w in ("housing", "per diem", "paid travel", "camp")):
        score += 5
        reasons.append("housing/per diem")
    if "cdl" in text and "required" in text:
        score -= 15
        reasons.append("CDL may be required")
    return True, max(0, min(100, score)), "; ".join(reasons)
