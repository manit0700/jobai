"""Shared application lifecycle + independent Agent Performance Auditor.

Deterministic and read-only on jobs. The auditor never flatters: any metric with a
sample below MIN_N is None, and honesty_flags() calls out numbers that look good for
the wrong reason (e.g. keyword coverage vs. real recruiter replies)."""
from __future__ import annotations

import statistics
from datetime import datetime, timezone

from . import budget, state_model, unresolved
from .store import SUBMITTED_STATUSES, now_iso

STATES = ["DISCOVERED", "VERIFIED", "ELIGIBLE", "TAILORED", "REVIEWED", "READY",
          "SUBMITTED", "CONFIRMED", "INTERVIEW", "OFFER"]
SIDE_STATES = ["SKIPPED", "HELD", "REJECTED", "POSITION_CLOSED", "WITHDRAWN", "GHOSTED"]
ALL_STATES = STATES + SIDE_STATES
MIN_N = 5                      # below this a rate is noise, so report None
MIN_APPS_FOR_RESPONSE_FLAG = 40
_REPLY_STATUSES = {"OA / Assessment", "Phone Screen", "Interviewing", "Offer", "Rejected"}
_STATUS_STATE = {
    "Ready to Submit": "READY", "Phone Screen": "INTERVIEW", "Interviewing": "INTERVIEW",
    "OA / Assessment": "INTERVIEW", "Offer": "OFFER", "Rejected": "REJECTED", "Position Closed": "POSITION_CLOSED",
    "Withdrawn": "WITHDRAWN", "Ghosted": "GHOSTED",
}


def state_of(job: dict) -> dict:
    """Map an existing job record onto the shared lifecycle."""
    status = job.get("status", "Not applied")
    out = lambda s, reason=None, rec=None: {"state": s, "reason": reason, "recovery": rec}  # noqa: E731
    if status in _STATUS_STATE:
        return out(_STATUS_STATE[status])
    if status == "Not applied":
        cap = job.get("capability") or {}
        if cap and not cap.get("cannot") and cap.get("verdict") != "cannot":
            return out("ELIGIBLE")
        if job.get("has_jd") or job.get("description"):
            return out("VERIFIED")
        return out("DISCOVERED")
    if status == "Resume Ready":
        return out("REVIEWED" if job.get("fit") else "TAILORED")
    if status == "Applied":
        return out("CONFIRMED" if job.get("confirmed_at") else "SUBMITTED")
    if status in ("Held", "Manual"):
        reason = job.get("last_reason") or ("needs manual submission" if status == "Manual" else None)
        rec = job.get("recovery")
        if isinstance(rec, dict):
            rec = rec.get("action") or rec.get("hint") or str(rec)
        return out("HELD", reason, rec)
    if status == "Skipped":
        sr = job.get("skip_reasons") or []
        return out("SKIPPED", sr[0] if sr else None)
    return out("DISCOVERED", f"unknown status {status!r}")


_FORWARD = {a: {b} for a, b in zip(STATES, STATES[1:])}
# Checked on every status move by store.set_status (store.GRAPH_MODE: record-only by default). Edges marked "2026-11-26" are moves the code already
# made that the graph lacked; none of them reaches SUBMITTED, and HELD -> CONFIRMED still needs a recorded receipt (store.set_status's Applied rule).
ALLOWED: dict[str, set[str]] = {
    "DISCOVERED": {"VERIFIED", "SKIPPED", "HELD"},             # HELD (2026-11-26): stale-claim recovery, possible-repost and preflight holds
    "VERIFIED": {"ELIGIBLE", "SKIPPED", "HELD", "TAILORED", "REVIEWED"},   # HELD, TAILORED, REVIEWED (2026-11-26): capability holds and tailoring
                                                               # run on a capability verdict kept in memory, so the stored state is still VERIFIED
    "ELIGIBLE": {"TAILORED", "SKIPPED", "HELD", "REVIEWED"},   # REVIEWED (2026-11-26): tailoring and the fit council write Resume Ready in one move
    "TAILORED": {"REVIEWED", "SKIPPED", "HELD", "VERIFIED", "ELIGIBLE"},   # VERIFIED, ELIGIBLE (2026-11-26): prepared but never attempted, back to the pool
    "REVIEWED": {"READY", "SKIPPED", "HELD", "VERIFIED", "ELIGIBLE"},      # VERIFIED, ELIGIBLE (2026-11-26): as TAILORED
    "READY": {"SUBMITTED", "HELD", "SKIPPED",
              "REVIEWED", "TAILORED", "ELIGIBLE", "VERIFIED"},     # (2026-11-27) pipeline_record.unmark_ready: the READY step's claim was refused before any
                                                               # click (pause, lost lease, claimed elsewhere), so nothing was sent and the job goes back to
                                                               # the status it had; refusal() still guards any uncertain submission
    "SUBMITTED": {"CONFIRMED", "INTERVIEW", "OFFER", "HELD", "REJECTED", "WITHDRAWN", "GHOSTED"},
    "CONFIRMED": {"INTERVIEW", "OFFER", "REJECTED", "WITHDRAWN", "GHOSTED"},
    "INTERVIEW": {"OFFER", "REJECTED", "WITHDRAWN", "GHOSTED"},
    "OFFER": {"WITHDRAWN", "REJECTED"},
    "HELD": {"ELIGIBLE", "TAILORED", "READY", "SUBMITTED", "SKIPPED", "WITHDRAWN",    # recovery paths
             "DISCOVERED", "VERIFIED", "CONFIRMED",            # DISCOVERED, VERIFIED (2026-11-26): re-queue to Not applied (refusal() still guards it);
                                                               # CONFIRMED (2026-11-26): reconcile.confirm, a receipt found for a held uncertain submit
             "INTERVIEW", "OFFER", "REJECTED"},                # (2026-11-26) gmail_sync: an employer reply naming the title of a held uncertain submit
    "SKIPPED": {"VERIFIED", "ELIGIBLE", "DISCOVERED"},          # un-skip after review; DISCOVERED (2026-11-26): un-skip of a job with no description
    "REJECTED": set(), "WITHDRAWN": set(),
    "GHOSTED": {"INTERVIEW", "OFFER", "REJECTED"},                                   # a late reply revives it
}


def transition_ok(a: str, b: str) -> bool:
    return b in ALLOWED.get(a, set())


def lifecycle_counts(store) -> dict:
    """The TRANSITION view: jobs per audit.state_of lifecycle state, the states the move graph (ALLOWED) is checked on. For the one explicit
    application state per job (unresolved, uncertain, confirmed by receipt, ...) use state_model.state_counts, which report() includes as "states"."""
    counts = {s: 0 for s in ALL_STATES}
    for j in store.list_jobs():
        counts[state_of(j)["state"]] += 1
    return counts


def _m(num: int | float | None, n: int, note: str, *, digits: int = 3, min_n: int = MIN_N) -> dict:
    if num is None or n < min_n:
        why = "no data" if n == 0 else f"sample too small (n={n}, need {min_n})"
        return {"value": None, "n": n, "note": f"{note} [{why}]"}
    return {"value": round(num, digits), "n": n, "note": f"{note} (based on {n})"}


def _ratio(num: int, den: int, note: str, **kw) -> dict:
    return _m(num / den if den else None, den, note, **kw)


def _first_reply_days(store, jobs: list[dict]) -> list[float]:
    applied = {j["id"]: j["applied_at"] for j in jobs if j.get("applied_at")}
    first: dict[str, datetime] = {}
    for e in store.list_events(limit=100000):
        # a bare "received" is the portal's auto-acknowledgement, not a human reply
        if e.get("kind") != "email" or e.get("email_kind") == "received" or e.get("job_id") not in applied:
            continue
        try:
            ts = datetime.fromisoformat(e["ts"])
        except (KeyError, ValueError):
            continue
        if e["job_id"] not in first or ts < first[e["job_id"]]:
            first[e["job_id"]] = ts
    days = []
    for jid, ts in first.items():
        try:
            a = datetime.fromisoformat(applied[jid])
        except ValueError:
            continue
        if a.tzinfo is None:
            a = a.replace(tzinfo=timezone.utc)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        days.append(max(0.0, (ts - a).total_seconds() / 86400))
    return days


def metrics(store) -> dict:
    jobs = store.list_jobs()
    total = len(jobs)
    states = [state_of(j)["state"] for j in jobs]
    submitted = [j for j in jobs if j.get("status") in SUBMITTED_STATUSES]
    ns = len(submitted)
    attempted = [j for j in jobs if j.get("last_result")]
    eligible = sum(1 for s in states if s not in ("DISCOVERED", "VERIFIED", "SKIPPED"))
    dup = sum(1 for j in jobs if j.get("status") == "Skipped"
              and any(str(r).lower().startswith("duplicate") for r in (j.get("skip_reasons") or [])))
    confirmed = sum(1 for j in submitted if state_model.receipt(j) and not unresolved.is_unresolved(j))   # any recorded receipt (confirmed_at, a receipt
    # email or the confirmation page with the form gone: state_model.receipt); the owner's unresolved list never counts as confirmed
    held = sum(1 for s in states if s == "HELD")
    replied = sum(1 for j in jobs if j.get("status") in _REPLY_STATUSES)
    interviews = sum(1 for s in states if s in ("INTERVIEW", "OFFER"))

    qa = [j["qa_check"] for j in jobs if isinstance(j.get("qa_check"), dict) and j["qa_check"].get("verdict")]
    sp = [j["sponsorship_intel"] for j in submitted if isinstance(j.get("sponsorship_intel"), dict)]
    sp_ok = sum(1 for i in sp if str(i.get("status", "")).lower() in ("confirmed", "likely"))

    res = _ratio(sum(1 for q in qa if q["verdict"] == "PASS"), len(qa), "share of QA-checked resumes that passed")
    if not qa:
        res["note"] = "needs the QA agent data"
    spons = _ratio(sp_ok, len(sp), "share of sent applications whose sponsorship intel was confirmed/likely")
    if not sp:
        spons["note"] = "needs the sponsorship agent data"

    spent = budget.summary(store).get("spent", 0.0)
    cost = _m(spent / ns if ns else None, ns, "estimated USD spent per submitted application (pessimistic x1.5)",
              digits=2, min_n=1)
    days = _first_reply_days(store, submitted)
    med = _m(statistics.median(days) if days else None, len(days),
             "days from application to first human reply (auto-acknowledgements excluded)", digits=1, min_n=3)
    return {
        "discovery_precision": _ratio(eligible, total, "ingested jobs that became eligible (not skipped)"),
        "application_completion": _ratio(sum(1 for j in attempted if j["last_result"] == "submitted"), len(attempted),
                                         "attempts that ended in a submission"),
        "submission_validity": _ratio(confirmed, ns, "submitted applications with independent confirmation"),
        "duplicate_rate": _ratio(dup, total, "ingested jobs skipped as duplicates"),
        "resume_accuracy": res,
        "sponsorship_accuracy": spons,
        "recruiter_response_rate": _ratio(replied, ns, "submitted applications with any reply (incl. rejections)"),
        "interview_conversion": _ratio(interviews, ns, "submitted applications now at interview or offer"),
        "cost_per_application": cost,
        "held_rate": _ratio(held, len(attempted), "attempted applications currently held"),
        "median_days_to_response": med,
    }


def _cov(v) -> float | None:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v / 100 if v > 1 else v


def honesty_flags(store) -> list[str]:
    jobs, m, flags = store.list_jobs(), metrics(store), []
    ns = m["recruiter_response_rate"]["n"]
    rr = m["recruiter_response_rate"]["value"]
    covs = [c for c in (_cov(j.get("ats_coverage")) for j in jobs) if c is not None]
    if covs and ns >= MIN_APPS_FOR_RESPONSE_FLAG and sum(covs) / len(covs) >= 0.95 and rr is not None and rr < 0.02:
        flags.append(f"Keyword coverage averages {sum(covs) / len(covs):.0%} but only {rr:.1%} of {ns} applications "
                     "got any reply: keyword coverage is not hiring probability.")
    held = m["held_rate"]
    if held["value"] is not None and held["value"] > 0.5:
        flags.append(f"{held['value']:.0%} of attempted applications are held: the apply step is mostly not completing.")
    sv = m["submission_validity"]
    if sv["value"] is not None and sv["value"] < 0.8:
        flags.append(f"Only {sv['value']:.0%} of {sv['n']} submissions are confirmed: some 'Applied' may not have gone through.")
    scored = sum(1 for j in jobs if isinstance(j.get("fit"), dict) and j["fit"].get("total") is not None)
    replies = sum(1 for j in jobs if j.get("status") in _REPLY_STATUSES)
    if scored and replies == 0:
        flags.append(f"Fit-council scores exist for {scored} jobs but there are no replies yet to calibrate them: "
                     "treat them as opinions, not predictions.")
    if ns < MIN_APPS_FOR_RESPONSE_FLAG:
        flags.append(f"Only {ns} submitted applications: too few to conclude anything about response or interview rates.")
    if m["resume_accuracy"]["value"] is None:
        flags.append("Resume accuracy is unmeasured (no QA agent data).")
    if m["sponsorship_accuracy"]["value"] is None:
        flags.append("Sponsorship accuracy is unmeasured (no sponsorship intel on sent applications).")
    return flags


def report(store) -> dict:
    return {"lifecycle": lifecycle_counts(store), "states": state_model.state_counts(store), "metrics": metrics(store),
            "flags": honesty_flags(store), "generated_at": now_iso()}


def _headline(rep: dict) -> str:
    m, flags = rep["metrics"], rep["flags"]
    ns = m["recruiter_response_rate"]["n"]
    rr = m["recruiter_response_rate"]["value"]
    first = flags[0] if flags else "No honesty warnings."
    resp = f"Reply rate {rr:.1%} over {ns} submitted." if rr is not None else f"{ns} submitted, reply rate not yet measurable."
    return f"{resp} {first}"


def run(store) -> dict:
    rep = report(store)
    store.set_setting("audit_report", rep)
    store.add_event(None, "agent", agent="Auditor", text=_headline(rep))
    return rep
