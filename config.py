"""All settings come from environment variables (set them in Railway → Variables)."""
import json
import os
from pathlib import Path

BASE_DIR = Path(__file__).parent


def _bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _list(name: str, default: str) -> list[str]:
    return [x.strip() for x in os.getenv(name, default).split(",") if x.strip()]


# --- storage ---
DB_PATH = os.getenv("DB_PATH", "jobs.db")  # on Railway: /app/data/jobs.db with a volume at /app/data

# --- safety switches ---
DRY_RUN = _bool("DRY_RUN", True)  # True = log what WOULD be emailed, send nothing
MAX_EMAILS_PER_DAY = int(os.getenv("MAX_EMAILS_PER_DAY", "8"))
COMPANY_COOLDOWN_DAYS = int(os.getenv("COMPANY_COOLDOWN_DAYS", "14"))  # don't email the same company twice inside this window

# --- schedule ---
SCAN_EVERY_HOURS = float(os.getenv("SCAN_EVERY_HOURS", "6"))
RUN_ON_STARTUP = _bool("RUN_ON_STARTUP", False)

# --- AI (Anthropic API credits, not the Claude.ai subscription) ---
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-haiku-5-5")

# --- what to hunt ---
ALLOWED_STATES = _list("ALLOWED_STATES", "TX")
ALWAYS_INCLUDE_COMPANIES = _list("ALWAYS_INCLUDE_COMPANIES", "Patterson-UTI,Patterson UTI,Patterson")
ROLE_KEYWORDS = _list(
    "ROLE_KEYWORDS",
    "floorhand,floor hand,roughneck,frac hand,frac operator,equipment operator,operator assistant,"
    "trainee,yard hand,roustabout,helper,laborer,field technician,field service technician,swamper,"
    "green hat,entry level,entry-level,leasehand,lease hand,pump down,crew member",
)
EXCLUDE_KEYWORDS = _list(
    "EXCLUDE_KEYWORDS",
    "driller,toolpusher,rig manager,supervisor,superintendent,engineer,manager,director,analyst,"
    "accountant,accounts receivable,payroll,recruiter,senior,sr.,foreman,derrickhand,derrick hand,"
    "motorhand,motor hand,intern",
)

# --- applicant facts the filters need ---
HAS_GED = _bool("HAS_GED", False)  # flip to true once you pass

# --- email (Gmail: turn on 2-Step Verification, then create an App Password) ---
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")

# --- Discord ---
DISCORD_JOBS_WEBHOOK = os.getenv("DISCORD_JOBS_WEBHOOK", "")

# --- dashboard login ---
DASHBOARD_PASSCODE = os.getenv("DASHBOARD_PASSCODE", "")
SESSION_SECRET = os.getenv("SESSION_SECRET", "change-me")


def load_profile() -> dict:
    """Personal info lives in the PROFILE_JSON Railway variable, not in the (public) repo."""
    raw = os.getenv("PROFILE_JSON")
    if raw:
        return json.loads(raw)
    path = BASE_DIR / "profile.json"
    if not path.exists():
        path = BASE_DIR / "profile.example.json"
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _materialize_resume() -> str:
    """Resume comes from the RESUME_B64 Railway variable so it never sits in the public repo."""
    b64 = os.getenv("RESUME_B64", "").strip()
    if not b64:
        return os.getenv("RESUME_PATH", str(BASE_DIR / "resume.pdf"))
    import base64
    import tempfile
    out = Path(tempfile.gettempdir()) / "resume.pdf"
    out.write_bytes(base64.b64decode(b64))
    return str(out)


def load_sources() -> list[dict]:
    with open(BASE_DIR / "sources.json", encoding="utf-8") as f:
        return [s for s in json.load(f) if s.get("enabled", True)]


RESUME_PATH = _materialize_resume()
