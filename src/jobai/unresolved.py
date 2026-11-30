"""Earlier applications whose outcome is unresolved (owner decision 2026-11-23; the list is `data/pilot_unresolved.json`, shared with `pilot`).

26 records where Submit was pressed and nothing confirmed the result, and 4 marked Applied on email evidence that is not a receipt for the role.
Until the owner resolves one of them:
  * it never counts as a confirmed submission (confirmed-success counts, outcome metrics, learning cohorts, the pilot);
  * it stays an anchor for duplicate and prior-application checks, so a matching posting is blocked;
  * no automatic job changes it: no retry, resubmit, withdraw, status move, evidence stamp, follow-up draft or duplicate close.
Reading, reporting and duplicate matching stay on. Only the owner resolves a record, through the existing owner paths: `reconcile.owner_not_submitted`
(sets `owner_checked`) or `reconcile.complete_verification` ("I completed it", sets `human_attested`). This module adds no write path of its own."""
from __future__ import annotations

import json
from functools import lru_cache
from typing import Callable

from . import profile as _profile

FILE = _profile.data_file("pilot_unresolved")           # the profile folder's copy, else the bundled data/ one


@lru_cache(maxsize=1)
def _load() -> tuple[frozenset, frozenset]:
    try:
        d = json.loads(FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return frozenset(), frozenset()
    return frozenset(d.get("uncertain") or []), frozenset(d.get("weak_evidence") or [])


def ids() -> frozenset:
    u, w = _load()
    return u | w


def kind_of(job: dict) -> str | None:
    u, w = _load()
    jid = (job or {}).get("id")
    return "uncertain" if jid in u else "weak_evidence" if jid in w else None


def listed(job: dict) -> bool:
    return bool(job) and job.get("id") in ids()


def resolved(job: dict) -> bool:
    """The owner has recorded what happened: checked and found it not submitted (or submitted), or completed it themselves."""
    return bool((job.get("owner_checked") or {}).get("outcome")) or bool(job.get("human_attested"))


def is_unresolved(job: dict) -> bool:
    return listed(job) and not resolved(job)


def report(jobs: list[dict]) -> list[dict]:
    """One row per listed record, as it is now. Pure read."""
    by_id = {j.get("id"): j for j in jobs}
    out = []
    for jid in sorted(ids()):
        j = by_id.get(jid) or {"id": jid}
        out.append({"id": jid, "kind": kind_of(j), "company": j.get("company"), "title": j.get("title"), "status": j.get("status"),
                    "recovery_state": j.get("recovery_state"), "resolution": "resolved" if resolved(j) else "unresolved",
                    "owner_checked": (j.get("owner_checked") or {}).get("outcome"), "present": jid in by_id})
    return out


def evidence_search(jobs: list[dict], fetch: Callable[[str, int], list[dict]]) -> list[dict]:
    """Read-only mailbox search for a receipt naming each unresolved application. `fetch` is `reconcile.gmail_fetcher(svc)` or a test double.
    Nothing is written: a hit is reported for the owner to judge, never stamped on the record."""
    from . import reconcile
    pool = [j for j in jobs if j.get("status") in ("Held", "Manual", "Applied", "Skipped")]
    out = []
    for j in jobs:
        if not is_unresolved(j):
            continue
        since = reconcile.submitted_at_cached(j)
        hit = reconcile.find_confirmation(j, fetch, reconcile._siblings(pool, j, since), since, [o for o in pool if o.get("id") != j.get("id")])
        out.append({"id": j["id"], "kind": kind_of(j), "company": j.get("company"), "title": j.get("title"), "searched_from": since.isoformat(timespec="seconds"),
                    "hit": hit})
    return out
