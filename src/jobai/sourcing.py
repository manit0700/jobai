"""Find entry-level postings, normalise them, filter, score, and store.

Sources (all public, no logins, no scraping behind auth):
  * SimplifyJobs New-Grad-Positions listings.json (curated new-grad roles)
  * Greenhouse / Lever / Ashby public job-board APIs for companies in config/targets.yml
"""
from __future__ import annotations

import html
import json
import re
from datetime import date as _date
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import httpx
import yaml

from .config import Config
from .home import jobai_home
from .filters import check_eligibility, score_match
from . import deadline as deadline_mod, decision, dedupe, discover, provenance, sponsors
from .legit import is_closed
from .store import canonical_url, job_id_for, now_iso

SIMPLIFY_URL = "https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions/dev/.github/scripts/listings.json"
UA = {"User-Agent": "Mozilla/5.0 (compatible; jobai/1.0)"}
# Sites whose application forms open without an account, so the form filler can use them.
AUTO_ATS = {"greenhouse", "lever", "ashby", "workable", "jazzhr", "rippling", "jobvite", "pinpoint",
            "paylocity", "bamboohr", "breezy", "recruitee", "teamtailor"}
# Sites whose application form sits behind bot protection the engine never tries to get past (SmartRecruiters: DataDome on oneclick-ui).
# Owner decision 2026-11-28: manual-only. A tailored resume is prepared and the job is listed for the owner to apply by hand; the engine
# never opens, fills or submits these forms, in the cloud or on the Mac.
MANUAL_ATS = {"smartrecruiters"}
# Sites that force an account (login, password, email verification per employer). Never auto-applied.
ACCOUNT_ATS = {"workday", "icims", "oracle", "successfactors", "taleo", "tiktok", "amazon", "linkedin"}

US_STATES = set("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split())
WANTED_CATEGORY = re.compile(r"software|ai|ml|data|machine|engineer", re.I)
# Graduating-class years that mark a new-grad posting: this year and the next three (no applicant's own year is built in; the eligibility
# filter checks the profile's graduating_class later).
_GRAD_YEARS = "|".join(str(y) for y in range(_date.today().year, _date.today().year + 4))
ENTRY_TITLE = re.compile(r"new grad|university grad|graduate|early career|entry[- ]level|associate|junior|engineer i\b|engineer 1\b|"
                         rf"developer i\b|\(?class of (?:{_GRAD_YEARS})\)?|\b(?:{_GRAD_YEARS})\b", re.I)
ENTRY_JD = re.compile(r"new grad|recent grad|early career|entry[- ]level|0\s*[-–to]+\s*[12]\s*years|"
                      rf"(no|zero) (prior )?(professional )?experience|university graduate|class of (?:{_GRAD_YEARS})", re.I)
ROLE_TITLE = re.compile(r"software|swe|backend|back-end|full[- ]?stack|frontend|front-end|platform|infrastructure|"
                        r"machine learning|ml |ai |data engineer|applied|research engineer|developer|forward deployed|"
                        r"solutions engineer|devops|site reliability|sre|security engineer", re.I)


EXCLUDE_TITLE = re.compile(r"operator|technician|postdoc|post-doc|recruit|sales|account (executive|manager)|marketing|"
                           r"mechanical|electrical|civil|nurse|attorney|counsel|accountant|clinical|warehouse|driver|"
                           r"\bintern\b|internship|co-?op|trainer|annotator|labeler|data collection|customer support|"
                           r"business development|designer|writer|copywriter|hr |human resources|support engineer|customer success|"
                           r"verification|validation engineer|hardware|fpga|asic|\brf\b|analog|cobol|mainframe|mechanic|manufactur|"
                           r"field |supply chain|process specialist|\bsap\b|salesforce|\berp\b|network engineer|help ?desk|it support|"
                           r"weekend|night shift|rotation program|administrator|coordinator|specialist|ai training|data annotation|"
                           r"annotation|content moderat|translator|linguist|"
                           r"thermal|\bgnc\b|guidance,? navigation|propulsion|aerospace|astronautic|avionics|structural|combustion|fluids?\b|chemical|"
                           r"biomedical|materials? (science )?engineer|mechatronic|power systems|firmware|embedded|optical|photonic|laser engineer|"
                           r"robotics systems|rf engineer|antenna|semiconductor process|wet lab|lab technician", re.I)
ENGINEER_WORD = re.compile(r"\b(engineer|developer|programmer|scientist|swe|sde)\b", re.I)


def title_relevant(title: str) -> bool:
    if EXCLUDE_TITLE.search(title):
        return False
    return bool(ROLE_TITLE.search(title) or ENGINEER_WORD.search(title))


def detect_ats(url: str) -> str:
    u = url.lower()
    for needle, name in (("greenhouse.io", "greenhouse"), ("lever.co", "lever"), ("ashbyhq.com", "ashby"),
                         ("smartrecruiters.com", "smartrecruiters"), ("workable.com", "workable"), ("applytojob.com", "jazzhr"),
                         ("ats.rippling.com", "rippling"), ("jobvite.com", "jobvite"), ("pinpointhq.com", "pinpoint"),
                         ("paylocity.com", "paylocity"), ("bamboohr.com", "bamboohr"), ("breezy.hr", "breezy"),
                         ("recruitee.com", "recruitee"), ("teamtailor.com", "teamtailor"),
                         ("myworkdayjobs", "workday"), ("myworkdaysite", "workday"), ("icims.com", "icims"),
                         ("jibeapply.com", "icims"), ("oraclecloud.com", "oracle"), ("successfactors", "successfactors"),
                         ("taleo.net", "taleo"), ("lifeattiktok.com", "tiktok"), ("bytedance.com", "tiktok"),
                         ("amazon.jobs", "amazon"), ("linkedin.com", "linkedin")):
        if needle in u:
            return name
    return "other"


def is_us(locations: list[str]) -> bool:
    if not locations:
        return True
    for loc in locations:
        if re.search(r"united states|\busa\b|\bus\b|remote", loc, re.I) and not re.search(r"canada|uk|india", loc, re.I):
            return True
        m = re.search(r",\s*([A-Z]{2})\b", loc)
        if m and m.group(1) in US_STATES:
            return True
    return False


def strip_html(s: str) -> str:
    s = html.unescape(s or "")
    s = re.sub(r"<(script|style).*?</\1>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<br\s*/?>|</p>|</li>|</h\d>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s).replace("\xa0", " ")                         # some boards double-encode (&amp;nbsp;)
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n", s)).strip()


# --- JD fetchers -----------------------------------------------------------

_API_ATS = {"greenhouse", "lever", "smartrecruiters", "workable", "ashby", "jazzhr", "jobvite", "pinpoint", "paylocity",
            "bamboohr", "breezy", "recruitee", "teamtailor", "rippling"}


def _jobposting_text(node) -> str:
    if isinstance(node, list):
        return next((t for x in node if (t := _jobposting_text(x))), "")
    if isinstance(node, dict):
        kinds = node.get("@type")
        if kinds == "JobPosting" or (isinstance(kinds, list) and "JobPosting" in kinds):
            return strip_html(str(node.get("description") or ""))
        return _jobposting_text(node.get("@graph") or [])
    return ""


def fetch_generic(client: httpx.Client, url: str) -> str:
    """Read a posting on a company's own site: structured JobPosting data if present, else the visible text.
    Returns "" when the page is gone or says the job is closed, so dead postings never enter the queue."""
    r = client.get(url)
    if r.status_code != 200:
        return ""
    for m in re.finditer(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', r.text, re.S | re.I):
        try:
            if text := _jobposting_text(json.loads(m.group(1))):
                return "" if is_closed(text) else text[:8000]
        except ValueError:
            continue
    text = strip_html(r.text)
    return "" if is_closed(text) or len(text) < 400 else text[:6000]

def _gh_parts(url: str):
    m = re.search(r"greenhouse\.io/(?:embed/job_app\?for=)?([^/?]+)/jobs/(\d+)", url)
    if m:
        return m.group(1), m.group(2)
    m = re.search(r"greenhouse\.io/embed/job_app\?[^#]*for=([^&]+)&token=(\d+)", url)
    return (m.group(1), m.group(2)) if m else None


def fetch_description(client: httpx.Client, url: str, ats: str, _ashby_cache: dict | None = None) -> str:
    try:
        if ats == "greenhouse" and (p := _gh_parts(url)):
            r = client.get(f"https://boards-api.greenhouse.io/v1/boards/{p[0]}/jobs/{p[1]}")
            return strip_html(r.json().get("content", "")) if r.status_code == 200 else ""
        if ats == "lever":
            m = re.search(r"lever\.co/([^/]+)/([0-9a-f-]{36})", url)
            if m:
                r = client.get(f"https://api.lever.co/v0/postings/{m.group(1)}/{m.group(2)}")
                if r.status_code == 200:
                    d = r.json()
                    extra = " ".join(strip_html(x.get("content", "")) + " " + x.get("text", "") for x in d.get("lists", []))
                    return f"{d.get('descriptionPlain', '')}\n{extra}\n{strip_html(d.get('additional', ''))}"
        if ats == "smartrecruiters":
            m = re.search(r"smartrecruiters\.com/([^/]+)/(\d+)", url)
            if m:
                r = client.get(f"https://api.smartrecruiters.com/v1/companies/{m.group(1)}/postings/{m.group(2)}")
                if r.status_code == 200:
                    secs = (r.json().get("jobAd") or {}).get("sections") or {}
                    return "\n".join(strip_html(v.get("text", "")) for v in secs.values() if isinstance(v, dict))
        if ats == "workable":
            m = re.search(r"workable\.com/(?:j/|[^/]+/j/)?([A-Za-z0-9]{8,})", url)
            co = re.search(r"apply\.workable\.com/([^/]+)/", url)
            if m and co:
                r = throttled_get(client, "workable", f"https://apply.workable.com/api/v2/accounts/{co.group(1)}/jobs/{m.group(1)}")
                if r is not None and r.status_code == 200:
                    d = r.json()
                    return strip_html((d.get("description") or "") + " " + (d.get("requirements") or ""))
        if ats not in _API_ATS and ats not in ACCOUNT_ATS:
            return fetch_generic(client, url)                     # a company's own careers page
        if ats in ("jazzhr", "jobvite", "pinpoint", "paylocity", "bamboohr", "breezy", "recruitee", "teamtailor", "rippling"):
            r = client.get(url)                                   # server-rendered pages: take the readable text
            if r.status_code == 200:
                txt = strip_html(r.text)
                return txt[:6000] if len(txt) > 400 else ""
        if ats == "ashby":
            m = re.search(r"ashbyhq\.com/([^/]+)/([0-9a-f-]{36})", url)
            if m:
                cache = _ashby_cache if _ashby_cache is not None else {}
                if m.group(1) not in cache:
                    r = client.get(f"https://api.ashbyhq.com/posting-api/job-board/{m.group(1)}")
                    cache[m.group(1)] = {j["id"]: j for j in r.json().get("jobs", [])} if r.status_code == 200 else {}
                return cache[m.group(1)].get(m.group(2), {}).get("descriptionPlain", "")
    except (httpx.HTTPError, ValueError):
        pass
    return ""


# --- sources ----------------------------------------------------------------

def simplify_rows(client: httpx.Client) -> list[dict]:
    return client.get(SIMPLIFY_URL, timeout=90).json()


SPEEDY_URLS = ["https://raw.githubusercontent.com/speedyapply/2026-SWE-College-Jobs/main/NEW_GRAD_USA.md"]


def parse_speedy(md: str, today=None) -> list[dict]:
    """Rows look like: | <a href=site><strong>Co</strong></a> | Title | Loc | Salary | <a href=APPLY>..</a> | 2d |"""
    from datetime import date, timedelta
    today = today or date.today()
    out = []
    for line in md.splitlines():
        if not line.startswith("|") or "href" not in line:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 6:
            continue
        link = re.search(r'href="(https?://[^"]+)"', cells[4])
        age = re.fullmatch(r"(\d+)\s*(h|d|w|mo)", cells[5].strip())
        if not link or not age:
            continue
        n, unit = int(age.group(1)), age.group(2)
        days = {"h": 0, "d": n, "w": 7 * n, "mo": 30 * n}[unit]
        company = re.sub(r"<[^>]+>", "", cells[0]).strip()
        title = html.unescape(re.sub(r"<[^>]+>", "", cells[1])).strip()
        loc = html.unescape(re.sub(r"<[^>]+>", "", cells[2])).strip()
        if not company or not title or not title_relevant(title) or not is_us([loc]):
            continue
        out.append({"company": company, "title": title, "url": link.group(1), "apply_url": link.group(1), "location": loc,
                    "posted": (today - timedelta(days=days)).isoformat(), "source": "speedyapply", "ats": detect_ats(link.group(1)),
                    "category": "Software Engineering", "sponsorship_hint": "", "description": ""})
    return out


def fetch_speedy(client: httpx.Client) -> list[dict]:
    """Raises httpx.HTTPError when no list could be read at all, so source health can tell 'down' from 'empty'."""
    out, failed = [], 0
    for u in SPEEDY_URLS:
        try:
            r = client.get(u, timeout=60)
            if r.status_code == 200:
                out.extend(parse_speedy(r.text))
            else:
                failed += 1
        except httpx.HTTPError:
            failed += 1
    if failed == len(SPEEDY_URLS):
        raise httpx.HTTPError("speedyapply list unreachable")
    return out


BOARD_PATTERNS = (("greenhouse", r"greenhouse\.io/(?:embed/job_app\?for=)?([A-Za-z0-9_-]+)(?:/jobs|&|$)"),
                  ("lever", r"jobs\.lever\.co/([A-Za-z0-9_.-]+)/"),
                  ("ashby", r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)/"),
                  ("workable", r"apply\.workable\.com/([a-z0-9][a-z0-9-]+)/"),
                  ("smartrecruiters", r"smartrecruiters\.com/([A-Za-z0-9_-]+)/\d"))


def board_of(url: str) -> tuple[str, str] | None:
    """The (ats, token) public board a posting URL belongs to, when it has one."""
    for ats, rx in BOARD_PATTERNS:
        m = re.search(rx, url or "")
        if m and m.group(1) not in ("embed", "jobs", "j"):
            return ats, m.group(1).lower()
    return None


def derive_board_targets(rows: list[dict]) -> list[dict]:
    """Every company that ever posted on Greenhouse/Lever/Ashby in the curated list becomes a
    board we crawl directly, which surfaces entry-level roles the curated list missed."""
    seen: dict[tuple[str, str], str] = {}
    for x in rows:
        u = x.get("url", "")
        for ats, rx in BOARD_PATTERNS:
            m = re.search(rx, u)
            if m and m.group(1) not in ("embed", "jobs", "j"):
                seen.setdefault((ats, m.group(1)), x.get("company_name", m.group(1)))
    return [{"name": n, "ats": a, "token": t} for (a, t), n in sorted(seen.items())]


def fetch_simplify(client: httpx.Client, rows: list[dict] | None = None) -> list[dict]:
    rows = rows if rows is not None else simplify_rows(client)
    out = []
    for x in rows:
        if not (x.get("active") and x.get("is_visible", True)):
            continue
        if not WANTED_CATEGORY.search(x.get("category", "") or "software"):
            continue
        if not title_relevant(x["title"]) or not is_us(x.get("locations") or []):
            continue
        url = x["url"]
        out.append({
            "company": x["company_name"], "title": x["title"], "url": url, "apply_url": url,
            "location": "; ".join(x.get("locations") or []),
            "posted": datetime.fromtimestamp(x.get("date_posted", 0), timezone.utc).date().isoformat(),
            "source": "SimplifyJobs", "ats": detect_ats(url), "category": x.get("category", ""),
            "sponsorship_hint": x.get("sponsorship", ""), "description": "",
        })
    return out


def fetch_board(client: httpx.Client, ats: str, token: str, company: str) -> list[dict]:
    return crawl_board(client, ats, token, company)[0]


def crawl_board(client: httpx.Client, ats: str, token: str, company: str) -> tuple[list[dict], bool, list[str]]:
    """List a company's open jobs from its public ATS board and keep entry-level engineering roles.
    Returns (kept postings, whether the board answered properly, URLs of EVERY posting the board lists): a failed crawl is not an empty board."""
    jobs: list[dict] = []
    r = None
    try:
        if ats == "greenhouse":
            r = client.get(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true")
            for j in r.json().get("jobs", []) if r.status_code == 200 else []:
                jobs.append({"title": j["title"], "url": j["absolute_url"], "location": (j.get("location") or {}).get("name", ""),
                             "posted": (j.get("first_published") or j.get("updated_at") or "")[:10],
                             "description": strip_html(j.get("content", ""))})
        elif ats == "lever":
            r = client.get(f"https://api.lever.co/v0/postings/{token}?mode=json")
            for j in r.json() if r.status_code == 200 else []:
                jobs.append({"title": j["text"], "url": j["hostedUrl"], "location": (j.get("categories") or {}).get("location", ""),
                             "posted": datetime.fromtimestamp(j.get("createdAt", 0) / 1000, timezone.utc).date().isoformat(),
                             "description": j.get("descriptionPlain", "") + " " + (j.get("additionalPlain") or "")})
        elif ats == "workable":
            r = throttled_get(client, "workable", f"https://apply.workable.com/api/v1/widget/accounts/{token}?details=true")
            for j in r.json().get("jobs", []) if r.status_code == 200 else []:
                jobs.append({"title": j["title"], "url": j.get("url") or j.get("shortlink", ""),
                             "location": ", ".join(x for x in (j.get("city"), j.get("state"), j.get("country")) if x),
                             "posted": (j.get("published_on") or "")[:10], "description": strip_html(j.get("description") or "")})
        elif ats == "smartrecruiters":
            r = client.get(f"https://api.smartrecruiters.com/v1/companies/{token}/postings?limit=100")
            for j in r.json().get("content", []) if r.status_code == 200 else []:
                loc = j.get("location") or {}
                jobs.append({"title": j["name"], "url": f"https://jobs.smartrecruiters.com/{token}/{j['id']}",
                             "location": ", ".join(x for x in (loc.get("city"), (loc.get("region") or "").upper(), (loc.get("country") or "").upper()) if x),
                             "posted": (j.get("releasedDate") or "")[:10], "description": ""})
        elif ats == "ashby":
            r = client.get(f"https://api.ashbyhq.com/posting-api/job-board/{token}")
            for j in r.json().get("jobs", []) if r.status_code == 200 else []:
                jobs.append({"title": j["title"], "url": j["jobUrl"], "location": j.get("location", ""),
                             "posted": (j.get("publishedAt") or "")[:10], "description": j.get("descriptionPlain", "")})
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):        # incl. a 200 with a body that is not a board
        return [], False, []
    ok = r is not None and r.status_code == 200
    listed = [j["url"] for j in jobs if j.get("url")]
    out = []
    for j in jobs:
        if not title_relevant(j["title"]):
            continue
        if not (ENTRY_TITLE.search(j["title"]) or ENTRY_JD.search(j["description"])):
            continue
        if not is_us([j["location"]] if j["location"] else []):
            continue
        out.append({**j, "company": company, "apply_url": j["url"], "source": f"{ats} board", "board": f"{ats}:{token.lower()}", "ats": ats,
                    "category": "Software Engineering", "sponsorship_hint": ""})
    return out, ok, listed


BOARD_HOSTS = {"boards-api.greenhouse.io": "greenhouse", "api.lever.co": "lever", "apply.workable.com": "workable",
               "api.smartrecruiters.com": "smartrecruiters", "api.ashbyhq.com": "ashby"}


class HostThrottle:
    """Paces and retries requests to one job-board API that rate-limits. Workable answered 429 to every one of 169 boards when they were all requested
    at once, so its requests are spaced out, a 429 is waited out (Retry-After when given, else growing waits) for ALL callers, and after several
    boards in a row still answer 429 the rest are skipped this run instead of hammering a service that is saying stop. Thread-safe."""
    def __init__(self, gap: float, retries: int = 3, base_wait: float = 5.0, max_wait: float = 60.0, trip_after: int = 4, clock=None, sleep=None):
        self.gap, self.retries, self.base_wait, self.max_wait, self.trip_after = gap, retries, base_wait, max_wait, trip_after
        self._clock, self._sleep = clock or time.monotonic, sleep or time.sleep
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.next_at, self.streak, self.open, self.skipped = 0.0, 0, False, 0

    def _pace(self) -> None:
        with self._lock:
            now = self._clock()
            at = max(now, self.next_at)
            self.next_at = at + self.gap
        if at > now:
            self._sleep(at - now)

    def _hold(self, seconds: float) -> None:
        with self._lock:
            self.next_at = max(self.next_at, self._clock() + seconds)

    def _wait(self, r, attempt: int) -> float:
        try:
            given = float(r.headers.get("Retry-After", ""))
        except (TypeError, ValueError):
            given = 0.0
        return min(self.max_wait, given if given > 0 else self.base_wait * (2 ** attempt))

    def get(self, client, url: str):
        """The response (a 429 one if the host kept refusing), or None when the throttle has stopped asking for this run. Network errors propagate."""
        with self._lock:
            if self.open:
                self.skipped += 1
                return None
        r = None
        for attempt in range(self.retries + 1):
            self._pace()
            r = client.get(url)
            if r.status_code != 429:
                with self._lock:
                    self.streak = 0
                return r
            if attempt == self.retries or self.open:
                break
            self._hold(self._wait(r, attempt))
        with self._lock:
            self.streak += 1
            if self.streak >= self.trip_after:
                self.open = True
        return r


THROTTLES = {"workable": HostThrottle(gap=1.5)}


def reset_throttles() -> None:
    for t in THROTTLES.values():
        t.reset()


def throttled_get(client, ats: str, url: str):
    t = THROTTLES.get(ats)
    return t.get(client, url) if t else client.get(url)


class StatusTally:
    """Counts the HTTP status each public job-board API answered with, per ATS, so a source that is failing says WHY (403 from a blocked address looks
    nothing like 404 from boards that no longer exist). Used as an httpx response hook; thread-safe."""
    def __init__(self):
        self.by_ats: dict[str, Counter] = {}
        self._lock = threading.Lock()

    def __call__(self, response) -> None:
        ats = BOARD_HOSTS.get(response.request.url.host)
        if ats is None or 300 <= response.status_code < 400:                 # not a board API, or a redirect on the way to the real answer
            return
        with self._lock:
            self.by_ats.setdefault(ats, Counter())[str(response.status_code)] += 1

    def why(self, ats: str) -> dict:
        return dict(self.by_ats.get(ats, {}))


def targets_file(path: str | Path = "config/targets.yml") -> Path | None:
    """The target list to read: `path` when it exists, else your own $JOBAI_HOME/targets.yml, else the shipped example next to `path`
    (config/targets.example.yml: a public checkout has no config/targets.yml). None when there is none."""
    p = Path(path)
    for c in (p, jobai_home() / "targets.yml", p.with_name("targets.example.yml")):
        if c.is_file():
            return c
    return None


def load_targets(path: str | Path = "config/targets.yml") -> list[dict]:
    p = targets_file(path)
    return (yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get("companies", []) if p else []


# --- ingest ------------------------------------------------------------------

def ingest(store, cfg: Config, postings: list[dict], client: httpx.Client | None = None, sponsor_table: dict | None = None) -> dict:
    """Dedupe, fetch missing JDs for new auto-apply candidates, filter, score, store."""
    client = client or httpx.Client(headers=UA, timeout=30, follow_redirects=True)
    stats = {"seen": len(postings), "new": 0, "eligible": 0, "skipped": 0, "review": 0, "duplicate": 0, "reseen": 0}
    new = []
    idx = dedupe.build_index([j for j in store.list_jobs() if j['status'] != 'Skipped'])   # the same position on two boards is one job; a skipped older-level posting must not hide a new one
    for p in postings:
        jid = job_id_for(p["url"])
        if known := store.get_job(jid):
            stats["duplicate"] += 1
            stats["reseen"] += provenance.note_seen(store, known, p.get("source", ""))        # still listed: record when, and by whom
            continue
        if hit := dedupe.match_in_index(idx, p):
            stats["duplicate"] += 1
            if stored := store.get_job(hit[0].get("id") or ""):                          # (the match may be a posting from this same batch)
                stats["reseen"] += provenance.note_seen(store, stored, p.get("source", ""))
            continue
        p["id"] = jid
        # quick title-level screen before spending an HTTP request on the JD
        quick = check_eligibility(p["title"], "", "New Grad", p.get("sponsorship_hint", ""), p.get("company", ""), p.get("location", ""))
        if quick.state == "ineligible":
            stats["skipped"] += 1
            continue
        dedupe.add_to_index(idx, p)
        new.append(p)

    ashby_cache: dict = {}
    for p in new: p["description"] = (p.get("description") or "").strip()          # a blank or whitespace-only text is no description
    from_listing = {p["id"] for p in new if p["description"]}
    need_jd = [p for p in new if not p["description"] and p["ats"] not in ACCOUNT_ATS]
    with ThreadPoolExecutor(max_workers=8) as ex:
        for p, desc in zip(need_jd, ex.map(lambda q: fetch_description(client, q["url"], q["ats"], ashby_cache), need_jd)):
            p["description"] = (desc or "").strip()

    for p in new:
        desc = p["description"]
        # curated lists are entry-level by construction; board postings were already signal-checked
        e = decision.decide(p, desc)
        pct, mine, missing = score_match(p["title"], desc or p["title"])
        job = {
            **p, "type": "New Grad", "h1b_approvals": sponsors.approvals(sponsor_table or {}, p.get("company", "")), "match": pct, "matched": mine, "missing": missing,
            **decision.initial_fields(e), "has_jd": provenance.has_text(desc),
            "created_at": now_iso(), "updated_at": now_iso(),
            "identity_key": provenance.identity_key(p["url"]),
            "provenance": provenance.stamp(p, desc, "listing" if p["id"] in from_listing else "fetched"),
        }
        job.pop("board", None)                                                         # kept inside provenance
        job["url"] = canonical_url(p["url"])
        dl = deadline_mod.find_deadline(desc)                                          # a deadline the posting itself states (advisory evidence; never read from a posted or start date)
        job["deadline"] = {k: dl[k] for k in ("deadline", "rolling", "past", "days_left", "year_inferred", "evidence")}
        closed = deadline_mod.closed(desc) and job["status"] == "Not applied"
        if closed:                                                                      # the posting says it closed and does not say it reviews on a rolling basis: not worth an attempt
            job.update(status="Skipped", skip_reasons=[f"application deadline passed ({dl['deadline']}), stated on the posting"])
        store.put_job(job)
        stats["new"] += 1
        stats[{"eligible": "eligible", "needs_review": "review"}.get(e.state, "skipped") if not closed else "skipped"] += 1
        stats["deadline_closed"] = stats.get("deadline_closed", 0) + (1 if closed else 0)
    store.add_event(None, "source", **stats)
    return stats


def run_sourcing(store, cfg: Config, targets_path: str = "config/targets.yml", max_boards: int = 2500) -> dict:
    client = httpx.Client(headers=UA, timeout=30, follow_redirects=True)
    box: dict = {}
    def simplify() -> list[dict]:
        box["rows"] = simplify_rows(client)
        return fetch_simplify(client, box["rows"])
    postings = provenance.run_source(store, "SimplifyJobs", simplify) + provenance.run_source(store, "speedyapply", lambda: fetch_speedy(client))   # a source being down is recorded; the others still run
    try:
        sponsor_table = sponsors.load()
    except Exception:  # noqa: BLE001 - no sponsor data just means no ranking boost
        sponsor_table = {}
    try:
        found = discover.discover(store, sponsor_table)
    except Exception:  # noqa: BLE001 - discovery is a bonus; never blocks sourcing
        found = {}
    seen_rows = box.get("rows", []) + [{"url": j["url"], "company_name": j.get("company", "")} for j in store.list_jobs()]   # every site ever seen becomes a board to crawl
    targets = {(t["ats"], t["token"]): t for t in derive_board_targets(seen_rows)}
    for t in load_targets(targets_path):
        targets[(t["ats"], t["token"])] = t
    for t in store.get_setting("discovered_boards", []) or []:              # employers found by the source scout
        targets.setdefault((t["ats"], t["token"]), t)
    board_list = list(targets.values())[:max_boards]
    crawled, per_ats = {}, {}                                                  # crawled: boards that answered with postings -> what they list now
    tally = StatusTally()
    reset_throttles()
    client.event_hooks["response"].append(tally)
    try:
        with ThreadPoolExecutor(max_workers=12) as ex:
            for t, (kept, ok, listed) in zip(board_list, ex.map(lambda t: crawl_board(client, t["ats"], t["token"], t["name"]), board_list)):
                postings.extend(kept)
                h = per_ats.setdefault(t["ats"], {"ok": 0, "failed": 0, "kept": 0})
                h["ok" if ok else "failed"] += 1; h["kept"] += len(kept)
                if ok and listed:
                    crawled[(t["ats"], t["token"].lower())] = {provenance.identity_key(u) for u in listed}
    finally:
        client.event_hooks["response"].remove(tally)
    for ats, h in per_ats.items():
        h["why"] = tally.why(ats)
        if (t := THROTTLES.get(ats)) and t.skipped:
            h["why"]["skipped after repeated 429"] = t.skipped          # not asked at all: the host kept saying stop
    provenance.record_boards(store, per_ats)
    seen, uniq = set(), []                     # same posting can arrive twice; dedupe by canonical URL
    for p in postings:
        k = canonical_url(p["url"])
        if k not in seen:
            seen.add(k); uniq.append(p)
    stats = ingest(store, cfg, uniq, client, sponsor_table)
    stats["provenance_filled"] = provenance.fill_legacy(store)                  # before freshness, which adds to a job's provenance
    stats.update(boards_crawled=len(board_list), sponsor_employers=len(sponsor_table), boards_discovered=found.get("found", 0),
                 freshness=provenance.mark_unseen(store, crawled, board_of))
    stats["backfilled"] = backfill(store, client, sponsor_table=sponsor_table)
    return stats


def backfill(store, client: httpx.Client | None = None, max_n: int = 400, max_age: int = 45, sponsor_table: dict | None = None) -> int:
    """Jobs saved earlier without a description (company sites, sites we could not read then) get one now,
    are re-screened for eligibility and legitimacy, and become candidates or are skipped with a reason."""
    from .store import update_job
    client = client or httpx.Client(headers=UA, timeout=30, follow_redirects=True)
    todo = []
    for j in store.list_jobs("Not applied"):
        ats = detect_ats(j["url"])
        if ats != j.get("ats"):
            update_job(store, j["id"], ats=ats); j["ats"] = ats
        try:
            age = (datetime.now(timezone.utc).date() - datetime.fromisoformat(j["posted"]).date()).days
        except (KeyError, ValueError):
            age = 999
        if sponsor_table and j.get("h1b_approvals") is None and ats not in ACCOUNT_ATS:
            update_job(store, j["id"], h1b_approvals=sponsors.approvals(sponsor_table, j.get("company", "")))
        if not j.get("has_jd") and ats not in ACCOUNT_ATS and age <= max_age:
            todo.append((age, j))
    todo = [j for _, j in sorted(todo, key=lambda t: t[0])][:max_n]
    cache: dict = {}
    n = 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        for j, desc in zip(todo, ex.map(lambda q: fetch_description(client, q["url"], q["ats"], cache), todo)):
            desc = (desc or "").strip()
            if not desc:
                continue
            e = decision.decide(j, desc)
            pct, mine, missing = score_match(j["title"], desc)
            fields = dict(description=desc, has_jd=True, match=pct, matched=mine, missing=missing,
                          sponsorship=e.sponsorship, cautions=e.cautions, identity_key=provenance.identity_key(j["url"]),
                          provenance={**(j.get("provenance") or {}), "description_source": "fetched", "description_fetched_at": now_iso()})
            decision.settle(store, j["id"], e, **fields)
            n += 1
    return n
