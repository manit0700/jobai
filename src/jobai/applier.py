"""Fill and (optionally) submit Greenhouse / Lever / Ashby application forms.

Safety design:
  * never bypasses CAPTCHA, login walls, or email-code steps: those become 'held'
  * a required field with no safe answer holds the job (never guessed)
  * dry-run (submit=False) fills everything, screenshots, and stops before submit
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

from . import formdiag as fd
from . import confirmation
from .ats import RESTRICTION_REASON, adapter_for
from .formnav import _signature, next_button, open_application, snapshot  # noqa: F401
from .answers import Answer, fuzzy_option, norm_q, pick_option, resolve  # noqa: F401 - kept importable from applier

from .formjs import AFTER_SUBMIT_JS, CAPTCHA_VISIBLE_JS, ENTRY_JS, EXTRACT_JS, SNAP_JS  # noqa: F401 - re-exported for callers and tests

SUCCESS_RX = re.compile(r"thank you for (applying|your application|submitting)|application (has been |was )?(successfully )?"
                        r"(submitted|received)|we('ve| have) received your application|successfully submitted|"
                        r"application complete", re.I)
ALREADY_RX = re.compile(r"already (applied|submitted|received)|previously (applied|submitted)|you have applied (to|for) this|duplicate application", re.I)
CODE_RX = re.compile(r"verification code|security code|enter the code|code (we )?(sent|emailed)", re.I)


# Field widgets and the form-level fill loop live in their own modules; every name stays importable from applier (ats, linkedin, tests).
from .applier_fields import (  # noqa: F401,E402
    DIAL, FOCUSED_JS, OWN_OPTIONS_JS, PLACEHOLDER_SHOWN, SHOWN_JS, STRICT_READBACK, _choose, _click_own, _combo_shows, _date_like,
    _fill_combobox, _focused, _kb, _norm_choice, _note, _own_options, _peek_options, _pressed_or_checked, _same_text, _set_field,
    _type_like_a_person, shown_matches)
from .applier_form import (  # noqa: F401,E402
    CITY_BOX, NOT_COVER, SOURCE_BOX, SOURCE_PREF, _field_key, _file_sha, city_group, fill_form, source_group)


@dataclass
class Result:
    outcome: str                 # submitted | dry_run_ok | held | failed | paused (stopped before the click because Pause landed; nothing was sent)
    reason: str = ""
    filled: int = 0
    unanswered: list[str] = field(default_factory=list)
    screenshot: str = ""
    qa: list = field(default_factory=list)    # every question, the answer given, and who gave it
    code: str = ""                            # structured hold code (formdiag), empty when submitted
    diag: dict = field(default_factory=dict)  # redacted evidence: where the engine went and what it saw
    missing: list = field(default_factory=list)   # required questions waiting for a verified answer
    confirmation: dict | None = None             # evidence that the employer accepted it (confirmation.page_evidence); a 'submitted' result without it is not trusted


CLOSED_RX = re.compile(r"no longer (accepting|available|open|active)|position (has been|is|was) (filled|closed)|"
                       r"(posting|job|position|role) (has )?(expired|closed)|this (job|position|role) (has been|is|was) (closed|filled|removed)|"
                       r"page (not found|you.re looking for)|we couldn.t find (that|this) (job|page)", re.I)


CODE_BOX = ('input[maxlength="1"]:visible, input[autocomplete="one-time-code"]:visible, input[name*="code" i]:visible, input[id*="code" i]:visible, '
            'input[aria-label*="code" i]:visible, input[placeholder*="code" i]:visible')


def _show_code_box(page: Page, on_prompt=None) -> None:
    """Make the code step easy to find: window forward, the code box scrolled into view with the cursor in it, and the owner alerted.
    Nothing is typed. Every step is best effort: a failure here never stops the wait."""
    for step in (lambda: page.bring_to_front(),
                 lambda: page.locator(CODE_BOX).first.scroll_into_view_if_needed(timeout=2000),
                 lambda: page.locator(CODE_BOX).first.focus(timeout=2000),
                 lambda: on_prompt and on_prompt()):
        try:
            step()
        except Exception:  # noqa: BLE001
            pass


def _wait_for_owner_code(page: Page, timeout_s: float, on_prompt=None) -> bool:
    """The owner enters an emailed code in the visible window. The engine never reads, types or stores the code: it shows the box, then only waits,
    up to timeout_s, for the page to leave the code prompt (or show a confirmation), then hands back to the normal confirmation check. False = still waiting."""
    _show_code_box(page, on_prompt)
    end = time.time() + timeout_s
    while time.time() < end:
        page.wait_for_timeout(1000)
        body = page.inner_text("body")
        if SUCCESS_RX.search(body) or not CODE_RX.search(body):
            return True
    return False


def _submit_button(scope, page=None):
    """The final submit control. Looked for in the form's frame first, then on the page."""
    for sc in ([scope] if page is None or page is scope else [scope, page]):
        for sel in ('button[type="submit"]', 'input[type="submit"]',
                    'button:has-text("Submit application")', 'button:has-text("Submit Application")',
                    'button:has-text("Submit")', 'button:has-text("Apply")'):
            loc = sc.locator(sel).first
            try:
                if loc.count() and loc.is_visible():
                    return loc
            except Exception:  # noqa: BLE001 - a frame that navigated away: try the next candidate
                continue
    return None


# ---- seeing the page: every frame, bounded waits, read-only ----------------------------------------------------------
# ---- finish a job ---------------------------------------------------------------------------------------------------
def _after_submit(page: Page, shot_path: str) -> tuple[dict, str]:
    """Post-click evidence for an unconfirmed submit: a second screenshot plus the redacted page state. Never raises."""
    after_path = ""
    try:
        after_path = str(Path(shot_path).with_name(Path(shot_path).stem + "_after.png"))
        page.screenshot(path=after_path, full_page=True)
    except Exception:  # noqa: BLE001
        after_path = ""
    try:
        raw = page.evaluate(AFTER_SUBMIT_JS)
    except Exception:  # noqa: BLE001 - a navigating or closed page has nothing to report
        return {"captured": False}, after_path
    return {"captured": True, "url": fd.safe_url(raw.get("url", "")), "title": fd.redact(raw.get("title", ""))[:120],
            "text": fd.redact(raw.get("text", ""))[:300], "challenge_widget": bool(raw.get("challenge_widget")),
            "challenge_token_present": bool(raw.get("challenge_token_present")),
            "alerts": [fd.redact(a)[:120] for a in raw.get("alerts", [])]}, after_path


def _form_gone(page: Page) -> bool:
    """The application form is no longer on the page (fewer than three fields and no file box): what a confirmation page looks like."""
    try:
        s = snapshot(page)
        return s["fields"] < 3 and s["files"] == 0
    except Exception:  # noqa: BLE001 - a page that is mid-navigation cannot vouch for itself
        return False


def _hold(reason: str, code: str, filled=0, unanswered=None, shot="", diag=None, missing=None) -> Result:
    return Result("held", reason, filled, list(unanswered or []), shot, code=code, diag=diag or {}, missing=list(missing or []))


def _apply_to_page(page: Page, url: str, profile: dict, resume: str, submit: bool, shot_path: str, assist=None, code_fn=None, cover: str | None = None, qa_fn=None, claim_fn=None) -> Result:
    adapter = adapter_for(url)                                    # per-ATS differences live in ats.py; the engine below stays generic
    url = adapter.entry_url(url)
    if (err := _load(page, url)) is not None:                     # before anything is filled a retry is safe; after a submit click it never is
        return Result("failed", f"page did not load ({err})", code=fd.ENGINE_ERROR)
    page.wait_for_timeout(1500)
    for sel in ('button:has-text("Reject all")', 'button:has-text("Decline")', 'button:has-text("Reject")', 'button:has-text("Only necessary")'):
        try:                                                      # cookie banners can cover the form: pick the privacy-friendly choice
            b = page.locator(sel).first
            if b.count() and b.is_visible():
                b.click(timeout=2000); page.wait_for_timeout(400); break
        except Exception:  # noqa: BLE001
            continue
    if CLOSED_RX.search(page.inner_text("body")[:2000]) and not page.locator('input[type="file"]').count():
        return _hold("posting closed (the page says the job is gone)", fd.POSTING_CLOSED)

    def shot() -> str:
        Path(shot_path).parent.mkdir(parents=True, exist_ok=True)
        try:
            page.screenshot(path=shot_path, full_page=True)
            return shot_path
        except Exception:  # noqa: BLE001
            return ""

    # 1. reach the form: delayed rendering, apply links ("Apply", "I'm interested"), iframes. Login walls and challenges stop here.
    snap, path = adapter.extract(page)
    diag = fd.diagnostics(snap, path)
    if (restriction := adapter.detect_restriction(snap)) is not None:
        reason = restriction.reason or RESTRICTION_REASON.get(restriction.code, "form not recognised (almost nothing could be filled)")
        return _hold(reason, restriction.code, shot=shot(), diag=diag)
    target = snap["frame"]                                        # the frame that actually holds the form

    # 2. fill, one step at a time; multi-step forms advance through Next/Continue (never through the final submit)
    filled, req, opt = 0, [], []
    steps = 0
    seen_sigs: set[str] = set()
    while steps < 6:
        steps += 1
        f, r, o = adapter.fill(page, profile, resume, assist, cover, frame=target)
        filled, req, opt = filled + f, req + r, opt + o
        if r:
            break
        nxt = next_button(target)
        sig = _signature(target)
        if nxt is None or sig in seen_sigs:
            break
        seen_sigs.add(sig)
        try:
            nxt.click(timeout=5000)
        except Exception:  # noqa: BLE001
            break
        for _ in range(12):                                       # bounded wait for the next step to render
            page.wait_for_timeout(500)
            if _signature(target) != sig:
                break
        else:
            return _hold("validation errors: the form would not move past a step", fd.VALIDATION_ERRORS, filled, opt, shot(), {**diag, "steps": steps})
        s2 = snapshot(page)
        cls2 = fd.classify_snapshot(s2)
        wall = adapter.detect_restriction(s2)                     # the adapter knows its own walls (a Workday sign-in, a DataDome page)
        if cls2 in (fd.AUTH_REQUIRED_PF, fd.HUMAN_VERIFICATION_REQUIRED) or (wall is not None and wall.code in (fd.AUTH_REQUIRED, fd.BOT_PROTECTION, fd.CAPTCHA_PRESENT)):
            code2 = wall.code if wall is not None and wall.code in (fd.AUTH_REQUIRED, fd.BOT_PROTECTION, fd.CAPTCHA_PRESENT) else fd.code_for_class(cls2, s2)
            why = wall.reason if wall is not None and wall.code == code2 and wall.reason else RESTRICTION_REASON.get(code2, 'form not recognised')
            return _hold(f"{why} (appeared after step {steps}; the session may have expired)",      # the session ended or a challenge appeared between steps: report it, fill nothing more
                         code2, filled, opt, shot(), {**diag, "steps": steps})
        if s2["frame"] is not target and s2["fields"]:
            target = s2["frame"]
    diag = {**diag, "steps": steps}
    if steps > 1:                                                 # a step that led away from the application (a listing, a closed page) is not a finished form
        last = snapshot(page)
        if not last["fields"] and not last["files"] and _submit_button(last["frame"], page) is None:
            return _hold(f"form not recognised (the page after step {steps - 1} no longer shows an application)", fd.FORM_UNRECOGNISED, filled, opt, shot(), diag)
        target = last["frame"] if last["fields"] else target
    qa_rows = list(getattr(page, "_jobai_qa", []))
    _settle_uploads(page, [Path(x).name for x in (resume, cover) if x and any(q["type"] == "file" and q["status"] == "filled" for q in qa_rows)])
    shot_path = shot()
    if req:
        return _hold("required fields with no safe answer", fd.MISSING_REQUIRED_ANSWER, filled, req, shot_path, diag, missing=req)
    if filled < 3:                      # a landing page or an unrecognised layout: never submit it blind
        return _hold("form not recognised (almost nothing could be filled)", fd.FORM_UNRECOGNISED, filled, opt, shot_path, diag)
    if page.evaluate(CAPTCHA_VISIBLE_JS):
        return _hold("captcha present (needs a human)", fd.CAPTCHA_PRESENT, filled, opt, shot_path, diag)
    try:
        invalid = adapter.invalid_values(target)                  # a value the page itself rejects must never reach QA or a submit click
    except Exception:  # noqa: BLE001 - an unreadable frame is not evidence of a problem
        invalid = []
    if invalid:
        return _hold("validation errors: the page rejects the value in " + "; ".join(invalid)[:200], fd.VALIDATION_ERRORS, filled, invalid, shot_path, {**diag, "invalid": invalid})
    if not submit:
        if qa_fn is not None:                                  # a dry run still gets the QA verdict, recorded for the report; it submits nothing
            try:
                v = qa_fn(page, qa_rows)
            except Exception as e:  # noqa: BLE001
                v = {"verdict": "REVIEW", "reasons": [f"QA could not run ({type(e).__name__})"], "score": 0}
            diag = {**diag, "qa_verdict": v.get("verdict"), "qa_score": v.get("score"), "qa_reasons": [fd.redact(x)[:120] for x in v.get("reasons", [])[:3]]}
        return Result("dry_run_ok", "filled; not submitted (dry run)", filled, opt, shot_path, diag=diag)
    # 3. the QA checkpoint is mandatory: no QA function, a crashing one, or anything but PASS means no submit click
    if qa_fn is None:
        return _hold("QA unavailable: no QA checkpoint was supplied, so nothing is submitted", fd.QA_BLOCKED, filled, opt, shot_path, diag)
    try:
        verdict = qa_fn(page, qa_rows)
    except Exception as e:  # noqa: BLE001 - an inspector that crashes must not wave the form through
        verdict = {"verdict": "REVIEW", "reasons": [f"QA could not run ({type(e).__name__})"], "score": 0}
    diag = {**diag, "qa_verdict": verdict.get("verdict"), "qa_score": verdict.get("score"), "qa_reasons": [fd.redact(x)[:120] for x in verdict.get("reasons", [])[:3]]}      # the checkpoint's verdict is part of every real attempt's record, PASS included
    if verdict.get("verdict") != "PASS":
        return _hold(f"QA {verdict.get('verdict')} (score {verdict.get('score')}): " + "; ".join(verdict.get("reasons", [])[:3]),
                     fd.QA_BLOCKED, filled, opt, shot_path, diag)

    btn = _submit_button(target, page)
    if btn is None:
        return Result("failed", "no submit button found", filled, opt, shot_path, code=fd.SUBMIT_NOT_FOUND, diag=diag)
    if claim_fn is not None:                                       # no claim, no click: the attempt is recorded BEFORE the click, so a crash cannot leave a silent duplicate
        try:
            claimed = bool(claim_fn())
        except Exception:  # noqa: BLE001
            claimed = False
        if not claimed and getattr(claim_fn, "refused", "") == "paused":
            return Result("paused", "not submitted: paused before the click", filled, opt, shot_path, diag=diag)
        if not claimed and getattr(claim_fn, "refused", "") == "lease":   # another execution holds the run lease: stand down like Pause, nothing was sent
            return Result("paused", "not submitted: this run no longer holds the run lease", filled, opt, shot_path, diag=diag)
        if not claimed:
            return Result("failed", "not submitted: the attempt could not be recorded first (or another attempt already holds this job)", filled, opt, shot_path,
                          code=fd.ENGINE_ERROR, diag=diag)
    # From here on a submission may have happened, so every ambiguous outcome is a HOLD (never retried).
    coded = False
    try:
        btn.click()
        deadline = time.time() + 20
        while time.time() < deadline:
            page.wait_for_timeout(700)
            body = page.inner_text("body")
            if ALREADY_RX.search(body):                          # the employer says this application already exists: never a NEW confirmed submission
                return _hold("submit clicked, but the page says an application already exists; check before any retry", fd.SUBMIT_UNCONFIRMED,
                             filled, opt, shot_path, diag)
            if (m := SUCCESS_RX.search(body)) and (ev := confirmation.page_evidence(m.group(0), page.url, _form_gone(page))):
                return Result("submitted", "confirmation page detected", filled, opt, shot_path, diag=diag, confirmation=ev)      # text AND the form is gone
            if CODE_RX.search(body):
                if getattr(code_fn, "owner_types", False) and not coded:      # visible window: the owner types the emailed code and presses the button
                    coded = True
                    if not _wait_for_owner_code(page, float(getattr(code_fn, "timeout_s", 600)), getattr(code_fn, "on_prompt", None)):
                        return _hold("email verification code: the owner did not finish entering it in time", fd.EMAIL_CODE_REQUIRED, filled, opt, shot_path, diag)
                    deadline = time.time() + 20
                    continue
                # Owner decision 2026-11-25 (verification plan, Phase 1): an emailed application code is a human step (Greenhouse uses it to check that a
                # person is applying). The engine never reads or types one; without the owner at a visible window the attempt is held, never retried.
                return _hold("email verification code required (a person must enter it)", fd.EMAIL_CODE_REQUIRED, filled, opt, shot_path, diag)
            if page.evaluate(CAPTCHA_VISIBLE_JS):
                return _hold("captcha challenge after submit", fd.CAPTCHA_PRESENT, filled, opt, shot_path, diag)
        errs = [e.strip() for e in page.locator('[aria-invalid="true"], .error, .field-error, [class*="error"]').all_inner_texts() if e.strip()]
        after, after_shot = _after_submit(page, shot_path)       # what the page looks like AFTER the click (the saved screenshot is from before it)
        diag = {**diag, "after_submit": after}
        shot_path = after_shot or shot_path
        if errs:
            return _hold("validation errors: " + "; ".join(errs)[:200], fd.VALIDATION_ERRORS, filled, opt, shot_path, diag)
        if after.get("challenge_widget") and not after.get("challenge_token_present"):
            return _hold("submit clicked but no confirmation seen; a bot-check widget (Turnstile/CAPTCHA) is on the page and was never "
                         "completed, so the submit may have been blocked; check manually", fd.SUBMIT_UNCONFIRMED, filled, opt, shot_path, diag)
        return _hold("submit clicked but no confirmation seen; check manually", fd.SUBMIT_UNCONFIRMED, filled, opt, shot_path, diag)
    except Exception as e:  # noqa: BLE001
        return _hold(f"submit clicked, then error: {type(e).__name__}", fd.SUBMIT_UNCONFIRMED, filled, opt, shot_path, diag)


def apply_to_page(page: Page, url: str, *args, **kw) -> Result:
    """Open the application, fill it, and (only after a QA PASS) submit it. The Result carries every question asked and who answered it."""
    res = _apply_to_page(page, url, *args, **kw)
    res.qa = list(getattr(page, "_jobai_qa", []))
    return res


def _settle_uploads(page: Page, names: list[str]) -> None:
    """Greenhouse and others upload an attached file in the background. Submitting before that finishes gets 'Resume/CV is required' even
    though the file was attached (seen on a live form). Wait, bounded, for the network to go quiet and for each file name to appear on the page."""
    if not names:
        return
    try:
        page.wait_for_load_state("networkidle", timeout=8000)
    except Exception:  # noqa: BLE001 - analytics beacons can keep a page 'busy': carry on after the bound
        pass
    for n in dict.fromkeys(names):
        try:
            page.wait_for_function("n => document.body.innerText.includes(n)", arg=n, timeout=3000)
        except Exception:  # noqa: BLE001 - some widgets never print the file name
            pass
    page.wait_for_timeout(500)


def _load(page: Page, url: str) -> str | None:
    """Open a page; one retry after a short pause for a transient network failure. None on success, else the error kind."""
    err = ""
    for attempt in (1, 2):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            return None
        except Exception as e:  # noqa: BLE001 - reset connections, DNS blips and timeouts are all 'try once more'
            err = type(e).__name__ + ": " + str(e).splitlines()[0][:80]
            if attempt == 1:
                time.sleep(1.5)
    return err


def new_context(browser, url: str):
    """A fresh browser context, with the owner's saved login session for that host when one exists and is readable.
    Returns (context, used_saved_session). A corrupt or rejected session file is ignored, never fatal: the job then meets
    the login wall and is reported as AUTH_REQUIRED instead of stopping the batch."""
    opts = {"viewport": {"width": 1280, "height": 1600}}
    state = auth_state_file(url)
    if state:
        try:
            return browser.new_context(**opts, storage_state=str(state)), True
        except Exception:  # noqa: BLE001
            pass
    return browser.new_context(**opts), False


def auth_state_file(url: str) -> Path | None:
    """A browser session the owner saved after logging in themselves (scripts/auth_login.py). Only used when it exists:
    a headless Cloud Run worker has none, and then a login wall becomes a manual handoff. Never logged, never in git."""
    d = os.getenv("JOBAI_AUTH_DIR")
    host = fd.safe_url(url).split("/")[0]
    if not d or not host:
        return None
    p = Path(d) / f"{host}.json"
    return p if p.is_file() else None


def apply_batch(items: list[dict], profile: dict, submit: bool, headless: bool = True, should_stop=None):
    """items: [{url, resume, shot}]. Yields (item, Result). One browser, fresh context per job.
    should_stop is checked before each job starts (no page is loaded once it says stop); the claim is still the authoritative gate before any click."""
    with sync_playwright() as pw:
        exe = os.getenv("CHROMIUM_PATH") or None      # lets a machine reuse an already-installed Chromium
        browser = pw.chromium.launch(headless=headless, **({"executable_path": exe} if exe else {}))
        try:
            for it in items:
                if should_stop is not None and should_stop():
                    break
                ctx, saved = None, False
                try:
                    ctx, saved = new_context(browser, it["url"])
                    page = ctx.new_page()
                    res = apply_to_page(page, it["url"], {**profile, **it.get("extra", {})}, it["resume"], submit, it["shot"], it.get("assist"), it.get("code_fn"), it.get("cover"), it.get("qa_fn"), it.get("claim_fn"))
                    res.qa = list(getattr(page, "_jobai_qa", []))
                    if saved and res.code == fd.AUTH_REQUIRED:
                        res.reason += "; a saved login session was loaded but the site no longer accepts it (log in again with scripts/auth_login.py)"
                except Exception as e:  # noqa: BLE001 - one bad page never stops the batch
                    res = Result("failed", f"{type(e).__name__}: {str(e)[:160]}", code=fd.ENGINE_ERROR)
                finally:
                    if ctx is not None:
                        ctx.close()
                yield it, res
        finally:
            browser.close()
