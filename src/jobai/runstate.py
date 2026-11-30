"""Persistent run state: ACTIVE or PAUSED, kept in the database so it survives a closed laptop, a closed dashboard and a restarted job.

The existing `paused` setting stays the single switch every worker already obeys (pipeline, LinkedIn run, budget stop). This module wraps it so that
Resume and Pause are recorded, explained and safe:

  ACTIVE    scheduled discovery, sync, reconcile, learning AND the apply jobs run. The apply jobs still obey every existing rule: approval policy, QA,
            duplicate protection, the daily cap, the budget stop. Resume changes none of those and never raises a cap.
  PAUSING   paused, but an attempt that already holds a submit claim is still finishing. It is left alone: the claim protocol resolves it (a finished
            attempt records its outcome; a dead one becomes an uncertain submission checked against Gmail, never retried).
  PAUSED    no new submission starts. Discovery, sync, reconcile and learning continue; nothing already collected is lost.

Durable scheduling is Cloud Scheduler triggering finite jobs (daily, apply, sync, reconcile), not a loop. This module only decides what those jobs may do."""
from __future__ import annotations

from . import budget, runlease
from .store import now_iso

KEY = "run_state"
ACTIVE, PAUSING, PAUSED = "ACTIVE", "PAUSING", "PAUSED"

# what the scheduled jobs do whatever the state (documentation that a test pins; the jobs themselves read `paused` and the budget)
ALWAYS = ("sync", "source", "dedupe", "sponsor", "strategist", "recovery", "reconcile", "followup", "prep", "audit", "optimize", "learn")


def in_flight(store) -> list[str]:
    """Jobs whose submit attempt holds a claim right now."""
    return [j["id"] for j in store.list_jobs() if j.get("submit_claim")]


def budget_stopped(store) -> bool:
    return bool((store.get_setting(budget.KEY, {}) or {}).get("stopped"))


def get(store) -> dict:
    paused = bool(store.get_setting("paused", False))
    rec = store.get_setting(KEY, {}) or {}
    flying = in_flight(store)
    mode = ACTIVE if not paused else (PAUSING if flying else PAUSED)
    return {"mode": mode, "paused": paused, "since": rec.get("since"), "by": rec.get("by"), "reason": rec.get("reason"), "in_flight": len(flying),
            "budget_stopped": budget_stopped(store), "recorded_mode": rec.get("mode"),
            "drift": bool(rec.get("mode")) and (rec.get("mode") == ACTIVE) == paused,       # the record disagrees with the switch: the switch wins
            "lease": lease_view(store)}


def lease_view(store) -> dict | None:
    """The run lease, read-only: holder, expires_at and whether it has expired (None when no apply run holds or left one). Clearing it is CLI-only."""
    try:
        v = runlease.view(store)
    except Exception as e:  # noqa: BLE001 - the state summary must not fail because the lease could not be read
        return {"error": type(e).__name__}
    return v and {k: v[k] for k in ("holder", "tasks", "renewed_at", "expires_at", "expired")}


def submissions_allowed(store) -> bool:
    return not store.get_setting("paused", False) and budget.can_spend(store)


def learning_allowed(store) -> bool:
    """Always. Analysing outcomes that were already collected never submits anything, so it runs paused or active."""
    return True


def allowed_work(store) -> dict:
    """What the scheduled jobs may do right now."""
    return {"always": list(ALWAYS), "apply": submissions_allowed(store), "state": get(store)["mode"]}


def resume(store, by: str = "owner", reason: str = "") -> dict:
    """Persist ACTIVE. Refuses while the budget stop is in force (that stop is the backstop and only a deliberate budget decision lifts it)."""
    if budget_stopped(store):
        store.add_event(None, "run_resume_refused", by=by, why="budget stop in force")
        return {"ok": False, "refused": "the budget stop is in force; it is not lifted by Resume", **get(store)}
    store.set_setting("paused", False)
    store.set_setting(KEY, {"mode": ACTIVE, "since": now_iso(), "by": by, "reason": reason[:200]})
    store.add_event(None, "run_resume", by=by, reason=reason[:200])
    return {"ok": True, **get(store)}


def pause(store, by: str = "owner", reason: str = "") -> dict:
    """Stop starting new submissions. In-flight attempts are not touched; every record, the audit trail and the learning history stay as they are."""
    store.set_setting("paused", True)
    store.set_setting(KEY, {"mode": PAUSED, "since": now_iso(), "by": by, "reason": reason[:200]})
    store.add_event(None, "run_pause", by=by, reason=reason[:200], in_flight=len(in_flight(store)))
    return {"ok": True, **get(store)}
