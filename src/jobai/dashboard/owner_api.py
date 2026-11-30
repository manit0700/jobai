"""Owner JSON API for the dashboard: writing policy, held answer drafts, per-job readiness, exclusions.

Registered on the dashboard app by app.py (`register`). Every route needs the dashboard login (`authed`); the app's middleware refuses a
cross-site non-GET /api/* call before it reaches a handler. Writes go through the owning module (writing_policy, answer_drafts, store
settings), are read back from storage before the response, and write an audit event that never carries answer text or a secret.
Nothing here submits an application, and nothing widens what the apply run may do beyond what the owner asked for."""
from __future__ import annotations

import re
from typing import Callable

from fastapi import Depends, FastAPI, HTTPException, Request

from .. import answer_drafts, approvals, dedupe, exclusions as excl, hold_release, improve, pilot, reconcile, unresolved, writing_policy
from .. import formdiag as fd
from ..answers import _eeo_category, norm_q
from ..store import set_status

MAX_TEXT = 4000                      # approve_draft keeps approved_text[:4000]; longer text is refused rather than cut
MAX_FIELD = 400
MAX_EXCLUSIONS = 500
EXCLUSION_SETTINGS = excl.SETTINGS                   # the lists improve.py learns and pipeline.py already honours
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_HOST = re.compile(r"^(?=.{3,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_CLEAN_Q = re.compile(r"\*|\(could not set\)")


def _clean_q(q: str) -> str:
    return _CLEAN_Q.sub("", str(q or "")).strip()


def refused_wording(question: str) -> str | None:
    """Why a question can never be approved as free text, or None. Immigration, work-authorization, sponsorship and self-identification
    wordings stay with the immigration engine and the per-job self-ID approvals (the same tests the teach route and approvals use)."""
    q = " ".join(str(question or "").split())
    from .. import immigration as imm
    if approvals._NOT_AN_ESSAY.search(q) or imm.classify_question(q)["kind"] is not None:
        return "an immigration, work-authorization, sponsorship or self-identification question is never approved as free text"
    if _eeo_category(q.lower(), []) or re.search(r"transgender|sexual orientation|lgbt", q, re.I):
        return "a voluntary self-identification question is answered only with the choices approved for each job"
    return None


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
    except ValueError:
        raise HTTPException(400, "a JSON object is required")
    if not isinstance(b, dict):
        raise HTTPException(400, "a JSON object is required")
    return b


def _text(b: dict, key: str, limit: int) -> str:
    v = b.get(key)
    if not isinstance(v, str) or not v.strip():
        raise HTTPException(400, f"{key} is required")
    if len(v) > limit:
        raise HTTPException(400, f"{key} is longer than {limit} characters")
    return v


def _essays(store, job_id: str) -> dict:
    return ((store.get_setting(approvals.SETTING, {}) or {}).get(job_id) or {}).get("essays") or {}


def _questions(job: dict) -> list[str]:
    raw = job.get("unanswered") or (job.get("hold") or {}).get("awaiting") or []
    return [q for q in (_clean_q(u) for u in raw) if q]


def _held_for_answers(job: dict) -> bool:
    return job.get("status") == "Held" and (job.get("last_code") == fd.MISSING_REQUIRED_ANSWER or str(job.get("last_reason") or "").startswith("required fields")
                                             or (job.get("hold") or {}).get("code") == fd.MISSING_REQUIRED_ANSWER)


def _pending(store) -> dict:
    return {k: v for k, v in (store.get_setting("answer_drafts", {}) or {}).items() if isinstance(v, dict) and v.get("status") == "pending_approval"}


def _host_value(v: str) -> str:
    v = v.strip().lower()
    h = improve.host_of(v) if "://" in v else (v[4:] if v.startswith("www.") else v).split("/")[0].split(":")[0]
    if not _HOST.match(h or ""):
        raise HTTPException(400, "host must be a site name such as jobs.example.com (or a URL on it)")
    return h


def _company_value(store, v: str) -> str:
    v = " ".join(v.split())
    if not 1 <= len(v) <= 200:
        raise HTTPException(400, "company must be 1 to 200 characters")
    k = excl.norm_company(v)
    for j in store.list_jobs():                      # matching ignores case and spacing; the stored spelling is kept for display
        if excl.norm_company(j.get("company")) == k:
            return " ".join(str(j["company"]).split())
    return v


def exclusions(store) -> dict:
    v = excl.view(store)                             # each entry with who added it and when; removed: the owner's removals the Learning agent respects
    return {"companies": [r["value"] for r in v["company"]], "hosts": sorted(r["value"] for r in v["host"]),
            "entries": {"company": v["company"], "host": v["host"]}, "removed": v["removed"], "max_per_kind": MAX_EXCLUSIONS}


def readiness(store, cfg, job: dict) -> dict:
    """Everything that decides whether this job can be applied to now, from stored state. Pure read."""
    jid = job["id"]
    essays = _essays(store, jid)
    mem = store.get_setting("qa_memory", {}) or {}
    pend = _pending(store)
    rows = []
    for q in _questions(job):
        k = norm_q(q)
        rows.append({"question": q, "approved_for_this_job": k in essays, "taught": k in mem, "draft_pending": f"{jid}:{k}" in pend,
                     "refused_as_free_text": refused_wording(q) is not None})
    hold = job.get("hold") or None
    claim = job.get("submit_claim") or None
    dup_reason = next((str(r) for r in (job.get("skip_reasons") or [])[:1] if str(r).startswith(dedupe.PREFIX)), None)
    try:
        other = dedupe.find_duplicate(store, job)
    except Exception:  # noqa: BLE001 - a duplicate check that cannot run is reported, never treated as "no duplicate"
        other, dup_error = None, "duplicate check could not run"
    else:
        dup_error = None
    hit = excl.job_exclusion(store, job)            # case- and spacing-insensitive, the same check the apply run makes
    blocked_co = bool(hit) and hit["kind"] == "company"
    host = improve.host_of(job.get("apply_url") or job.get("url") or "")
    blocked_host = bool(hit) and hit["kind"] == "host"
    release = hold_release.describe(store, job)
    qa_check = job.get("qa_check") if isinstance(job.get("qa_check"), dict) else None
    out = {
        "job_id": jid, "company": job.get("company"), "title": job.get("title"), "status": job.get("status"), "ats": job.get("ats"),
        "approved": bool(job.get("approved")),
        "hold": ({k: hold.get(k) for k in ("code", "title", "why", "who", "next_action", "detail")} if isinstance(hold, dict) else None),
        "last_code": job.get("last_code"), "last_reason": job.get("last_reason"),
        "qa_check": qa_check,
        "resume_gate": job.get("resume_gate"),       # not stored separately today: the resume integrity check is part of qa_check
        "resume_attached": bool(job.get("resume_key") or job.get("resume_pdf")),
        "unanswered": rows,
        "pilot": {"active": pilot.active(store), "allows": pilot.allows(store, job)},
        "duplicate": {"skipped_as_duplicate": dup_reason,
                      "same_position_as": ({k: other.get(k) for k in ("id", "company", "title", "status")} if other else None), "error": dup_error,
                      "possible_repost": ({"of": job.get("repost_of"), "held_at": job.get("repost_held_at"),
                                           "cleared": sorted(dedupe.repost_cleared(job))}
                                          if job.get("repost_of") or job.get("repost_cleared") else None)},
        "submit_claim": {"exists": bool(claim), "at": (claim or {}).get("at") if isinstance(claim, dict) else None,
                         "by": (claim or {}).get("by") if isinstance(claim, dict) else None},     # never the claim token
        "submission_may_exist": reconcile.submission_may_exist(job),
        "unresolved_prior": unresolved.kind_of(job) if unresolved.is_unresolved(job) else None,
        "excluded": {"company": blocked_co, "host": host if blocked_host else None, "why": (hit or {}).get("why"),
                     "skipped_in_run": job.get("excluded_skip") if isinstance(job.get("excluded_skip"), dict) else None},
        "release": release,                          # POSSIBLE_REPOST / WRITING_POLICY: what Approve does, in plain words
        "paused": bool(store.get_setting("paused", False)),
    }
    blocking = []
    if job.get("status") == "Held" and out["hold"]:
        blocking.append({"code": out["hold"]["code"], "detail": release["plain"] if release else out["hold"]["title"]})
    if qa_check and qa_check.get("verdict") not in (None, "PASS"):
        blocking.append({"code": "QA_" + str(qa_check.get("verdict")), "detail": "; ".join(qa_check.get("reasons") or [])[:300]})
    open_q = [r["question"] for r in rows if not r["approved_for_this_job"] and not r["taught"]]
    if open_q:
        blocking.append({"code": "UNANSWERED", "detail": f"{len(open_q)} required question(s) without an answer"})
    if not out["pilot"]["allows"]:
        blocking.append({"code": "PILOT_PLATFORM", "detail": f"the active pilot does not include {job.get('ats')}"})
    if dup_reason or other:
        blocking.append({"code": "DUPLICATE", "detail": dup_reason or f"same position as {other.get('company')} {other.get('title')}"})
    if dup_error:
        blocking.append({"code": "DUPLICATE_CHECK_ERROR", "detail": dup_error})
    if claim:
        blocking.append({"code": "SUBMIT_CLAIM", "detail": "an attempt holds a submit claim; recovery must judge it first"})
    if out["submission_may_exist"]:
        blocking.append({"code": "SUBMISSION_MAY_EXIST", "detail": "Submit was pressed and the outcome is not confirmed"})
    if out["unresolved_prior"]:
        blocking.append({"code": "UNRESOLVED_PRIOR", "detail": "on the owner's unresolved list"})
    if blocked_co or blocked_host:
        blocking.append({"code": "EXCLUDED", "detail": hit["why"]})
    if out["paused"]:
        blocking.append({"code": "PAUSED", "detail": "the apply run is paused"})
    out["blocking"] = blocking
    try:                                                                 # the canonical state (state_model), read-only; None if it cannot be derived
        from .. import state_model
        out["state"] = state_model.derive(job, bool(getattr(cfg, "auto_submit", False)))
    except Exception as e:                                               # noqa: BLE001 - never fail readiness over the derived view
        out["state"] = None
        out.setdefault("errors", []).append({"section": "state", "error": type(e).__name__})
    return out


def register(app: FastAPI, get_store: Callable, authed: Callable, cfg) -> None:
    """Add the owner API routes to `app`. `get_store` returns the dashboard's store at call time."""
    auth = [Depends(authed)]

    # --- writing policy --------------------------------------------------------------------------------------------------------------
    def _policy_view(store) -> dict:
        return {"policy": writing_policy.get(store), "categories": list(writing_policy.CATEGORIES),
                "max_words_range": [writing_policy.MIN_WORDS, writing_policy.MAX_WORDS]}

    @app.get("/api/writing-policy", dependencies=auth)
    def writing_policy_view():
        return _policy_view(get_store())

    @app.post("/api/writing-policy/approve", dependencies=auth)
    async def writing_policy_approve(request: Request):
        b = await _body(request)
        auto = b.get("auto")
        if not isinstance(auto, list) or not auto or not all(isinstance(c, str) for c in auto):
            raise HTTPException(400, f"auto must be a non-empty list drawn from {list(writing_policy.CATEGORIES)}; to hold everything, revoke the policy")
        unknown = sorted({c for c in auto if c not in writing_policy.CATEGORIES})
        if unknown:
            raise HTTPException(400, f"unknown category: {unknown}")
        store = get_store()
        cats = {c: ("auto" if c in auto else "hold") for c in writing_policy.CATEGORIES}
        try:
            writing_policy.approve(store, cats, b.get("max_words"), by="dashboard")      # writes the writing_policy_approved event
        except ValueError as e:
            raise HTTPException(400, str(e))
        return _policy_view(store)                                                     # read back from storage

    @app.post("/api/writing-policy/revoke", dependencies=auth)
    def writing_policy_revoke():
        store = get_store()
        writing_policy.revoke(store, by="dashboard")                                   # writes the writing_policy_revoked event
        return _policy_view(store)

    # --- held answer drafts ----------------------------------------------------------------------------------------------------------
    @app.get("/api/answer-drafts", dependencies=auth)
    def answer_drafts_view():
        store = get_store()
        out = []
        for d in _pending(store).values():
            q = d.get("question") or ""
            j = store.get_job(d.get("job_id") or "") or {}
            out.append({"job_id": d.get("job_id"), "company": d.get("company"), "title": d.get("title"), "job_status": j.get("status"),
                        "question": q, "category": writing_policy.classify(q), "draft": d.get("draft"), "sources": d.get("sources") or [],
                        "created_at": d.get("at"), "approvable": refused_wording(q) is None})
        out.sort(key=lambda d: d.get("created_at") or "", reverse=True)
        return {"drafts": out, "count": len(out)}

    @app.post("/api/answer-drafts/approve", dependencies=auth)
    async def answer_drafts_approve(request: Request):
        b = await _body(request)
        job_id, question, text = _text(b, "job_id", 200), _text(b, "question", MAX_FIELD), _text(b, "text", MAX_TEXT)
        if why := refused_wording(question):
            raise HTTPException(409, why)
        store = get_store()
        if not store.get_job(job_id):
            raise HTTPException(404, "no such job")
        if f"{job_id}:{norm_q(question)}" not in _pending(store):
            raise HTTPException(404, "no held draft for this job and question; nothing was approved")
        try:
            answer_drafts.approve_draft(store, job_id, question, text, by="dashboard")   # stores the exact text; writes answer_draft_approved (no text)
        except ValueError as e:
            raise HTTPException(400, str(e))
        stored = (_essays(store, job_id).get(norm_q(question)) or {}).get("text") == text          # read back: the exact text, word for word
        j = store.get_job(job_id) or {}
        essays = _essays(store, job_id)
        still = [q for q in _questions(j) if norm_q(q) not in essays]
        requeued = False
        if stored and _held_for_answers(j) and _questions(j) and not still:
            # held only for questions that now have approved text for this job: the same re-queue the teach route uses. set_status is not an owner
            # move here, so its refusal rules (uncertain submission, submit claim, submitted already) still apply.
            set_status(store, job_id, "Not applied", attempts=0, taught_retry=True)
            requeued = (store.get_job(job_id) or {}).get("status") == "Not applied"
            if requeued:
                store.add_event(job_id, "answer_draft_requeued", by="dashboard", company=j.get("company"))
        cur = store.get_job(job_id) or {}
        return {"approved": stored, "job_id": job_id, "words": len(text.split()), "requeued": requeued, "status": cur.get("status"),
                "still_blocking": still if not requeued else [],
                "hold": ((cur.get("hold") or {}).get("code") if cur.get("status") == "Held" else None)}

    # --- readiness ---------------------------------------------------------------------------------------------------------------------
    @app.get("/api/jobs/{job_id}/readiness", dependencies=auth)
    def job_readiness(job_id: str):
        store = get_store()
        j = store.get_job(job_id)
        if not j:
            raise HTTPException(404)
        return readiness(store, cfg, j)

    # --- exclusions ----------------------------------------------------------------------------------------------------------------------
    @app.get("/api/exclusions", dependencies=auth)
    def exclusions_view():
        return exclusions(get_store())

    @app.post("/api/exclusions", dependencies=auth)
    async def exclusions_change(request: Request):
        b = await _body(request)
        ops = [k for k in ("add", "remove") if k in b]
        if len(ops) != 1 or set(b) - {"add", "remove"}:
            raise HTTPException(400, 'send exactly one of {"add": {...}} or {"remove": {...}}')
        action = ops[0]
        spec = b[action]
        if not isinstance(spec, dict) or spec.get("kind") not in EXCLUSION_SETTINGS or not isinstance(spec.get("value"), str):
            raise HTTPException(400, "kind must be company or host, and value a string")
        raw = spec["value"]
        if not raw.strip() or len(raw) > 300 or _CTRL.search(raw):
            raise HTTPException(400, "value must be 1 to 300 printable characters")
        store = get_store()
        kind = spec["kind"]
        value = _host_value(raw) if kind == "host" else _company_value(store, raw)
        try:                                                                        # by and at recorded; exclusion_changed event on a change
            changed = (excl.add(store, kind, value, by="dashboard", limit=MAX_EXCLUSIONS) if action == "add"
                       else excl.remove(store, kind, value, by="dashboard"))       # a removal sticks: the Learning agent never re-adds it
        except OverflowError:
            raise HTTPException(409, f"the {kind} list is full ({MAX_EXCLUSIONS}); remove one first")
        present = excl.key(kind, value) in excl.keys(store, kind)                  # read back from storage
        if (action == "add") != present:
            raise HTTPException(500, "the change did not persist")
        return {"changed": changed, "action": action, "kind": kind, "value": value, **exclusions(store)}
