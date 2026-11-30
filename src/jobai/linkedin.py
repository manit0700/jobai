"""LinkedIn: public guest search + conservative Easy Apply, for the owner's own Mac only.

LinkedIn's terms discourage automation; the owner accepts that risk. This module is built to be gentle:
  * sourcing uses only the PUBLIC guest endpoints (no login, no cookies)
  * the owner signs in PERSONALLY in a visible browser; the code never types credentials and never reads,
    exports or stores cookies or passwords (the browser keeps its own profile folder)
  * Easy Apply is human-paced, capped per day, limited to 7am-9pm local time, and the whole run stops the
    moment LinkedIn shows a checkpoint, CAPTCHA, 'unusual activity', login or rate-limit page
  * a required question with no safe answer holds the job (never guessed); dry-run never clicks Submit
"""
from __future__ import annotations

import html
import json
import os
import random
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode, urlparse

import httpx
from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

from . import formdiag as fd, home as _home
from . import linkedin_guard as lg
from .answers import Answer, resolve
from .applier import CAPTCHA_VISIBLE_JS, EXTRACT_JS, Result, _form_gone, _set_field
from .store import now_iso

HOME = _home.jobai_home()                      # $JOBAI_HOME, else ~/.jobai (read at import, like the rest of the configuration)
PROFILE_DIR = HOME / "linkedin-profile"       # the browser's own profile folder (its sign-in); maint never exports it
STATE_PATH = HOME / "linkedin-state.json"
GUEST_SEARCH = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
GUEST_POSTING = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{id}"
FEED_URL = "https://www.linkedin.com/feed/"
LOGIN_URL = "https://www.linkedin.com/login"
BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/124.0.0.0 Safari/537.36")
PAGE_SIZE = 25


class LinkedInBlocked(Exception):
    """LinkedIn rate-limited or challenged us. `partial` holds anything already collected."""
    def __init__(self, msg: str, partial: list | None = None):
        super().__init__(msg); self.partial = partial or []


# --------------------------------------------------------------------------------------------------
# Public guest sourcing (no login)
# --------------------------------------------------------------------------------------------------

def _txt(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def parse_cards(markup: str, easy_apply_only: bool = True) -> list[dict]:
    """Turn guest-API result HTML into postings shaped for sourcing.ingest."""
    out = []
    for m in re.finditer(r"<li\b[^>]*>(.*?)</li>", markup or "", re.S):
        card = m.group(1)
        jid = re.search(r"urn:li:jobPosting:(\d+)", card) or re.search(r"/jobs/view/(?:[^\"'?/]*?-)?(\d{6,})", card)
        title = re.search(r'<h3[^>]*base-search-card__title[^>]*>(.*?)</h3>', card, re.S) \
            or re.search(r'<span class="sr-only">(.*?)</span>', card, re.S)
        company = re.search(r'<h4[^>]*base-search-card__subtitle[^>]*>(.*?)</h4>', card, re.S)
        if not (jid and title and company):
            continue
        loc = re.search(r'class="[^"]*job-search-card__location[^"]*"[^>]*>(.*?)</span>', card, re.S)
        when = re.search(r'<time[^>]*datetime="([\d-]{10})', card)
        easy = easy_apply_only or bool(re.search(r"easy[- ]apply", card, re.I))
        url = f"https://www.linkedin.com/jobs/view/{jid.group(1)}"
        out.append({"company": _txt(company.group(1)), "title": _txt(title.group(1)), "url": url, "apply_url": url,
                    "location": _txt(loc.group(1)) if loc else "", "posted": when.group(1) if when else "",
                    "source": "LinkedIn", "ats": "linkedin", "category": "Software Engineering",
                    "sponsorship_hint": "", "description": "", "linkedin_id": jid.group(1), "easy_apply": easy})
    return out


def _client() -> httpx.Client:
    return httpx.Client(headers={"User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"}, timeout=30,
                        follow_redirects=True)


def _guard(r: httpx.Response, partial: list | None = None) -> None:
    if r.status_code in (429, 999, 401, 403) or "authwall" in str(r.url) or "/checkpoint" in str(r.url):
        raise LinkedInBlocked(f"LinkedIn answered HTTP {r.status_code} ({urlparse(str(r.url)).path})", partial)


def search_guest(keywords: str, location: str = "United States", pages: int = 3, easy_apply_only: bool = True,
                 f_tpr: str = "r604800", geo_id: str = "", client: httpx.Client | None = None,
                 sleep=time.sleep) -> list[dict]:
    """Entry-level (f_E=2) Easy Apply (f_AL=true) postings from the public guest endpoint, newest week by default.
    Raises LinkedInBlocked (with the postings found so far) on any rate limit or challenge."""
    client, found, seen = client or _client(), [], set()
    for page in range(max(1, pages)):
        q = {"keywords": keywords, "location": location, "f_E": "2", "start": page * PAGE_SIZE}
        if easy_apply_only:
            q["f_AL"] = "true"
        if f_tpr:
            q["f_TPR"] = f_tpr
        if geo_id:
            q["geoId"] = geo_id
        try:
            r = client.get(GUEST_SEARCH, params=q)
        except httpx.HTTPError as e:
            raise LinkedInBlocked(f"network error: {type(e).__name__}", found) from e
        _guard(r, found)
        cards = [c for c in parse_cards(r.text, easy_apply_only) if c["linkedin_id"] not in seen]
        if not cards:
            break
        seen.update(c["linkedin_id"] for c in cards); found.extend(cards)
        if page + 1 < pages:
            sleep(random.uniform(2.5, 6.0))
    return found


def fetch_description(job_id: str, client: httpx.Client | None = None) -> str:
    """Job description text from the public guest posting endpoint ('' when it is not available)."""
    r = (client or _client()).get(GUEST_POSTING.format(id=job_id))
    _guard(r)
    if r.status_code != 200:
        return ""
    m = re.search(r'<div[^>]*show-more-less-html__markup[^>]*>(.*?)</div>', r.text, re.S)
    body = m.group(1) if m else ""
    body = re.sub(r"<br\s*/?>|</p>|</li>|</h\d>|</ul>", "\n", body, flags=re.I)
    body = re.sub(r"<[^>]+>", " ", body)
    return "\n".join(re.sub(r"[ \t]+", " ", ln).strip() for ln in html.unescape(body).splitlines() if ln.strip())


# --------------------------------------------------------------------------------------------------
# Browser: owner signs in personally
# --------------------------------------------------------------------------------------------------

def _launch(pw, headless: bool, profile_dir: Path | str | None):
    """Persistent profile: the browser itself keeps the session. A headless shell cannot show the sign-in window, so
    headful launches ignore CHROMIUM_PATH (use LINKEDIN_CHROMIUM_PATH / LINKEDIN_BROWSER_CHANNEL to pick a browser)."""
    Path(profile_dir or PROFILE_DIR).mkdir(parents=True, exist_ok=True)
    kw: dict = {"headless": headless, "viewport": {"width": 1280, "height": 900}}
    exe = os.getenv("CHROMIUM_PATH") if headless else os.getenv("LINKEDIN_CHROMIUM_PATH")
    if exe:
        kw["executable_path"] = exe
    elif os.getenv("LINKEDIN_BROWSER_CHANNEL"):
        kw["channel"] = os.getenv("LINKEDIN_BROWSER_CHANNEL")
    return pw.chromium.launch_persistent_context(str(profile_dir or PROFILE_DIR), **kw)


def _wait_until_closed(ctx, deadline: float, clock=time.time) -> bool:
    """Wait while the owner uses the window. True when the browser itself closed, False when its last window closed (macOS keeps the app
    alive then) or the deadline passed. Waits through Playwright, not time.sleep: the sync API only processes browser events (a window
    closing, the context closing) while a Playwright call is running, so a plain sleep never sees the window close."""
    while clock() < deadline:
        try:
            ctx.wait_for_event("close", timeout=1000)
            return True
        except PlaywrightTimeoutError:
            pass
        if not ctx.pages:
            return False
    return False


def login(profile_dir: Path | str | None = None, wait_minutes: int = 20) -> str:
    """Open a VISIBLE browser on LinkedIn's sign-in page and wait while the owner signs in personally.
    Nothing is typed, read or exported by this code; close the window when done."""
    print(f"Opening a browser window. Sign in to LinkedIn yourself (including any verification), then CLOSE the window.\n"
          f"Profile folder: {profile_dir or PROFILE_DIR}")
    with sync_playwright() as pw:
        ctx = _launch(pw, False, profile_dir)
        closed = []
        ctx.on("close", lambda *_: closed.append(1))
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(LOGIN_URL, wait_until="domcontentloaded")
        try:
            if _wait_until_closed(ctx, time.time() + wait_minutes * 60):
                closed.append(1)
        finally:
            if not closed:
                ctx.close()                   # a clean close lets Chrome write the login cookies to disk
            time.sleep(1.0)
    return "browser closed; if you finished signing in, the session is saved in the profile"


# --------------------------------------------------------------------------------------------------
# Safety: stop signals, daily counter, allowed hours
# --------------------------------------------------------------------------------------------------

STOP_PATH_RX = re.compile(r"^/(checkpoint|authwall|uas|login|m/login|challenge|signup)(/|$|\?)", re.I)
STOP_TEXT_RX = re.compile(r"unusual activity|quick security check|security (check|verification)|verify (that )?you('|’)?re (a )?human|"
                          r"are you a robot|not a robot|captcha|too many requests|temporarily restricted|"
                          r"account (has been )?(temporarily )?restricted|we('|’)?ve restricted|rate limit|"
                          r"sign in to continue|join linkedin to", re.I)


def stop_check(page: Page, status: int | None = None) -> tuple[str, str] | None:
    """(hold code, reason) when the run must stop right now, or None: an emailed / texted code (EMAIL_CODE_REQUIRED), a CAPTCHA or
    'verify you're human' (CAPTCHA_PRESENT), a sign-in wall or password prompt (AUTH_REQUIRED), a checkpoint, security check, restriction
    or rate limit (BOT_PROTECTION). Never bypassed: the owner deals with it personally."""
    if status in (429, 999):
        return fd.BOT_PROTECTION, f"LinkedIn rate-limited the session (HTTP {status})"
    path = urlparse(page.url).path
    try:
        head = page.evaluate("""() => [document.title, ...[...document.querySelectorAll('h1,h2')].slice(0, 6).map(e => e.innerText),
                                       (document.body.innerText || '').slice(0, 500)].join(' | ')""")
        password = bool(page.locator('input[name="session_password"]:visible, input[type="password"]:visible').count())
        captcha = bool(page.evaluate(CAPTCHA_VISIBLE_JS))
    except Exception:  # noqa: BLE001 - a page mid-navigation: do not guess, the next check will see it
        head, password, captcha = "", False, False
    code = lg.stop_code(path, head, None, password, captcha)
    if code is None and not STOP_PATH_RX.search(path) and not STOP_TEXT_RX.search(head):
        return None
    code = code or fd.BOT_PROTECTION
    if code == fd.EMAIL_CODE_REQUIRED:
        return code, "LinkedIn asks for a verification code (two-step / emailed code): a person must enter it"
    if code == fd.CAPTCHA_PRESENT:
        return code, "CAPTCHA / human-verification challenge shown"
    if STOP_PATH_RX.search(path):
        return code, f"LinkedIn redirected to {path} (security checkpoint or login)"
    if password:
        return code, "LinkedIn is asking for a password: the session is not signed in"
    return code, "LinkedIn showed a security / unusual-activity / sign-in page: " + re.sub(r"\s+", " ", head)[:140]


def stop_reason(page: Page, status: int | None = None) -> str | None:
    """Why the run must stop right now (checkpoint, CAPTCHA, MFA code, login, rate limit), or None."""
    hit = stop_check(page, status)
    return hit[1] if hit else None


def load_state(path: Path | str | None, today: str) -> dict:
    try:
        d = json.loads(Path(path or STATE_PATH).read_text(encoding="utf-8"))
        if d.get("date") == today:
            return {"date": today, "submitted": int(d.get("submitted", 0)), "dry_run": int(d.get("dry_run", 0))}
    except (OSError, ValueError):
        pass
    return {"date": today, "submitted": 0, "dry_run": 0}


def save_state(path: Path | str | None, state: dict) -> None:
    p = Path(path or STATE_PATH)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state), encoding="utf-8")


# --------------------------------------------------------------------------------------------------
# Easy Apply
# --------------------------------------------------------------------------------------------------

@dataclass
class LResult(Result):
    maybe_submitted: bool = False      # a stop happened after Submit was clicked: the application may have gone through
    external_url: str = ""             # an external 'Apply': the employer's apply URL, for the ATS engine (never filled on LinkedIn)


# Same extractor as the ATS filler, but scoped to the Easy Apply dialog instead of the whole page.
SCOPED_EXTRACT = EXTRACT_JS.replace("const SCOPE_ROOT = null;", "const SCOPE_ROOT = document.querySelector('[data-jobai-scope]');")
assert "data-jobai-scope" in SCOPED_EXTRACT, "applier.EXTRACT_JS changed: update the scope hook in linkedin.py"

TAG_MODAL_JS = r"""
() => {
  document.querySelectorAll('[data-jobai-scope]').forEach(e => e.removeAttribute('data-jobai-scope'));
  document.querySelectorAll('[data-jobai]').forEach(e => e.removeAttribute('data-jobai'));
  const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  // LinkedIn's older markup, then its native <dialog open> (late 2026: hashed classes, data-testid="dialog", no role attribute)
  for (const sel of ['.jobs-easy-apply-modal', '[data-test-modal-id="easy-apply-modal"]', 'dialog[open][data-testid="dialog"]', 'dialog[open]',
                     'div[role="dialog"]']) {
    const c = [...document.querySelectorAll(sel)].find(vis);
    if (c) { c.setAttribute('data-jobai-scope', '1'); return true; }
  }
  return false;
}
"""
SCOPE = '[data-jobai-scope]'
FILE_LIKE = re.compile(r"\.(pdf|docx?|rtf|txt)\b", re.I)
NAV = {"submit": re.compile(r"^submit application\b", re.I), "review": re.compile(r"^review\b", re.I),
       "next": re.compile(r"^(continue to next step|next|continue)\b", re.I)}


def _pause(page: Page, lo: float = 0.5, hi: float = 1.4) -> None:
    page.wait_for_timeout(int(random.uniform(lo, hi) * 1000))


def _nav_button(page: Page, kind: str):
    for b in page.locator(f"{SCOPE} button").all():
        try:
            if not (b.is_visible() and b.is_enabled()):
                continue
            if any(NAV[kind].search((t or "").strip()) for t in (b.get_attribute("aria-label"), b.inner_text())):
                return b
        except Exception:  # noqa: BLE001
            continue
    return None


STEP_READY_JS = r"""
() => {
  const s = document.querySelector('[data-jobai-scope]'); if (!s) return false;
  const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const nav = [...s.querySelectorAll('button')].some(b => vis(b) && /^(next|continue|review|submit)/i.test(((b.getAttribute('aria-label') || '') + ' ' + (b.innerText || '')).trim()));
  const fields = [...s.querySelectorAll('input, select, textarea')].some(e => e.type !== 'hidden' && vis(e));
  return nav || fields;
}
"""


def _wait_step_loaded(page: Page, timeout_ms: int = 15000) -> bool:
    """Wait until the tagged dialog shows a field or a Next / Review / Submit button (re-tagging, since LinkedIn may swap the dialog while
    it loads). False when it is still only a spinner after `timeout_ms`."""
    waited = 0
    while True:
        try:
            if page.evaluate(STEP_READY_JS):
                return True
        except Exception:  # noqa: BLE001
            pass
        if waited >= timeout_ms:
            return False
        page.wait_for_timeout(300); waited += 300
        try:
            page.evaluate(TAG_MODAL_JS)
        except Exception:  # noqa: BLE001
            pass


def _buttons_seen(page: Page, limit: int = 8) -> str:
    """The dialog's buttons as the engine saw them (label, and whether hidden or disabled), for a hold's reason. Never field values."""
    out = []
    for b in page.locator(f"{SCOPE} button").all()[:limit]:
        try:
            label = ((b.get_attribute("aria-label") or "") or b.inner_text()).strip()[:30] or "(no label)"
            out.append(label + ("" if b.is_visible() and b.is_enabled() else " [hidden/disabled]"))
        except Exception:  # noqa: BLE001
            continue
    return ", ".join(out)


def _uncheck_follow(page: Page, qa: list) -> None:
    """LinkedIn pre-ticks 'Follow <company> to stay up to date'. Always untick it."""
    for sel in ("#follow-company-checkbox", f'{SCOPE} input[type="checkbox"][id*="follow" i]'):
        box = page.locator(sel).first
        if not box.count() or not box.is_checked():
            continue
        try:
            box.set_checked(False, force=True, timeout=3000)
        except Exception:  # noqa: BLE001
            pass
        if box.is_checked():                         # visually hidden input: click its label instead
            try:
                page.locator(f'label[for="{box.get_attribute("id")}"]').first.click(timeout=3000)
            except Exception:  # noqa: BLE001
                pass
        qa.append({"question": "Follow company to stay up to date", "type": "checkbox", "required": False,
                   "answer": "left unchecked" if not box.is_checked() else "COULD NOT UNCHECK", "source": "linkedin-policy",
                   "status": "filled" if not box.is_checked() else "could not set"})


WORK_ENTRIES_JS = r"""
() => {
  const s = document.querySelector('[data-jobai-scope]'); if (!s) return {entries: [], map: {}};
  const lab = e => { let t = '';
    if (e.id) { const l = s.querySelector(`label[for="${CSS.escape(e.id)}"]`); if (l) t = l.innerText; }
    if (!t) { const l = e.closest('label'); if (l) t = l.innerText; }
    return (t || e.getAttribute('aria-label') || e.placeholder || '').trim(); };
  const TITLE = /^\s*(your )?(job )?title\b|^\s*position\b/i, COMP = /^\s*(company|employer|organi[sz]ation)\b/i;
  const ins = el => [...el.querySelectorAll('input')];
  const titles = ins(s).filter(e => TITLE.test(lab(e)));
  const entries = [], map = {};
  for (const t of titles) {
    let box = t.parentElement;                                   // grow to the largest ancestor that still holds exactly this one title
    while (box && box !== s && !ins(box).some(e => e !== t && COMP.test(lab(e)))) box = box.parentElement;
    if (!box || box === s) continue;
    while (box.parentElement && box.parentElement !== s && ins(box.parentElement).filter(e => TITLE.test(lab(e))).length === 1) box = box.parentElement;
    const comp = ins(box).find(e => COMP.test(lab(e)));
    entries.push({title: (t.value || '').trim(), company: comp ? (comp.value || '').trim() : ''});
    box.querySelectorAll('[data-jobai]').forEach(e => { map[e.getAttribute('data-jobai')] = entries.length - 1; });
  }
  return {entries, map};
}
"""


EDU_ENTRIES_JS = r"""
() => {
  const s = document.querySelector('[data-jobai-scope]'); if (!s) return {entries: [], map: {}, months: [], years: []};
  const lab = e => { let t = '';
    if (e.id) { const l = s.querySelector(`label[for="${CSS.escape(e.id)}"]`); if (l) t = l.innerText; }
    if (!t) { const l = e.closest('label'); if (l) t = l.innerText; }
    return (t || e.getAttribute('aria-label') || e.placeholder || '').trim(); };
  const SCHOOL = /^\s*school\b/i;
  const MONTH = /^(january|february|march|april|may|june|july|august|september|october|november|december)$/i;
  const kind = el => { if (el.tagName !== 'SELECT') return ''; const o = [...el.options].map(x => x.text.trim());
    if (o.filter(t => MONTH.test(t)).length >= 10) return 'month'; if (o.filter(t => /^(19|20)\d\d$/.test(t)).length >= 5) return 'year'; return ''; };
  const schools = [...s.querySelectorAll('input')].filter(e => SCHOOL.test(lab(e)));
  const entries = [], map = {}, months = [], years = [];
  for (const sc of schools) {
    let box = sc.parentElement;
    while (box && box !== s && ![...box.querySelectorAll('select')].some(x => kind(x))) box = box.parentElement;
    if (!box || box === s) continue;
    while (box.parentElement && box.parentElement !== s && [...box.parentElement.querySelectorAll('input')].filter(e => SCHOOL.test(lab(e))).length === 1) box = box.parentElement;
    const i = entries.length;
    entries.push({school: (sc.value || '').trim()});
    const m = [], y = [];
    box.querySelectorAll('[data-jobai]').forEach(e => { const h = e.getAttribute('data-jobai'); map[h] = i;
      const k = kind(e); if (k === 'month') m.push(h); if (k === 'year') y.push(h); });
    months.push(m); years.push(y);
  }
  return {entries, map, months, years};
}
"""
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")


def _edu_entries(page: Page, profile: dict) -> tuple[list[dict], dict, list[bool], dict, dict]:
    """The step's education entries, which handle belongs to which, whether each is the profile's school (an empty school box counts: the
    entry is new and gets the profile's school), and the profile's start/end month and year for each entry's From / To boxes."""
    try:
        got = page.evaluate(EDU_ENTRIES_JS) or {}
    except Exception:  # noqa: BLE001
        return [], {}, [], {}, {}
    from . import profile as _profile
    from .answers import _is_our_school
    R = _profile.rule_facts()
    others = [x for x in (_profile.current().get("education") or [])[1:] if isinstance(x, dict) and x.get("school")]
    norm = lambda x: " ".join(str(x or "").lower().split())         # noqa: E731
    which: list = []                                                  # 0 = the primary school, k = profile education entry k, None = not listed
    for e in got.get("entries") or []:
        sch = e.get("school") or ""
        if not sch or _is_our_school(sch, profile.get("school"), R["school_aliases"], R.get("school_short")):
            which.append(0); continue
        k = next((n for n, x in enumerate(others, 1) if norm(x["school"]) == norm(sch) or norm(sch) in [norm(a) for a in x.get("school_aliases") or []]), None)
        which.append(k)
    ok = [w is not None for w in which]
    dates: dict = {}
    for n, (months, years) in enumerate(zip(got.get("months") or [], got.get("years") or [])):
        w = which[n] if n < len(which) else None
        if w is None:
            continue
        src = (profile.get("edu_start"), profile.get("edu_end")) if w == 0 else (_ym2(others[w - 1].get("start")), _ym2(others[w - 1].get("end")))
        for h, ym in zip(months, src):
            if ym:
                dates[str(h)] = MONTHS[int(ym[1]) - 1]
        for h, ym in zip(years, src):
            if ym:
                dates[str(h)] = str(int(ym[0]))
    extra = {n: others[w - 1] for n, w in enumerate(which) if w}       # a secondary school's own facts (degree, major) for its empty boxes
    return got.get("entries") or [], got.get("map") or {}, ok, dates, extra


def _other_school_answer(f: dict, label: str, school: dict):
    """Degree / field of study for a secondary school entry, from that school's own profile.yml entry; None when it states none."""
    from .answers import pick_option
    want = school.get("degree") if re.search(r"degree", label or "", re.I) else school.get("major") if re.search(r"field|major|study", label or "", re.I) else None
    if not want:
        return None
    if f["type"] == "select":
        o = next((c for a in (want, *(school.get("degree_aliases") or [])) if (c := pick_option(f.get("options") or [], a))), None)
        return Answer(o, "profile-school") if o else None
    return Answer(want, "profile-school")


def _ym2(v):
    if isinstance(v, (list, tuple)) and len(v) == 2:
        return (int(v[0]), int(v[1]))
    return None


def _work_jobs() -> list[dict]:
    from . import profile as _profile
    return _profile.current().get("employment_history.jobs") or []


def _work_entries(page: Page) -> tuple[list[dict], dict, list[bool]]:
    """The step's work-experience entries ({title, company} as LinkedIn pre-filled them), which extractor handle belongs to which entry,
    and per entry whether both its title and company match a job in profile.yml (owner decision 2026-11-28)."""
    try:
        got = page.evaluate(WORK_ENTRIES_JS) or {}
    except Exception:  # noqa: BLE001
        return [], {}, []
    entries, entry_of = got.get("entries") or [], got.get("map") or {}
    from . import profile as _profile
    P = _profile.current()
    pats, cur = P.get("employment_history.patterns") or [], {"company": P.get("current_role.company"), "title": P.get("current_role.title")}
    return entries, entry_of, [lg.work_entry_matches(e["title"], e["company"], pats, cur) for e in entries]


def _same(a: str, b) -> bool:
    return " ".join(str(a or "").lower().split()) == " ".join(str(b or "").lower().split())


def _prefilled(page: Page, f: dict) -> str:
    """The value LinkedIn already put in a field from the owner's profile ('' when empty)."""
    try:
        if f["type"] in ("text", "textarea"):
            return (f.get("value") or "").strip()
        if f["type"] == "select":
            return page.locator(f'[data-jobai="{f["h"]}"]').evaluate(
                "e => e.selectedIndex > 0 ? e.options[e.selectedIndex].text.trim() : ''")
        if f["type"] == "combobox":                                  # LinkedIn's location typeahead is a plain input that already holds the city
            return page.locator(f'[data-jobai="{f["h"]}"]').evaluate("e => e.tagName === 'INPUT' ? (e.value || '').trim() : ''")
        if f["type"] == "radio":
            for h, o in zip(f["handles"], f["options"]):
                if page.locator(f'[data-jobai="{h}"]').is_checked():
                    return o
    except Exception:  # noqa: BLE001
        pass
    return ""


def fill_step(page: Page, profile: dict, resume: str, assist, qa: list, done: set, resume_sha: str = "") -> tuple[int, list[str], list[str]]:
    """Fill the visible Easy Apply step with the same rules/memory/assist the ATS filler uses.
    Returns (filled, unanswered_required, unanswered_optional).
      * the resume box gets the approved PDF, and the bytes the box then holds must hash to `resume_sha` (the approved file)
      * a LinkedIn pre-fill is kept only for contact details from the owner's own profile; any other pre-filled answer is held
      * work authorization / sponsorship / immigration / self-ID questions: rules and the immigration engine only, never the model
      * a required cover letter (file or text) is held under the writing policy: the LinkedIn path never generates one"""
    filled, hold_req, hold_opt = 0, [], []
    resume_sha = resume_sha or lg.sha256_file(resume)

    def rec(f, value, source, status, **extra):
        qa.append({"question": (f.get("label") or f.get("name") or "")[:200], "type": f["type"], "required": bool(f["required"]),
                   "answer": str(value)[:1500], "source": source, "status": status, **extra})
    for _pass in range(3):                                     # LinkedIn opens the next work / education entry after one is completed
        fields, progressed = page.evaluate(SCOPED_EXTRACT), False
        files = [x for x in fields if x["type"] == "file"]
        entries, entry_of, entry_ok = _work_entries(page)          # each work-experience entry, and whether it matches a job in profile.yml
        edus, edu_of, edu_ok, edu_dates, edu_extra = _edu_entries(page, profile)   # education entries: listed school?, date boxes, other schools' facts
        nth: dict = {}                                            # a field's position inside its entry (entries repeat labels; handles are
        for f in fields:                                          # renumbered on every read, so neither identifies an entry's field)
            ent = entry_of.get(str(f["h"]))
            ed0 = edu_of.get(str(f["h"]))
            grp = ("work", entries[ent]["title"], entries[ent]["company"]) if ent is not None else \
                  ("edu", edus[ed0]["school"]) if ed0 is not None else None
            if grp is not None:
                nth[grp] = nth.get(grp, -1) + 1
            key = (f["type"], f["label"], f["name"]) if grp is None else (*grp, f["type"], f["label"], nth[grp])
            label = f["label"] or f["name"]
            if key in done:
                continue
            ed = edu_of.get(str(f["h"]))
            if ed is not None and not lg.sensitive(label) and f["type"] not in ("file", "checkbox"):
                done.add(key)
                e, pre = edus[ed], _prefilled(page, f)
                if not edu_ok[ed]:
                    if f["required"] or pre:
                        rec(f, pre, "linkedin-prefill", "held", edu_entry=ed)
                        msg = f"education entry '{e['school'] or '?'}' is not your school"
                        if msg not in hold_req:
                            hold_req.append(msg)
                    continue
                if pre:
                    filled += 1; rec(f, pre, "linkedin-prefill-edu-match", "filled", edu_entry=ed); continue
                val = edu_dates.get(str(f["h"]))                     # a From/To month or year box: that school's start / end
                if val:
                    ans = Answer(val, "edu-dates")
                elif ed in edu_extra:                                # another school in profile.yml: only ITS OWN degree / major, never the primary's
                    ans = _other_school_answer(f, label, edu_extra[ed])
                else:
                    ans = resolve(f, profile)
                if ans is not None and ans.value not in (None, "") and _set_field(page, f, ans, resume):
                    filled += 1; rec(f, ans.value, ans.rule, "filled", edu_entry=ed); continue
                if f["required"]:
                    rec(f, "", "none", "held", edu_entry=ed)
                    hold_req.append(f"{label or 'field'} (education at '{e['school'] or 'your school'}': no verified answer)")
                continue
            if ent is not None and not lg.sensitive(label) and f["type"] != "file":
                done.add(key)                                         # owner decision 2026-11-28: work entries are kept or held, never answered by rules
                e, pre = entries[ent], _prefilled(page, f)
                if entry_ok[ent] and pre:
                    filled += 1; rec(f, pre, "linkedin-prefill-work-match", "filled", work_entry=ent); continue
                if entry_ok[ent]:
                    own = lg.work_job_value(label, e["title"], e["company"], _work_jobs()) if f["type"] == "text" else ""
                    if own and _set_field(page, f, Answer(own, "profile-job"), resume):
                        filled += 1; rec(f, own, "profile-job", "filled", work_entry=ent); continue
                    if f["required"]:
                        rec(f, "", "none", "held", work_entry=ent)
                        hold_req.append(f"{label or 'field'} (work experience '{e['title']}' at '{e['company']}': empty; fill it yourself)")
                    continue
                if f["required"] or pre:
                    rec(f, pre, "linkedin-prefill", "held", work_entry=ent)
                    msg = f"work experience '{e['title'] or '?'}' at '{e['company'] or '?'}' is not a job in your profile"
                    if msg not in hold_req:
                        hold_req.append(msg)
                continue
            if f["type"] == "checkbox" and re.search(r"^\s*follow\b", f["label"] or "", re.I):
                done.add(key); continue                              # handled by _uncheck_follow
            if f["type"] == "radio" and f["options"] and all(FILE_LIKE.search(o) for o in f["options"]):
                done.add(key); continue                              # LinkedIn's saved resumes: checked by linkedin_guard.pick_saved after the upload
            if f["type"] == "file":
                text = f"{f['label']} {f['name']} {f.get('ctx', '')}"
                if re.search(r"cover letter|transcript|portfolio|writing sample", text, re.I) and not re.search(r"resume|\bcv\b", text, re.I):
                    is_resume = False
                else:
                    labeled = [x for x in files if re.search(r"resume|\bcv\b", f"{x['label']} {x['name']} {x.get('ctx', '')}", re.I)]
                    is_resume = f is (labeled[0] if labeled else files[0])
                done.add(key)
                if not is_resume:
                    rec(f, "", "none", "held" if f["required"] else "skipped")
                    if f["required"]:
                        hold_req.append(label + (" (cover letter: held under the writing policy)" if lg.COVER_RX.search(text) else ""))
                    continue
                try:
                    page._jobai_readback = None                      # the shared setter leaves its upload read-back rule here (applier_fields.upload_ok)
                except Exception:  # noqa: BLE001
                    pass
                if not _set_field(page, f, Answer(resume, "resume"), resume):
                    rule = str(getattr(page, "_jobai_readback", "") or "")
                    if rule == "upload-different":               # the box now holds some other file: the wrong resume must never go out
                        got = lg.read_upload(page, f["h"])
                        rec(f, "(uploaded file does not match the approved resume)", "resume", "held", file_sha256=(got or {}).get("sha256", ""),
                            file_name=(got or {}).get("name", ""), upload=rule[len("upload-"):])
                        hold_req.append(f"{label} (the file in the upload box is not the approved resume)")
                        continue
                    rec(f, "", "none", "held" if f["required"] else "could not set", **({"upload": rule[len("upload-"):]} if rule.startswith("upload-") else {}))
                    (hold_req if f["required"] else hold_opt).append(f"{label} (could not upload the resume)")
                    continue
                got = lg.read_upload(page, f["h"])
                if not got or not resume_sha or got["sha256"] != resume_sha:
                    rec(f, "(uploaded file does not match the approved resume)", "resume", "held", file_sha256=(got or {}).get("sha256", ""),
                        file_name=(got or {}).get("name", ""))
                    hold_req.append(f"{label} (the file in the upload box is not the approved resume)")
                    continue
                filled += 1; progressed = True
                rec(f, "(tailored resume PDF uploaded)", "resume", "filled", file_sha256=got["sha256"], file_name=got["name"] or Path(resume).name)
                continue
            if lg.COVER_RX.search(label or "") and f["type"] in ("text", "textarea"):
                done.add(key)
                rec(f, "", "none", "held" if f["required"] else "skipped")
                if f["required"]:
                    hold_req.append(f"{label} (cover letter: held under the writing policy)")
                continue
            ans = resolve(f, profile)
            if ans is not None and f["type"] == "combobox" and ans.value not in (None, ""):
                pre = _prefilled(page, f)                        # already holds exactly the profile's own spelling: keep it, do not retype
                if pre and any(_same(pre, a) for a in (ans.value, *(getattr(ans, "alts", None) or ()))):
                    done.add(key); filled += 1
                    rec(f, pre, "linkedin-prefill-match", "filled"); continue
            if ans is not None and ans.rule == "phone" and profile.get("phone_digits"):
                ans = Answer(profile["phone_digits"], "phone")       # LinkedIn's phone box (next to its own country-code dropdown) takes digits only
            if ans is None or ans.value in (None, ""):
                pre = _prefilled(page, f)
                if pre and lg.keep_prefill(label):                   # LinkedIn copied it from the owner's own profile (email, phone, city): keep it
                    done.add(key); filled += 1
                    rec(f, pre, "linkedin-prefill", "filled"); continue
                if pre:                                              # a remembered screening answer is not a verified fact: hold, never submit it
                    done.add(key)
                    rec(f, pre, "linkedin-prefill", "held")
                    hold_req.append(f"{label} (LinkedIn pre-filled an answer that is not a verified fact)")
                    continue
            if ans is None and f["required"] and assist is not None and not lg.sensitive(label):
                ans = assist(f)                                      # the assist applies the writing policy to free text and holds what it may not write
            if ans is None or ans.value in (None, ""):
                done.add(key)
                if not (f["type"] == "checkbox" and not f["required"]):
                    rec(f, "", "none", "held" if f["required"] else "skipped")
                    (hold_req if f["required"] else hold_opt).append(label)
                continue
            done.add(key)
            if _set_field(page, f, ans, resume):
                filled += 1; progressed = True
                rec(f, ("checked" if ans.value else "left unchecked") if f["type"] == "checkbox" else ans.value, ans.rule, "filled",
                    **({"auth": ans.auth} if getattr(ans, "auth", None) else {}))
            else:
                rec(f, ans.value, ans.rule, "could not set", readback=str(getattr(page, "_jobai_readback", "") or ""))
                (hold_req if f["required"] else hold_opt).append(f"{label} (could not set)")
        if not progressed:
            break
        page.wait_for_timeout(1200)                              # let LinkedIn finish collapsing a completed entry and opening the next
    if resume and not any(q["source"] == "resume" and q["type"] == "file" for q in qa) and not files:
        got, why = _upload_via_button(page, resume)              # LinkedIn's resume step: an 'Upload resume' button, no file box until clicked
        if why != "no-button":
            row = {"question": "Upload resume (button)", "type": "file", "required": True, "source": "resume"}
            if got and resume_sha and got["sha256"] == resume_sha:
                filled += 1
                qa.append({**row, "answer": "(tailored resume PDF uploaded)", "status": "filled", "file_sha256": got["sha256"],
                           "file_name": got["name"] or Path(resume).name})
            else:
                qa.append({**row, "answer": "(the uploaded file could not be verified as the approved resume)", "status": "held",
                           "file_sha256": (got or {}).get("sha256", ""), "file_name": (got or {}).get("name", "")})
                hold_req.append("Upload resume (" + (why or "the file in the upload box is not the approved resume") + ")")
    return filled, hold_req, hold_opt


UPLOAD_BTN_RX = re.compile(r"^\s*upload (a |your )?(resume|cv)\b", re.I)


def _upload_via_button(page: Page, resume: str) -> tuple[dict | None, str]:
    """Upload the approved resume through the dialog's own 'Upload resume' button (LinkedIn creates the file box only when it is clicked).
    Returns ({'name', 'sha256'} of the bytes the file box received, or None, why). The bytes are read from that box straight after the
    file is set, before LinkedIn replaces it; a box that cannot be read fails closed."""
    btn = None
    for b in page.locator(f"{SCOPE} button").all():
        try:
            label = f"{b.get_attribute('aria-label') or ''} {b.inner_text() or ''}".strip()
            if UPLOAD_BTN_RX.search(label) or UPLOAD_BTN_RX.search(b.inner_text() or ""):
                if b.is_visible() and b.is_enabled():
                    btn = b; break
        except Exception:  # noqa: BLE001
            continue
    if btn is None:
        return None, "no-button"
    try:
        with page.expect_file_chooser(timeout=6000) as fc:
            btn.click()
        chooser = fc.value
        chooser.set_files(resume)
        chooser.element.evaluate("e => e.setAttribute('data-jobai', 'upload-button-box')")
    except Exception as e:  # noqa: BLE001
        return None, f"the upload did not open a file box ({type(e).__name__})"
    got = lg.read_upload(page, "upload-button-box")
    page.wait_for_timeout(1500)                                   # LinkedIn adds the uploaded file to the saved list and selects it
    return got, "" if got else "the file box could not be read back"


def _find_easy_apply(page: Page):
    """(button, why_not, code). The Easy Apply button, or why this job cannot be done inside LinkedIn."""
    for sel in ("button.jobs-apply-button", 'button[aria-label^="Easy Apply" i]', 'button:has-text("Easy Apply")'):
        for b in page.locator(sel).all():
            try:
                if b.is_visible() and re.search(r"easy apply", f"{b.inner_text()} {b.get_attribute('aria-label') or ''}", re.I):
                    return b, "", ""
            except Exception:  # noqa: BLE001
                continue
    body = page.inner_text("body")[:6000]
    if re.search(r"no longer accepting|job (is )?no longer available|position has been filled", body, re.I):
        return None, "posting closed", fd.POSTING_CLOSED
    if re.search(r"\bapplied\b.{0,40}\bago\b|you applied|application submitted", body, re.I):
        return None, "already applied on LinkedIn (not a new application)", lg.ALREADY_APPLIED
    return None, "no Easy Apply button (external Apply or not available)", fd.NO_APPLY_ENTRY


def _external_apply(page: Page) -> tuple[bool, str]:
    """(found, employer_url) for LinkedIn's external 'Apply' (the employer's own site). Its href is read without clicking; a button with
    no href is clicked only to learn where its new tab goes, and that tab is closed at once. Nothing is ever filled from here."""
    for sel in ("a.jobs-apply-button", "button.jobs-apply-button", ".jobs-apply-button--top-card a", 'a[aria-label^="Apply" i]',
                'button[aria-label^="Apply" i]', 'a:has-text("Apply")', 'button:has-text("Apply")'):
        for el in page.locator(sel).all():
            try:
                if not el.is_visible():
                    continue
                text, aria = el.inner_text().strip(), (el.get_attribute("aria-label") or "").strip()
                if re.search(r"easy apply", f"{text} {aria}", re.I) or not (lg.EXTERNAL_TEXT.match(text) or lg.EXTERNAL_ARIA.match(aria)):
                    continue
                href = el.get_attribute("href") or ""
            except Exception:  # noqa: BLE001
                continue
            if href:
                return True, lg.external_target(href, page.url)
            before = page.url
            try:
                with page.context.expect_page(timeout=8000) as pi:
                    el.click()
                tab = pi.value
                try:
                    tab.wait_for_load_state("domcontentloaded", timeout=10000)
                except Exception:  # noqa: BLE001
                    pass
                url = tab.url
                tab.close()
            except Exception:  # noqa: BLE001 - no new tab: it may have navigated this tab instead
                url = page.url if page.url != before else ""
            return True, lg.external_target(url) if url and url != "about:blank" else ""
    return False, ""


def _close_modal(page: Page) -> None:
    """Abandon an unfinished application cleanly (dry run / held): dismiss, then discard the draft."""
    try:
        page.locator(f'{SCOPE} button[aria-label="Dismiss"], {SCOPE} button[aria-label="Close"], button[aria-label="Dismiss"]').first.click(timeout=2500)
        page.wait_for_timeout(500)
        page.locator('button:has-text("Discard")').first.click(timeout=2500)
    except Exception:  # noqa: BLE001
        pass


def _shot(page: Page, path: str) -> str:
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=path); return path
    except Exception:  # noqa: BLE001
        return ""


def _hold_code(req: list[str]) -> str:
    """Resume problems are QA blocks (the wrong file must never go out); a withheld cover letter is the writing policy; else a missing answer."""
    if any("approved resume" in r or r.startswith("Resume (") for r in req):
        return fd.QA_BLOCKED
    return fd.WRITING_POLICY if any("writing policy" in r for r in req) else fd.MISSING_REQUIRED_ANSWER


STOP_REFUSALS = ("paused", "lease")      # lifecycle.Claim.refused values that end the whole batch (the others concern only this job)


def _apply_one(page: Page, item: dict, profile: dict, submit: bool, assist, track: dict | None = None) -> LResult:
    """One job: open it, walk the Easy Apply dialog, stop at Review (dry run) or Submit.
    Every result carries a formdiag hold code; an external 'Apply' is handed off with the employer's URL (external_url).
    `track` (optional) gets submit_clicked=True just before the Submit click, so a caller that catches an exception knows a submission may
    have happened."""
    qa: list = []
    shot, filled, opt, opened = item.get("shot", ""), 0, [], [False]

    pre_shot = [""]

    def close() -> None:
        """Screenshot the open dialog BEFORE abandoning it (the hold then shows the form, not the job page), then Dismiss + Discard."""
        if shot and opened[0] and not pre_shot[0]:
            pre_shot[0] = _shot(page, shot)
        _close_modal(page)

    def out(outcome, reason, req=None, code="", missing=None, **kw):
        pic = pre_shot[0] or (_shot(page, shot) if shot and opened[0] and outcome != "skipped" else "")
        r = LResult(outcome, reason, filled, req if req is not None else opt, pic, code=code, missing=list(missing or []), **kw)
        r.qa = qa
        return r
    resume = str(item.get("resume") or "")
    resume_sha = lg.sha256_file(resume) if resume else ""
    if not resume_sha:
        return out("held", "no approved resume file for this job; nothing was opened", code=fd.QA_BLOCKED)
    if item.get("resume_sha256") and item["resume_sha256"] != resume_sha:
        return out("held", "the resume file is not the approved resume for this job (its hash differs); nothing was opened or uploaded",
                   code=fd.QA_BLOCKED)
    resp = page.goto(item["url"], wait_until="domcontentloaded", timeout=45000)
    opened[0] = True
    page.wait_for_timeout(1800)
    if hit := stop_check(page, resp.status if resp else None):
        return out("stopped", hit[1], code=hit[0])
    btn, why_not, code = _find_easy_apply(page)
    if btn is None:
        if code == fd.NO_APPLY_ENTRY:
            found, url = _external_apply(page)
            if found:
                where = fd.safe_url(url) if url else "the employer's site (its URL could not be read)"
                return out("skipped", f"external Apply (not Easy Apply): hand off to {where}; nothing was filled on LinkedIn",
                           code=lg.EXTERNAL_APPLY, external_url=url)
        return out("skipped", why_not, code=code)
    btn.click()
    try:
        page.wait_for_selector('.jobs-easy-apply-modal, div[role="dialog"], dialog[open]', timeout=9000)
    except Exception:  # noqa: BLE001
        return out("held", "Easy Apply dialog did not open", code=fd.FORM_NEVER_RENDERED)
    done: set = set()
    last_sig, repeats = "", 0
    for _step in range(14):
        _pause(page)
        if hit := stop_check(page):
            return out("stopped", hit[1], code=hit[0])
        if not page.evaluate(TAG_MODAL_JS):
            return out("held", "Easy Apply dialog disappeared", code=fd.FORM_UNRECOGNISED)
        if not _wait_step_loaded(page):                         # LinkedIn shows a spinner while a step loads: never read a half-loaded step
            close()
            return out("held", "LinkedIn: the Easy Apply step never finished loading", code=fd.FORM_NEVER_RENDERED)
        _uncheck_follow(page, qa)
        before = lg.saved_resumes(page)
        n0 = len(qa)
        n, req, o = fill_step(page, profile, resume, assist, qa, done, resume_sha)
        filled += n; opt += o
        after = lg.saved_resumes(page) if before or any(q["type"] == "file" for q in qa[n0:]) else []
        uploaded = any(q["source"] == "resume" and q["status"] == "filled" for q in qa[n0:])
        ok, why, chosen = lg.pick_saved(page, before, after, Path(resume).name, uploaded)
        if after:
            qa.append({"question": "LinkedIn saved resume", "type": "radio", "required": True, "answer": chosen or why, "source": "resume",
                       "status": "filled" if ok else "held"})
        if not ok:
            req = req + [f"Resume ({why})"]
        if req:
            close()
            return out("held", "LinkedIn: required question(s) with no safe answer", req, code=_hold_code(req), missing=req)
        empty, invalid = lg.step_problems(page)             # BEFORE any Next / Review / Submit click: nothing required empty, invalid or flagged
        if empty or invalid:
            close()
            if invalid:
                return out("held", "LinkedIn: the form flags a problem: " + "; ".join(invalid)[:200], invalid + empty, code=fd.VALIDATION_ERRORS,
                           missing=invalid + empty)
            return out("held", "LinkedIn: required field(s) still empty: " + "; ".join(empty)[:200], empty, code=fd.MISSING_REQUIRED_ANSWER, missing=empty)
        sig = page.locator(SCOPE).inner_text()[:400]
        repeats = repeats + 1 if sig == last_sig else 0
        last_sig = sig
        if repeats >= 2:
            errs = [e.strip() for e in page.locator(f'{SCOPE} [aria-invalid="true"], {SCOPE} [class*="error"]').all_inner_texts() if e.strip()]
            close()
            return out("held", "LinkedIn: step did not advance" + (": " + "; ".join(errs)[:160] if errs else ""), code=fd.VALIDATION_ERRORS)
        page.evaluate(TAG_MODAL_JS)                           # LinkedIn may re-render the dialog after a field changes: find it again before the buttons
        sub = _nav_button(page, "submit")
        if sub is not None:
            qa_fn = item.get("qa_fn")                          # the QA checkpoint is mandatory: no PASS, no Submit click
            if not submit and qa_fn is None:
                r = out("dry_run_ok", "walked every step to the final Submit; not submitted (dry run)")
                close()
                return r
            if qa_fn is None:
                close()
                return out("held", "QA unavailable: no QA checkpoint was supplied, so nothing is submitted", code=fd.QA_BLOCKED)
            try:
                verdict = qa_fn(page, qa)                      # a dry run runs the same checkpoint, so it predicts what the real attempt would do
            except Exception as e:  # noqa: BLE001 - an inspector that crashes must not wave the form through
                verdict = {"verdict": "REVIEW", "reasons": [f"QA could not run ({type(e).__name__})"], "score": 0}
            if not submit and verdict.get("verdict") == "PASS":
                r = out("dry_run_ok", "walked every step to the final Submit and QA passed; not submitted (dry run)")
                close()
                return r
            if verdict.get("verdict") != "PASS":
                close()
                return out("held", f"QA {verdict.get('verdict')} (score {verdict.get('score')}): " + "; ".join(verdict.get("reasons", [])[:3]),
                           code=fd.QA_BLOCKED)
            claim_fn = item.get("claim_fn")                      # no claim, no click: the attempt is recorded BEFORE Submit, so a crash cannot leave a silent duplicate
            if claim_fn is not None:
                try:
                    claimed = bool(claim_fn())
                except Exception:  # noqa: BLE001
                    claimed = False
                if not claimed:
                    close()
                    why = getattr(claim_fn, "refused", "") or ""
                    if why in STOP_REFUSALS:                     # paused, or this run lost the run lease: open and fill nothing more
                        return out("stopped", f"not submitted: the last check before Submit refused ({why}); nothing was clicked and the run stops",
                                   code="")
                    return out("failed", "not submitted: the attempt could not be recorded first (or another attempt already holds this job)"
                               + (f" ({why})" if why else ""), code=fd.ENGINE_ERROR)
            if track is not None:
                track["submit_clicked"] = True                   # set BEFORE the click: an error from here on may follow a sent application
            return _after_submit(page, sub, out)
        nxt = _nav_button(page, "review") or _nav_button(page, "next")
        if nxt is None:
            seen = _buttons_seen(page)
            close()
            return out("held", "LinkedIn: no Next / Review / Submit button found" + (f" (buttons in the dialog: {seen})" if seen else " (no dialog buttons)"),
                       code=fd.SUBMIT_NOT_FOUND)
        if re.search(r"submit", f"{nxt.get_attribute('aria-label')} {nxt.inner_text()}", re.I):
            close()                                # belt and braces: Submit is only ever clicked in the branch above
            return out("held", "LinkedIn: unexpected Submit-like button", code=fd.SUBMIT_NOT_FOUND)
        nxt.click()
    close()
    return out("held", "LinkedIn: too many steps (more than 14)", code=fd.FORM_UNRECOGNISED)


def _after_submit(page: Page, sub, out) -> LResult:
    """Click Submit once and decide. From the click on, every outcome that is not a verified confirmation is an uncertain submission
    (SUBMIT_UNCONFIRMED, maybe_submitted): it is held for a manual check and never retried. 'Already applied' is never a new submission."""
    unsure = dict(code=fd.SUBMIT_UNCONFIRMED, maybe_submitted=True)
    try:
        sub.click()
        deadline = time.time() + 20
        while time.time() < deadline:
            page.wait_for_timeout(700)
            if hit := stop_check(page):
                return out("stopped", hit[1] + " (after Submit was clicked; the application may have been sent)", **unsure,
                           diag={"stop_code": hit[0]})
            state, phrase = lg.confirm_state(page.evaluate(lg.CONFIRM_JS), page.inner_text("body"))
            if state == "already":
                return out("held", f"Submit clicked, but LinkedIn says '{phrase}': not counted as a new application; check LinkedIn manually", **unsure)
            if state == "sent":
                # LinkedIn's own 'application sent' text inside a visible dialog, not negated, with no form field and no Submit button left in it
                return out("submitted", "LinkedIn confirmed the application was sent",
                           confirmation={"kind": "page", "phrase": phrase[:80], "url": "linkedin.com/jobs", "form_gone": True, "scope": "dialog",
                                         "page_form_gone": _form_gone(page), "at": now_iso()})
            if state == "sent_page" and _form_gone(page):
                # the dialog is gone and the job page's own status card says 'Application submitted' just now (no dialog, no form left)
                return out("submitted", "LinkedIn's job page shows the application as submitted just now",
                           confirmation={"kind": "page", "phrase": phrase[:80], "url": "linkedin.com/jobs", "form_gone": True,
                                         "scope": "job_page_status", "page_form_gone": True, "at": now_iso()})
    except Exception as e:  # noqa: BLE001 - an error after the click must never become a retry
        return out("held", f"Submit clicked, then {type(e).__name__}; check LinkedIn manually", **unsure)
    return out("held", "Submit clicked but no confirmation seen; check LinkedIn manually", **unsure)


def easy_apply(items: list[dict], profile: dict, submit: bool = False, daily_cap: int = 25, headless: bool = False,
               profile_dir: Path | str | None = None, state_path: Path | str | None = None, check_url: str | None = FEED_URL,
               delay: tuple[float, float] = (25, 70), hours: tuple[int, int] = (7, 21), sleep=time.sleep,
               now=datetime.now, on_result=None) -> list[tuple[dict, LResult]]:
    """items: [{url, resume, resume_sha256?, shot, extra?, assist?, qa_fn?, claim_fn?}]. resume_sha256 is the approved PDF's hash (resume
    version pdf_sha256): when given, a resume file that no longer matches it is never opened or uploaded. Returns [(item, LResult)] for every job attempted.
    The list ends with an outcome 'stopped' entry (and nothing after it) when the run was aborted or limited:
    checkpoint / CAPTCHA / login / rate limit, outside 7am-9pm, the daily cap reached, or the claim refused because of a pause or a lost lease.
    on_result(item, result), when given, is called as each job finishes (stop entries included), before the next job is opened, so the caller
    can record every outcome at once and a crash later in the batch cannot erase it. An exception it raises ends the batch (and propagates).
    Without it nothing changes: the same list is returned at the end."""
    if not items:
        return []
    results: list[tuple[dict, LResult]] = []

    def emit(it, res) -> None:
        results.append((it, res))
        if on_result is not None:
            on_result(it, res)
    counter = "submitted" if submit else "dry_run"

    def gate(item) -> LResult | None:
        t = now()
        if not hours[0] <= t.hour < hours[1]:
            return LResult("stopped", f"outside the allowed hours {hours[0]:02d}:00-{hours[1]:02d}:00 local time")
        if load_state(state_path, t.date().isoformat())[counter] >= daily_cap:
            return LResult("stopped", f"daily cap of {daily_cap} {'applications' if submit else 'dry runs'} reached")
        return None

    if (g := gate(items[0])) is not None:
        emit(items[0], g)
        return results
    with sync_playwright() as pw:
        ctx = _launch(pw, headless, profile_dir)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            if check_url:
                try:
                    resp = page.goto(check_url, wait_until="domcontentloaded", timeout=45000)
                    page.wait_for_timeout(1500)
                    hit = stop_check(page, resp.status if resp else None)
                except Exception as e:  # noqa: BLE001 - e.g. redirect loops are LinkedIn's way of blocking
                    hit = (fd.BOT_PROTECTION, f"could not open LinkedIn ({type(e).__name__}: {str(e)[:80]})")
                if hit:
                    emit(items[0], LResult("stopped", hit[1] + ". If you are signed out run: linkedin-login", code=hit[0]))
                    return results
            for i, it in enumerate(items):
                if i:
                    if (g := gate(it)) is not None:
                        emit(it, g); break
                    sleep(random.uniform(*delay))               # human-paced: 25-70s between jobs
                    if (g := gate(it)) is not None:             # the clock may have moved past 9pm while waiting
                        emit(it, g); break
                track: dict = {}
                try:
                    res = _apply_one(page, it, {**profile, **it.get("extra", {})}, submit, it.get("assist"), track)
                except Exception as e:  # noqa: BLE001 - one bad page never stops the batch, but redirect loops do
                    if track.get("submit_clicked"):             # the error came after the Submit click: the application may have been sent
                        res = LResult("held", f"Submit clicked, then {type(e).__name__}: {str(e)[:140]}; check LinkedIn manually",
                                      code=fd.SUBMIT_UNCONFIRMED, maybe_submitted=True)
                    else:
                        blocked = "REDIRECT" in str(e).upper()
                        res = LResult("stopped" if blocked else "failed", f"{type(e).__name__}: {str(e)[:160]}",
                                      code=fd.BOT_PROTECTION if blocked else fd.ENGINE_ERROR)
                if res.outcome == "submitted" or (submit and res.maybe_submitted) or (not submit and res.outcome == "dry_run_ok"):
                    st = load_state(state_path, now().date().isoformat())
                    st[counter] += 1
                    save_state(state_path, st)
                emit(it, res)
                if res.outcome == "stopped":
                    break
        finally:
            ctx.close()
    return results
