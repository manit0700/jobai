"""Why an application form could not be filled: structured hold codes, redacted diagnostics and the plain-English
hold card the dashboard shows. Pure functions, no browser and no network, so every rule is unit-tested.

A hold code says WHAT stopped the application. It never changes whether an application is submitted: that stays
the job of the QA checkpoint in applier.apply_to_page."""
from __future__ import annotations

import re
from urllib.parse import urlparse

# --- hold codes -------------------------------------------------------------------------------------------------------
AUTH_REQUIRED = "AUTH_REQUIRED"                          # the site wants an account or a login before the form
BOT_PROTECTION = "BOT_PROTECTION"                        # the site served an anti-bot challenge instead of the form
CAPTCHA_PRESENT = "CAPTCHA_PRESENT"                      # a visible CAPTCHA on the form
NO_APPLY_ENTRY = "NO_APPLY_ENTRY"                        # a posting page with no apply link the engine could find
FORM_NEVER_RENDERED = "FORM_NEVER_RENDERED"              # clicked the apply link but no fields appeared in time
FORM_UNRECOGNISED = "FORM_UNRECOGNISED"                  # fields rendered, but almost nothing could be filled
MISSING_REQUIRED_ANSWER = "MISSING_REQUIRED_ANSWER"      # a required question has no verified answer
POSTING_CLOSED = "POSTING_CLOSED"
ELIGIBILITY_REVIEW = "ELIGIBILITY_REVIEW"                # the posting's wording could go either way: only the owner can settle it
QA_BLOCKED = "QA_BLOCKED"                                # the QA checkpoint did not return PASS
SUBMIT_NOT_FOUND = "SUBMIT_NOT_FOUND"
SUBMIT_UNCONFIRMED = "SUBMIT_UNCONFIRMED"                # submit was clicked and no confirmation was seen
EMAIL_CODE_REQUIRED = "EMAIL_CODE_REQUIRED"
VALIDATION_ERRORS = "VALIDATION_ERRORS"
ENGINE_ERROR = "ENGINE_ERROR"                            # our own crash or timeout, not the site's fault
LINKEDIN_CONFLICT = "LINKEDIN_CONFLICT"                  # LinkedIn contradicts an owner-approved job (closed, senior, 3+ years): held for their confirmation
READY_FOR_REVIEW = "READY_FOR_REVIEW"                    # a reprocessed form filled cleanly; waiting for the owner's OK, nothing submitted
POSSIBLE_REPOST = "POSSIBLE_REPOST"                      # same company and title as a recent application, under a different requisition id
WRITING_POLICY = "WRITING_POLICY"                        # the form requires a cover letter and the writing policy does not allow a generated one

# preflight classes: what the apply loop does with a job BEFORE it spends effort tailoring a resume
AUTOMATION_READY = "AUTOMATION_READY"
AUTH_REQUIRED_PF = "AUTH_REQUIRED"
HUMAN_VERIFICATION_REQUIRED = "HUMAN_VERIFICATION_REQUIRED"
UNSUPPORTED_FORM = "UNSUPPORTED_FORM"
NEEDS_INSPECTION = "NEEDS_INSPECTION"
PREFLIGHT_CLASSES = (AUTOMATION_READY, AUTH_REQUIRED_PF, HUMAN_VERIFICATION_REQUIRED, UNSUPPORTED_FORM, NEEDS_INSPECTION)

# Engine-side codes: our fault, so they must never count against the website when ranking sites.
ENGINE_SIDE = {NO_APPLY_ENTRY, FORM_NEVER_RENDERED, FORM_UNRECOGNISED, ENGINE_ERROR, SUBMIT_NOT_FOUND}

_HOLD = {
    AUTH_REQUIRED: ("Login required", "The site wants an account or a login before it shows the form.", "you",
                    "Open the application, log in yourself and submit. Press 'I completed it' afterwards."),
    BOT_PROTECTION: ("Blocked by bot protection", "The site served an anti-bot challenge instead of the form. It is never bypassed.", "you",
                     "Open the application in your own browser; the saved resume and answers are in the handoff package."),
    CAPTCHA_PRESENT: ("CAPTCHA on the form", "A visible CAPTCHA needs a human.", "you",
                      "Open the application, solve the check and submit. Press 'I completed it' afterwards."),
    NO_APPLY_ENTRY: ("Could not find the apply button", "The posting page has no apply link the engine recognises.", "engine",
                     "Re-checked automatically; apply by hand if it stays stuck."),
    FORM_NEVER_RENDERED: ("Form did not appear", "The apply link was followed but no form fields rendered within the wait limit.", "engine",
                          "Re-checked automatically; apply by hand if it stays stuck."),
    FORM_UNRECOGNISED: ("Form not recognised", "The form loaded but almost no field could be matched to a safe answer.", "engine",
                        "Re-checked after engine fixes; apply by hand if it stays stuck."),
    MISSING_REQUIRED_ANSWER: ("Waiting for your answer", "A required question has no verified answer. Nothing is guessed.", "you",
                              "Answer it once on the Agents page (Questions waiting). It is remembered and the application resumes."),
    POSTING_CLOSED: ("Posting closed", "The page says the job is gone.", "none", "Nothing to do."),
    ELIGIBILITY_REVIEW: ("Needs your decision", "The posting's wording could go either way (for example a clearance or citizenship that is only preferred, or a request for permanent work authorization). It is never applied to or dropped on a guess.", "you",
                         "Read the reason. Press Approve if the wording does not rule you out, or skip it."),
    QA_BLOCKED: ("Stopped by QA", "The QA checkpoint did not pass the finished form.", "you", "Read the QA reasons, fix the answer, then re-queue."),
    SUBMIT_NOT_FOUND: ("No submit button", "The form was filled but no submit button was found.", "engine", "Apply by hand."),
    SUBMIT_UNCONFIRMED: ("Submitted, not confirmed", "Submit was clicked but no confirmation was seen. Never retried automatically.", "agent",
                         "The Recovery agent checks Gmail at 15 minutes, 1 hour and 24 hours."),
    EMAIL_CODE_REQUIRED: ("Email code needed", "The site emailed a code that a person must enter (Greenhouse uses it to check that a person is applying). "
                          "JobAI never reads or types it.", "you",
                          "Finish it yourself: local-submit --headed (you type the code in the window) or apply by hand. Nothing is retried."),
    VALIDATION_ERRORS: ("Form rejected an answer", "The form showed validation errors after the submit click.", "you", "Open the application and correct it."),
    LINKEDIN_CONFLICT: ("LinkedIn disagrees", "LinkedIn contradicts this posting (see the detail). You approved it earlier, so it is held, not sent.", "you",
                        "Press Approve to send it anyway, or skip it."),
    READY_FOR_REVIEW: ("Filled, not submitted", "The form was filled and checked but deliberately not submitted.", "you",
                       "Press Approve on the dashboard to let the next run submit it through QA, or skip it."),
    ENGINE_ERROR: ("Engine error", "The browser step crashed or timed out.", "engine", "Retried once automatically."),
    POSSIBLE_REPOST: ("Possible repost", "The same company posted the same title again under a different requisition id, within 60 days of an "
                      "application that was sent, may have been sent, or is still unresolved. It is neither applied to nor skipped on a guess.", "you",
                      "Compare it with the earlier application (see the detail). Press Approve to apply to this posting as well, or skip it. "
                      "The owner decides."),
    WRITING_POLICY: ("Cover letter not allowed", "The form requires a cover letter. No writing policy approved by the owner allows a generated one, "
                     "so none was attached and nothing was submitted.", "you",
                     "Approve a writing policy with cover_letter set to auto (python -m jobai.cli writing-policy approve ...) and it is retried, "
                     "or apply by hand with your own letter."),
}


def hold_card(code: str, detail: str = "", missing: list[str] | None = None) -> dict:
    """The dashboard card for one hold: a title, why, who acts next and the exact next step."""
    title, why, who, nxt = _HOLD.get(code, ("Held", detail or "Held for review.", "you", "Review the application."))
    card = {"code": code, "title": title, "why": why, "who": who, "next_action": nxt, "detail": redact(detail)[:240]}
    if missing:
        card["awaiting"] = [redact(m)[:160] for m in missing[:8]]
        from .eligibility import hint
        hints = {redact(m)[:160]: h for m in missing[:8] if (h := hint(m))}
        if hints:
            card["hints"] = hints                              # a suggestion shown next to the question; never filled in automatically
    return card


# --- redaction --------------------------------------------------------------------------------------------------------
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
_PHONE = re.compile(r"\(?\b\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}\b")
_LONG_TOKEN = re.compile(r"\b[A-Za-z0-9_~=-]{24,}\b")
_SECRET_KV = re.compile(r"(?i)\b(pass(word)?|pwd|token|secret|api[_-]?key|authorization|cookie|session)\b\s*[:=]\s*\S+")
_IPV4 = re.compile(r"\b\d{1,3}(\.\d{1,3}){3}\b")


def redact(text) -> str:
    """Strip addresses, phone numbers, IPs, key=value secrets and long opaque tokens before anything is logged."""
    s = str(text or "")
    s = _SECRET_KV.sub(lambda m: m.group(1) + "=[redacted]", s)
    s = _EMAIL.sub("[email]", s)
    s = _PHONE.sub("[phone]", s)
    s = _IPV4.sub("[ip]", s)
    return _LONG_TOKEN.sub("[token]", s)


def safe_url(url: str) -> str:
    """Host and path only: query strings carry session ids, tracking ids and sometimes email addresses."""
    u = urlparse(url or "")
    return f"{u.hostname or ''}{u.path or ''}"[:160]


# --- page classification ----------------------------------------------------------------------------------------------
BOT_TEXT = re.compile(r"access is temporarily restricted|we detected unusual activity|unusual traffic|verify (that )?you are (a )?human|"
                      r"are you a robot|just a moment\.\.\.|attention required|checking your browser|request unsuccessful|"
                      r"automated \(bot\) activity|px-captcha|press (&|and) hold|"
                      r"^\s*(403|401)\s*(forbidden|unauthori[sz]ed)|access denied|you don.?t have permission to access|request (was )?blocked|error 1020|"
                      r"your (request|ip|access) (has been|was|is) (blocked|denied)", re.I)
BOT_FRAME = re.compile(r"captcha-delivery\.com|/cdn-cgi/challenge|perimeterx|px-cdn\.net|px-client\.net|human\.security|"
                       r"hcaptcha\.com/captcha|challenges\.cloudflare\.com", re.I)
LOGIN_TEXT = re.compile(r"already registered|sign in to (continue|apply)|log ?in to (continue|apply)|create (an )?account to apply|"
                        r"you must (be )?(logged|signed) in|please (log|sign) ?in|authentication screen|"
                        r"please provide (an |your )?e-?mail address|sign in (or|and) (create|register)|(sign|log) ?in with your (microsoft|work|school|account)|"
                        r"candidate (log ?in|sign ?in)|select a method below to sign in|sign in using (microsoft|linkedin|google|facebook)|"
                        r"first time here\??\s*create an account|enter your e-?mail( address)? to (begin|continue|apply|get started|log ?in|sign ?in)", re.I)
APPLY_ENTRY = re.compile(r"^(apply( now| today| here| online| for (this|the) (job|position|role)( online)?)?|i['’]m interested|i am interested|"
                         r"start( your)? application|begin application|apply to (this )?job)\W*$", re.I)
NOT_ENTRY = re.compile(r"linkedin|indeed|xing|google|facebook|apple|easy apply|save|share|alert|sign ?in|log ?in|talent|referral", re.I)
COND_Q = re.compile(r"^\s*(if|when)\b.{0,140}\b(selected|chose|chosen|checked|picked|answered|applicable)\b", re.I)       # 'If "X" was selected, please explain...' applies only to that choice
NEXT_BUTTON = re.compile(r"^(next|continue|save (and|&) continue|next step|continue to \w+)\W*$", re.I)
FINAL_BUTTON = re.compile(r"submit|send application|finish|complete application|apply", re.I)


def classify_snapshot(snap: dict) -> str:
    """snap: {fields, files, password, text, frame_urls, captcha, forms}. Returns a preflight class.
    Deterministic and read-only; the same function drives preflight and the post-click diagnosis."""
    fields, files = int(snap.get("fields") or 0), int(snap.get("files") or 0)
    text = snap.get("text") or ""
    frames = " ".join(snap.get("frame_urls") or [])
    if BOT_TEXT.search(text[:1500]) and fields < 3:
        return HUMAN_VERIFICATION_REQUIRED
    if BOT_FRAME.search(frames) and fields < 3 and len(text.strip()) < 120:
        return HUMAN_VERIFICATION_REQUIRED
    if snap.get("password"):                         # a visible password box is an account wall, even if a resume box sits beside it
        return AUTH_REQUIRED_PF
    if fields >= 3 or (fields >= 1 and files):
        return HUMAN_VERIFICATION_REQUIRED if snap.get("captcha") else AUTOMATION_READY
    if LOGIN_TEXT.search(text[:3000]) and not files:
        return AUTH_REQUIRED_PF
    if len(text.strip()) < 40:
        return NEEDS_INSPECTION                      # a blank page: still loading or blocked silently
    if snap.get("entry"):
        return NEEDS_INSPECTION                      # an apply link exists but the form behind it was not reached
    return UNSUPPORTED_FORM


def code_for_class(cls: str, snap: dict) -> str:
    """The hold code to record when the apply attempt could not start because of this preflight class."""
    if cls == AUTH_REQUIRED_PF:
        return AUTH_REQUIRED
    if cls == HUMAN_VERIFICATION_REQUIRED:
        text = snap.get("text") or ""
        frames = " ".join(snap.get("frame_urls") or [])
        if BOT_TEXT.search(text[:1500]) or BOT_FRAME.search(frames):
            return BOT_PROTECTION if int(snap.get("fields") or 0) < 3 else CAPTCHA_PRESENT
        return CAPTCHA_PRESENT
    if snap.get("entry_followed"):
        return FORM_NEVER_RENDERED
    return NO_APPLY_ENTRY if cls == UNSUPPORTED_FORM else FORM_UNRECOGNISED


def diagnostics(snap: dict, path: list[str], steps: int = 0) -> dict:
    """The redacted evidence kept on the job: where the engine went, what it saw and what it concluded."""
    return {"url": safe_url(snap.get("url", "")), "fields": int(snap.get("fields") or 0), "files": int(snap.get("files") or 0),
            "forms": int(snap.get("forms") or 0), "frames": [safe_url(u) for u in (snap.get("frame_urls") or [])][:8],
            "password_field": bool(snap.get("password")), "captcha": bool(snap.get("captcha")),
            "followed": [redact(p)[:60] for p in path][:4], "steps": steps, "snippet": redact((snap.get("text") or "")[:160])}
