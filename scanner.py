"""Fetches job pages and has Claude pull structured job info out of them.

Using Claude to read the page (instead of hand-written HTML scrapers) means a site
redesign doesn't break the bot. Each page is cut to plain text first to keep cost low.
"""
import json
import re
from urllib.parse import urljoin

import httpx
from anthropic import AsyncAnthropic
from bs4 import BeautifulSoup

import config

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}
MAX_PAGE_CHARS = 45_000

_client: AsyncAnthropic | None = None


def claude() -> AsyncAnthropic:
    global _client
    if _client is None:
        _client = AsyncAnthropic(api_key=config.ANTHROPIC_API_KEY)
    return _client


async def fetch(client: httpx.AsyncClient, url: str) -> str:
    r = await client.get(url, headers=HEADERS, follow_redirects=True, timeout=30)
    r.raise_for_status()
    return r.text


def page_to_text(html: str, base_url: str) -> str:
    """Plain text with links kept as [text](url) so Claude can return real job URLs."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "header", "footer", "nav", "form", "iframe"]):
        tag.decompose()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("javascript:", "#")):
            continue
        label = a.get_text(" ", strip=True)
        full = href if href.startswith("mailto:") else urljoin(base_url, href)
        a.replace_with(f" [{label}]({full}) " if label else f" ({full}) ")
    text = soup.get_text("\n", strip=True)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text[:MAX_PAGE_CHARS]


def _parse_json(raw: str):
    raw = raw.strip()
    raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.M).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        m = re.search(r"(\[.*\]|\{.*\})", raw, re.S)
        return json.loads(m.group(1)) if m else None


async def _ask(prompt: str, max_tokens: int = 4000):
    msg = await claude().messages.create(
        model=config.CLAUDE_MODEL,
        max_tokens=max_tokens,
        messages=[{"role": "user", "content": prompt}],
    )
    return _parse_json("".join(b.text for b in msg.content if getattr(b, "type", "") == "text"))


LISTING_PROMPT = """You are reading a page from a job board or company careers site.
Source: {name} ({url})
{hint}
List every individual job opening or hiring event on this page. Return ONLY a JSON array (no prose).
Each item:
{{
 "kind": "job" or "hiring_event",
 "title": "...",
 "company": "...",
 "location": "city, ST" or "",
 "state": "two-letter state code" or "",
 "pay": "as written, e.g. $20-$34/hr" or "",
 "rotation": "e.g. 14/14" or "",
 "url": "the link to this specific job, copied exactly from a [text](url) on the page" or "",
 "entry_level": true if it says entry level / no experience / trainee / training provided, false if it requires prior experience, null if unclear,
 "summary": "one short sentence: perks like housing, per diem, paid travel, event date"
}}
Rules: never invent URLs, pay, or companies. Skip navigation links, ads for schools, and anything that is not a job or hiring event.
If there are no jobs, return [].

PAGE:
{text}"""

DETAIL_PROMPT = """You are reading a single job posting.
Return ONLY a JSON object (no prose):
{{
 "title": "...",
 "company": "...",
 "location": "city, ST" or "",
 "state": "two-letter code" or "",
 "pay": "" ,
 "rotation": "",
 "entry_level": true/false/null,
 "requirements": "short list as one string (age, license, CDL, drug test, experience)",
 "apply_method": "email" ONLY if the posting tells applicants to email their resume/application to a specific address; "portal" if there is an apply button/online application; "event" for walk-in hiring events; "phone" if it says to call; otherwise "unknown",
 "apply_email": "the exact address applicants are told to send their resume to" or "",
 "apply_url": "the direct link to the online application, copied exactly from a [text](url) on the page" or ""
}}
Never treat accommodation/disability/privacy/HR-policy contact addresses as apply_email.

POSTING ({url}):
{text}"""


async def extract_listings(text: str, source: dict) -> list[dict]:
    hint = f"Hint: {source['hint']}" if source.get("hint") else ""
    data = await _ask(LISTING_PROMPT.format(name=source["name"], url=source["url"], hint=hint, text=text), 6000)
    if not isinstance(data, list):
        return []
    jobs = []
    for j in data:
        if not isinstance(j, dict) or not j.get("title"):
            continue
        if j.get("url") and j["url"] not in text:  # reject made-up links
            j["url"] = ""
        if not j.get("company") and source.get("company"):
            j["company"] = source["company"]
        jobs.append(j)
    return jobs


async def extract_detail(text: str, url: str) -> dict:
    data = await _ask(DETAIL_PROMPT.format(url=url, text=text), 1500)
    if not isinstance(data, dict):
        return {}
    if data.get("apply_url") and data["apply_url"] not in text:
        data["apply_url"] = ""
    return data
