"""Phase 10: the control-center view. One read-only picture of what needs the owner: alerts, refused moves, source health, gone listings,
eligibility reviews, submission evidence, uncertain submissions and resume versions.

Everything here is derived from the store; nothing is written. Nothing in the output is a credential: jobs are reduced to an allow-list of
fields, free text is scrubbed (secret-looking assignments, long tokens, URL query strings) and truncated, and settings other than the
source-health record are never read."""
from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timedelta, timezone

from . import alerts, bank, confirmation, decision, optimize, provenance, reconcile
from .config import load_config
from .store import SUBMITTED_STATUSES

LIMIT = 20                                    # rows shown per list; the counts above them are always complete
STALE_AFTER = timedelta(hours=48)
QUEUE_STATUSES = {"Not applied", "Resume Ready", "Ready to Submit"}

_SECRET = re.compile(r"(?i)\b(password|passwd|pwd|token|secret|api[_-]?key|authorization|cookie|session)\b\s*[:=]\s*(?:(?:bearer|basic)\s+)?\S+|\bbearer\s+\S+")
_QUERY = re.compile(r"(https?://[^\s?#]+)[?#]\S*")
_LONG = re.compile(r"[A-Za-z0-9_\-+/=]{32,}")


def scrub(text, n: int = 200) -> str:
    """Free text made safe to show: secret-looking assignments, URL query strings and long opaque strings are removed."""
    s = _QUERY.sub(r"\1", str(text or ""))
    s = _SECRET.sub("[hidden]", s)
    s = _LONG.sub("[hidden]", s)
    return s[:n]


def _job(j: dict, **extra) -> dict:
    return {"id": j.get("id"), "company": scrub(j.get("company"), 80), "title": scrub(j.get("title"), 100), "status": j.get("status"), **extra}


def _parse(ts):
    try:
        d = datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


# --- blocks ---------------------------------------------------------------------------------------------------------------------
def alerts_block(store) -> dict:
    rows = alerts.recent(store, 1000)
    shown = [{"ts": e.get("ts"), "severity": e.get("severity"), "code": e.get("code"), "text": scrub(e.get("text"), 300),
              "job_id": e.get("job_id"), "company": scrub(e.get("company"), 80), "title": scrub(e.get("title"), 100)} for e in rows[:50]]
    return {"total": len(rows), "by_severity": dict(Counter(e.get("severity") for e in rows)), "by_code": dict(Counter(e.get("code") for e in rows)),
            "items": shown, "refused": [a for a in shown if a["code"] == "TRANSITION_REFUSED"][:LIMIT]}


def source_status(e: dict, now: datetime) -> str:
    if int(e.get("consecutive_failures") or 0) > 0:
        return "failing"
    ran = _parse(e.get("last_run"))
    if ran is None or now - ran > STALE_AFTER:
        return "stale"
    if int(e.get("last_count") or 0) == 0:
        return "empty"
    return "ok"


def sources_block(store, now: datetime) -> dict:
    health = store.get_setting("source_health", {}) or {}
    rows = [{"name": scrub(name, 60), "status": source_status(e, now), "last_run": e.get("last_run"), "last_ok_at": e.get("last_ok_at"),
             "last_count": int(e.get("last_count") or 0), "consecutive_failures": int(e.get("consecutive_failures") or 0),
             "boards_ok": int(e.get("boards_ok") or 0), "boards_failed": int(e.get("boards_failed") or 0), "last_error": scrub(e.get("last_error"), 160)}
            for name, e in sorted(health.items())]
    order = {"failing": 0, "stale": 1, "empty": 2, "ok": 3}
    rows.sort(key=lambda r: (order[r["status"]], r["name"]))
    return {"items": rows, "by_status": dict(Counter(r["status"] for r in rows))}


def listings_block(jobs: list[dict]) -> dict:
    gone = [j for j in jobs if provenance.listing_gone(j)]
    wasted = [j for j in gone if j.get("status") in QUEUE_STATUSES]
    gaps = Counter(g for j in jobs for g in provenance.gaps(j))
    return {"gone": len(gone), "gone_in_queue": len(wasted), "by_status": dict(Counter(j.get("status") for j in gone)),
            "items": [_job(j, gone_at=j.get("listing_gone_at")) for j in sorted(wasted, key=lambda j: str(j.get("listing_gone_at")), reverse=True)[:LIMIT]],
            "jobs": len(jobs), "gaps": dict(gaps), "legacy": sum(1 for j in jobs if (j.get("provenance") or {}).get("legacy")),
            "by_source": dict(Counter((j.get("provenance") or {}).get("source") or j.get("source") or "unknown" for j in jobs))}


def eligibility_block(jobs: list[dict]) -> dict:
    states = Counter((j.get("eligibility") or {}).get("state") or "unrecorded" for j in jobs)
    review = [j for j in jobs if j.get("status") == "Held" and j.get("last_code") == decision.REVIEW_CODE]
    reasons = Counter(scrub(r, 70) for j in jobs if j.get("status") == "Skipped" for r in (j.get("skip_reasons") or [])[:1])
    return {"by_state": dict(states), "review_total": len(review),
            "review": [_job(j, reason=scrub(j.get("last_reason"), 240)) for j in review[:LIMIT]],
            "top_skip_reasons": reasons.most_common(10)}


def evidence_kind(j: dict) -> str:
    from . import unresolved
    if unresolved.is_unresolved(j):                     # owner's unresolved list: its stored email is not counted as evidence
        return "unresolved"
    c = j.get("confirmation")
    if isinstance(c, dict) and c.get("kind"):
        return str(c["kind"])
    if j.get("confirmed_at"):
        return "email"
    if j.get("mode") == "manual":
        return "owner"
    if (j.get("qa_post") or {}).get("verified") in ("confirmed", "likely"):
        return "post_submit"
    return "none"


def evidence_block(jobs: list[dict]) -> dict:
    sent = [j for j in jobs if j.get("status") in SUBMITTED_STATUSES]
    kinds = Counter(evidence_kind(j) for j in sent)
    none = [j for j in sent if j.get("mode") != "manual" and not confirmation.has_evidence(j)]
    pending = [j for j in jobs if j.get("recovery_state") and j["recovery_state"] not in reconcile.FINAL]
    may_exist = [j for j in pending if reconcile.submission_may_exist(j)]                      # Submit was pressed: an application may exist, so it is never blindly retried
    waiting = [j for j in pending if not reconcile.submission_may_exist(j)]                    # stopped before Submit (CAPTCHA, login): nothing was sent
    return {"submitted": len(sent), "by_evidence": dict(kinds), "unverified": len(none),
            "unverified_items": [_job(j, applied_at=j.get("applied_at")) for j in none[:LIMIT]],
            "uncertain": len(may_exist), "uncertain_by_state": dict(Counter(j["recovery_state"] for j in may_exist)),
            "uncertain_items": [_job(j, state=j["recovery_state"], since=j.get("recovery_since")) for j in may_exist[:LIMIT]],
            "waiting": len(waiting), "waiting_by_state": dict(Counter(j["recovery_state"] for j in waiting)),
            "waiting_items": [_job(j, state=j["recovery_state"], since=j.get("recovery_since")) for j in waiting[:LIMIT]]}


def resumes_block(jobs: list[dict]) -> dict:
    current, c = bank.fingerprint(), Counter()
    for j in jobs:
        if not j.get("has_resume"):
            continue
        v = j.get("resume_version")
        c["unversioned" if not isinstance(v, dict) else "current" if v.get("bank") == current else "older_bank"] += 1
    return {"bank": current, "by_version": dict(c)}


def optimization_block(store, jobs: list[dict], cfg, now: datetime) -> dict:
    r = optimize.analyse(jobs, now)
    open_ = [p for p in optimize.proposals(store) if p.get("status") == "proposed"]
    return {"verified": r["verified"], "unverified": r["unverified"], "too_recent": r["too_recent"], "cohort": r["cohort"], "min_n": r["min_n"],
            "wait_days": r["wait_days"], "groups": {d: {scrub(k, 40): g for k, g in by.items()} for d, by in r["groups"].items()},
            "proposals": [{"id": p["id"], "kind": p["kind"], "dimension": p["dimension"], "text": scrub(p["text"], 500), "origin": p.get("origin")}
                          for p in open_[:LIMIT]],
            "decided": sum(1 for p in optimize.proposals(store) if p.get("status") in ("accepted", "rejected")),
            "thresholds": optimize.thresholds(store, cfg)}


def access_block(cfg) -> dict:
    """How the dashboard is protected. Only whether things are set, never their values."""
    return {"open": bool(cfg.open_dashboard), "password_set": bool(cfg.dashboard_password), "link_set": bool(cfg.link_token),
            "weak_session_secret": cfg.session_secret == "dev-only-change-me", "store": cfg.store}


def attention(a: dict, s: dict, ev: dict, el: dict, ls: dict, op: dict | None = None, ac: dict | None = None) -> list[dict]:
    """The short list at the top: what the owner should look at first, most serious first."""
    out = []
    if ac and ac["open"]:
        out.append({"level": "critical", "text": "The dashboard is OPEN: anyone with its web address can read these pages, including company names and job titles. "
                                                 "Close it with deploy/release.sh access close --yes"})
    if ac and ac["store"] == "firestore" and ac["weak_session_secret"]:
        out.append({"level": "critical", "text": "The session secret is the built-in default, so logins can be forged"})
    crit = a["by_severity"].get("critical", 0)
    if crit:
        out.append({"level": "critical", "text": f"{crit} critical alert(s): a submission may exist without a record, or a run broke"})
    if ev["uncertain"]:
        out.append({"level": "critical", "text": f"{ev['uncertain']} submission(s) uncertain: check before anything is retried"})
    if ev["waiting"]:
        out.append({"level": "warning", "text": f"{ev['waiting']} application(s) stopped before Submit (CAPTCHA or login) and are waiting for you; none was sent"})
    if ev["unverified"]:
        out.append({"level": "warning", "text": f"{ev['unverified']} Applied job(s) with no recorded evidence"})
    bad = s["by_status"].get("failing", 0)
    if bad:
        out.append({"level": "warning", "text": f"{bad} posting source(s) failing"})
    if el["review_total"]:
        out.append({"level": "warning", "text": f"{el['review_total']} job(s) held for an eligibility question only you can settle"})
    if op and op["thresholds"]["drifted"]:
        out.append({"level": "warning", "text": "threshold(s) differ from their defaults: " + ", ".join(op["thresholds"]["drifted"]) + ". Nothing changes them but you"})
    if op and op["proposals"]:
        n = len([p for p in op["proposals"] if p["kind"] != "info"])
        if n:
            out.append({"level": "info", "text": f"{n} suggestion(s) waiting for your decision; none is applied"})
    if ls["gone_in_queue"]:
        out.append({"level": "info", "text": f"{ls['gone_in_queue']} queued job(s) were taken down by the employer and will not be picked"})
    return out


def immigration_block(store, now: datetime) -> dict:
    """The answer engine at a glance: mode, review queue, flags on past applications (counts and the worst few), guidance freshness. No documents, no answers' source text."""
    try:
        from . import immigration_review as rev
        d = now.date()
        s, aud = rev.summary(store, d), rev.audit_submitted(store, d)
        return {**{k: s[k] for k in ("mode", "profile_version", "policies_active", "review_queue", "review_by_state", "audit_flags", "unknown_facts")},
                "guidance_recheck_due": s["guidance"]["recheck_due"], "guidance_stale": s["guidance"]["stale"],
                "worst_flags": [{k: f[k] for k in ("company", "title", "severity", "why", "wording", "recorded_answer")} for f in aud if f["severity"] == "HIGH"][:10]}
    except Exception as e:  # noqa: BLE001 - one block failing must not take the page down
        return {"error": f"{type(e).__name__}"}


def accounts_block(store) -> dict:
    try:
        from . import accounts
        s = accounts.summary(store)
        return {"policy": s["policy"], "by_state": s["by_state"], "total": len(s["accounts"]), "needs_action": [{k: a[k] for k in ("employer", "ats", "state", "needs_owner_action")} for a in s["needs_action"]][:20]}
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}"}


def recruiters_block(store) -> dict:
    try:
        from . import recruiter_discovery as rd
        o = rd.outreach(store)
        return {**rd.analytics(store), "drafts_waiting": sum(1 for x in o.values() if x["status"] == "drafted")}
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}"}


def run_state_block(store) -> dict:
    try:
        from . import runstate
        return {**runstate.get(store), "work": runstate.allowed_work(store)}
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}"}


def learning_block(store) -> dict:
    """The last learning run, compact: funnel rates, failures by stage, and the top proposals (each one is a proposal for the owner; none is applied)."""
    r = store.get_setting("learning_report")
    if not r:
        return {"ran": False}
    return {"ran": True, "at": r.get("at"), "rates": {k: {"k": v.get("k"), "n": v.get("n"), "rate": v.get("rate"), "enough": v.get("enough")} for k, v in r["metrics"]["rates"].items()},
            "counts": r["metrics"]["counts"], "cost_per_confirmed_usd": r["metrics"].get("cost_per_confirmed_usd"), "failures_by_stage": r.get("failures_by_stage"),
            "failures_by_recovery": r.get("failures_by_recovery"), "proposals": [{k: h[k] for k in ("title", "area", "affected", "priority", "needs_review", "activation")} for h in r.get("hypotheses", [])[:8]]}


def build(store, now: datetime | None = None, cfg=None) -> dict:
    now = now or datetime.now(timezone.utc)
    cfg = cfg or load_config()
    jobs = store.list_jobs()
    a, s = alerts_block(store), sources_block(store, now)
    ev, el, ls, op = evidence_block(jobs), eligibility_block(jobs), listings_block(jobs), optimization_block(store, jobs, cfg, now)
    ac = access_block(cfg)
    im, rs, lb, ac2 = immigration_block(store, now), run_state_block(store), learning_block(store), accounts_block(store)
    rc = recruiters_block(store)
    rc = recruiters_block(store)
    att = attention(a, s, ev, el, ls, op, ac)
    if im.get("review_queue"):
        att.append({"level": "warning", "text": f"{im['review_queue']} immigration question(s) in waiting applications need your confirmation (Answers section); none is answered without it"})
    if (im.get("audit_flags") or {}).get("HIGH"):
        att.append({"level": "warning", "text": f"{im['audit_flags']['HIGH']} previously submitted application(s) may contain an immigration answer the verified facts do not support: review them (nothing was changed or sent)"})
    if im.get("guidance_recheck_due"):
        att.append({"level": "warning", "text": "official immigration guidance is older than 90 days: recheck it before relying on it"})
    if ac2.get("needs_action"):
        att.append({"level": "warning", "text": f"{len(ac2['needs_action'])} employer account(s) need you (login problem, verification, CAPTCHA or a missing credential); see Accounts"})
    if rc.get("drafts_waiting"):
        att.append({"level": "info", "text": f"{rc['drafts_waiting']} recruiter outreach draft(s) wait for your approval; nothing is sent by JobAI"})
    if rs.get("mode") in ("PAUSED", "PAUSING"):
        att.append({"level": "info", "text": f"automation is {rs['mode']}: no new submission starts (discovery, sync, reconcile and learning continue)"})
    return {"generated_at": now.isoformat(timespec="seconds"), "attention": att, "access": ac, "alerts": a, "sources": s,
            "listings": ls, "eligibility": el, "evidence": ev, "resumes": resumes_block(jobs), "optimization": op, "immigration": im, "run_state": rs, "learning": lb, "accounts": ac2, "recruiters": rc}
