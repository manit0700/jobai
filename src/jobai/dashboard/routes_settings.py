"""Dashboard routes for what the owner reviews and sets: immigration answers, employer accounts, recruiter contacts and drafts, run
status, the controlled pilot, and notifications.

The routers carry no login of their own: app.py registers them with `dependencies=[Depends(authed)]` (routes_base.py), so every route here needs the
dashboard login, and the app's middleware refuses a cross-site non-GET /api/* call before it reaches a handler. The store and the
config are read from the app module on every call (`_app()`), because tests reload that module and patch `cfg` on it.
Nothing here submits an application, sends a message, or edits a submitted application."""
from __future__ import annotations

from fastapi import HTTPException, Request

from .routes_base import Routes, current_app as _app

router = Routes()            # answers, accounts, recruiters, status; registered before the /app page route
pilot_router = Routes()      # pilot and notifications; registered after the /app page route


# --- immigration answers: review queue, approvals, corrections (owner-only; nothing here submits or edits a submitted application) -------------------------
@router.get("/api/answers")
def answers_view():
    """The immigration answer engine's state: mode, review queue, audit flags on past applications, policies, profile facts (status and source, no documents), guidance status."""
    from .. import immigration as imm, immigration_review as rev
    store = _app().store
    prof = imm.load_profile(store)
    return {"summary": rev.summary(store), "queue": rev.review_queue(store), "audit": rev.audit_submitted(store)[:200],
            "policies": [{k: v for k, v in p.items() if k in ("id", "wording", "kind", "answer", "status", "approved_by", "approved_at", "source", "conflicts_with_facts")}
                         for p in rev.policies(store).values()],
            "profile": {"version": prof["version"], "facts": {k: {"value": f["value"], "status": f["status"], "source": f["source"], "verified_at": f["verified_at"]} for k, f in prof["facts"].items()},
                        "history": prof["history"][-10:]},
            "disclaimer": imm.DISCLAIMER}


@router.post("/api/answers/policy")
async def answers_policy(request: Request):
    from .. import immigration_review as rev
    store = _app().store
    b = await request.json()
    if not str(b.get("wording") or "").strip() or not str(b.get("answer") or "").strip():
        raise HTTPException(400, "wording and answer are required")
    return rev.approve(store, str(b["wording"]), str(b["answer"]), by="dashboard", options=b.get("options") or None, note=str(b.get("note") or ""))


@router.post("/api/answers/policy/{pid}/revoke")
def answers_revoke(pid: str):
    from .. import immigration_review as rev
    try:
        return rev.revoke(_app().store, pid, by="dashboard")
    except KeyError:
        raise HTTPException(404, "no such policy")


@router.post("/api/answers/correction")
async def answers_correction(request: Request):
    from .. import immigration_review as rev
    store = _app().store
    b = await request.json()
    if not str(b.get("wording") or "").strip() or not str(b.get("answer") or "").strip():
        raise HTTPException(400, "wording and answer are required")
    ups = [(u["key"], u["value"], u.get("status", "verified"), str(u.get("source") or "owner correction via dashboard"), *([u["docs"]] if u.get("docs") else []))
           for u in (b.get("fact_updates") or [])]
    try:
        return rev.record_correction(store, str(b["wording"]), str(b["answer"]), by="dashboard", options=b.get("options") or None, fact_updates=ups, note=str(b.get("note") or ""))
    except (KeyError, ValueError) as e:
        raise HTTPException(400, str(e))


@router.post("/api/answers/mode")
async def answers_mode(request: Request):
    from .. import immigration_review as rev
    store = _app().store
    try:
        return {"mode": rev.set_mode(store, str((await request.json()).get("mode")), by="dashboard")}
    except ValueError as e:
        raise HTTPException(400, str(e))


# --- employer accounts: metadata only. Credentials are entered in the owner's own terminal (python -m jobai.cli account-credential), never through this page. ----
@router.get("/api/accounts")
def accounts_view():
    from .. import accounts as acc
    store, cfg = _app().store, _app().cfg
    return {**acc.summary(store), "application_email": acc.approved_email(store, cfg), "credential_setup": "python -m jobai.cli account-credential <employer> <ats> <host>"}


@router.post("/api/accounts/policy")
async def accounts_policy(request: Request):
    from .. import accounts as acc
    store = _app().store
    b = await request.json()
    ch = {k: b[k] for k in ("allow_account_creation", "allowed_ats", "allowed_employers", "max_per_day", "accept_terms") if k in b}
    if not ch:
        raise HTTPException(400, "nothing to change")
    return acc.set_policy(store, "dashboard", **ch)


@router.post("/api/accounts/email")
async def accounts_email(request: Request):
    from .. import accounts as acc
    store = _app().store
    try:
        return acc.set_application_email(store, str((await request.json()).get("email") or ""), "dashboard")
    except ValueError as e:
        raise HTTPException(400, str(e))


# --- recruiter discovery: contacts and DRAFTS only. Nothing here sends a message; the owner approves a draft and records that they sent it themselves. ---------------
@router.get("/api/recruiters")
def recruiters_view():
    from .. import recruiter_discovery as rd
    store = _app().store
    return {"contacts": sorted(rd.contacts(store).values(), key=lambda c: -c.get("relevance", 0)), "drafts": sorted(rd.outreach(store).values(), key=lambda o: o["created_at"], reverse=True),
            "analytics": rd.analytics(store)}


@router.post("/api/recruiters/discover/{job_id}")
def recruiters_discover(job_id: str):
    """Look for contacts the job's own stored posting text names. No network, no third party."""
    from .. import recruiter_discovery as rd
    store = _app().store
    j = store.get_job(job_id)
    if j is None:
        raise HTTPException(404, "no such job")
    return rd.discover(store, j, posting_text=str(j.get("description") or ""))


@router.post("/api/recruiters/{cid}/draft")
async def recruiters_draft(cid: str, request: Request):
    from .. import recruiter_discovery as rd
    store = _app().store
    j = store.get_job(str((await request.json()).get("job_id") or ""))
    if j is None:
        raise HTTPException(404, "no such job")
    try:
        from .. import profile as _profile
        return rd.draft(store, cid, j, facts={"standing": _profile.intro("standing"), "standing_source": _profile.intro("standing_source") or "owner profile", "signature": _profile.signature()["name"] or ""})
    except KeyError:
        raise HTTPException(404, "no such contact")
    except ValueError as e:
        raise HTTPException(409, str(e))


@router.post("/api/recruiters/drafts/{oid}/{action}")
async def recruiters_action(oid: str, action: str, request: Request):
    from .. import recruiter_discovery as rd
    store = _app().store
    b = await request.json() if request.headers.get("content-length", "0") != "0" else {}
    try:
        if action == "approve":
            return rd.approve(store, oid, "dashboard", b.get("body"))
        if action == "reject":
            return rd.reject(store, oid, "dashboard")
        if action == "sent":
            return rd.mark_sent(store, oid, "dashboard")
        if action == "reply":
            return rd.record_reply(store, oid, "dashboard", str(b.get("kind") or "reply"))
    except KeyError:
        raise HTTPException(404, "no such draft")
    except ValueError as e:
        raise HTTPException(409, str(e))
    raise HTTPException(404, "unknown action")


@router.get("/api/status")
def status_view():
    """ACTIVE, PAUSED, DEGRADED or ACTION_REQUIRED, computed from stored state with the reason and data source for each."""
    from .. import status as status_mod
    return status_mod.health(_app().store, _app().cfg)


# --- controlled pilot (off unless the owner starts it) ---------------------------------------------------------------------------------------------
@pilot_router.get("/api/pilot")
def pilot_view():
    from .. import pilot as pl
    from ..pipeline import cap_used_today
    store, cfg = _app().store, _app().cfg
    used_today = cap_used_today(store)
    return {"settings": pl.get(store), "report": pl.report(store), "trip_reason": pl.trip_reason(store),
            "used": pl.used(store), "remaining": pl.remaining(store) if pl.active(store) else None,       # no pilot: no pilot total (null, not a huge number)
            "used_today": used_today, "daily_room": pl.daily_room(store, cfg.daily_cap, used_today)}


@pilot_router.post("/api/pilot/start")
async def pilot_start(request: Request):
    from .. import pilot as pl
    store = _app().store
    b = await request.json() if request.headers.get("content-length", "0") != "0" else {}
    if not isinstance(b, dict):
        raise HTTPException(400, "a JSON object is required")
    try:
        return pl.start(store, "dashboard", b.get("allowed_ats"), b.get("daily_cap"), b.get("total_limit"))
    except ValueError as e:
        raise HTTPException(400, str(e))


@pilot_router.post("/api/pilot/stop")
def pilot_stop():
    from .. import pilot as pl
    return pl.stop(_app().store, "dashboard")


# --- notifications (local inbox and log by default; the webhook cannot be approved from here) ------------------------------------------------------
@pilot_router.get("/api/notifications")
def notifications_view(done: bool = False):
    from .. import notify as nf
    store = _app().store
    return {"summary": nf.summary(store), "items": nf.inbox(store, include_done=done), "config": nf.get_config(store)}


@pilot_router.post("/api/notifications/scan")
def notifications_scan():
    from .. import notify as nf
    r = nf.scan(_app().store, _app().cfg)
    return {"new": len(r["new"]), "resolved": r["resolved"], "open": r["open"], "external": r["external"]}


@pilot_router.post("/api/notifications/ack")
async def notifications_ack(request: Request):
    from .. import notify as nf
    store = _app().store
    b = await request.json()
    return {"acknowledged": nf.ack(store, str(b.get("id", "")), "dashboard")}


@pilot_router.post("/api/notifications/config")
async def notifications_config(request: Request):
    from .. import notify as nf
    store = _app().store
    b = await request.json()
    b.pop("external_approved", None); b.pop("external_since", None)                      # external delivery is approved by the owner through the CLI only
    return nf.get_config(store) if not b else nf.set_config(store, b, "dashboard")
