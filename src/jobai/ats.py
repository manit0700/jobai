"""ATS adapter layer (Phase 4 / P4-2): one interface per applicant tracking system around the generic form engine.

The engine (formnav, formjs, applier.fill_form, formdiag) is generic and does the real work. An adapter says only what is
different about one ATS, and answers four questions in one place:

  extract(page)            open the application and describe the form (a snapshot) without filling anything
  fill(page, ...)          fill the form in the current step, returns (filled, required_unanswered, optional_unanswered)
  validate(scope)          the required questions that are still empty on the live page
  detect_restriction(snap) is this page a login wall, a bot-check or a visible CAPTCHA? (never worked around, only reported)

Nothing here submits, solves or bypasses anything. An adapter cannot widen what the engine may do: consent, work
authorization and unknown-question rules live in answers/llm_assist/evidence, and the submit path in applier keeps its
mandatory QA gate. `adapter_for(url)` always returns an adapter; an unknown site gets the generic one."""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from . import formdiag as fd


@dataclass(frozen=True)
class Restriction:
    """What stops automation on a page. `code` is a formdiag hold code, `cls` a preflight class."""
    cls: str
    code: str
    reason: str


@dataclass
class Adapter:
    name: str = "generic"
    hosts: tuple[str, ...] = ()                       # host suffixes this adapter claims
    known_risks: tuple[str, ...] = ()                 # documented ways a submit can go unconfirmed on this ATS (for reports only)
    notes: str = ""

    # --- addressing ---------------------------------------------------------------------------------------------------
    def matches(self, url: str) -> bool:
        host = (urlsplit(url if "//" in url else "//" + url).hostname or "").lower()
        return any(host == h or host.endswith("." + h) for h in self.hosts)

    def entry_url(self, url: str) -> str:
        """Where the form lives for a posting URL. Generic: the URL itself."""
        return url

    # --- the four operations ------------------------------------------------------------------------------------------
    def extract(self, page) -> tuple[dict, list[str]]:
        """Reach the form (delayed rendering, apply links, iframes) and return (snapshot, path). Fills nothing."""
        from .formnav import open_application
        return open_application(page)

    def fill(self, page, profile: dict, resume: str, assist=None, cover: str | None = None, frame=None) -> tuple[int, list[str], list[str]]:
        from .applier import fill_form
        return fill_form(page, profile, resume, assist, cover, frame=frame)

    def validate(self, scope) -> list[str]:
        """Labels of required questions still empty. Read-only."""
        from .formjs import EMPTY_REQUIRED_JS
        return list(scope.evaluate(EMPTY_REQUIRED_JS))

    def invalid_values(self, scope) -> list[str]:
        """Labels of filled fields the page's own validation rejects (native constraints or aria-invalid). Read-only."""
        from .formjs import INVALID_FILLED_JS
        return list(scope.evaluate(INVALID_FILLED_JS))

    def detect_restriction(self, snap: dict) -> Restriction | None:
        """None when the form is open to automation; otherwise what blocks it. Reported, never bypassed."""
        cls = fd.classify_snapshot(snap)
        if cls == fd.AUTOMATION_READY:
            return None
        return Restriction(cls, fd.code_for_class(cls, snap), RESTRICTION_REASON.get(fd.code_for_class(cls, snap), "form not recognised"))


RESTRICTION_REASON = {
    fd.AUTH_REQUIRED: "login or account creation required",
    fd.BOT_PROTECTION: "captcha present (the site served a bot-protection challenge instead of the form; needs a human)",
    fd.CAPTCHA_PRESENT: "captcha present (needs a human)",
    fd.NO_APPLY_ENTRY: "form not recognised (no application form or apply link was found on the page)",
    fd.FORM_NEVER_RENDERED: "form not recognised (the apply link was followed but no form appeared in time)",
}


class Workable(Adapter):
    def entry_url(self, url: str) -> str:
        return url.rstrip("/") + "/apply" if not url.rstrip("/").endswith("/apply") else url      # the form lives at /apply; the posting page has no clickable Apply link


# --- account-wall ATSs ----------------------------------------------------------------------------------------------------
# Workday and iCIMS give every employer its own candidate accounts. Before an application form appears the candidate must sign in
# or create an account (email + password, often an emailed link). JobAI never creates an account, types a password or logs in, so on
# these hosts any page that is not already an open application form is an account wall: a clean AUTH_REQUIRED hold with a reason
# that says so, instead of an engine-side "form never rendered" that would be retried and blamed on the engine.
WORKDAY_WALL = re.compile(r"start your application|autofill with resume|apply manually|use my last application|create account|"
                          r"sign in|already have an account|verify new password|candidate home", re.I)
ICIMS_WALL = re.compile(r"log ?in|sign ?in|create (an )?account|enter your e-?mail|e-?mail address|returning candidate|new candidate|"
                        r"forgot (your )?password|candidate (profile|portal)", re.I)


@dataclass
class AccountWall(Adapter):
    """An ATS whose forms sit behind a per-employer candidate account. Reported, never logged into."""
    wall: re.Pattern | None = None
    wall_reason: str = ""

    def detect_restriction(self, snap: dict) -> Restriction | None:
        cls = fd.classify_snapshot(snap)
        if cls == fd.AUTOMATION_READY:
            return None                                   # an open form (the owner's own saved session): the generic engine and its QA gate decide
        if cls == fd.HUMAN_VERIFICATION_REQUIRED:
            return super().detect_restriction(snap)       # a bot check or CAPTCHA is reported as itself
        text = snap.get("text") or ""
        if cls == fd.AUTH_REQUIRED_PF or (self.wall is not None and self.wall.search(text[:3000])) or snap.get("entry_followed"):
            return Restriction(fd.AUTH_REQUIRED_PF, fd.AUTH_REQUIRED, self.wall_reason or RESTRICTION_REASON[fd.AUTH_REQUIRED])
        return super().detect_restriction(snap)


# --- bot-protected ATSs ---------------------------------------------------------------------------------------------------
# SmartRecruiters' application UI (jobs.smartrecruiters.com/oneclick-ui) is behind DataDome. When the challenge iframe is visible the
# generic classifier already says BOT_PROTECTION. When the challenge never draws (a blocked iframe, a blank 403 shell) the page stays
# empty; after the bounded wait a blank oneclick-ui page that loaded a challenge script is the same block, not an engine fault.
@dataclass
class BotWalled(Adapter):
    blank_is_block: re.Pattern | None = None              # URL paths where a blank page after the wait means the bot wall

    def detect_restriction(self, snap: dict) -> Restriction | None:
        r = super().detect_restriction(snap)
        if r is None or r.code == fd.BOT_PROTECTION:
            return r
        blank = int(snap.get("fields") or 0) == 0 and int(snap.get("files") or 0) == 0 and len((snap.get("text") or "").strip()) < 120
        on_ui = self.blank_is_block is not None and bool(self.blank_is_block.search(snap.get("url") or ""))
        if blank and on_ui and (snap.get("challenge_script") or fd.BOT_FRAME.search(" ".join(snap.get("frame_urls") or []))):
            return Restriction(fd.HUMAN_VERIFICATION_REQUIRED, fd.BOT_PROTECTION, RESTRICTION_REASON[fd.BOT_PROTECTION])
        return r


ADAPTERS: tuple[Adapter, ...] = (
    Adapter("greenhouse", ("greenhouse.io",), notes="job-boards.greenhouse.io/embed forms; react-select dropdowns for most questions; emailed security code after submit"),
    Adapter("lever", ("lever.co",), notes="urls[LinkedIn] style fields, cards[...] custom questions (required marked with a ✱ and a required-field box); hCaptcha on some accounts"),
    Adapter("ashby", ("ashbyhq.com",), notes="single-page form; yes/no questions are button pairs"),
    Workable("workable", ("workable.com",),
             known_risks=("submit never confirmed in 3 production attempts; a Turnstile widget without a token is suspected",),
             notes="form at /apply; confirmation page not reached after the click; sourcing disabled by the owner (HTTP 429)"),
    BotWalled("smartrecruiters", ("smartrecruiters.com",), blank_is_block=re.compile(r"/oneclick-ui/", re.I),
              known_risks=("the application UI is behind DataDome bot protection; every attempt so far met the challenge",),
              notes="posting says \"I'm interested\"; the form (oneclick-ui) is a web-component app behind DataDome; held as BOT_PROTECTION"),
    AccountWall("workday", ("myworkdayjobs.com", "myworkdaysite.com", "myworkday.com"), wall=WORKDAY_WALL,
                wall_reason="login or account creation required (Workday needs a candidate account for each employer; never created automatically)",
                known_risks=("every employer has its own Workday account; the logged-in multi-step flow has never been exercised",),
                notes="Apply opens a start dialog (Autofill with Resume / Apply Manually) and then Sign In / Create Account"),
    AccountWall("icims", ("icims.com",), wall=ICIMS_WALL,
                wall_reason="login or account creation required (iCIMS asks for a candidate login before the form; never created automatically)",
                known_risks=("each employer's iCIMS portal has its own candidate login; the logged-in profile flow has never been exercised",),
                notes="posting content inside icims_content_iframe; 'Apply for this job online' leads to an email-first login"),
    Adapter("recruitee", ("recruitee.com",)),
    Adapter("jazzhr", ("applytojob.com",), notes="resumator-* field ids"),
    Adapter("breezy", ("breezy.hr",)),
    Adapter("rippling", ("rippling.com",)),
)
GENERIC = Adapter()


def adapter_for(url: str) -> Adapter:
    """The adapter for a URL. Unknown hosts get the generic one; this never raises."""
    try:
        for a in ADAPTERS:
            if a.matches(url or ""):
                return a
    except Exception:  # noqa: BLE001 - a malformed URL must not stop a batch
        pass
    return GENERIC


def names() -> list[str]:
    return [a.name for a in ADAPTERS]
