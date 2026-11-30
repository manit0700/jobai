"""One explicit application state per job, derived from the fields that today carry it between them: `status`, `last_code` / `last_reason`,
`recovery_state`, `submit_claim`, `verification_session`, the confirmation evidence (`confirmation`, `confirmed_at`), the hold card, the owner's
marks (`owner_checked`, `human_attested`, `mode == "manual"`) and the owner's unresolved list (`unresolved`).

`derive(job)` is pure: it reads the record (and the unresolved list file) and writes nothing. It returns
    {"state": one of STATES, "reasons": [plain sentences, each naming the field it came from], "blocking": bool}
`blocking` is True when the record waits on someone or something before it may move on (the owner, evidence, or an attempt in flight), so no
automatic job should act on it. Terminal and filtered-out records are not blocking: nothing is waiting.

Precedence, safety first (the first rule that matches decides):
  1. UNRESOLVED   on the owner's unresolved list and not resolved by them. Outranks everything, whatever the status or stored evidence says.
  2. UNCERTAIN    a submission may exist without a record here: Submit was pressed (`last_reason`), `last_code` is SUBMIT_UNCONFIRMED, or recovery
                  is still looking (`recovery_state` SUBMISSION_UNCONFIRMED / RECONCILIATION_IN_PROGRESS). Outranks every status, Applied included.
                  It is settled only by evidence or the owner: recovery SUBMISSION_CONFIRMED or VERIFICATION_COMPLETED, `human_attested`,
                  `owner_checked` with an outcome, a submitted status carrying a receipt or the owner's manual mark, or an employer reply status.
                  A RETRY_READY or DUPLICATE_DETECTED record stays uncertain: neither says whether this attempt went in.
  3. SUBMITTING   an attempt claim (`submit_claim`) on a job not yet in a submitted status.
  4. OFFER > INTERVIEW (OA, phone screen, interviewing) > CLOSED (rejected, ghosted, withdrawn) > APPLIED_CONFIRMED > APPLIED_UNCONFIRMED.
                  APPLIED_CONFIRMED needs the existing confirmation evidence fields: `confirmed_at`, or a `confirmation` record (a receipt email
                  match, or the employer's confirmation page with the form gone). The owner's own mark, `human_attested` or a post-submit QA guess
                  alone is APPLIED_UNCONFIRMED.
  5. VERIFICATION a pre-submit job stopped at a human check or login (hold code, `recovery_state` CAPTCHA_REQUIRED / HUMAN_VERIFICATION_IN_PROGRESS,
                  or an open / owner-step `verification_session`).
  6. HELD         any other Held or Manual job: the owner decides.
  7. FILTERED     Skipped, or a stored capability verdict of "cannot".
  8. READY (Ready to Submit, approved or auto-submit on) > FORM_PREPARED (Ready to Submit: a dry run filled the form)
     > ANSWERS_PREPARED (Resume Ready: resume and answers prepared) > QUALIFIED (Not applied with a description) > DISCOVERED."""
from __future__ import annotations

from . import formdiag as fd, reconcile, unresolved
from .store import INTERVIEW_STATUSES as _COUNTED_INTERVIEWS, SUBMITTED_STATUSES

DISCOVERED = "Discovered"
FILTERED_OUT = "Filtered out"
QUALIFIED = "Qualified"
ANSWERS_PREPARED = "Answers prepared"
FORM_PREPARED = "Form prepared"
HELD = "Held (owner decision)"
VERIFICATION_REQUIRED = "Verification required"
READY = "Ready to submit"
SUBMITTING = "Submitting (claimed)"
UNCERTAIN = "Submission uncertain"
APPLIED_UNCONFIRMED = "Applied (unconfirmed)"
APPLIED_CONFIRMED = "Applied (confirmed by receipt)"
UNRESOLVED = "Unresolved (historical)"
CLOSED = "Rejected/Closed"
INTERVIEW = "Interview"
OFFER = "Offer"
STATES = (DISCOVERED, FILTERED_OUT, QUALIFIED, ANSWERS_PREPARED, FORM_PREPARED, HELD, VERIFICATION_REQUIRED, READY, SUBMITTING, UNCERTAIN,
          APPLIED_UNCONFIRMED, APPLIED_CONFIRMED, UNRESOLVED, CLOSED, INTERVIEW, OFFER)
BLOCKING = {UNRESOLVED, UNCERTAIN, SUBMITTING, VERIFICATION_REQUIRED, HELD}

PRE_SUBMIT = {"Not applied", "Resume Ready", "Ready to Submit", "Held", "Manual"}
REPLY_STATUSES = {"OA / Assessment", "Phone Screen", "Interviewing", "Offer", "Rejected", "Position Closed"}   # the employer answered: the application exists
# Statuses whose derived state is Interview: the counted interviews (store.INTERVIEW_STATUSES) except an Offer, which is its own state, plus an
# online assessment, an active employer step before any interview. Counts of interviews use store.INTERVIEW_STATUSES, not this set.
INTERVIEW_STATE_STATUSES = (_COUNTED_INTERVIEWS - {"Offer"}) | {"OA / Assessment"}
CLOSED_STATUSES = {"Rejected", "Position Closed", "Ghosted", "Withdrawn"}
_SETTLED_RECOVERY = {reconcile.SUBMISSION_CONFIRMED, reconcile.VERIFICATION_COMPLETED}
_LOOKING = {reconcile.SUBMISSION_UNCONFIRMED, reconcile.RECONCILIATION_IN_PROGRESS}
_VERIFY_CODES = {fd.AUTH_REQUIRED, fd.BOT_PROTECTION, fd.CAPTCHA_PRESENT, fd.EMAIL_CODE_REQUIRED, fd.HUMAN_VERIFICATION_REQUIRED}
_VERIFY_RECOVERY = {reconcile.CAPTCHA_REQUIRED, reconcile.HUMAN_VERIFICATION_IN_PROGRESS}
_OPEN_SESSION = {"open", "owner_step"}


def receipt(job: dict) -> str | None:
    """The recorded confirmation evidence, described, or None. Only the existing evidence fields count; a submit click, the owner's word or a
    post-submit QA guess never does."""
    if job.get("confirmed_at"):
        return f"a receipt was recorded at {job['confirmed_at']} (confirmed_at)"
    c = job.get("confirmation")
    if isinstance(c, dict) and c:
        if c.get("kind") == "page":
            return "the employer's confirmation page, with the form gone (confirmation)" if c.get("form_gone") else None
        return f"a receipt email: '{str(c.get('subject') or c.get('kind') or 'recorded')[:80]}' (confirmation)"
    return None


def _owner_word(job: dict) -> bool:
    return job.get("mode") == "manual" or bool(job.get("human_attested"))


def _uncertain_markers(job: dict) -> list[str]:
    why = []
    if reconcile.submit_clicked(job):
        why.append(f"Submit was pressed: '{str(job.get('last_reason'))[:80]}' (last_reason)")
    if job.get("last_code") == fd.SUBMIT_UNCONFIRMED:
        why.append("no confirmation was seen after the attempt (last_code SUBMIT_UNCONFIRMED)")
    if job.get("recovery_state") in _LOOKING:
        why.append(f"recovery is still looking for a confirmation (recovery_state {job['recovery_state']})")
    if (job.get("owner_checked") or {}).get("outcome") == "not_submitted":
        return []                                         # the owner looked: not submitted (reconcile.submission_may_exist agrees)
    return why


def _settled(job: dict) -> str | None:
    """What settles an uncertain submission, or None."""
    st, status = job.get("recovery_state"), job.get("status")
    if st in _SETTLED_RECOVERY:
        return f"recovery settled it ({st})"
    if job.get("human_attested"):
        return "the owner said they completed it (human_attested)"
    if (job.get("owner_checked") or {}).get("outcome"):
        return f"the owner checked: {job['owner_checked']['outcome']} (owner_checked)"
    if status in REPLY_STATUSES:
        return f"the employer replied (status {status})"
    if status in SUBMITTED_STATUSES and (receipt(job) or _owner_word(job)):
        return "a submitted status with recorded evidence"
    return None


def _out(state: str, reasons: list[str]) -> dict:
    return {"state": state, "reasons": reasons, "blocking": state in BLOCKING}


def _verification(job: dict) -> list[str]:
    why = []
    code = (job.get("hold") or {}).get("code") or job.get("last_code")
    if code in _VERIFY_CODES:
        why.append(f"stopped at a human check or login ({code})")
    if job.get("recovery_state") in _VERIFY_RECOVERY:
        why.append(f"waiting on the human check (recovery_state {job['recovery_state']})")
    s = job.get("verification_session") or {}
    if isinstance(s, dict) and s.get("state") in _OPEN_SESSION:
        why.append(f"a {s.get('kind') or 'verification'} step is {s['state'].replace('_', ' ')} (verification_session)")
    return why


def derive(job: dict, auto_submit: bool = False) -> dict:
    """Map one job record to exactly one state in STATES (see the module docstring for the precedence). Pure: nothing is written.
    `auto_submit` is the configured switch: with it on, a Ready to Submit job is submitted without a per-job approval."""
    job = job or {}
    status = job.get("status") or "Not applied"
    if unresolved.is_unresolved(job):
        return _out(UNRESOLVED, [f"on the owner's unresolved list ({unresolved.kind_of(job)}); only the owner resolves it",
                                 f"stored status '{status}' is not trusted until then"])
    markers = _uncertain_markers(job)
    if markers and not (settled := _settled(job)):
        extra = [f"recovery_state {job['recovery_state']}: not proof either way"] if job.get("recovery_state") in (reconcile.RETRY_READY, reconcile.DUPLICATE_DETECTED) else []
        return _out(UNCERTAIN, markers + extra + ["never retried automatically; checked against Gmail or by the owner"])
    reasons = [f"earlier uncertainty settled: {settled}"] if markers else []
    if job.get("submit_claim") and status not in SUBMITTED_STATUSES and status != "Withdrawn":
        return _out(SUBMITTING, reasons + [f"an attempt holds a claim since {(job['submit_claim'] or {}).get('at')} (submit_claim)"])
    if job.get("submit_claim"):
        reasons.append("a leftover attempt claim on a submitted job (submit_claim)")
    if status == "Offer":
        return _out(OFFER, reasons + ["status Offer"])
    if status in INTERVIEW_STATE_STATUSES:
        return _out(INTERVIEW, reasons + [f"status {status}"])
    if status in CLOSED_STATUSES:
        return _out(CLOSED, reasons + [{"Rejected": "the employer rejected it", "Ghosted": "no reply after the follow-up window",
                                        "Position Closed": "the employer closed the position (not a rejection)",
                                        "Withdrawn": "the application was withdrawn"}[status] + f" (status {status})"])
    if status == "Applied":
        if r := receipt(job):
            return _out(APPLIED_CONFIRMED, reasons + [r])
        own = ["the owner's own mark, not a receipt (mode manual / human_attested)"] if _owner_word(job) else []
        qa = (job.get("qa_post") or {}).get("verified")
        return _out(APPLIED_UNCONFIRMED, reasons + own + ([f"post-submit check says '{qa}' (qa_post), not a receipt"] if qa else [])
                    + ["no receipt recorded (confirmation / confirmed_at)"])
    if status in PRE_SUBMIT and (v := _verification(job)):
        return _out(VERIFICATION_REQUIRED, reasons + v)
    if status in ("Held", "Manual"):
        h = job.get("hold") or {}
        why = h.get("title") or job.get("last_reason") or job.get("manual_note") or "no reason recorded"
        return _out(HELD, reasons + [f"status {status}: {str(why)[:120]}" + (f" ({h['code']})" if h.get("code") else "")])
    cap = job.get("capability") or {}
    if status == "Skipped" or (status == "Not applied" and isinstance(cap, dict) and cap.get("verdict") == "cannot"):
        sr = job.get("skip_reasons") or cap.get("cannot") or []
        return _out(FILTERED_OUT, reasons + [f"filtered out: {str(sr[0])[:120]}" if sr else f"status {status}"])
    if status == "Ready to Submit":
        if job.get("approved") or auto_submit:
            return _out(READY, reasons + ["a dry run filled the form, and " + ("the owner approved it (approved)" if job.get("approved") else "auto-submit is on")])
        return _out(FORM_PREPARED, reasons + ["a dry run filled the form; waiting for approval or auto-submit"])
    if status == "Resume Ready":
        return _out(ANSWERS_PREPARED, reasons + ["the tailored resume and answers are prepared (status Resume Ready)"])
    if status == "Not applied":
        if job.get("has_jd") or job.get("description"):
            return _out(QUALIFIED, reasons + ["the description is in and nothing filtered it out"])
        return _out(DISCOVERED, reasons + ["found; no description yet"])
    return _out(DISCOVERED, reasons + [f"unknown status {status!r}"])


def state_counts(store, auto_submit: bool = False) -> dict:
    """Read-only: how many jobs are in each state (every state listed, zeros included), how many are blocking, and the total."""
    counts = {s: 0 for s in STATES}
    blocking = 0
    jobs = store.list_jobs()
    for j in jobs:
        d = derive(j, auto_submit)
        counts[d["state"]] += 1
        blocking += d["blocking"]
    return {"counts": counts, "blocking": blocking, "total": len(jobs)}
