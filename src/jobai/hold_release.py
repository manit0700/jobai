"""The owner's Approve on a POSSIBLE_REPOST or WRITING_POLICY hold releases it at once instead of at the next apply run.

Releasing only moves the job back to the status it may be applied from (through store.set_status as an ordinary, non-owner move, so the
store's refusal rules still apply on top of the checks here). It never submits anything: the job waits for a future apply run, which still
runs the capability, immigration, duplicate, pilot, paused, cap and QA checks as for any other job.

Never released: a job whose submission may exist (Submit pressed, unconfirmed or under recovery), one holding a submit claim, one on the
owner's unresolved list, anything already sent, and a move the shared lifecycle (audit.ALLOWED) does not allow."""
from __future__ import annotations

from . import audit, formdiag as fd, reconcile, unresolved, writing_policy
from .store import APPLY_ELIGIBLE, SUBMITTED_STATUSES, _UNCERTAIN_STATES, set_status

RELEASABLE = (fd.POSSIBLE_REPOST, fd.WRITING_POLICY)
BY = {fd.POSSIBLE_REPOST: "owner: dashboard Approve on the possible-repost hold", fd.WRITING_POLICY: "owner: dashboard Approve on the writing-policy hold"}
# The lifecycle stage a released job re-enters at: it was picked as eligible before it was held, and every check runs again when it is next picked.
_REENTRY = {"Not applied": "ELIGIBLE", "Resume Ready": "TAILORED", "Ready to Submit": "READY"}

PLAIN = {
    fd.POSSIBLE_REPOST: ("This looks like the same job as one you already applied to (or may have applied to): same company, nearly the same "
                         "title, a different requisition id, within 60 days. Nothing was sent. Approve if you want to apply to this posting "
                         "as well; the job goes straight back to the queue and is applied to on a later run. The same requisition id or "
                         "posting link still blocks."),
    fd.WRITING_POLICY: ("The form requires a cover letter, and your writing policy does not let the system write one for you, so nothing was "
                        "sent. To release it, first approve a writing policy that sets cover letters to auto; then Approve puts the job back "
                        "in the queue for a later run."),
}


def code_of(job: dict) -> str | None:
    return (job.get("hold") or {}).get("code") or job.get("last_code")


def target(job: dict) -> str:
    if code_of(job) == fd.POSSIBLE_REPOST and job.get("repost_from") in APPLY_ELIGIBLE:
        return job["repost_from"]
    return "Not applied"


def refusal(store, job: dict) -> str | None:
    """Why this hold cannot be released now, or None."""
    code = code_of(job)
    if code not in RELEASABLE:
        return f"Approve releases only {', '.join(RELEASABLE)} holds here"
    status = job.get("status")
    if status in SUBMITTED_STATUSES or status == "Withdrawn":
        return f"already sent ('{status}'): a submitted application never goes back to the queue"
    if status != "Held":
        return f"not held (status '{status}')"
    if job.get("submit_claim"):
        return "an attempt holds a submit claim; recovery must judge it first"
    if job.get("last_code") == fd.SUBMIT_UNCONFIRMED or job.get("recovery_state") in _UNCERTAIN_STATES or reconcile.submission_may_exist(job):
        return "Submit may already have been pressed for this job and the outcome is not confirmed"
    if unresolved.is_unresolved(job):
        return "on your unresolved list: it is never moved automatically"
    if code == fd.POSSIBLE_REPOST and not job.get("repost_of"):
        return "no earlier application is recorded on this hold; approve it with repost-approve and name the earlier application"
    if code == fd.WRITING_POLICY and not writing_policy.category_is_auto(store, "cover_letter"):
        return "your writing policy still holds cover letters; approve a policy with cover letters on auto first"
    to = target(job)
    if not audit.transition_ok(audit.state_of(job)["state"], _REENTRY[to]):
        return f"the lifecycle does not allow {audit.state_of(job)['state']} -> {_REENTRY[to]}"
    return None


def describe(store, job: dict) -> dict | None:
    """For readiness: what Approve would do for this hold, in plain words. None when the job is not held for one of these codes."""
    code = code_of(job)
    if job.get("status") != "Held" or code not in RELEASABLE:
        return None
    why = refusal(store, job)
    return {"code": code, "plain": PLAIN[code], "approve_releases": why is None, "release_to": None if why else target(job), "why_not": why}


def release(store, job_id: str) -> dict:
    """Release one approved hold now. {"released": bool, "code", "to", "why_not", "status"}; nothing changes when refused."""
    j = store.get_job(job_id) or {}
    code = code_of(j)
    if why := refusal(store, j):
        return {"released": False, "code": code, "to": None, "why_not": why, "status": j.get("status")}
    to = target(j)
    extra = {}
    if code == fd.POSSIBLE_REPOST:
        from . import repost
        repost.approve_repost(store, job_id, by=BY[code])          # lifts only the possible-repost rule for the recorded earlier application
    else:
        extra = {"attempts": 0, "policy_retried": True}            # the same one retry requeue_unanswered gives once the policy allows it
    cur = set_status(store, job_id, to, hold=None, last_code=None, last_reason=None, **extra)       # not an owner move: the store's refusals apply
    ok = cur.get("status") == to
    if ok:
        store.add_event(job_id, "hold_released", by=BY[code], hold_code=code, to=to, company=j.get("company"), title=j.get("title"))
    return {"released": ok, "code": code, "to": to if ok else None, "why_not": None if ok else "the store refused the move", "status": cur.get("status")}
