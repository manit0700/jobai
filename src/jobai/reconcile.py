"""Recovery Center: the Recovery agent's submission-reconciliation and human-verification handoff.

Two groups of applications end up needing a person or a second look:
  * CAPTCHA stops (a human check that this system never solves, bypasses or farms out), and
  * unconfirmed submits (the submit button was clicked but no confirmation was seen).

This module gives both an explicit, logged state machine. It never resubmits an application whose earlier
submission is uncertain, and it never treats a submit click, or a "security code" email, as a confirmation.
Evidence comes from the applicant's Gmail (all folders), plus what the apply run itself recorded."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Callable

from . import confirmation, dedupe
from .store import now_iso, set_status, update_job

AGENT = "Recovery agent"

CAPTCHA_REQUIRED = "CAPTCHA_REQUIRED"
HUMAN_VERIFICATION_IN_PROGRESS = "HUMAN_VERIFICATION_IN_PROGRESS"
VERIFICATION_COMPLETED = "VERIFICATION_COMPLETED"
SUBMISSION_UNCONFIRMED = "SUBMISSION_UNCONFIRMED"
RECONCILIATION_IN_PROGRESS = "RECONCILIATION_IN_PROGRESS"
SUBMISSION_CONFIRMED = "SUBMISSION_CONFIRMED"
RETRY_READY = "RETRY_READY"
MANUAL_REVIEW_REQUIRED = "MANUAL_REVIEW_REQUIRED"
DUPLICATE_DETECTED = "DUPLICATE_DETECTED"
STATES = (CAPTCHA_REQUIRED, HUMAN_VERIFICATION_IN_PROGRESS, VERIFICATION_COMPLETED, SUBMISSION_UNCONFIRMED,
          RECONCILIATION_IN_PROGRESS, SUBMISSION_CONFIRMED, RETRY_READY, MANUAL_REVIEW_REQUIRED, DUPLICATE_DETECTED)

FINAL = {SUBMISSION_CONFIRMED, VERIFICATION_COMPLETED, DUPLICATE_DETECTED, RETRY_READY}
LADDER_MIN = (0, 15, 60, 1440)                      # right after the uncertain submit, then 15 min, 1 hour, 24 hours
SLOW_RECHECK_MIN = 360                              # a CAPTCHA application that is past the ladder is still watched, but only every 6 hours
LOG_MAX = 25
SUBMIT_CLICKED = ("submit clicked", "captcha challenge after submit", "email verification code")
UTC = timezone.utc

_SUFFIX = re.compile(r"\b(inc|llc|ltd|corp|corporation|co|company|technologies|labs)\b\.?", re.I)
_STOP = {"the", "and", "for", "with", "engineer", "software", "developer", "junior", "senior", "associate", "entry", "level",
         "full", "time", "remote", "new", "grad", "early", "career", "i", "ii", "iii", "intern"}


# --- time helpers ---------------------------------------------------------------------------------------------------
def _parse(ts) -> datetime | None:
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def _iso(d: datetime) -> str:
    return d.astimezone(UTC).isoformat(timespec="seconds")


# --- state helpers ----------------------------------------------------------------------------------------------------
def submit_clicked(job: dict) -> bool:
    """True when the submit button was pressed, so a submission may exist and must never be blindly repeated."""
    return str(job.get("last_reason") or "").lower().startswith(SUBMIT_CLICKED)


def submission_may_exist(job: dict) -> bool:
    """True while an application might exist at the employer without a record here: Submit was pressed, or the recovery code is still looking
    for the confirmation. A CAPTCHA or login before the form is not that. Once the owner has looked and says it was not submitted, it is not either."""
    if (job.get("owner_checked") or {}).get("outcome") == "not_submitted":
        return False
    return submit_clicked(job) or job.get("recovery_state") in (SUBMISSION_UNCONFIRMED, RECONCILIATION_IN_PROGRESS)


def initial_state(job: dict) -> str | None:
    low = str(job.get("last_reason") or "").lower()
    if low.startswith(("captcha challenge after submit", "captcha present")):
        return CAPTCHA_REQUIRED
    if low.startswith(SUBMIT_CLICKED):
        return SUBMISSION_UNCONFIRMED
    return None


def state_of(job: dict) -> str | None:
    return job.get("recovery_state") or initial_state(job)


def transition(store, job: dict, to: str, text: str, **fields) -> dict:
    """Move a job to a recovery state and write the move to the job's log and the audit trail. Same state and
    same text is a no-op, so running the recovery agent twice never double-logs."""
    assert to in STATES, to
    frm = job.get("recovery_state")
    log = list(job.get("recovery_log") or [])
    if frm == to and log and log[-1].get("text") == text:
        return job
    entry = {"at": now_iso(), "from": frm, "to": to, "text": text[:300]}
    updated = update_job(store, job["id"], recovery_state=to, recovery_log=(log + [entry])[-LOG_MAX:],
                         last_verified_action=text[:300], recovery_state_at=entry["at"], **fields)
    store.add_event(job["id"], "recovery_state", frm=frm, to=to, text=text[:300], agent=AGENT,
                    company=job.get("company"), title=job.get("title"))
    return updated


def submitted_at(store, job: dict) -> datetime:
    """When the submit click happened: the last apply event for the job, else the recorded attempt time."""
    for field in ("attempt_at",):
        d = _parse(job.get(field))
        if d:
            return d
    for ev in store.list_events(60, job["id"]):
        if ev.get("kind") == "apply" and _parse(ev.get("ts")):
            return _parse(ev["ts"])
    return _parse(job.get("applied_at")) or _parse(job.get("recovery_since")) or _parse(job.get("updated_at")) or datetime.now(UTC)


def ensure_state(store, job: dict) -> dict:
    """Give a job with an uncertain or captcha outcome its recovery state the first time it is seen."""
    if job.get("recovery_state") or not (st := initial_state(job)):
        return job
    since = _iso(submitted_at(store, job)) if submit_clicked(job) else now_iso()
    text = ("Human check (CAPTCHA) appeared after the submit click; it may or may not have been accepted. Complete it by hand."
            if st == CAPTCHA_REQUIRED and submit_clicked(job)
            else "A human check (CAPTCHA) stopped the form before submit. Complete it by hand." if st == CAPTCHA_REQUIRED
            else "Submit was clicked but no confirmation was seen. Checking Gmail; never retried automatically.")
    return transition(store, job, st, text, recovery_since=since, recon_rung=0)


def note_uncertain(store, job_id: str) -> None:
    """Called right after an apply run ends uncertain: enter the state machine and (for CAPTCHA) hand the job to the owner."""
    job = store.get_job(job_id)
    if not job:
        return
    job = ensure_state(store, job)
    if state_of(job) == CAPTCHA_REQUIRED and job.get("status") == "Held":
        set_status(store, job_id, "Manual", manual_at=now_iso(), manual_note="Human verification required (CAPTCHA). Open the application and complete it.")


def note_auth(store, job_id: str) -> None:
    """The site wants a login before the form. A headless server cannot hold the owner's logged-in session, so the
    application is saved for them (resume, answers, link) and the job moves to Manual; nothing is retried automatically."""
    job = store.get_job(job_id)
    if not job:
        return
    transition(store, job, MANUAL_REVIEW_REQUIRED, "Login required before the form. The agent never sees or stores your password, so the saved application waits for you.",
               recovery_since=now_iso())
    set_status(store, job_id, "Manual", manual_at=now_iso(), manual_note="Login required. Open the application, log in yourself and submit; the resume and answers are saved.")


# --- evidence ---------------------------------------------------------------------------------------------------------
def company_name(job: dict) -> str:
    return re.sub(r"\s+", " ", _SUFFIX.sub("", str(job.get("company") or ""))).strip()


def _words(s: str) -> str:
    return " " + re.sub(r"[^a-z0-9]+", " ", str(s).lower()).strip() + " "


def title_tokens(title: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9+#]+", str(title).lower()) if len(w) > 2 and w not in _STOP}


def local_evidence(job: dict) -> dict:
    """What the apply run itself recorded: never a confirmation on its own, but it shapes the next step."""
    return {"last_reason": job.get("last_reason"), "submit_clicked": submit_clicked(job), "attempts": job.get("attempts", 0),
            "has_screenshot": bool(job.get("shot_key") or job.get("screenshot")), "answers_recorded": len(job.get("qa") or []),
            "resume": bool(job.get("resume_key") or job.get("resume_pdf")), "email_confirmation": bool(job.get("confirmed_at")),
            "application_id": job.get("application_id")}


def find_confirmation(job: dict, fetch: Callable[[str, int], list[dict]], siblings: int = 0, since: datetime | None = None, others: list[dict] | None = None) -> dict | None:
    """Search mail for the receipt of THIS application.

    `fetch(company, after_epoch)` returns [{id, sender, subject, snippet, ts(epoch seconds)}] from every folder.
    A message counts only if it is a real receipt (not a security-code email), names the company as whole words,
    carries a date (`ts`) after the submit click (an undated message is refused: it cannot be placed in the window), and either names the job title
    or the company has no other application in the same window (`siblings == 0`). A company-strength hit must also name the employer in the sender or
    the subject (confirmation.names_employer), not only somewhere in the body."""
    from .gmail_sync import classify
    name, since_dt = company_name(job), since or datetime.now(UTC) - timedelta(days=2)
    if len(_words(name).strip()) < 3:
        return None
    after = int((since_dt - timedelta(minutes=10)).timestamp())
    want = title_tokens(job.get("title") or "")
    best = None
    for m in fetch(name, after):
        try:
            ts = float(m.get("ts") or 0)
        except (TypeError, ValueError):
            ts = 0.0
        if ts <= 0 or ts < after:                                 # undated (missing, zero, unreadable) or older than the click: never a receipt
            continue
        hay = _words(f"{m.get('sender', '')} {m.get('subject', '')} {m.get('snippet', '')}")
        if _words(name) not in hay:
            continue
        kind = classify(m.get("subject", ""), m.get("snippet", ""))
        if kind is None:                                          # a code email, a newsletter, an unrelated mention
            continue
        got = want & set(_words(f"{m.get('subject', '')} {m.get('snippet', '')}").split())
        strength = "title" if want and len(got) >= max(1, len(want) // 2) else "company"
        if strength == "company" and siblings:
            continue                                              # cannot tell which of several applications this receipt is
        if strength == "company" and (kind != "received" or confirmation.names_another_job(job, others or [], f"{m.get('subject', '')} {m.get('snippet', '')}")):
            continue                                              # only a plain receipt can confirm on the company alone, and never one that names a different role
        if strength == "company" and not confirmation.names_employer(job, str(m.get("sender", "")), str(m.get("subject", ""))):
            continue                                              # on the company alone, the employer must be the sender or named in the subject
        hit = {"email_id": m.get("id"), "subject": str(m.get("subject", ""))[:140], "sender": str(m.get("sender", ""))[:80],
               "kind": kind, "strength": strength, "at": datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")}
        if best is None or (strength == "title" and best["strength"] != "title"):
            best = hit
    return best


def gmail_fetcher(svc, applicant: str | None = None) -> Callable[[str, int], list[dict]]:
    """Real Gmail search over ALL folders (inbox, archive, the Jobs label, spam, trash).
    Only mail whose To header lists the applicant's address (`applicant`, default the configured applicant email) is returned."""
    from .gmail_sync import _retry
    if applicant is None:
        from .config import load_config
        applicant = load_config().applicant_email

    def fetch(company: str, after: int) -> list[dict]:
        q = f'in:anywhere after:{after} "{company}"'
        ids = _retry(lambda: svc.users().messages().list(userId="me", q=q, maxResults=25).execute()).get("messages", [])
        out = []
        for m in ids:
            meta = _retry(lambda: svc.users().messages().get(userId="me", id=m["id"], format="metadata",
                                                             metadataHeaders=["From", "To", "Subject"]).execute())
            h = {x["name"].lower(): x["value"] for x in meta["payload"].get("headers", [])}
            if not confirmation.addressed_to(h.get("to", ""), applicant):
                continue                                          # sent to someone else: never this applicant's receipt
            out.append({"id": m["id"], "sender": h.get("from", ""), "to": h.get("to", ""), "subject": h.get("subject", ""),
                        "snippet": meta.get("snippet", ""), "ts": int(meta.get("internalDate", "0")) / 1000})
        return out
    return fetch


# --- one job ----------------------------------------------------------------------------------------------------------
def _siblings(jobs: list[dict], job: dict, since: datetime) -> int:
    key = _words(company_name(job))
    return sum(1 for o in jobs if o["id"] != job["id"] and _words(company_name(o)) == key
               and o.get("status") in ("Held", "Manual", "Applied") and abs((submitted_at_cached(o) - since).total_seconds()) < 86400)


def submitted_at_cached(job: dict) -> datetime:
    return _parse(job.get("recovery_since")) or _parse(job.get("attempt_at")) or _parse(job.get("updated_at")) or datetime.now(UTC)


def confirm(store, job: dict, hit: dict) -> dict:
    """Reliable evidence found: the job becomes Applied. Evidence is saved on the job."""
    ev = {"confirmation": hit, "confirmed_at": now_iso()}
    job = transition(store, job, SUBMISSION_CONFIRMED, f"Confirmation email found: '{hit['subject']}' ({hit['strength']} match).", recovery_resolved_at=now_iso(), **ev)
    if job.get("status") in ("Held", "Manual", "Not applied"):
        job = set_status(store, job["id"], "Applied", applied_at=job.get("applied_at") or job.get("recovery_since") or now_iso(), mode="auto",
                         last_email=hit["subject"][:120], hold=None)
    return job


def reconcile_one(store, job: dict, fetch: Callable, jobs: list[dict] | None = None, now: datetime | None = None) -> str:
    """Check one uncertain application against Gmail and saved evidence. Returns the resulting state.
    An application on the owner's unresolved list is never changed here (no state move, duplicate close, status or evidence); see `unresolved`."""
    from . import unresolved
    if unresolved.is_unresolved(job):
        return state_of(job) or "none"
    now = now or datetime.now(UTC)
    job = ensure_state(store, job)
    st = state_of(job)
    if st in FINAL or st is None:
        return st or "none"
    since = submitted_at_cached(job)
    prior = dedupe.find_duplicate(store, job)
    if prior and prior["id"] != job["id"]:
        transition(store, job, DUPLICATE_DETECTED, f"Same position already applied: {prior.get('company')} {prior.get('title')}. Not retried.",
                   duplicate_of=prior["id"], recovery_resolved_at=now_iso())
        set_status(store, job["id"], "Skipped", skip_reasons=[f"duplicate of {prior.get('company')} {prior.get('title')} (recovery check)"])
        return DUPLICATE_DETECTED
    elapsed = (now - since).total_seconds() / 60
    due = sum(1 for m in LADDER_MIN if m <= elapsed)
    hit = find_confirmation(job, fetch, _siblings(jobs or store.list_jobs(["Held", "Manual", "Applied"]), job, since), since, store.list_jobs())
    if hit:
        confirm(store, job, hit)
        return SUBMISSION_CONFIRMED
    rung = min(len(LADDER_MIN), max(due, int(job.get("recon_rung") or 0) + 1))
    nxt = _iso(since + timedelta(minutes=LADDER_MIN[rung])) if rung < len(LADDER_MIN) else None
    note = f"Checked Gmail (all folders) at +{int(elapsed)} min: no confirmation yet."
    if st == CAPTCHA_REQUIRED:
        # Past the ladder there is no next rung, and a missing time meant "due on every pass": every 15 minutes, for ever, each pass a Gmail search
        # and a log line per application. Keep watching for a late receipt, but slowly.
        nxt = nxt or _iso(now + timedelta(minutes=SLOW_RECHECK_MIN))
        transition(store, job, CAPTCHA_REQUIRED, note + " Needs the human check completed.", recon_rung=rung, next_check_at=nxt)
        return CAPTCHA_REQUIRED
    if rung >= len(LADDER_MIN):
        transition(store, job, MANUAL_REVIEW_REQUIRED, note + " 24 hours passed; kept for manual review, not assumed failed, not retried.",
                   recon_rung=rung, next_check_at=None)
        if job.get("status") == "Held":
            set_status(store, job["id"], "Manual", manual_at=now_iso(), manual_note="No confirmation after 24 hours. Check the employer's portal or email, then apply by hand if needed.")
        return MANUAL_REVIEW_REQUIRED
    transition(store, job, SUBMISSION_UNCONFIRMED, note, recon_rung=rung, next_check_at=nxt)
    return SUBMISSION_UNCONFIRMED


def is_due(job: dict, now: datetime) -> bool:
    nxt = _parse(job.get("next_check_at"))
    return nxt is None or nxt <= now


def run(store, cfg=None, fetch: Callable | None = None, now: datetime | None = None, force: bool = False) -> dict:
    """Reconcile every uncertain application that is due. Safe to run every few minutes; idempotent.
    The owner's unresolved list (2026-11-23) is left alone: it is counted as seen, never written; `unresolved.evidence_search` reads mail for it."""
    from . import unresolved
    now = now or datetime.now(UTC)
    jobs = store.list_jobs(["Held", "Manual"])
    out = {"seen": 0, "confirmed": 0, "duplicates": 0, "manual_review": 0, "captcha": 0, "unconfirmed": 0, "checked": 0, "skipped": "", "unresolved_left_alone": 0}
    for j in jobs:
        if not j.get("recovery_state") and initial_state(j) and not unresolved.is_unresolved(j):
            ensure_state(store, j)
    jobs = store.list_jobs(["Held", "Manual"])
    out["unresolved_left_alone"] = sum(1 for j in jobs if unresolved.is_unresolved(j))
    def wanted(j: dict) -> bool:
        if unresolved.is_unresolved(j):
            return False
        st = state_of(j)
        if not st or st in FINAL or not submit_clicked(j):          # nothing was submitted, or it is already settled
            return False
        if st == MANUAL_REVIEW_REQUIRED:                            # the 24-hour ladder is finished: only a manual re-check
            return force
        return force or is_due(j, now)

    todo = [j for j in jobs if wanted(j)]
    out["seen"] = sum(1 for j in jobs if state_of(j))
    if todo and fetch is None:
        from . import gmail_sync, mail_health
        if hasattr(cfg, "applicant_email") and not str(cfg.applicant_email or "").strip():      # a real Config always carries the field
            st = gmail_sync._status(gmail_sync.GMAIL_NO_APPLICANT_EMAIL)       # no address to match receipts against: nothing is searched
            svc = None
        else:
            svc, st = gmail_sync.load_service(cfg) if cfg else (None, gmail_sync._status(gmail_sync.GMAIL_NOT_CONFIGURED))
        if svc is None:
            code, line = mail_health.skip_message(st, "nothing checked")
            out["skipped"], out["gmail_code"] = line, code
            store.add_event(None, "agent", agent=AGENT, text=f"Reconciliation skipped: {line}", gmail_code=code)
            return out
        fetch = gmail_fetcher(svc, cfg.applicant_email)
    all_jobs = store.list_jobs(["Held", "Manual", "Applied"])
    for j in todo:
        res = reconcile_one(store, j, fetch, all_jobs, now)
        out["checked"] += 1
        out[{SUBMISSION_CONFIRMED: "confirmed", DUPLICATE_DETECTED: "duplicates", MANUAL_REVIEW_REQUIRED: "manual_review",
             CAPTCHA_REQUIRED: "captcha", SUBMISSION_UNCONFIRMED: "unconfirmed"}.get(res, "unconfirmed")] += 1
    if out["checked"] or out["seen"]:
        store.add_event(None, "agent", agent=AGENT,
                        text=f"Reconciliation: checked {out['checked']} uncertain applications; {out['confirmed']} confirmed by email, "
                             f"{out['duplicates']} duplicates, {out['unconfirmed']} still unconfirmed, {out['captcha']} waiting on a human check, "
                             f"{out['manual_review']} sent to manual review.")
    return out


# --- human verification handoff -----------------------------------------------------------------------------------------
def handoff(store, job_id: str) -> dict:
    """Everything the owner needs to finish a CAPTCHA application in their own browser, without starting over.
    A live browser cannot be kept open on a headless server, so the saved package is the preserved state."""
    job = store.get_job(job_id)
    if not job:
        raise KeyError(job_id)
    job = ensure_state(store, job)
    if state_of(job) in (CAPTCHA_REQUIRED, SUBMISSION_UNCONFIRMED, MANUAL_REVIEW_REQUIRED):
        job = transition(store, job, HUMAN_VERIFICATION_IN_PROGRESS, "Owner opened the application to complete the human check.")
    answers = [{"question": q.get("label") or q.get("question"), "answer": q.get("value") or q.get("answer"), "source": q.get("source")}
               for q in (job.get("qa") or []) if q.get("label") or q.get("question")]
    warn = ("Submit was already clicked once, so the employer may already have this application. Look for a confirmation email "
            "or an 'already applied' message BEFORE submitting again." if submit_clicked(job) else "")
    return {"job_id": job_id, "company": job.get("company"), "title": job.get("title"), "url": job.get("apply_url") or job.get("url"),
            "state": state_of(job), "warning": warn, "resume": f"/files/resume/{job_id}" if job.get("resume_key") or job.get("resume_pdf") else None,
            "cover": f"/files/cover/{job_id}" if job.get("cover_key") or job.get("cover_pdf") else None,
            "screenshot": f"/files/shot/{job_id}" if job.get("shot_key") or job.get("screenshot") else None, "answers": answers,
            "hold": job.get("hold"),
            "steps": (["Open the application link.", "Log in (or create the account) yourself. The agent never sees or stores your password.",
                       "Upload the saved resume, answer the questions listed here, submit, then press 'I completed it'."]
                      if (job.get("hold") or {}).get("code") == "AUTH_REQUIRED" else
                      ["Open the application link and complete the human check yourself.", "Upload the saved resume if the form is empty.",
                       "Submit, then press 'I completed it'; the agent then looks for the confirmation email."])}


def owner_not_submitted(store, job_id: str) -> dict:
    """The owner looked in their inbox and the employer's portal and it is not there. Their word is recorded; nothing is retried and nothing is sent.
    The job waits in the manual queue for them to apply by hand, and a confirmation that arrives later is still recorded as evidence."""
    job = store.get_job(job_id)
    if not job:
        raise KeyError(job_id)
    job = ensure_state(store, job)
    st = state_of(job)
    stamp = {"outcome": "not_submitted", "at": now_iso()}
    transition(store, job, st, "Owner checked their inbox and the employer's portal: the application was not submitted. Not retried.", owner_checked=stamp)
    if job.get("status") == "Held":
        set_status(store, job_id, "Manual", manual_at=now_iso(), manual_note="Owner checked: not submitted. Apply by hand if you still want this role.")
    return {"job_id": job_id, "owner_checked": stamp, "status": store.get_job(job_id).get("status")}


def complete_verification(store, job_id: str, fetch: Callable | None = None) -> dict:
    """The owner says they completed the check and submitted. Their word moves the job to Applied; email evidence is added when it arrives."""
    job = store.get_job(job_id)
    if not job:
        raise KeyError(job_id)
    job = ensure_state(store, job)
    job = transition(store, job, VERIFICATION_COMPLETED, "Owner completed the human check and submitted (owner-reported; email confirmation still searched).",
                     recovery_resolved_at=now_iso(), human_attested=True, hold=None)
    set_status(store, job_id, "Applied", applied_at=now_iso(), mode="manual")
    if fetch:
        # as unresolved.evidence_search: from the recorded submit, with siblings and the other roles; no recorded submit: the last day
        since = _parse(job.get("recovery_since")) or _parse(job.get("attempt_at")) or datetime.now(UTC) - timedelta(days=1)
        pool = store.list_jobs(["Held", "Manual", "Applied", "Skipped"])
        hit = find_confirmation(job, fetch, _siblings(pool, job, since), since, [o for o in pool if o.get("id") != job.get("id")])
        if hit:
            update_job(store, job_id, confirmation=hit, confirmed_at=now_iso())
            return {"status": "Applied", "confirmation": hit}
    return {"status": "Applied", "confirmation": None}


# --- retry safety -------------------------------------------------------------------------------------------------------
def retry_check(store, job: dict, fetch: Callable | None = None) -> tuple[bool, list[str]]:
    """May this application be tried again? Only when every safeguard passes AND the owner asked for it."""
    from . import capability, legit
    why: list[str] = []
    low = str(job.get("last_reason") or "").lower()
    if low.startswith(("captcha challenge", "captcha present")):
        why.append("a CAPTCHA will block the bot again: finish it by hand")
    if not (job.get("resume_key") or job.get("resume_pdf")):
        why.append("no tailored resume is saved")
    if not job.get("company") or not job.get("title"):
        why.append("employer or position is missing")
    prior = dedupe.find_duplicate(store, job)
    if prior and prior["id"] != job["id"]:
        why.append(f"same position already applied: {prior.get('company')} {prior.get('title')}")
    if job.get("confirmed_at") or job.get("confirmation"):
        why.append("a confirmation already exists")
    try:
        if legit.is_closed(job):
            why.append("the posting looks closed")
    except Exception:  # noqa: BLE001 - an unreadable posting is not proof either way
        pass
    try:
        if capability.assess(job).get("verdict") == "cannot":
            why.append("the capability check says this role is outside what the owner can do")
    except Exception:  # noqa: BLE001
        pass
    if fetch:
        hit = find_confirmation(job, fetch, 0, submitted_at_cached(job))
        if hit:
            why.append(f"a confirmation email exists: '{hit['subject']}'")
    return (not why), why


def approve_retry(store, job_id: str, fetch: Callable | None = None) -> dict:
    """Owner-approved retry of an uncertain application. Re-queues it only if every safeguard passes."""
    job = store.get_job(job_id)
    if not job:
        raise KeyError(job_id)
    ok, why = retry_check(store, job, fetch)
    if not ok:
        transition(store, job, MANUAL_REVIEW_REQUIRED, "Retry refused: " + "; ".join(why)[:240])
        return {"ok": False, "reasons": why}
    transition(store, job, RETRY_READY, "Owner approved a retry; every safety check passed. QA runs again before any submit.")
    set_status(store, job_id, "Not applied", owner=True, attempts=0, recovery_approved_retry=True)
    return {"ok": True, "reasons": []}


# --- dashboard view ---------------------------------------------------------------------------------------------------------
def next_action(job: dict) -> str:
    st = state_of(job)
    h = job.get("hold") or {}
    if h.get("who") == "you" and st in (MANUAL_REVIEW_REQUIRED, CAPTCHA_REQUIRED, HUMAN_VERIFICATION_IN_PROGRESS) and not submit_clicked(job):
        return h.get("next_action") or "Review"
    return {CAPTCHA_REQUIRED: "Open the application and complete the human check yourself",
            HUMAN_VERIFICATION_IN_PROGRESS: "Finish the form, submit, then press 'I completed it'",
            SUBMISSION_UNCONFIRMED: "Wait: the agent re-checks Gmail at 15 min, 1 hour and 24 hours",
            RECONCILIATION_IN_PROGRESS: "Wait: a check is running",
            MANUAL_REVIEW_REQUIRED: "Look in the employer portal or your email; apply by hand only if it truly is not there",
            RETRY_READY: "Queued for another try after QA", DUPLICATE_DETECTED: "None: the same position is already applied",
            SUBMISSION_CONFIRMED: "None: confirmed", VERIFICATION_COMPLETED: "None: you completed it"}.get(st, "Review")


def row(job: dict) -> dict:
    return {"id": job["id"], "company": job.get("company"), "title": job.get("title"), "url": job.get("apply_url") or job.get("url"),
            "state": state_of(job), "status": job.get("status"), "failure": job.get("last_reason"),
            "last_verified_action": job.get("last_verified_action"), "next_action": next_action(job), "next_check_at": job.get("next_check_at"),
            "submit_clicked": submit_clicked(job), "log": (job.get("recovery_log") or [])[-5:]}


def summary(store) -> dict:
    jobs = [j for j in store.list_jobs() if j.get("recovery_state") or (j.get("status") in ("Held", "Manual") and initial_state(j))]
    groups = {"captcha": [], "awaiting": [], "recovered": [], "manual_review": [], "duplicates": []}
    spans = []
    for j in jobs:
        st = state_of(j)
        key = {CAPTCHA_REQUIRED: "captcha", HUMAN_VERIFICATION_IN_PROGRESS: "captcha", SUBMISSION_UNCONFIRMED: "awaiting",
               RECONCILIATION_IN_PROGRESS: "awaiting", SUBMISSION_CONFIRMED: "recovered", VERIFICATION_COMPLETED: "recovered",
               RETRY_READY: "awaiting", MANUAL_REVIEW_REQUIRED: "manual_review", DUPLICATE_DETECTED: "duplicates"}.get(st, "manual_review")
        groups[key].append(row(j))
        a, b = _parse(j.get("recovery_since")), _parse(j.get("recovery_resolved_at"))
        if key == "recovered" and a and b and b >= a:
            spans.append((b - a).total_seconds() / 3600)
    total, rec = len(jobs), len(groups["recovered"])
    return {"total": total, "counts": {k: len(v) for k, v in groups.items()}, "groups": groups,
            "success_rate": round(100 * rec / total, 1) if total else None,
            "avg_recovery_hours": round(sum(spans) / len(spans), 1) if spans else None}
