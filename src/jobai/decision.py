"""Phase 6: one explainable eligibility verdict per job, and what each verdict does to the job.

`eligible`      nothing rules the job out: it stays 'Not applied' and may be picked.
`ineligible`    something rules it out: 'Skipped', with the reasons (quoted from the posting where they come from the posting).
`needs_review`  the wording could go either way (a clearance or citizenship that is only preferred, a request for permanent or unrestricted
                work authorization): 'Held' with code ELIGIBILITY_REVIEW and what to clarify. It is never applied to or discarded on a guess.

The verdict is stored on the job as `eligibility` so the dashboard and the owner can see why."""
from __future__ import annotations

from . import formdiag
from .filters import Eligibility, check_eligibility
from .legit import check_legit
from .store import now_iso, set_status, update_job

REVIEW_CODE = formdiag.ELIGIBILITY_REVIEW


def decide(p: dict, desc: str) -> Eligibility:
    """Eligibility and legitimacy of one posting. A failed legitimacy check is a hard 'ineligible'."""
    e = check_eligibility(p["title"], desc, "New Grad", p.get("sponsorship_hint", ""), p.get("company", ""), p.get("location", ""))
    lg = check_legit(p.get("company", ""), p["title"], p.get("url", ""), desc)
    if not lg.ok:
        reasons = e.reasons if e.state == "ineligible" else []
        e.ok, e.state, e.reasons = False, "ineligible", reasons + lg.reasons
    return e


def record(e: Eligibility) -> dict:
    return {"state": e.state, "reasons": list(e.reasons), "sponsorship": e.sponsorship, "decided_at": now_iso()}


def review_reason(e: Eligibility) -> str:
    return ("needs clarification: " + "; ".join(e.reasons))[:300]


def initial_fields(e: Eligibility) -> dict:
    """Fields for a job being stored for the first time."""
    f = {"status": {"eligible": "Not applied", "needs_review": "Held"}.get(e.state, "Skipped"), "sponsorship": e.sponsorship,
         "cautions": e.cautions, "skip_reasons": e.reasons if e.state == "ineligible" else [], "eligibility": record(e)}
    if e.state == "needs_review":
        f.update(last_code=REVIEW_CODE, last_reason=review_reason(e), hold=formdiag.hold_card(REVIEW_CODE, review_reason(e)))
    return f


def settle(store, job_id: str, e: Eligibility, **fields) -> str:
    """Apply a verdict to a job that is already stored (a description arrived later); extra fields are saved with it. Returns the state."""
    fields["eligibility"] = record(e)
    old = (store.get_job(job_id) or {}).get("hold") or {}
    if old.get("code") == REVIEW_CODE:
        fields["hold"] = None                                    # the question is settled one way or the other; the old card no longer applies
    if e.state == "eligible":
        update_job(store, job_id, **fields)
    elif e.state == "needs_review":
        set_status(store, job_id, "Held", last_code=REVIEW_CODE, last_reason=review_reason(e), hold=formdiag.hold_card(REVIEW_CODE, review_reason(e)), **fields)
    else:
        set_status(store, job_id, "Skipped", skip_reasons=e.reasons, **fields)
    return e.state
