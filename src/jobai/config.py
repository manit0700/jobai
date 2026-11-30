"""Runtime configuration.

Precedence for every setting: environment variable > $JOBAI_HOME/config.toml > safe default. The defaults hold no personal
values: no Google Cloud project, no applicant email, no sprint. An empty applicant email fails closed wherever it is used
(no mail and no document is ever accepted as the applicant's).

config.toml uses flat keys named after the settings: store, sqlite_path, gcp_project, bucket, data_dir, applicant_email,
auto_submit, daily_cap, min_match, dashboard_open, legacy_link, max_age_days, company_cooldown_days, sprint_start,
sprint_deadline, target_interviews, host, port ([dashboard] host/port are read too, and JOBAI_DASHBOARD_HOST is a second name
for JOBAI_HOST). The language model comes from [llm]: provider, model, base_url, budget_limit_usd (environment: JOBAI_LLM_PROVIDER,
JOBAI_LLM_MODEL, JOBAI_LLM_BASE_URL, JOBAI_BUDGET_LIMIT_USD). With no budget limit configured, budget.py keeps its own rule. Secrets (DASHBOARD_PASSWORD, DASHBOARD_LINK_TOKEN,
SESSION_SECRET) are never read from config.toml: they come from the environment, and locally the session secret is generated
once into $JOBAI_HOME/secrets/session_secret (0600). Other modules may keep their own tables in the same file; those are ignored here.

In the cloud (JOBAI_STORE=firestore, or Cloud Run's K_SERVICE) the deploy scripts pass every personal value as an environment
variable, and the defaults that hold no personal data behave exactly as before.
"""
from __future__ import annotations

import logging
import os
import secrets
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from . import home

DEFAULT_SESSION_SECRET = "dev-only-change-me"     # never used locally; the cloud dashboard refuses to run on it
LEGACY_SQLITE = Path("data/jobai.sqlite")          # the old repo-relative store: kept only when it already exists
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
_log = logging.getLogger("jobai.config")
_announced: set[str] = set()

# setting -> environment variable (the names production already uses)
ENV = {
    "store": "JOBAI_STORE", "sqlite_path": "JOBAI_SQLITE", "gcp_project": "GCP_PROJECT", "bucket": "JOBAI_BUCKET",
    "data_dir": "JOBAI_DATA_DIR", "applicant_email": "APPLICANT_EMAIL", "auto_submit": "AUTO_SUBMIT", "daily_cap": "DAILY_CAP",
    "min_match": "MIN_MATCH", "dashboard_open": "DASHBOARD_OPEN", "legacy_link": "DASHBOARD_LEGACY_LINK",
    "max_age_days": "MAX_AGE_DAYS", "company_cooldown_days": "COMPANY_COOLDOWN_DAYS", "sprint_start": "SPRINT_START",
    "sprint_deadline": "SPRINT_DEADLINE", "target_interviews": "TARGET_INTERVIEWS",
    "host": "JOBAI_HOST", "port": "PORT", "llm_provider": "JOBAI_LLM_PROVIDER", "llm_model": "JOBAI_LLM_MODEL",
    "llm_base_url": "JOBAI_LLM_BASE_URL", "budget_limit_usd": "JOBAI_BUDGET_LIMIT_USD",
}


@dataclass(frozen=True)
class Config:
    store: str                # "sqlite" | "firestore"
    sqlite_path: str
    gcp_project: str          # "" unless configured
    bucket: str               # GCS bucket for resumes/screenshots ("" = local dir)
    data_dir: str             # local working dir for resumes, screenshots
    applicant_email: str      # account used on application forms + Gmail monitoring; "" = not configured, fails closed
    auto_submit: bool         # False = dry-run: fill forms, never click submit
    daily_cap: int
    min_match: int
    open_dashboard: bool
    legacy_link: bool         # the old /open/<token> address still works (the token is in the URL, so it reaches request logs)
    max_age_days: int
    company_cooldown_days: int
    start_date: date          # with no sprint configured: start_date == deadline == today, target_interviews == 0, sprint_set False
    deadline: date
    target_interviews: int
    dashboard_password: str
    link_token: str           # private bookmark link /open/<token>: signs in with no typing
    session_secret: str
    host: str = "127.0.0.1"   # where `serve` listens; 0.0.0.0 on Cloud Run
    port: int = 8080
    sprint_set: bool = False  # True only when both sprint dates are configured
    llm_provider: str = ""    # "" = not configured (llm_providers.py then picks vertex when GCP_PROJECT is set, else none)
    llm_model: str = ""
    llm_base_url: str = ""
    budget_limit_usd: float | None = None   # None = not configured (budget.py's compatibility rule applies)


def is_cloud(store: str | None = None) -> bool:
    return (store or os.getenv("JOBAI_STORE", "")) == "firestore" or bool(os.getenv("K_SERVICE"))


def is_loopback(host: str) -> bool:
    h = (host or "").strip().strip("[]").lower()
    if h in LOOPBACK_HOSTS:
        return True
    import ipaddress
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    return ip.is_loopback or bool(mapped and mapped.is_loopback)


def _announce(key: str, msg: str, *args) -> None:
    if key not in _announced:
        _announced.add(key)
        _log.info(msg, *args)


# extra places a setting may come from: more environment names, and a [table] key in config.toml (what `jobai init` writes)
ENV_ALIASES = {"host": ("JOBAI_DASHBOARD_HOST",)}
TOML_TABLES = {"host": ("dashboard", "host"), "port": ("dashboard", "port"), "llm_provider": ("llm", "provider"), "llm_model": ("llm", "model"),
               "llm_base_url": ("llm", "base_url"), "budget_limit_usd": ("llm", "budget_limit_usd")}
LLM_KEYS = ("llm_provider", "llm_model", "llm_base_url", "budget_limit_usd")


def _get(toml: dict, key: str, default=None):
    for name in (ENV[key], *ENV_ALIASES.get(key, ())):
        env = os.getenv(name)
        if env is not None and env.strip() != "":
            return env.strip()
    val = toml.get(key)
    if val is None and key in TOML_TABLES:
        table, sub = TOML_TABLES[key]
        val = (toml.get(table) or {}).get(sub) if isinstance(toml.get(table), dict) else None
    if val is not None and not isinstance(val, (dict, list)):
        return val
    return default


def _as_bool(v, key: str) -> bool:
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off", ""):
        return False
    raise ValueError(f"{key} must be true or false")


def _as_int(v, key: str, lo: int = 0) -> int:
    if isinstance(v, bool):
        raise ValueError(f"{key} must be a whole number")
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a whole number") from None
    if n < lo:
        raise ValueError(f"{key} must be at least {lo}")
    return n


def _as_date(v, key: str) -> date | None:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v).strip())
    except ValueError:
        raise ValueError(f"{key} must be a date like 2027-01-31") from None


def _email(v) -> str:
    e = str(v or "").strip()
    local, _, domain = e.partition("@")
    if e and (e.count("@") != 1 or not local or "." not in domain or any(c.isspace() for c in e)):
        _announce("bad-email", "applicant_email is not a valid address; it is treated as not configured")
        return ""
    return e


def _sqlite_default() -> str:
    if LEGACY_SQLITE.exists():
        _announce("sqlite", "store: using the existing %s", LEGACY_SQLITE)
        return str(LEGACY_SQLITE)
    p = home.sqlite_path()
    _announce("sqlite", "store: using %s", p)
    return str(p)


def local_session_secret() -> str:
    """This installation's own session key: read from secrets/session_secret, generated (0600) on first use. Never the public default."""
    p = home.secret_path("session_secret")
    try:
        if p.is_file():
            val = p.read_text(encoding="utf-8").strip()
            if len(val) >= 32:
                return val
        val = secrets.token_urlsafe(48)
        home.write_secret(p, val)
        _announce("session", "dashboard: generated a session key under %s", p.parent)
        return val
    except OSError:
        _announce("session-mem", "dashboard: could not save a session key; this process uses a temporary one")
        return secrets.token_urlsafe(48)


def load_config() -> Config:
    toml = home.load_toml()
    store = str(_get(toml, "store", "sqlite"))
    cloud = is_cloud(store)
    sqlite_path = _get(toml, "sqlite_path")
    if sqlite_path is None:
        sqlite_path = str(LEGACY_SQLITE) if cloud else _sqlite_default()
    data_dir = _get(toml, "data_dir")
    if data_dir is None:                               # the cloud image sets JOBAI_DATA_DIR; the old layout keeps its files beside its store
        data_dir = "data" if cloud or Path(sqlite_path) == LEGACY_SQLITE else str(home.data_dir())

    start = _as_date(_get(toml, "sprint_start"), "sprint_start")
    deadline = _as_date(_get(toml, "sprint_deadline"), "sprint_deadline")
    sprint_set = bool(start and deadline)
    if sprint_set and deadline < start:
        raise ValueError("sprint_deadline is before sprint_start")
    if not sprint_set:
        start = deadline = date.today()                # no sprint: an empty window, never somebody else's dates

    session = os.getenv("SESSION_SECRET", "").strip()
    if not session:
        session = DEFAULT_SESSION_SECRET if cloud else local_session_secret()

    return Config(
        store=store,
        sqlite_path=str(sqlite_path),
        gcp_project=str(_get(toml, "gcp_project", "")),
        bucket=str(_get(toml, "bucket", "")),
        data_dir=str(data_dir),
        applicant_email=_email(_get(toml, "applicant_email", "")),
        auto_submit=_as_bool(_get(toml, "auto_submit", False), "auto_submit"),
        daily_cap=_as_int(_get(toml, "daily_cap", 25), "daily_cap"),
        min_match=_as_int(_get(toml, "min_match", 70), "min_match"),
        open_dashboard=_as_bool(_get(toml, "dashboard_open", False), "dashboard_open"),
        legacy_link=_as_bool(_get(toml, "legacy_link", True), "legacy_link"),
        max_age_days=_as_int(_get(toml, "max_age_days", 14), "max_age_days"),
        company_cooldown_days=_as_int(_get(toml, "company_cooldown_days", 30), "company_cooldown_days"),
        start_date=start,
        deadline=deadline,
        target_interviews=_as_int(_get(toml, "target_interviews", 0), "target_interviews"),
        dashboard_password=os.getenv("DASHBOARD_PASSWORD", ""),
        link_token=os.getenv("DASHBOARD_LINK_TOKEN", ""),
        session_secret=session,
        host=str(_get(toml, "host", "0.0.0.0" if cloud else "127.0.0.1")),     # Cloud Run needs every interface; a laptop only this one
        port=_as_int(_get(toml, "port", 8080), "port", lo=1),
        sprint_set=sprint_set,
        **_llm_settings(toml),
    )


def _budget(v) -> float | None:
    if v is None or str(v).strip() == "":
        return None
    try:
        n = float(v)
    except (TypeError, ValueError):
        _announce("bad-budget", "budget_limit_usd is not a number; paid model calls stay off")
        return 0.0                                     # unreadable limit fails closed, as budget.py does
    return n if 0 < n < float("inf") else 0.0


def _llm_settings(toml: dict) -> dict:
    out = {k: str(_get(toml, k, "")) for k in ("llm_provider", "llm_model", "llm_base_url")}
    out["llm_provider"] = out["llm_provider"].strip().lower()
    out["budget_limit_usd"] = _budget(_get(toml, "budget_limit_usd"))
    return out


def __getattr__(name: str):
    """`jobai.config.llm_provider` etc.: budget.py and llm_providers.py read these from the module when they have no Config.
    Read fresh from the environment and config.toml; a missing or unreadable config.toml means not configured (never an error here)."""
    if name in LLM_KEYS:
        try:
            toml = home.load_toml()
        except (OSError, ValueError):
            toml = {}
        return _llm_settings(toml)[name]
    raise AttributeError(name)
