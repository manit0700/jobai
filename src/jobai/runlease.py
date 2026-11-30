"""Run lease: at most one apply execution applies at a time.

Why: every apply run computes its room under the daily cap, the pilot's total and the budget from what is already recorded. Two executions that
overlap (two Cloud Run job executions, or a local run against the same store while a cloud run is going) each see the same room, so together they
could exceed the cap, the pilot total or the zero-uncertain limit before either records an outcome. The per-job submit claim stops two attempts on
the SAME job; the lease stops two RUNS.

The lease is one setting (`run_lease`) written atomically (store.transact_setting: BEGIN IMMEDIATE on SQLite, a transaction on Firestore):
  holder       who holds it: the Cloud Run execution id (CLOUD_RUN_EXECUTION), so the parallel tasks of ONE execution share it, or a fresh local id
  tasks        the task indexes of that execution that are still running; the lease is gone when the last one releases
  acquired_at, renewed_at, expires_at
  - acquire: refused while another holder's lease is unexpired (an audit event and a warning alert are recorded; the run applies nothing);
  - renew:   extends expires_at; it fails once another holder has taken the lease (ours had expired), and the run then stops before the next click;
  - release: only by its holder, and only its own task;
  - expiry:  a lease whose expires_at has passed (a run that was killed and never released) is free; the next acquire takes it over and says so."""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

from .alerts import alert

KEY = "run_lease"
TTL_MIN = 90      # renewed before every job's preparation and before every click, so a live run never comes near it; a killed run blocks at most this long


def holder_id() -> str:
    """The Cloud Run execution (shared by its parallel tasks), else a fresh id for this local run."""
    ex = os.getenv("CLOUD_RUN_EXECUTION", "").strip()
    return f"cloud:{ex}" if ex else f"local:{uuid.uuid4().hex[:12]}"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(d: datetime) -> str:
    return d.isoformat(timespec="seconds")


def _parse(ts) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def live(rec, now: datetime | None = None) -> bool:
    """True when rec is a lease that still binds. A record with no holder or an unreadable expiry is treated as expired (it cannot be renewed by
    anyone, so keeping it would block every run forever; the per-job claims still guard each job)."""
    if not isinstance(rec, dict) or not rec.get("holder"):
        return False
    exp = _parse(rec.get("expires_at"))
    return exp is not None and (now or _now()) < exp


def current(store, now: datetime | None = None) -> dict | None:
    """The lease in force right now, or None."""
    rec = store.get_setting(KEY, None)
    return rec if live(rec, now) else None


class Lease:
    def __init__(self, store, holder: str | None = None, task: str | None = None, ttl_min: int = TTL_MIN, clock=_now):
        self.store, self.holder, self.ttl, self.clock = store, holder or holder_id(), timedelta(minutes=ttl_min), clock
        self.task = str(task if task is not None else os.getenv("CLOUD_RUN_TASK_INDEX", "0"))
        self.held, self.refused, self.other = False, "", None

    def _rec(self, now: datetime, tasks, acquired_at: str | None = None) -> dict:
        return {"holder": self.holder, "tasks": sorted({str(t) for t in tasks}), "acquired_at": acquired_at or _iso(now),
                "renewed_at": _iso(now), "expires_at": _iso(now + self.ttl)}

    def acquire(self) -> bool:
        """Take the lease, or join it when this execution already holds it. False (and nothing applied) while another holder's lease is live."""
        seen: dict = {}

        def fn(cur):
            now = self.clock()
            seen.clear()
            if live(cur, now) and cur["holder"] != self.holder:
                seen["other"] = cur
                return False, cur
            if live(cur, now):                                           # another task of this execution holds it: join
                return True, self._rec(now, set(cur.get("tasks") or []) | {self.task}, cur.get("acquired_at"))
            if isinstance(cur, dict) and cur.get("holder"):
                seen["stale"] = cur
            return True, self._rec(now, {self.task})

        ok, rec = self.store.transact_setting(KEY, fn)
        if not ok:
            other = seen.get("other") or rec or {}
            self.other = other
            self.refused = f"another apply run holds the run lease ({other.get('holder')}, until {other.get('expires_at')}); this run applies nothing"
            self.store.add_event(None, "run_lease_refused", holder=self.holder, task=self.task, held_by=other.get("holder"),
                                 expires_at=other.get("expires_at"))
            alert(self.store, "warning", "RUN_LEASE_HELD", self.refused)
            return False
        if stale := seen.get("stale"):
            self.store.add_event(None, "run_lease_expired", holder=stale.get("holder"), expired_at=stale.get("expires_at"), taken_by=self.holder)
        self.held = True
        self.store.add_event(None, "run_lease_acquired", holder=self.holder, task=self.task, expires_at=rec.get("expires_at"))
        return True

    def renew(self) -> bool:
        """Extend the lease. False once it is no longer ours (another holder took it after ours expired, or it was released); the run must stop."""
        if not self.held:
            return False

        def fn(cur):
            if not isinstance(cur, dict) or cur.get("holder") != self.holder:
                return False, cur
            return True, self._rec(self.clock(), set(cur.get("tasks") or []) | {self.task}, cur.get("acquired_at"))

        ok, cur = self.store.transact_setting(KEY, fn)
        if not ok:
            self.held = False
            self.store.add_event(None, "run_lease_lost", holder=self.holder, task=self.task, held_by=(cur or {}).get("holder"))
        return ok

    def release(self) -> bool:
        """Give back this task's share; the lease is cleared when no task of the execution remains. Only the holder can release. Never raises."""
        if not self.held:
            return False

        def fn(cur):
            if not isinstance(cur, dict) or cur.get("holder") != self.holder:
                return False, cur
            left = set(cur.get("tasks") or []) - {self.task}
            return True, ({**cur, "tasks": sorted(left)} if left else None)

        try:
            ok, _ = self.store.transact_setting(KEY, fn)
        except Exception as e:  # noqa: BLE001 - an unreleased lease simply expires
            try:
                self.store.add_event(None, "run_lease_release_failed", holder=self.holder, error=str(e)[:160])
            except Exception:  # noqa: BLE001
                pass
            return False
        self.held = False
        if ok:
            self.store.add_event(None, "run_lease_released", holder=self.holder, task=self.task)
        return ok


# ---------------------------------------------------------------- owner tools (CLI only: `jobai lease show|clear`; never wired to the dashboard)

FIELDS = ("holder", "tasks", "acquired_at", "renewed_at", "expires_at")
FORCE_WARNING = ("WARNING: this lease has not expired, so the run that holds it may still be applying. Clearing it makes that run stop before its next "
                 "claim (its renew fails), but an attempt that already holds a submit claim finishes and is recorded; check the run before starting another.")


def view(store, now: datetime | None = None) -> dict | None:
    """Read-only summary of the lease record (holder, tasks, acquired/renewed/expires, expired flag), or None when there is no lease record.
    A record that no longer binds (expired, or unreadable) is still shown, flagged expired, so a killed run's leftover is visible."""
    rec = store.get_setting(KEY, None)
    if not isinstance(rec, dict) or not rec:
        return None
    return {**{k: rec.get(k) for k in FIELDS}, "expired": not live(rec, now)}


def clear(store, by: str, reason: str, force: bool = False, now: datetime | None = None) -> dict:
    """The owner clears the run lease. Only an expired lease is cleared, unless force=True (then the result carries FORCE_WARNING).
    Requires who (by) and why (reason). Every clear and every refusal writes an audit event with by, reason and the previous holder."""
    by, reason = (by or "").strip()[:120], (reason or "").strip()[:200]
    if not by or not reason:
        return {"ok": False, "refused": "both --by and --reason are required", "previous": view(store, now)}
    seen: dict = {}

    def fn(cur):
        seen.clear()
        if not isinstance(cur, dict) or not cur:
            return False, cur
        seen["prev"], seen["live"] = cur, live(cur, now)
        if seen["live"] and not force:
            return False, cur
        seen["cleared"] = True
        return True, None

    store.transact_setting(KEY, fn)
    prev = seen.get("prev")                                              # what was there before (the transaction returns what it wrote)
    prev_view = {**{k: prev.get(k) for k in FIELDS}, "expired": not seen.get("live")} if isinstance(prev, dict) and prev else None
    if prev_view is None:
        return {"ok": True, "cleared": False, "note": "there is no run lease to clear", "previous": None}
    if not seen.get("cleared"):
        store.add_event(None, "run_lease_clear_refused", by=by, reason=reason, previous_holder=prev_view["holder"], expires_at=prev_view["expires_at"],
                        why="lease is live and --force was not given")
        return {"ok": False, "cleared": False, "previous": prev_view,
                "refused": f"the lease held by {prev_view['holder']} has not expired (until {prev_view['expires_at']}); pass --force to clear it anyway"}
    forced = bool(seen.get("live"))
    store.add_event(None, "run_lease_cleared", by=by, reason=reason, previous_holder=prev_view["holder"], previous_tasks=prev_view["tasks"],
                    expires_at=prev_view["expires_at"], was_live=forced, forced=bool(force))
    if forced:
        alert(store, "warning", "RUN_LEASE_FORCE_CLEARED", f"{by} force-cleared a live run lease held by {prev_view['holder']}: {reason}")
    return {"ok": True, "cleared": True, "forced": forced, "previous": prev_view, **({"warning": FORCE_WARNING} if forced else {})}
