"""Dashboard routes for the application record: summary, job list and detail, owner status changes and approvals, the Recovery Center,
holds, the handoff queue, pause, and stored files.

The routers carry no login of their own: app.py registers them with `dependencies=[Depends(authed)]` (routes_base.py), so every route here needs the
dashboard login, and the app's middleware refuses a cross-site non-GET /api/* call before it reaches a handler. The store, the config
and the Gmail fetcher are read from the app module on every call (`_app()`), because tests reload that module and patch `cfg` and
`_fetcher` on it, and the store it builds is the one to use."""
from __future__ import annotations

import collections
import re
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, Response

from .. import audit, blobs, budget, followup, handoff_queue, reconcile
from ..answers import norm_q
from ..pipeline import CT, applied_today, strategy, today_ct
from ..sourcing import AUTO_ATS
from ..store import INTERVIEW_STATUSES, STATUSES, SUBMITTED_STATUSES, set_status, update_job
from ..strategist import funnel
from .routes_base import Routes, current_app as _app

router = Routes()            # summary ... files, registered before the internal budget alert and the page routes
queue_router = Routes()      # the handoff queue, registered after the page routes


def _ct_day(ts: str) -> str:
    return datetime.fromisoformat(ts).astimezone(CT).date().isoformat()


def _run_state(store):
    """Read-only run state (including the run lease) for the dashboard; None if it cannot be read."""
    try:
        from .. import runstate
        return runstate.get(store)
    except Exception:                                                    # noqa: BLE001 - the summary never fails over this block
        return None


@router.get("/api/summary")
def summary():
    store, cfg = _app().store, _app().cfg
    jobs = store.list_jobs()
    f = funnel(store, cfg)
    per_day: dict[str, int] = collections.Counter(_ct_day(j["applied_at"]) for j in jobs
                                                    if j.get("applied_at") and j["status"] in SUBMITTED_STATUSES)
    events = store.list_events(400)
    iv_day = collections.Counter(_ct_day(e["ts"]) for e in events if e["kind"] == "status" and e.get("to") in INTERVIEW_STATUSES)
    days = [(today_ct() - timedelta(days=i)).isoformat() for i in range(29, -1, -1)]
    held = [j for j in jobs if j["status"] == "Held"]
    reasons = collections.Counter(((j.get("hold") or {}).get("title") or j.get("last_reason") or "unknown") for j in held)
    unanswered = collections.Counter(u[:70] for j in held for u in (j.get("unanswered") or []))
    auto_pool = [j for j in jobs if j["status"] == "Not applied" and j["ats"] in AUTO_ATS and j.get("has_jd")]
    return {
        "funnel": f, "budget": budget.summary(store), "strategy": strategy(store, cfg),
        "flags": {"paused": store.get_setting("paused", False), "auto_submit": cfg.auto_submit,
                  "daily_cap": cfg.daily_cap, "applied_today": applied_today(store), "target": cfg.target_interviews if cfg.sprint_set else None,
                  "deadline": cfg.deadline.isoformat() if cfg.sprint_set else None, "sprint_set": cfg.sprint_set, "email": cfg.applicant_email},
        "series": {"days": days, "applied": [per_day.get(d, 0) for d in days], "interviews": [iv_day.get(d, 0) for d in days]},
        "queues": {"held": len(held), "manual": sum(j["status"] == "Manual" for j in jobs),
                   "ready": sum(j["status"] == "Ready to Submit" for j in jobs),
                   "needs_reply": sum(bool(j.get("needs_reply")) for j in jobs),
                   "outreach": sum(1 for j in jobs if (j.get("outreach") or {}).get("status") == "draft"),
                   "auto_pool": len(auto_pool)},
        "held_reasons": reasons.most_common(6), "held_questions": unanswered.most_common(8),
        "status_counts": collections.Counter(j["status"] for j in jobs),
        "run_state": _run_state(store),
        "events": [e for e in store.list_events(40) if e["kind"] in
                   ("status", "email", "gmail_token_expired", "gmail_auth_error", "step_failed", "fit_skip", "apply_run", "source", "strategist", "gmail_sync", "gmail_sync_skipped", "budget_stop", "outreach_drafted", "ats_circuit_open")][:25],
    }


SLIM = ("id", "company", "title", "status", "ats", "match", "posted", "applied_at", "mode", "sponsorship", "last_reason",
        "unanswered", "url", "apply_url", "ats_coverage", "track", "location", "approved", "needs_reply", "hold", "last_code")


@router.get("/api/jobs")
def jobs(status: str = "", q: str = "", limit: int = 300):
    store = _app().store
    out = []
    wanted = {s for s in status.split(",") if s}
    for j in store.list_jobs():
        if wanted and j["status"] not in wanted:
            continue
        if q and q.lower() not in f"{j['company']} {j['title']}".lower():
            continue
        d = {k: j.get(k) for k in SLIM}
        d.update(has_resume=bool(j.get("resume_key") or j.get("resume_pdf")), has_cover=bool(j.get("cover_key") or j.get("cover_pdf")), has_shot=bool(j.get("shot_key") or j.get("screenshot")),
                 outreach=bool(j.get("outreach")), reply=bool(j.get("reply_draft")))
        out.append(d)
    out.sort(key=lambda d: (d.get("applied_at") or "", d.get("posted") or ""), reverse=True)
    return out[:limit]


@router.get("/api/jobs/{job_id}")
def job_detail(job_id: str):
    store = _app().store
    j = store.get_job(job_id)
    if not j:
        raise HTTPException(404)
    j = {k: v for k, v in j.items() if k != "screenshot"}
    j["lifecycle"] = audit.state_of(j)
    if j.get("description"):
        j["description"] = re.sub(r"[ \t]+", " ", __import__("html").unescape(j["description"]).replace("\xa0", " ")).strip()
    return {**j, "events": store.list_events(30, job_id)}


@router.post("/api/jobs/{job_id}/followup-sent")
async def followup_sent(job_id: str, request: Request):
    """The owner sent the drafted follow-up themselves; remember the stage so the next one is due later."""
    store = _app().store
    stage = int((await request.json()).get("stage") or 0)
    if stage not in (1, 2, 3) or not store.get_job(job_id):
        raise HTTPException(400, "bad request")
    return followup.mark_sent(store, job_id, stage)


@router.post("/api/jobs/{job_id}/status")
async def set_job_status(job_id: str, request: Request):
    store = _app().store
    body = await request.json()
    if body.get("status") not in STATUSES:
        raise HTTPException(400, "bad status")
    extra = {"applied_at": datetime.now(CT).isoformat(), "mode": "manual"} if body["status"] == "Applied" else {}
    return set_status(store, job_id, body["status"], owner=True, **extra)["status"]       # the owner's own change


@router.post("/api/jobs/{job_id}/approve")
def approve(job_id: str):
    from .. import hold_release
    store = _app().store
    j = store.get_job(job_id)
    if not j:
        raise HTTPException(404)
    update_job(store, job_id, approved=True)
    code = (j.get("hold") or {}).get("code")
    # A possible-repost or writing-policy hold is released now, not at the next run. Nothing is submitted: a later apply run picks the job up,
    # and every guard (submit claim, uncertain submission, unresolved list, already sent, lifecycle) can refuse the release.
    rel = hold_release.release(store, job_id) if code in hold_release.RELEASABLE and j.get("status") == "Held" else None
    store.add_event(job_id, "owner_approved", by="dashboard", status=j.get("status"), hold_code=code,
                    **({"released": rel["released"], "released_to": rel["to"], "why_not": rel["why_not"]} if rel else {}))
    if code == "ELIGIBILITY_REVIEW" and j.get("status") == "Held":
        update_job(store, job_id, review_cleared=True)                    # they have read the wording and it does not rule them out
        set_status(store, job_id, "Not applied", owner=True, hold=None, last_code=None, last_reason=None)
    if code in ("READY_FOR_REVIEW", "LINKEDIN_CONFLICT") and j.get("status") == "Held":
        if code == "LINKEDIN_CONFLICT":
            update_job(store, job_id, linkedin_override=True)             # they have seen what LinkedIn says and approves anyway
        set_status(store, job_id, "Ready to Submit", owner=True, hold=None)           # the next apply run submits it, through the QA checkpoint
    cur = store.get_job(job_id) or {}
    return {"ok": True, "status": cur.get("status"), "lifecycle": audit.state_of(cur)["state"],
            "hold": (cur.get("hold") or {}).get("code") if cur.get("status") == "Held" else None, "release": rel}


def _need(job_id: str) -> dict:
    j = _app().store.get_job(job_id)
    if not j:
        raise HTTPException(404)
    return j


@router.get("/api/recovery")
def recovery_center():
    return reconcile.summary(_app().store)


def _holds() -> dict:
    """Why applications are held: a count per hold code, who has to act, and the questions waiting for the owner's answer."""
    store = _app().store
    by_code: dict[str, dict] = {}
    awaiting: dict[str, dict] = {}
    mem = store.get_setting("qa_memory", {})
    for j in store.list_jobs(["Held", "Manual"]):
        h = j.get("hold")
        if not h:
            continue
        d = by_code.setdefault(h["code"], {"code": h["code"], "title": h["title"], "who": h["who"], "next_action": h["next_action"], "jobs": []})
        d["jobs"].append({"id": j["id"], "company": j.get("company"), "title": j.get("title"), "status": j["status"], "detail": h.get("detail", "")})
        for q in h.get("awaiting") or []:
            k = norm_q(re.sub(r"\*|\(could not set\)", "", q))
            if k and k not in mem:
                a = awaiting.setdefault(k, {"question": re.sub(r"\*|\(could not set\)", "", q).strip(), "jobs": []})
                a["jobs"].append(j.get("company"))
    return {"by_code": sorted(by_code.values(), key=lambda d: -len(d["jobs"])), "awaiting_answers": list(awaiting.values())}


@router.get("/api/holds")
def holds():
    return _holds()


@router.get("/api/jobs/{job_id}/handoff")
def job_handoff(job_id: str):
    """Resume Application: the saved package for finishing a human-verification application in the owner's own browser."""
    _need(job_id)
    return reconcile.handoff(_app().store, job_id)


@router.post("/api/jobs/{job_id}/verify-submission")
def verify_submission(job_id: str):
    """Verify Submission: search Gmail (all folders) for this application's confirmation right now."""
    store = _app().store
    j = _need(job_id)
    fetch = _app()._fetcher()
    if fetch is None:
        raise HTTPException(503, "Gmail is not authorized; run scripts/gmail_auth.py")
    state = reconcile.reconcile_one(store, j, fetch)
    return {"state": state, "job": reconcile.row(store.get_job(job_id))}


@router.post("/api/jobs/{job_id}/verification-complete")
def verification_complete(job_id: str):
    _need(job_id)
    return reconcile.complete_verification(_app().store, job_id, _app()._fetcher())


@router.post("/api/jobs/{job_id}/approve-retry")
def approve_retry(job_id: str):
    _need(job_id)
    return reconcile.approve_retry(_app().store, job_id, _app()._fetcher())


@router.post("/api/pause")
async def pause(request: Request):
    from .. import runstate
    store, cfg = _app().store, _app().cfg
    want = bool((await request.json()).get("paused"))
    res = runstate.pause(store, by="dashboard") if want else runstate.resume(store, by="dashboard")
    from .. import status as status_mod
    h = status_mod.health(store, cfg)                                  # read back from storage: the page shows this, never the click
    return {"paused": store.get_setting("paused"), "state": res.get("mode"), "refused": res.get("refused"), "in_flight": res.get("in_flight"), "status": h["status"], "health": h}


@router.get("/files/{kind}/{job_id}")
def files(kind: str, job_id: str):
    store, cfg = _app().store, _app().cfg
    j = store.get_job(job_id) or {}
    key, local = {"resume": (j.get("resume_key"), j.get("resume_pdf")), "cover": (j.get("cover_key"), j.get("cover_pdf"))}.get(
        kind, (j.get("shot_key"), j.get("screenshot")))
    if key and (data := blobs.fetch(cfg, key)):
        return Response(data, media_type="image/png" if kind == "shot" else "application/pdf")
    if local and Path(local).exists():
        return FileResponse(local)
    raise HTTPException(404)


@queue_router.get("/api/handoff-queue")
def handoff_queue_data():
    """Applications where Submit was pressed and no confirmation was seen, grouped by portal, with what to check. Read-only."""
    return handoff_queue.build(_app().store, _app().cfg.applicant_email)


@queue_router.post("/api/jobs/{job_id}/not-submitted")
def not_submitted(job_id: str):
    """The owner looked and it is not there. Recorded; nothing is retried or sent."""
    _need(job_id)
    return reconcile.owner_not_submitted(_app().store, job_id)
