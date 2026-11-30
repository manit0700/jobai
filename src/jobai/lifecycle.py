"""Job lifecycle safety: the attempt claim written BEFORE a submit click, and recovery of claims a crashed run left behind.

Why: the outcome of an attempt is recorded after the whole job ends. A run killed between the submit click and that record would leave the job
'Not applied', and the next run would apply again (a duplicate). A claim is written first ("no claim, no click"); a claim that is still there
later means an attempt began and its outcome was never recorded, so the job becomes an uncertain submission (checked against Gmail, never retried)."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from . import formdiag as fd
from .alerts import alert
from .store import SUBMITTED_STATUSES, now_iso, set_status, update_job

CLAIM_STALE_MIN = 15                                  # a submit attempt takes well under a minute; a claim this old belongs to a run that ended


class Claim:
    """Callable claim for one job. Calling it acquires the claim (False when another attempt holds one, the write cannot be confirmed, the system is
    paused, the run lost its lease, or the job's company or site is now excluded). `refused` says why: paused | lease | excluded | claimed | missing |
    unconfirmed (approval for the local-submit subclass); it stays "" once the claim is acquired.

    Pause protocol. This is the last gate before the Submit click, so it is where Pause is made airtight:
      1. refuse when the persisted `paused` setting is already True;
      2. write the claim, read it back, then read `paused` AGAIN. If Pause landed in between, give the claim back and refuse.
    Pause writes `paused` first and only then looks at claims (runstate.get). Because the claim is written before the second read, either the second read sees
    Pause (this attempt stands down) or Pause's later look sees the claim (the state is PAUSING, not PAUSED). So once PAUSED has been reported, no new attempt can click.
    An attempt whose claim was acquired before Pause is in flight: it finishes and is recorded normally."""

    def __init__(self, store, job_id: str, lease=None):
        self.store, self.job_id, self.token, self.acquired, self.refused = store, job_id, uuid.uuid4().hex, False, ""
        self.lease = lease                                # the run's lease (runlease.Lease); when given, it must still be ours before a claim is taken

    def _lease_lost(self) -> bool:
        """True when this run no longer holds its run lease (another run took it after ours expired). Fails closed on a store error."""
        if self.lease is None:
            return False
        try:
            ok = self.lease.renew()
        except Exception:  # noqa: BLE001 - the lease cannot be confirmed: no click
            ok = False
        if not ok:
            self.refused = "lease"
            self.store.add_event(self.job_id, "submit_claim", ok=False, why="this run no longer holds the run lease")
        return not ok

    def _take(self, **extra) -> bool | None:
        """Write the claim atomically (store.claim_submit sets it only when the job has none), then read it back as a second check: only the token
        that stuck may click. None = refused before or at the write (the refusal is already in the audit trail); False = written but not confirmed."""
        job = self.store.get_job(self.job_id)
        if job is None or job.get("submit_claim"):
            self.refused = "claimed" if job else "missing"
            self.store.add_event(self.job_id, "submit_claim", ok=False, why="another attempt already holds a claim" if job else "no such job")
            return None
        if self._excluded(job):
            return None
        if not self.store.claim_submit(self.job_id, {"token": self.token, "at": now_iso(), **extra}):
            self.refused = "claimed"
            self.store.add_event(self.job_id, "submit_claim", ok=False, why="another attempt claimed this job first")
            return None
        mine = (self.store.get_job(self.job_id) or {}).get("submit_claim", {}).get("token") == self.token
        self.acquired = mine
        if not mine:
            self.refused = "unconfirmed"
        return mine

    def _excluded(self, job: dict) -> bool:
        """The owner's exclusions are read again here, right before the click: a company or site excluded while the run was filling the form is
        never submitted. Fails closed: when the exclusion lists cannot be read, no claim is taken."""
        try:
            from . import exclusions                                 # lazy: exclusions -> improve -> answers would make an import cycle here
            hit = exclusions.job_exclusion(self.store, job)
        except Exception as e:  # noqa: BLE001
            hit = {"why": f"the exclusion lists could not be read ({type(e).__name__})"}
        if not hit:
            return False
        self.refused = "excluded"
        self.store.add_event(self.job_id, "submit_claim", ok=False, why=hit["why"])
        return True

    def _stand_down(self) -> bool:
        self.refused = "paused"
        self.store.add_event(self.job_id, "submit_claim", ok=False, why="paused: no new submission may begin")
        return False

    def __call__(self) -> bool:
        if self.store.get_setting("paused", False):
            return self._stand_down()
        if self._lease_lost():
            return False
        mine = self._take()
        if mine is None:
            return False
        if mine and self.store.get_setting("paused", False):         # Pause landed between the first check and the claim: stand down
            self.release()
            return self._stand_down()
        self.store.add_event(self.job_id, "submit_claim", ok=mine, token=self.token[:8])
        return mine

    def release(self) -> None:
        """Clear the claim once the outcome is recorded. Only the run that acquired it can release it."""
        if not self.acquired:
            return
        try:
            self.store.release_submit(self.job_id, self.token)       # compare-and-clear: a claim with another token is never touched
            self.acquired = False
        except Exception:  # noqa: BLE001 - left in place, the stale-claim recovery handles it
            pass


def _parse(ts):
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def recover_stale_claims(store, now: datetime | None = None, max_age_min: int = CLAIM_STALE_MIN) -> list[str]:
    """Resolve claims whose run ended. A job that already shows a submitted status just loses the claim; any other job becomes an uncertain submission
    (Held, SUBMIT_UNCONFIRMED) and enters the Gmail reconciliation ladder. Returns the job ids that were turned into uncertain submissions."""
    now = now or datetime.now(timezone.utc)
    recovered: list[str] = []
    for j in store.list_jobs():
        claim = j.get("submit_claim")
        if not claim:
            continue
        at = _parse(claim.get("at"))
        if at and now - at < timedelta(minutes=max_age_min):
            continue                                             # may belong to a run that is still going
        if j.get("status") in SUBMITTED_STATUSES:
            update_job(store, j["id"], submit_claim=None)
            continue
        reason = "submit clicked, but no outcome was recorded (the run ended during the attempt); check Gmail before any retry"
        set_status(store, j["id"], "Held", submit_claim=None, last_code=fd.SUBMIT_UNCONFIRMED, last_reason=reason, last_result="held",
                   hold=fd.hold_card(fd.SUBMIT_UNCONFIRMED, "the run ended during the submit attempt"), attempts=int(j.get("attempts") or 0) + 1,
                   attempt_at=claim.get("at") or now_iso())
        store.add_event(j["id"], "claim_recovered", company=j.get("company"), title=j.get("title"), claim_at=claim.get("at"))
        alert(store, "critical", "CLAIM_RECOVERED", "An attempt began and its outcome was never recorded; the job is held as an uncertain submission and will be checked against Gmail.", j)
        try:
            from . import reconcile
            reconcile.note_uncertain(store, j["id"])
        except Exception as e:  # noqa: BLE001 - the Gmail ladder starting late is acceptable; the Held status already blocks a retry
            store.add_event(j["id"], "reconcile_failed", error=str(e)[:160])
        recovered.append(j["id"])
    return recovered
