"""Dashboard routes for the agents page and the control center: the control-center report, per-agent cards and journal, and the
answers the owner teaches or withdraws.

The router carries no login of its own: app.py registers it with `dependencies=[Depends(authed)]` (routes_base.py), after the owner API, so every route
here needs the dashboard login, and the app's middleware refuses a cross-site non-GET /api/* call before it reaches a handler. The
store, the config and the agents cache are read from the app module on every call (`_app()`): tests reload that module, and the
reload gives a new store and an empty cache."""
from __future__ import annotations

import collections
import re
import time
from datetime import datetime

from fastapi import HTTPException, Request

from .. import capability, controlcenter, dedupe, followup, prep, qa, reconcile, recovery, sponsorship
from ..answers import norm_q
from ..pipeline import CT, today_ct
from ..store import set_status, update_job
from .routes_base import Routes, current_app as _app
from .routes_jobs import _holds

router = Routes()

AGENTS = [
    ("Sourcer", "Finds entry-level, sponsorship-friendly roles on Greenhouse, Lever, Ashby and curated lists, and filters out what the owner cannot take."),
    ("Source scout", "Checks the employers with the most H-1B approvals (USCIS data) for public hiring boards, so postings from companies that really sponsor are found first."),
    ("Capability agent", "Decides what the owner can and cannot do. Reads every job against their degree, skills, level and visa, and skips anything outside their reach, with the reasons."),
    ("Recovery agent", "Reviews every held application, retries what is safe to retry, and shows which single question is blocking how many applications. It never invents visa, graduation, reference or salary answers."),
    ("Sponsorship agent", "Rates each job's visa realism from the posting and USCIS history. History is evidence, never a guarantee; a posting that refuses sponsorship overrides it."),
    ("Duplicate agent", "Stops the same position being applied to twice through different boards, URLs or job ids."),
    ("Auditor", "Independent of every other agent: measures real completion, confirmation and reply rates, and flags where the numbers flatter the system."),
    ("QA agent", "The independent inspector. Before any application is sent it checks the resume claims, the employer, every required answer, the visa answers and duplicates, and only a PASS is submitted."),
    ("Follow-up agent", "Drafts a polite follow-up 7, 14 and 21 days after an unanswered application. It only drafts; you send."),
    ("Interview prep agent", "As soon as a job reaches a test or interview, builds company-specific prep from the owner's real projects: topics, practice questions, STAR stories and gaps."),
    ("Resume tailor", "Builds a one-page resume for each job from verified facts only, mirrors the posting's keywords, and checks it parses in an ATS."),
    ("Fit council", "Four reviewers (ATS, recruiter, hiring manager, visa) decide whether the resume fits the job before anything is sent."),
    ("Form filler", "Opens the real application form like a person would, fills every field, uploads the resume, and submits."),
    ("Answer assistant", "Gemini answers questions the rules cannot, using verified facts only, and refuses legal, medical and salary topics."),
    ("Gmail tracker", "Reads confirmations and replies, reads emailed security codes, and moves each application to the right status."),
    ("Recruiter agent", "Drafts outreach to recruiters and alumni and replies to inbound mail. It only drafts; you send."),
    ("Learning agent", "Learns after every application: which sites accept us, which sites to skip, which questions need a rule, and which tracks get replies. Also writes study plans for deep-technical questions."),
    ("Strategist", "Widens or tightens the search each day and adjusts the council's bar so the plan reaches 10 interviews."),
]


def _line(e: dict) -> tuple[str, str] | None:
    k = e["kind"]
    if k == "agent":
        return e.get("agent", "Agent"), e.get("text", "")
    if k == "source":
        return "Sourcer", f"Scanned the boards: {e.get('new', 0)} new postings, {e.get('eligible', 0)} eligible, {e.get('skipped', 0)} filtered out."
    if k == "llm_assist":
        a = e.get("answer")
        return "Answer assistant", f"{e.get('company', '')}: asked \u201c{(e.get('question') or '')[:90]}\u201d \u2192 " + (f"wrote \u201c{a[:110]}\u201d" if a else "declined (not known, or not safe to answer).")
    if k == "gmail_sync":
        return "Gmail tracker", f"Checked {e.get('messages', 0)} emails: {e.get('matched', 0)} matched applications, {e.get('updated', 0)} status changes."
    if k == "email":
        return "Gmail tracker", f"{e.get('company', '')}: {e.get('email_kind')}" + (f" \u2192 {e['new_status']}" if e.get("new_status") else "")
    if k == "recovery_state":
        return "Recovery agent", f"{e.get('company', '')} {e.get('title', '')}: {e.get('frm') or 'new'} to {e.get('to')}. {e.get('text', '')}"[:300]
    if k == "outreach_drafted":
        return "Recruiter agent", f"Drafted outreach for {e.get('count', 0)} applications."
    if k == "strategist":
        return "Strategist", " ".join(e.get("why", []))
    if k == "fit_skip":
        return "Fit council", f"Skipped {e.get('company', '')}: {'; '.join(e.get('vetoes') or []) or 'weighted fit below the bar'}."
    return None


@router.get("/api/control")
def control():
    """Control center: alerts, refused moves, source health, gone listings, eligibility reviews, evidence. Read-only; no credentials."""
    return controlcenter.build(_app().store, cfg=_app().cfg)


@router.get("/api/agents")
def agents():
    store, _agents_cache = _app().store, _app()._agents_cache
    now = time.time()
    if _agents_cache["v"] is not None and now - _agents_cache["t"] < 20:
        return _agents_cache["v"]
    events = store.list_events(700)
    today = today_ct().isoformat()
    per: dict[str, list] = {n: [] for n, _ in AGENTS}
    feed = []
    for e in events:                                         # newest first
        ln = _line(e)
        if not ln or ln[0] not in per:
            continue
        item = {"ts": e["ts"], "agent": ln[0], "text": ln[1], "job_id": e.get("job_id"), "company": e.get("company")}
        per[ln[0]].append(item); feed.append(item)
    def today_n(agent, pred=lambda e: True):
        return sum(1 for e in events if _line(e) and _line(e)[0] == agent and e["ts"][:10] == today and pred(e))
    counts = {
        "Sourcer": {"new today": sum(e.get("new", 0) for e in events if e["kind"] == "source" and e["ts"][:10] == today)},
        "Resume tailor": {"resumes today": today_n("Resume tailor")},
        "Fit council": {"reviewed today": today_n("Fit council"), "skipped": sum(1 for e in events if e["kind"] == "fit_skip" and e["ts"][:10] == today)},
        "Form filler": {"submitted": sum(1 for e in events if e["kind"] == "apply" and e.get("outcome") == "submitted" and e["ts"][:10] == today),
                        "held": sum(1 for e in events if e["kind"] == "apply" and e.get("outcome") == "held" and e["ts"][:10] == today)},
        "Answer assistant": {"answered": sum(1 for e in events if e["kind"] == "llm_assist" and e.get("answered") and e["ts"][:10] == today),
                             "declined": sum(1 for e in events if e["kind"] == "llm_assist" and not e.get("answered") and e["ts"][:10] == today)},
        "Gmail tracker": {"emails read": sum(e.get("messages", 0) for e in events if e["kind"] == "gmail_sync" and e["ts"][:10] == today)},
        "Recruiter agent": {"drafts": sum(e.get("count", 0) for e in events if e["kind"] == "outreach_drafted" and e["ts"][:10] == today)},
        "Capability agent": {k: v for k, v in collections.Counter((j.get("capability") or {}).get("verdict") for j in store.list_jobs() if j.get("capability")).items() if k},
        "Recovery agent": {"held reviewed": recovery.summary(store)["held"], "re-queued": recovery.summary(store)["requeued_total"]},
        "Sponsorship agent": {k: v for k, v in sponsorship.summary(store).get("status", {}).items()},
        "Duplicate agent": {"duplicates skipped": dedupe.stats(store)["duplicates_skipped"]},
        "QA agent": {k: v for k, v in qa.summary(store).items() if k in ("checked", "PASS", "FIX", "REVIEW", "BLOCK") and v},
        "Follow-up agent": {k: v for k, v in followup.summary(store).items() if v},
        "Interview prep agent": {k: v for k, v in prep.summary(store).items() if v},
        "Auditor": {"flags": len((store.get_setting("audit_report", {}) or {}).get("flags", []))},
        "Source scout": {"boards found": len(store.get_setting("discovered_boards", []) or []), "employers checked": int(store.get_setting("discover_offset", 0) or 0)},
        "Learning agent": {"plans written": len(store.get_setting("learning_plans", {})), "gaps logged": len(store.get_setting("learning_backlog", {})),
                           "sites blocked": len(store.get_setting("blocked_hosts", []) or []), "fields to teach": len(store.get_setting("field_gaps", {}) or {})},
        "Strategist": {"adjustments today": today_n("Strategist")},
    }
    cards = []
    for name, role in AGENTS:
        recent = per[name][:8]
        last = recent[0]["ts"] if recent else None
        age = (datetime.now(CT).astimezone().timestamp() - datetime.fromisoformat(last).timestamp()) if last else None
        cards.append({"name": name, "role": role, "last_ts": last, "working": age is not None and age < 480,
                      "counts": counts[name], "recent": recent})
    jobs = store.list_jobs()
    mem = store.get_setting("qa_memory", {})
    unans: dict[str, dict] = {}
    for j in jobs:
        if j["status"] not in ("Held", "Not applied"):
            continue
        for u in j.get("unanswered") or []:
            q = re.sub(r"\s*\(could not set\)|\*", "", u).strip()
            k = norm_q(q)
            if not k or k in mem or len(q) < 6:
                continue
            d = unans.setdefault(k, {"question": q, "count": 0, "example": j["company"]})
            d["count"] += 1
    gaps = collections.Counter(g for j in jobs for g in ((j.get("fit") or {}).get("gaps") or []))
    verdicts = collections.Counter(((j.get("fit") or {}).get("verdict")) for j in jobs if j.get("fit"))
    ev_llm = [e for e in events if e["kind"] == "llm_assist"]
    out = {"cards": cards, "journal": feed[:70],
           "lab": {"unanswered": sorted(unans.values(), key=lambda d: -d["count"])[:15],
                   "skill_gaps": gaps.most_common(12), "verdicts": dict(verdicts),
                   "qa": qa.summary(store), "audit": store.get_setting("audit_report", {}) or {}, "recovery": store.get_setting("recovery_queue", []) or [], "recovery_center": reconcile.summary(store), "holds": _holds(),
                   "capability": {"can": [{"area": a, "detail": d} for a, d in capability.CAN_DO], "cannot": [{"area": a, "detail": d} for a, d in capability.CANNOT_DO]},
                   "memory": [{"question": k, "answer": v} for k, v in sorted(mem.items()) if k != "owner_confirmed_wordings"][:60], "memory_size": len([k for k in mem if k != "owner_confirmed_wordings"]),
                   "assistant": {"asked": len(ev_llm), "answered": sum(1 for e in ev_llm if e.get("answered"))},
                   "learning": [{"question": e["question"], "count": e["count"], "companies": e["companies"],
                                 "plan": store.get_setting("learning_plans", {}).get(k)}
                                for k, e in sorted(store.get_setting("learning_backlog", {}).items(), key=lambda kv: -kv[1]["count"])][:12]}}
    _agents_cache.update(t=now, v=out)
    return out


@router.post("/api/qa/teach")
async def teach(request: Request):
    """Give the agents one answer; every future form with that question fills automatically."""
    store = _app().store
    b = await request.json()
    q, a = (b.get("question") or "").strip(), (b.get("answer") or "").strip()
    if not q or not a:
        raise HTTPException(400, "question and answer required")
    from .. import immigration as imm
    if imm.classify_question(q)["kind"] is not None or imm.topics(q) and re.search(r"sponsor|authori[sz]|visa|citizen|clearance|\bcpt\b|\bopt\b|\bead\b", q, re.I):
        raise HTTPException(409, "this is an immigration or work-authorization question: it is answered only from your verified facts and an approval for its exact wording (Immigration Answers page)")
    from .. import approvals
    from ..answers import _eeo_category
    if _eeo_category(q.lower(), []) or approvals._NOT_AN_ESSAY.search(q):
        raise HTTPException(409, "this is a voluntary self-identification question: it is answered only with the choices you approve for each job, never from saved answers")
    mem = dict(store.get_setting("qa_memory", {}))
    mem[norm_q(q)] = a[:1500]
    store.set_setting("qa_memory", mem)
    n = 0
    for j in store.list_jobs("Held"):                         # jobs held only for this question get another try
        if str(j.get("last_reason", "")).startswith("required fields") and any(norm_q(re.sub(r"\*|\(could not set\)", "", u)) == norm_q(q) for u in (j.get("unanswered") or [])):
            update_job(store, j["id"], attempts=0, taught_retry=True)
            set_status(store, j["id"], "Not applied"); n += 1
    _app()._agents_cache["v"] = None
    store.add_event(None, "agent", agent="Answer assistant", text=f"Learned from you: \u201c{q[:90]}\u201d. {n} held application(s) will retry.")
    return {"saved": True, "requeued": n}


@router.post("/api/qa/forget")
async def forget(request: Request):
    store = _app().store
    q = ((await request.json()).get("question") or "").strip()
    mem = dict(store.get_setting("qa_memory", {}))
    existed = mem.pop(norm_q(q), None) is not None
    store.set_setting("qa_memory", mem)
    _app()._agents_cache["v"] = None
    store.add_event(None, "qa_forget", by="dashboard", question_key=norm_q(q)[:160], existed=existed)       # the key only, never the answer
    return {"saved": True}
