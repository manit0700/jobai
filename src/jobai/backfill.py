"""Phase 15: evidence backfill. An application marked Applied without any recorded evidence may in fact have a receipt in the mailbox that was never
attached to it (the match ran before the rules were stricter, or the mail arrived out of order). This finds those receipts and attaches them.

Rules, all inherited from `reconcile.find_confirmation`: the message must be a real receipt (not a security-code email), name the company as whole words,
arrive after the submit click, and name the job title, or the company must have no other application in the same window. On top of that, one receipt is
never attached to two jobs: if two jobs would claim the same message the case is reported as ambiguous and neither gets it.

It attaches evidence only. It never changes a status, a date or a mode, never marks anything Applied that was not, and never submits. `plan` reads;
`apply` writes the planned evidence and nothing else."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone

from . import confirmation, reconcile, unresolved
from .store import now_iso, update_job


def candidates(store) -> list[dict]:
    """Applied by the system with no evidence at all (the same list the Control page shows). The owner's own manual entries are not candidates, and
    neither is the owner's unresolved list (2026-11-23): those records are never written; `unresolved.evidence_search` reports mail for them."""
    ids = {u["id"] for u in confirmation.unverified_applied(store)}
    return [j for j in store.list_jobs() if j["id"] in ids and not unresolved.is_unresolved(j)]


def plan(store, fetch, now: datetime | None = None) -> dict:
    """Search the mailbox for each candidate's receipt. Writes nothing."""
    now = now or datetime.now(timezone.utc)
    jobs = store.list_jobs()
    found, none = [], []
    for j in candidates(store):
        since = reconcile.submitted_at(store, j)
        hit = reconcile.find_confirmation(j, fetch, reconcile._siblings(jobs, j, since), since, jobs)
        row = {"id": j["id"], "company": j.get("company"), "title": j.get("title"), "applied_at": j.get("applied_at")}
        (found if hit else none).append({**row, "hit": hit} if hit else row)
    claims: dict[str, list[str]] = defaultdict(list)
    for f in found:
        claims[str(f["hit"].get("email_id"))].append(f["id"])
    shared = {m for m, who in claims.items() if len(who) > 1}
    attach = [f for f in found if str(f["hit"].get("email_id")) not in shared]
    ambiguous = [{**f, "also_claimed_by": [i for i in claims[str(f["hit"].get("email_id"))] if i != f["id"]]}
                 for f in found if str(f["hit"].get("email_id")) in shared]
    return {"candidates": len(found) + len(none), "attach": attach, "ambiguous": ambiguous, "none": none, "generated_at": now.isoformat(timespec="seconds")}


def apply(store, planned: dict) -> dict:
    """Attach the planned evidence. Status, applied date and mode are left exactly as they are."""
    done = []
    for f in planned["attach"]:
        job = store.get_job(f["id"])
        if not job or confirmation.has_evidence(job) or unresolved.is_unresolved(job):   # changed since the plan, or on the owner's unresolved list: leave it
            continue
        update_job(store, f["id"], confirmation=f["hit"], confirmed_at=f["hit"].get("at") or now_iso())
        store.add_event(f["id"], "evidence_backfill", company=job.get("company"), title=job.get("title"), subject=f["hit"].get("subject"),
                        strength=f["hit"].get("strength"))
        done.append(f["id"])
    return {"attached": done, "left_ambiguous": len(planned["ambiguous"]), "no_receipt": len(planned["none"])}
