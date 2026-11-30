"""Analytics summary: the application funnel, per-ATS counts, the limits in force and the state counts, from stored data only. Read-only.

Canonical view: `state_model.derive`. Every count here comes from the one state each job is in under state_model's precedence (unresolved >
uncertain > submitting > offer > interview > closed > applied confirmed > applied unconfirmed > verification > held > filtered > ready ...).
`audit.lifecycle_counts` is NOT used for reporting: it maps the raw `status` field onto the transition graph that `store.set_status` checks, so it
ignores the owner's unresolved list and the uncertain-submission markers (`last_reason` Submit clicked, `last_code` SUBMIT_UNCONFIRMED,
`recovery_state`), and it calls an application CONFIRMED only on `confirmed_at`, not on a recorded confirmation email or page. It stays the
transition view; it is not a second source of totals. `strategist.funnel` (the /api/summary funnel) takes its outcome numbers from `funnel_counts`
below, so both endpoints give the same applied / interview / offer / rejected numbers.

Funnel keys (each is a count of job records; `discovered` is the total):
  discovered   every job record stored.
  qualified    records past discovery and filtering: every state except Discovered (no description yet) and Filtered out.
  ready        Ready to Submit right now: states Ready to submit + Form prepared (approval pending). `states` has the split.
  submitted    applications that exist by record: states Applied (confirmed), Applied (unconfirmed), Interview, Offer, and Rejected/Closed with
               status Rejected, Position Closed or Ghosted. Uncertain, unresolved and withdrawn records are not in it.
  confirmed    submitted, with a receipt per `state_model.receipt` (`confirmed_at`, a receipt email, or the employer's confirmation page with the
               form gone). The owner's own mark or a post-submit QA guess is not a receipt. An employer reply proves the application exists but is
               not a receipt either: it shows in interview / offer / rejected.
  unconfirmed  submitted without such a receipt. Always confirmed + unconfirmed == submitted.
  uncertain    a submission may exist with no record: state Submission uncertain, plus Unresolved (the owner's unresolved list, which outranks
               any stored status or evidence). Never counted as submitted or confirmed.
  unresolved   the Unresolved part of `uncertain`.
  submitting   an attempt holds a submit claim right now.
  held         waiting on the owner before submit: states Held (owner decision) + Verification required. A Held record whose Submit may have
               been pressed is uncertain, not held (state_model precedence).
  interview    states Interview (OA / Assessment, Phone Screen, Interviewing) + Offer: reached the interview stage as stored now.
  oa           the OA / Assessment part of `interview` (strategist's `interviews` = interview - oa).
  offer        state Offer.
  rejected     status Rejected (the employer said no). A missing response is NOT a rejection.
  position_closed  status Position Closed (the employer closed or filled the position). Kept apart from rejected: it is not a no to the applicant.
  ghosted      status Ghosted (no reply after the follow-up window). Silence, kept apart from rejected.
  withdrawn    status Withdrawn. Not counted as submitted: the status does not say whether it was sent first.
  filtered_out state Filtered out.

Limits: `daily_cap` is the cap in force (`pilot.effective_cap`), `used_today` is what the cap counts (`pipeline_pick.cap_used_today`: submitted
today plus attempts today whose submission may exist). During a pilot `total_limit` / `used_total` are the pilot's total and `pilot.used`; with
no pilot there is no total limit (null) and `used_total` is submitted + uncertain over all records (every application that exists or may exist).

Errors: a source that fails leaves its section (or field) null with an entry in `errors` naming the section and the source. No number is
estimated, defaulted or carried over to fill the gap."""
from __future__ import annotations

from collections import Counter

from . import pilot, reconcile, state_model as sm
from .pipeline_pick import applied_on, today_ct
from .store import SUBMITTED_STATUSES, now_iso

FUNNEL_KEYS = ("discovered", "qualified", "ready", "submitted", "confirmed", "unconfirmed", "uncertain", "held", "interview", "offer", "rejected",
               "unresolved", "submitting", "oa", "ghosted", "withdrawn", "filtered_out", "position_closed")
ATS_KEYS = ("submitted", "confirmed", "held", "uncertain")
_SUBMITTED_STATES = {sm.APPLIED_CONFIRMED, sm.APPLIED_UNCONFIRMED, sm.INTERVIEW, sm.OFFER}
_NOT_QUALIFIED = {sm.DISCOVERED, sm.FILTERED_OUT}


def buckets(job: dict, state: str) -> list[str]:
    """The funnel keys one job counts in, given its state_model state (see the module docstring)."""
    status = job.get("status") or "Not applied"
    out = ["discovered"]
    if state not in _NOT_QUALIFIED:
        out.append("qualified")
    if state in (sm.READY, sm.FORM_PREPARED):
        out.append("ready")
    if state in _SUBMITTED_STATES or (state == sm.CLOSED and status in SUBMITTED_STATUSES):
        out += ["submitted", "confirmed" if sm.receipt(job) else "unconfirmed"]
    if state in (sm.UNCERTAIN, sm.UNRESOLVED):
        out.append("uncertain")
    if state == sm.UNRESOLVED:
        out.append("unresolved")
    if state == sm.SUBMITTING:
        out.append("submitting")
    if state in (sm.HELD, sm.VERIFICATION_REQUIRED):
        out.append("held")
    if state in (sm.INTERVIEW, sm.OFFER):
        out.append("interview")
    if state == sm.INTERVIEW and status == "OA / Assessment":
        out.append("oa")
    if state == sm.OFFER:
        out.append("offer")
    if state == sm.CLOSED and (k := {"Rejected": "rejected", "Position Closed": "position_closed", "Ghosted": "ghosted",
                                                     "Withdrawn": "withdrawn"}.get(status)):
        out.append(k)
    if state == sm.FILTERED_OUT:
        out.append("filtered_out")
    return out


def _ats(job: dict) -> str:
    return str(job.get("ats") or "unknown").strip().lower() or "unknown"


def _used_today_one(job: dict, day) -> bool:
    """pipeline_pick.cap_used_today for one job: submitted today, or an attempt today whose submission may exist."""
    if job.get("status") in SUBMITTED_STATUSES:
        return applied_on(job, day)
    return reconcile.submission_may_exist(job) and applied_on({"applied_at": job.get("attempt_at")}, day)


def scan(jobs: list[dict], auto_submit: bool = False) -> dict:
    """One pass over the jobs: funnel, per-ATS counts, state_model.state_counts output and today's cap use. Raises nothing for a bad record; a
    record whose state cannot be derived is counted in `failed` (with its id) and the caller must not report the derived sections."""
    funnel = dict.fromkeys(FUNNEL_KEYS, 0)
    by_ats: dict[str, Counter] = {}
    counts = dict.fromkeys(sm.STATES, 0)
    blocking = 0
    failed: list[str] = []
    day, used_today, today_failed = today_ct(), 0, []
    for j in jobs:
        try:
            d = sm.derive(j, auto_submit)
            keys = buckets(j, d["state"])
        except Exception:  # noqa: BLE001 - a record that cannot be read is reported, never guessed
            failed.append(str((j or {}).get("id")))
            continue
        counts[d["state"]] += 1
        blocking += bool(d["blocking"])
        for k in keys:
            funnel[k] += 1
        a = by_ats.setdefault(_ats(j), Counter())
        for k in ATS_KEYS:
            a[k] += k in keys
        try:
            used_today += _used_today_one(j, day)
        except (TypeError, ValueError):
            today_failed.append(str(j.get("id")))
    return {"funnel": funnel, "by_ats": {k: {f: v[f] for f in ATS_KEYS} for k, v in sorted(by_ats.items())},
            "states": {"counts": counts, "blocking": blocking, "total": len(jobs)},
            "used_today": used_today, "failed": failed, "today_failed": today_failed}


def funnel_counts(jobs: list[dict], auto_submit: bool = False) -> dict:
    """The funnel alone, for strategist.funnel. Raises ValueError when any record cannot be derived (no partial totals)."""
    s = scan(jobs, auto_submit)
    if s["failed"]:
        raise ValueError(f"state could not be derived for {len(s['failed'])} job(s)")
    return s["funnel"]


def _err(section: str, source: str, e: Exception | str) -> dict:
    msg = e if isinstance(e, str) else f"{type(e).__name__}: {str(e)[:200]}"
    return {"section": section, "source": source, "error": msg}


def _pilot_block(store, normal_cap: int | None, used_today: int | None, errors: list) -> dict | None:
    """The active pilot's limits and use, from pilot.py (the numbers the apply run enforces), or None when no pilot is active."""
    p = pilot.get(store)
    if not p.get("active"):
        return None
    out = {"active": True, "allowed_ats": list(p.get("allowed_ats") or []), "daily_cap": p.get("daily_cap"), "total_limit": p.get("total_limit"),
           "started_at": p.get("started_at"), "tripped": p.get("tripped"), "used": None, "remaining": None, "daily_room": None}
    try:
        out["used"] = pilot.used(store)
        out["remaining"] = pilot.remaining(store)
    except Exception as e:  # noqa: BLE001
        errors.append(_err("limits.pilot.used", "pilot.used", e))
        return out
    if normal_cap is not None and used_today is not None:
        out["daily_room"] = pilot.daily_room(store, normal_cap, used_today)
    return out


def summary(store, cfg) -> dict:
    """GET /api/analytics/summary. Every section is computed from the store; a section whose source fails is null, named in `errors`."""
    errors: list[dict] = []
    out = {"funnel": None, "by_ats": None, "limits": None, "states": None, "generated_at": now_iso(), "errors": errors}
    auto = bool(getattr(cfg, "auto_submit", False))
    s = None
    try:
        jobs = store.list_jobs()
    except Exception as e:  # noqa: BLE001
        for sec in ("funnel", "by_ats", "states"):
            errors.append(_err(sec, "store.list_jobs", e))
    else:
        s = scan(jobs, auto)
        if s["failed"]:
            why = f"state could not be derived for {len(s['failed'])} job(s): {', '.join(s['failed'][:5])}"
            for sec in ("funnel", "by_ats", "states"):
                errors.append(_err(sec, "state_model.derive", why))
        else:
            out.update(funnel=s["funnel"], by_ats=s["by_ats"], states=s["states"])

    limits = {"daily_cap": None, "used_today": None, "total_limit": None, "used_total": None, "pilot": None}
    normal = getattr(cfg, "daily_cap", None)
    if isinstance(normal, bool) or not isinstance(normal, int):
        normal = None
        errors.append(_err("limits.daily_cap", "config.daily_cap", "no daily cap configured"))
    if s is not None and not s["failed"] and not s["today_failed"]:
        limits["used_today"] = s["used_today"]
    elif s is not None:
        bad = s["today_failed"] or s["failed"]
        errors.append(_err("limits.used_today", "applied_at / attempt_at", f"unreadable for {len(bad)} job(s): {', '.join(bad[:5])}"))
    else:
        errors.append(_err("limits.used_today", "store.list_jobs", "jobs could not be read"))
    try:
        p = pilot.get(store)
        if normal is not None:
            limits["daily_cap"] = pilot.effective_cap(store, normal)
        limits["pilot"] = _pilot_block(store, normal, limits["used_today"], errors)
    except Exception as e:  # noqa: BLE001
        for sec in ("limits.daily_cap", "limits.pilot", "limits.total_limit"):
            errors.append(_err(sec, "pilot settings", e))
        p = None
    if p is not None and p.get("active"):
        limits["total_limit"] = p.get("total_limit")
        limits["used_total"] = (limits["pilot"] or {}).get("used")
    elif p is not None and out["funnel"] is not None:
        limits["used_total"] = out["funnel"]["submitted"] + out["funnel"]["uncertain"]
    if limits["used_total"] is None and p is not None:
        errors.append(_err("limits.used_total", "pilot.used" if p.get("active") else "funnel", "not available (see the other errors)"))
    out["limits"] = limits
    return out


def unavailable(source: str, e: Exception) -> dict:
    """The summary when the store itself cannot be opened: every section null, each one named."""
    return {"funnel": None, "by_ats": None, "limits": None, "states": None, "generated_at": now_iso(),
            "errors": [_err(sec, source, e) for sec in ("funnel", "by_ats", "limits", "states")]}
