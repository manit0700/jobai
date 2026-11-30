"""Possible reposts: the owner decides (see dedupe.check).

The same company and a near-identical title under a different requisition id, within dedupe.REPOST_DAYS of an application that was sent,
may have been sent, or is on the owner's unresolved list, is held with code POSSIBLE_REPOST: never applied to, never skipped on a guess.
The owner approves it through the existing paths: the dashboard's Approve on the hold (released at once by hold_release.release;
release_approved_reposts at the next apply run catches any approval that could not be released then) or `python -m jobai.cli repost-approve --id=<id> --by='...'` (approve_repost). Approval lifts only the possible-repost rule for
the named earlier application(s); the same requisition id or posting URL still blocks, and so does every other earlier application."""
from __future__ import annotations

from . import dedupe, formdiag as fd
from .store import APPLY_ELIGIBLE, now_iso, set_status, update_job


def hold_repost(store, job: dict, verdict: dict) -> dict:
    """Hold a possible repost for the owner. Nothing is applied and nothing is skipped."""
    other = verdict["job"]
    reason = (f"possible repost of {other.get('company')} {other.get('title')} ({other.get('status')}, job {other.get('id')}): "
              f"{verdict['reason']}")[:300]
    return set_status(store, job["id"], "Held", last_code=fd.POSSIBLE_REPOST, last_reason=reason, hold=fd.hold_card(fd.POSSIBLE_REPOST, reason),
                      repost_of=other.get("id"), repost_from=job.get("status"), repost_held_at=now_iso())


def approve_repost(store, job_id: str, by: str, anchors=None) -> dict:
    """The owner's decision: apply to this posting as well as the earlier application(s) it resembles. Only the possible-repost rule is
    lifted for those anchors; the same requisition id or posting URL still blocks, and so does any other earlier application."""
    if not job_id or not str(by or "").strip():
        raise ValueError("job_id and who approved it are required")
    j = store.get_job(job_id)
    if j is None:
        raise KeyError(job_id)
    new = {str(a) for a in (anchors or [j.get("repost_of")]) if a}
    if not new:
        raise ValueError("no possible-repost anchor is recorded on this job; name the earlier application")
    rec = {"anchors": sorted(dedupe.repost_cleared(j) | new), "by": str(by).strip()[:200], "at": now_iso()}
    update_job(store, job_id, repost_cleared=rec)
    store.add_event(job_id, "repost_approved", by=rec["by"], anchors=rec["anchors"], company=j.get("company"), title=j.get("title"))
    return rec


def _owner_approved_hold(store, j: dict) -> bool:
    """The dashboard's Approve on THIS possible-repost hold: the approved flag plus an owner_approved event for the code, after the hold."""
    if not j.get("approved") or (j.get("hold") or {}).get("code") != fd.POSSIBLE_REPOST:
        return False
    since = str(j.get("repost_held_at") or "")
    return any(e.get("kind") == "owner_approved" and e.get("hold_code") == fd.POSSIBLE_REPOST and str(e.get("ts") or "") >= since
               for e in store.list_events(50, j["id"]))


def release_approved_reposts(store) -> int:
    """Possible-repost holds the owner approved on the dashboard go back to the status they were held from, with the approval recorded.
    The ordinary transition guards still apply; an application on the owner's unresolved list is never moved."""
    from . import unresolved
    n = 0
    for j in store.list_jobs("Held"):
        if unresolved.is_unresolved(j) or not _owner_approved_hold(store, j):
            continue
        try:
            approve_repost(store, j["id"], by="owner: dashboard Approve on the possible-repost hold")
        except ValueError:                              # no earlier application recorded on the hold: it stays held for the owner
            continue
        back = j.get("repost_from") if j.get("repost_from") in APPLY_ELIGIBLE else "Not applied"
        if set_status(store, j["id"], back, hold=None, last_code=None, last_reason=None).get("status") == back:
            n += 1
    return n
