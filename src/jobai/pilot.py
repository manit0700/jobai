"""Controlled pilot: a small, enforced trial after Resume. OFF unless the owner starts it, and while on it narrows what the apply run may do and stops the run by itself when something goes wrong.

While a pilot is active:
  * only the allowed ATS platforms are tried (for example Greenhouse, the one platform with confirmed submissions);
  * the daily cap is the pilot cap (never above the normal cap);
  * the run pauses itself, with the reason recorded, when any trip condition is met: an uncertain submission, a duplicate, an application with no evidence, an immigration answer the verified
    facts do not support, an error rate above the limit, or the pilot's own total is reached.
Nothing here raises a cap, enables a platform or changes the pause rules for any other time. The owner starts and ends the pilot; a trip only pauses, it never retries anything."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from . import confirmation, formdiag as fd, profile as _profile, reconcile, runstate
from .store import SUBMITTED_STATUSES, now_iso

KEY = "pilot"
HUMANS = ("owner", "dashboard", "cli")
UNRESOLVED_FILE = _profile.data_file("pilot_unresolved")      # the profile folder's copy, else the bundled data/ one
DEFAULTS = {"active": False, "allowed_ats": ["greenhouse"], "daily_cap": 3, "total_limit": 10, "max_uncertain": 0, "max_failed_share": 0.5}


def unresolved() -> dict:
    """Owner-approved list (2026-11-23) of earlier applications whose outcome is unconfirmed: submitted with no confirmation, or marked Applied on weak evidence. Read-only data, never written back to a record."""
    try:
        d = json.loads(UNRESOLVED_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"uncertain": [], "weak_evidence": [], "rule": ""}
    return {"uncertain": list(d.get("uncertain") or []), "weak_evidence": list(d.get("weak_evidence") or []), "rule": d.get("rule", "")}


def unresolved_ids() -> set:
    u = unresolved()
    return set(u["uncertain"]) | set(u["weak_evidence"])


def get(store) -> dict:
    return {**DEFAULTS, **(store.get_setting(KEY, {}) or {})}


MAX_DAILY_CAP, MAX_TOTAL_LIMIT = 10, 50


def _ats_list(v) -> list[str]:
    """A non-empty list of known ATS names (a bare string is refused: it would be split into letters)."""
    from .sourcing import ACCOUNT_ATS, AUTO_ATS, MANUAL_ATS
    if not isinstance(v, (list, tuple)) or not v or not all(isinstance(a, str) and a.strip() for a in v):
        raise ValueError("allowed_ats must be a non-empty list of ATS names")
    out = [a.strip().lower() for a in v]
    manual = sorted(set(out) & MANUAL_ATS)
    if manual:
        raise ValueError(f"manual-only ATS (bot protection; the owner applies by hand): {manual}")
    unknown = sorted(set(out) - AUTO_ATS - ACCOUNT_ATS)
    if unknown:
        raise ValueError(f"unknown ATS: {unknown}")
    return list(dict.fromkeys(out))


def _bounded_int(v, name: str, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= hi:
        raise ValueError(f"{name} must be a whole number from 1 to {hi}")
    return v


def start(store, by: str, allowed_ats=None, daily_cap: int | None = None, total_limit: int | None = None) -> dict:
    if by not in HUMANS:
        raise PermissionError("only the owner starts a pilot")
    p = {**DEFAULTS, "active": True, "started_at": now_iso(), "started_by": by, "tripped": None}
    if allowed_ats is not None:
        p["allowed_ats"] = _ats_list(allowed_ats)
    if daily_cap is not None:
        p["daily_cap"] = _bounded_int(daily_cap, "daily_cap", MAX_DAILY_CAP)
    if total_limit is not None:
        p["total_limit"] = _bounded_int(total_limit, "total_limit", MAX_TOTAL_LIMIT)
    store.set_setting(KEY, p)
    store.add_event(None, "pilot_started", by=by, allowed_ats=p["allowed_ats"], daily_cap=p["daily_cap"], total_limit=p["total_limit"])
    return p


def stop(store, by: str, note: str = "") -> dict:
    if by not in HUMANS:
        raise PermissionError("only the owner ends a pilot")
    p = {**get(store), "active": False, "ended_at": now_iso(), "ended_by": by, "note": note[:200]}
    store.set_setting(KEY, p)
    store.add_event(None, "pilot_stopped", by=by, note=note[:200])
    return p


def active(store) -> bool:
    return bool(get(store)["active"])


def effective_cap(store, normal_cap: int) -> int:
    """The daily cap in force: the pilot's while a pilot is active, never above the normal cap."""
    p = get(store)
    return min(normal_cap, p["daily_cap"]) if p["active"] else normal_cap


def allows(store, job: dict) -> bool:
    p = get(store)
    return (not p["active"]) or str(job.get("ats") or "").lower() in p["allowed_ats"]


def pilot_jobs(store) -> list[dict]:
    p = get(store)
    t = p.get("started_at")
    skip = unresolved_ids()                                   # never counted as pilot results, in either direction
    return [j for j in store.list_jobs() if j.get("id") not in skip and t and (j.get("attempt_at") or j.get("applied_at") or "") >= t and (j.get("status") in SUBMITTED_STATUSES or reconcile.submission_may_exist(j) or j.get("attempts"))]


def report(store, today=None) -> dict:
    """What the pilot has produced, for the owner: per application the resume attached, the immigration answers and whether any needed a person, the evidence, and the problems."""
    p = get(store)
    jobs = pilot_jobs(store)
    sent = [j for j in jobs if j.get("status") in SUBMITTED_STATUSES]
    uncertain = [j for j in jobs if reconcile.submission_may_exist(j) and j.get("status") not in SUBMITTED_STATUSES]
    no_evidence = [j for j in sent if not confirmation.has_evidence(j)]
    failed = [j for j in jobs if j.get("status") in ("Held", "Manual") and j not in uncertain]
    seen, dups = {}, []
    for j in sent + uncertain:
        k = ((j.get("company") or "").lower(), (j.get("title") or "").lower())
        if k in seen:
            dups.append([seen[k], j["id"]])
        seen[k] = j["id"]
    answers = []
    for j in jobs:
        for r in j.get("qa") or []:
            a = r.get("auth")
            if a:
                answers.append({"job_id": j["id"], "question": r.get("question", "")[:100], "state": a.get("state"), "answer": r.get("answer"), "policy": a.get("policy_id")})
    unapproved = [x for x in answers if x["state"] != "AUTO_ANSWER_APPROVED"]
    u = unresolved()
    prior = {"count": len(u["uncertain"]) + len(u["weak_evidence"]), "uncertain": len(u["uncertain"]), "weak_evidence": len(u["weak_evidence"]), "status": "unresolved",
             "note": "excluded from confirmed-success counts and pilot metrics; still block duplicates; no retry, resubmit, withdraw or edit"}
    return {"unresolved_prior": prior, "active": p["active"], "started_at": p.get("started_at"), "tripped": p.get("tripped"), "attempted": len(jobs), "submitted_with_record": len(sent), "uncertain": len(uncertain),
            "without_evidence": len(no_evidence), "duplicates": dups, "stalled": len(failed), "resume_attached": sum(1 for j in jobs if j.get("resume_key") or j.get("resume_pdf")),
            "immigration_answers": len(answers), "immigration_answers_not_auto_approved": len(unapproved), "limits": {k: p[k] for k in ("allowed_ats", "daily_cap", "total_limit", "max_uncertain")}}


def trip_reason(store) -> str | None:
    """The first trip condition that is true, or None. Pure: it only reads."""
    p = get(store)
    if not p["active"]:
        return None
    r = report(store)
    if r["uncertain"] > p["max_uncertain"]:
        return f"{r['uncertain']} uncertain submission(s) during the pilot"
    if r["duplicates"]:
        return "a duplicate application was recorded during the pilot"
    if r["without_evidence"]:
        return f"{r['without_evidence']} submitted application(s) without recorded evidence"
    if r["immigration_answers_not_auto_approved"]:
        return "an immigration answer was filled without the engine's approval"
    if r["attempted"] and r["stalled"] / r["attempted"] > p["max_failed_share"] and r["attempted"] >= 4:
        return f"too many stopped attempts ({r['stalled']} of {r['attempted']})"
    if r["submitted_with_record"] >= p["total_limit"]:
        return f"the pilot's total of {p['total_limit']} applications is reached"
    return None


def check_and_trip(store) -> str | None:
    """Called between applications. If a trip condition holds, pause (never retry, never undo) and record why."""
    why = trip_reason(store)
    if why:
        p = {**get(store), "tripped": {"at": now_iso(), "why": why}}
        store.set_setting(KEY, p)
        runstate.pause(store, by="pilot-guard", reason=why)
        store.add_event(None, "pilot_tripped", why=why)
    return why


NO_LIMIT = 10 ** 9                                            # what remaining() returns when no pilot is active: the pilot sets no total then


def used(store) -> int:
    """Pilot applications that use up the pilot's total: every one submitted with a record, and every one whose submission may exist (uncertain).
    An uncertain one is counted because it may be at the employer; leaving it out would let the pilot go past its total."""
    r = report(store)
    return int(r["submitted_with_record"]) + int(r["uncertain"])


def remaining(store) -> int:
    """How many more applications the active pilot allows in total (never below 0). NO_LIMIT while no pilot is active."""
    p = get(store)
    if not p["active"]:
        return NO_LIMIT
    return max(0, int(p["total_limit"]) - used(store))


def daily_room(store, normal_cap: int, used_today: int) -> int:
    """Applications still allowed today under the pilot: the smaller of the pilot's daily room and its remaining total."""
    return max(0, min(effective_cap(store, normal_cap) - int(used_today), remaining(store)))
