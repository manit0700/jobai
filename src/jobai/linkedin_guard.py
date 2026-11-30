"""Easy Apply guards used by linkedin._apply_one: page JS and pure helpers, split out so linkedin.py stays readable.

  * stop_code       which hold code a LinkedIn stop page means (MFA code, CAPTCHA, sign-in wall, checkpoint / rate limit)
  * external_target the employer's own apply URL behind LinkedIn's external "Apply" (never filled on LinkedIn: handed off)
  * read_upload     the bytes the file box actually holds, hashed, so the upload is proven to be the approved resume
  * saved_resumes   LinkedIn's list of previously saved resumes (only the file uploaded in this attempt may be the chosen one)
  * step_problems   empty required fields, invalid values and visible error messages in the dialog, BEFORE Next / Review / Submit
  * confirm_state   the post-Submit evidence: the dialog says the application was sent, its form is gone, nothing negates it,
                    and nothing says it was already applied

Nothing here was validated against the live LinkedIn site: the selectors follow the offline fake (tests/fake_linkedin.py) and LinkedIn's
publicly documented markup, so any mismatch fails closed (a hold), never open (a guess or an unconfirmed 'submitted')."""
from __future__ import annotations

import base64
import hashlib
import re
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

from . import formdiag as fd
from .approvals import _NOT_AN_ESSAY
from .formjs import EMPTY_REQUIRED_JS, INVALID_FILLED_JS

EXTERNAL_APPLY = "EXTERNAL_APPLY"            # the posting applies on the employer's own site: recorded for the ATS engine, never filled here
ALREADY_APPLIED = "ALREADY_APPLIED"          # LinkedIn shows this job as already applied before anything was opened: not a new application

# --------------------------------------------------------------------------------------------------
# Stop pages: never bypassed, the owner acts
# --------------------------------------------------------------------------------------------------

MFA_RX = re.compile(r"two[- ]step verification|2-step verification|verification code|enter (the|your) (\d-digit )?(code|pin)|"
                    r"(code|pin) (we )?(just )?(sent|texted|emailed)|we (just )?sent (a|the|you a) (\d-digit )?(code|pin)|authenticator app|"
                    r"one-time (code|password|passcode)", re.I)
CAPTCHA_RX = re.compile(r"captcha|verify (that )?you('|’)?re (a )?human|are you a (robot|human)|not a robot", re.I)
AUTH_RX = re.compile(r"sign in to continue|join linkedin to|sign in to (view|apply|see)|your session (has )?expired|please sign in", re.I)
BLOCK_RX = re.compile(r"unusual activity|quick security check|security (check|verification)|verify your identity|too many requests|rate limit|"
                      r"temporarily restricted|account (has been )?(temporarily )?restricted|we('|’)?ve restricted", re.I)
AUTH_PATH = re.compile(r"^/(authwall|uas|login|m/login|signup)(/|$|\?)", re.I)
CHALLENGE_PATH = re.compile(r"^/(checkpoint|challenge)(/|$|\?)", re.I)


def stop_code(path: str, text: str, status: int | None = None, password: bool = False, captcha: bool = False) -> str | None:
    """The hold code for a page that must stop the run, or None. An emailed / texted code is EMAIL_CODE_REQUIRED (a person types it),
    a CAPTCHA or 'verify you're human' is CAPTCHA_PRESENT, a sign-in wall or password box is AUTH_REQUIRED, and a checkpoint, security
    check, restriction or rate limit is BOT_PROTECTION. Pure: the caller supplies what the page showed."""
    text = text or ""
    if status in (429, 999):
        return fd.BOT_PROTECTION
    if MFA_RX.search(text):
        return fd.EMAIL_CODE_REQUIRED
    if captcha or CAPTCHA_RX.search(text):
        return fd.CAPTCHA_PRESENT
    if AUTH_PATH.search(path or "") or password or AUTH_RX.search(text):
        return fd.AUTH_REQUIRED
    if CHALLENGE_PATH.search(path or "") or BLOCK_RX.search(text):
        return fd.BOT_PROTECTION
    return None


# --------------------------------------------------------------------------------------------------
# External Apply: record the employer's URL, hand it off
# --------------------------------------------------------------------------------------------------

EXTERNAL_TEXT = re.compile(r"^\s*apply(\s+now)?(\s+on\s+(the\s+)?(company|employer)('s)?\s+(web)?site)?\s*$", re.I)
EXTERNAL_ARIA = re.compile(r"^\s*apply\b.*\b(company|employer)('s)? (web)?site|^\s*apply to\b|^\s*apply\s*$", re.I)


def external_target(href: str, base: str = "") -> str:
    """The employer's apply URL from an external Apply link: LinkedIn's externalApply redirect carries it in ?url=. '' when the link only
    points back into LinkedIn."""
    if not href:
        return ""
    u = urlparse(urljoin(base, href))
    if u.scheme not in ("http", "https"):
        return ""
    target = (parse_qs(u.query).get("url") or [""])[0]
    if target:
        t = urlparse(target)
        return target if t.scheme in ("http", "https") and t.hostname else ""
    if (u.hostname or "").endswith("linkedin.com") or "externalApply" in u.path:
        return ""
    return u.geturl()


# --------------------------------------------------------------------------------------------------
# Resume: the uploaded bytes are the approved file; LinkedIn's saved resumes are never trusted blindly
# --------------------------------------------------------------------------------------------------

READ_FILE_JS = r"""
async el => {
  const f = el && el.files && el.files[0];
  if (!f) return null;
  const buf = new Uint8Array(await f.arrayBuffer());
  let s = '';
  for (let i = 0; i < buf.length; i += 0x8000) s += String.fromCharCode.apply(null, buf.subarray(i, i + 0x8000));
  return {name: f.name, size: f.size, b64: btoa(s)};
}
"""


def sha256_file(path) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def read_upload(page, handle) -> dict | None:
    """{'name', 'sha256'} of the file the box with this extractor handle now holds, or None when it cannot be read (fails closed)."""
    try:
        got = page.locator(f'[data-jobai="{handle}"]').first.evaluate(READ_FILE_JS, timeout=8000)
    except Exception:  # noqa: BLE001 - an input LinkedIn replaced after the upload cannot vouch for the file
        return None
    if not got or not got.get("b64"):
        return None
    try:
        return {"name": got.get("name") or "", "sha256": hashlib.sha256(base64.b64decode(got["b64"])).hexdigest()}
    except (ValueError, TypeError):
        return None


SAVED_RESUMES_JS = r"""
() => {
  const ROOT = document.querySelector('[data-jobai-scope]') || document;
  const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const FILE = /\.(pdf|docx?|rtf|txt)\b/i;
  const txt = el => (el && el.innerText ? el.innerText : '').replace(/\s+/g, ' ').trim();
  const out = [];
  ROOT.querySelectorAll('input[type="radio"], [role="radio"]').forEach((el, i) => {
    const lab = (el.id && ROOT.querySelector(`label[for="${CSS.escape(el.id)}"]`)) || el.closest('label') || el;
    const text = txt(lab) || el.getAttribute('aria-label') || '';
    if (!FILE.test(text) || !(vis(lab) || vis(el))) return;
    const checked = el.tagName === 'INPUT' ? el.checked : el.getAttribute('aria-checked') === 'true';
    // LinkedIn's radios carry no value (the browser default 'on' for every entry): key them by their own id instead
    const own = el.value && el.value !== 'on' ? el.value : '';
    out.push({key: own || el.id || el.getAttribute('data-id') || ('#' + i + ':' + text), text: text.slice(0, 160), checked});
  });
  return out;
}
"""

SELECT_SAVED_JS = r"""
key => {
  const ROOT = document.querySelector('[data-jobai-scope]') || document;
  for (const el of ROOT.querySelectorAll('input[type="radio"], [role="radio"]')) {
    if (((el.value && el.value !== 'on' ? el.value : '') || el.id || el.getAttribute('data-id')) !== key) continue;
    const lab = (el.id && ROOT.querySelector(`label[for="${CSS.escape(el.id)}"]`)) || el.closest('label') || el;
    lab.click();
    return el.tagName === 'INPUT' ? el.checked : el.getAttribute('aria-checked') === 'true';
  }
  return false;
}
"""


def saved_resumes(page) -> list[dict]:
    try:
        return page.evaluate(SAVED_RESUMES_JS) or []
    except Exception:  # noqa: BLE001
        return []


def pick_saved(page, before: list[dict], after: list[dict], file_name: str, uploaded_now: bool) -> tuple[bool, str, str]:
    """(ok, why_not, chosen). LinkedIn lists saved resumes and preselects one. The only acceptable choice is the entry that appeared
    because THIS attempt uploaded the approved file (names are not unique: two jobs with the same title share a file name), so an entry
    that existed before the upload is never chosen, whatever it is called."""
    if not after:
        return True, "", ""
    if not uploaded_now:
        return False, "LinkedIn offers only previously saved resumes; the approved resume was not uploaded, so the file it would send cannot be verified", ""
    old = {x["key"] for x in before}
    new = [x for x in after if x["key"] not in old and file_name.lower() in x["text"].lower()]
    if len(new) != 1:
        return False, "LinkedIn's saved-resume list does not show exactly one new entry for the approved resume", ""
    pick = new[0]
    if not pick["checked"]:
        try:
            page.evaluate(SELECT_SAVED_JS, pick["key"])
        except Exception:  # noqa: BLE001
            pass
        page.wait_for_timeout(300)
        now = {x["key"]: x for x in saved_resumes(page)}
        if not now.get(pick["key"], {}).get("checked"):
            return False, "LinkedIn kept another saved resume selected and the approved one could not be chosen", ""
    if sum(1 for x in saved_resumes(page) if x["checked"]) != 1:
        return False, "LinkedIn shows more than one saved resume selected", ""
    return True, "", pick["text"]


# --------------------------------------------------------------------------------------------------
# Before Next / Review / Submit: nothing required is empty, invalid or flagged
# --------------------------------------------------------------------------------------------------

def _scoped(js: str) -> str:
    body = js.strip()
    n = body.count("document.querySelectorAll(")
    assert n, "formjs changed: update linkedin_guard._scoped"
    return ("() => { const ROOT = document.querySelector('[data-jobai-scope]') || document; return ("
            + body.replace("document.querySelectorAll(", "ROOT.querySelectorAll(") + ")(); }")


SCOPED_EMPTY_REQUIRED_JS = _scoped(EMPTY_REQUIRED_JS)
SCOPED_INVALID_JS = _scoped(INVALID_FILLED_JS)

ERRORS_JS = r"""
() => {
  const ROOT = document.querySelector('[data-jobai-scope]') || document;
  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el); return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const txt = el => (el && el.innerText ? el.innerText : '').replace(/\s+/g, ' ').trim();
  const out = new Set();
  for (const c of ROOT.querySelectorAll('[aria-invalid="true"]')) {
    if (!vis(c) && c.type !== 'radio') continue;
    const l = (c.labels && c.labels[0]) || (c.id && ROOT.querySelector(`label[for="${CSS.escape(c.id)}"]`)) || c.closest('fieldset')?.querySelector('legend');
    out.add(((l ? txt(l) : '') || c.getAttribute('aria-label') || c.name || 'a field').slice(0, 90) + ': marked invalid');
  }
  for (const e of ROOT.querySelectorAll('.artdeco-inline-feedback--error, [data-test-form-element-error-messages], [role="alert"], [class*="error" i]')) {
    if (!vis(e) || e.querySelector('input, select, textarea, button')) continue;
    const t = txt(e);
    if (!t || t.length > 200) continue;
    let lab = '', w = e.parentElement;
    for (let i = 0; i < 3 && w && w !== ROOT.parentElement; i++, w = w.parentElement) {
      const labs = w.querySelectorAll('label, legend');
      if (labs.length === 1) { lab = txt(labs[0]); break; }
      if (labs.length > 1) break;
    }
    out.add(lab ? `${lab.slice(0, 90)}: ${t.slice(0, 120)}` : t.slice(0, 160));
  }
  return [...out].slice(0, 10);
}
"""


def step_problems(page) -> tuple[list[str], list[str]]:
    """(empty_required, invalid_or_flagged) in the Easy Apply dialog. An unreadable dialog reports nothing here; the step-did-not-advance
    check and the post-Submit confirmation still apply."""
    out = []
    for js in (SCOPED_EMPTY_REQUIRED_JS, SCOPED_INVALID_JS, ERRORS_JS):
        try:
            out.append([str(x) for x in (page.evaluate(js) or [])])
        except Exception:  # noqa: BLE001
            out.append([])
    empty, invalid, errors = out
    return empty, list(dict.fromkeys(invalid + errors))


# --------------------------------------------------------------------------------------------------
# Answers LinkedIn already filled in, and questions the model never answers
# --------------------------------------------------------------------------------------------------

CONTACT_RX = re.compile(r"e-?mail|phone|mobile|country code|first name|last name|full name|^\s*name\s*\*?$|\bcity\b|location|address|zip|postal", re.I)
COVER_RX = re.compile(r"cover letter|covering letter|motivation letter", re.I)


def sensitive(label: str) -> bool:
    """Work authorization, sponsorship, immigration and self-identification wordings: only the verified rules and the immigration engine
    answer them. A LinkedIn pre-fill or a model answer is never used for them."""
    from . import immigration
    try:
        if immigration.classify_question(label or "")["kind"] is not None:
            return True
    except Exception:  # noqa: BLE001 - an unreadable wording is treated as sensitive
        return True
    return bool(_NOT_AN_ESSAY.search(label or ""))


WORK_TITLE_RX = re.compile(r"^\s*(your )?(job )?title\b|^\s*position\b", re.I)
WORK_COMPANY_RX = re.compile(r"^\s*(company|employer|organi[sz]ation)\b", re.I)


def work_entry_matches(title: str, company: str, patterns: list[str], current: dict | None = None) -> bool:
    """Owner decision (2026-11-28): LinkedIn's pre-filled work-experience entry may stay only when BOTH its employer and its title match a
    job in profile.yml (current_role, or employment_history.patterns). A pattern only counts for the title if it does not also match the
    employer name (so the school's own name cannot vouch for the title). Blank title or company never matches."""
    title, company = (title or "").strip(), (company or "").strip()
    if not title or not company:
        return False
    cur = current or {}
    same = lambda a, b: " ".join(str(a or "").lower().split()) == " ".join(str(b or "").lower().split())     # noqa: E731
    rx = [re.compile(x, re.I) for x in patterns or [] if x]
    company_ok = same(company, cur.get("company")) or any(r.search(company) for r in rx)
    title_ok = same(title, cur.get("title")) or any(r.search(title) and not r.search(company) for r in rx)
    return bool(company_ok and title_ok)


WORK_CITY_RX = re.compile(r"^\s*(city|location)\b", re.I)


def work_job_value(label: str, title: str, company: str, jobs: list[dict]) -> str:
    """The owner's own value for an empty field of a matching work entry, from profile.yml employment_history.jobs
    ([{title, company, city}]): only the City/Location of the job whose title AND company equal this entry's. '' otherwise."""
    if not WORK_CITY_RX.search(label or ""):
        return ""
    norm = lambda x: " ".join(str(x or "").lower().split())         # noqa: E731
    for j in jobs or []:
        if isinstance(j, dict) and norm(j.get("title")) == norm(title) and norm(j.get("company")) == norm(company) and j.get("city"):
            return str(j["city"]).strip()
    return ""


def keep_prefill(label: str) -> bool:
    """LinkedIn copies contact details from the owner's own profile (email, phone, country code, city): those may stay. Anything else
    LinkedIn pre-fills (screening answers it remembered from earlier applications) is not a verified fact and is held."""
    return bool(CONTACT_RX.search(label or "")) and not sensitive(label)


# --------------------------------------------------------------------------------------------------
# After Submit: reliable confirmation
# --------------------------------------------------------------------------------------------------

CONFIRM_JS = r"""
() => {
  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el); return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const dialogs = [...document.querySelectorAll('[role="dialog"], [role="alertdialog"], .artdeco-modal, .jobs-easy-apply-modal, dialog[open]')]
    .filter(vis).filter((d, _, all) => !all.some(o => o !== d && o.contains(d)));
  let fields = 0, submit = false;
  for (const d of dialogs) {
    for (const c of d.querySelectorAll('input, select, textarea'))
      if (!['hidden', 'submit', 'button'].includes(c.type) && (vis(c) || c.type === 'file')) fields++;
    for (const b of d.querySelectorAll('button'))
      if (vis(b) && /submit application/i.test(`${b.getAttribute('aria-label') || ''} ${b.innerText || ''}`)) submit = true;
  }
  return {dialogs: dialogs.length, text: dialogs.map(d => (d.innerText || '').replace(/\s+/g, ' ').trim()).join(' | ').slice(0, 4000), fields, submit};
}
"""

SENT_RX = re.compile(r"application (was )?sent|your application was sent|application (has been |was )?(successfully )?submitted|"
                     r"thank you for (applying|your application)|we('ve| have) received your application", re.I)
NEGATED_RX = re.compile(r"(couldn'?t|could not|unable to|failed to|was not|wasn'?t|has not been|not been)\b[^.\n|]{0,40}\b(confirm|sent|submit)", re.I)
ALREADY_RX = re.compile(r"already (applied|submitted|sent)|previously (applied|submitted)|you have applied (to|for) this|you('|’)?ve applied to this|"
                        r"duplicate application", re.I)


# LinkedIn (live, 2026-11-29) may close the dialog after Submit and show the job's own status card instead: "Application status /
# Application submitted / now". Only a fresh entry counts ("now", seconds, or at most PAGE_STATUS_MAX_MIN minutes ago): an older one is an
# earlier application, never this click.
PAGE_STATUS_RX = re.compile(r"application status\s+application submitted\s*[·•\-]?\s*(just now|now|(\d+)\s*(s|sec|secs|seconds?|m|min|mins|minutes?)\s+ago)\b", re.I)
PAGE_STATUS_MAX_MIN = 5


def page_status_fresh(body: str) -> str:
    """The job page's 'Application submitted' status phrase when it is fresh, else ''."""
    m = PAGE_STATUS_RX.search(" ".join((body or "").split()))
    if not m:
        return ""
    n, unit = m.group(2), (m.group(3) or "").lower()
    if n and unit.startswith("m") and int(n) > PAGE_STATUS_MAX_MIN:
        return ""
    return m.group(0)


def confirm_state(snap: dict, body: str) -> tuple[str, str]:
    """('already'|'negated'|'sent'|'sent_page'|'pending', phrase). 'sent' only when a visible dialog says so, the dialog holds no form fields
    and no Submit button, and nothing on the page negates it. 'sent_page' only when no dialog is left and the job page's own status card says
    'Application submitted' with a fresh time. 'already applied' is never a new submission."""
    text = (snap or {}).get("text") or ""
    if (m := ALREADY_RX.search(text)) or (m := ALREADY_RX.search(body or "")):
        return "already", m.group(0)
    if NEGATED_RX.search(text) or NEGATED_RX.search(body or ""):
        return "negated", ""
    m = SENT_RX.search(text)
    if m and not snap.get("fields") and not snap.get("submit"):
        return "sent", m.group(0)
    if not (snap or {}).get("dialogs") and (phrase := page_status_fresh(body)):
        return "sent_page", phrase
    return "pending", ""
