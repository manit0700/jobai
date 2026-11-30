"""Verification sessions and e-mail matching for applications (owner's email-verification plan, 2026-11-25, Phase 2). Local building block:
nothing here opens a page, reads Gmail, types a code or changes a job's status. The engine and the Gmail reader are wired to it in later
phases, each with the owner's approval.

A verification session is opened the moment a flow asks for verification. It names one job, one recipient address, one ATS and employer,
and expires (links after LINK_TTL_H, codes after CODE_TTL_MIN). A message is accepted for a session only when EVERY check passes:
  the session is open and unexpired; the job is not unresolved, uncertain, claimed or already submitted; the message went to the
  session's recipient; the sender belongs to the ATS family or the employer's own domain; the subject or body names the employer;
  the message arrived after the session opened (1 minute of clock slack) and before it expired; exactly one message qualifies; and
  verification_policy says the step is AUTOMATABLE. Only then is a link returned. A code value is never returned or stored.

Audit events never hold a code, a link with its token, or a message body: only the job, the session id, a hash of the message id,
the sender's domain, a link's host and the reasons."""
from __future__ import annotations

import hashlib
import re
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from . import verification_policy as vp
from .accounts import SENDER_FAMILIES, _host_ok, link_problem
from .store import SUBMITTED_STATUSES, update_job

LINK_TTL_H = 24
CODE_TTL_MIN = 15
CLOCK_SLACK = timedelta(minutes=1)
OPEN, USED, EXPIRED, REJECTED, OWNER_STEP = "open", "used", "expired", "rejected", "owner_step"
FIELD = "verification_session"


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(timezone.utc)


def _parse(ts) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _hash(s) -> str:
    return hashlib.sha256(str(s or "").encode()).hexdigest()[:12]


def _domain(addr: str) -> str:
    a = re.sub(r".*<([^>]+)>.*", r"\1", str(addr or "")).strip().lower()
    return a.rsplit("@", 1)[-1] if "@" in a else ""


def _audit(store, job_id: str, kind: str, **fields) -> None:
    store.add_event(job_id, kind, **fields)


def blocked(job: dict) -> str:
    """Why no verification may be acted on for this job (empty = none). The 30 unresolved applications and every uncertain or submitted job
    stay exactly as they are: a matching message for them is evidence for the owner, nothing more."""
    from . import dedupe, unresolved
    if unresolved.is_unresolved(job):
        return "the application is on the owner's unresolved list"
    if job.get("status") in SUBMITTED_STATUSES:
        return "the application is already submitted"
    if job.get("submit_claim"):
        return "an attempt holds a claim on this job"
    if dedupe._uncertain(job):
        return "an earlier submission may exist (uncertain)"
    return ""


def open_session(store, job: dict, kind: str, recipient: str, ats: str = "", employer_host: str = "", account_approved: bool = False,
                 now: datetime | None = None) -> dict:
    """Start a session for one verification step and record why it is (or is not) automatable."""
    now = _now(now)
    ttl = timedelta(hours=LINK_TTL_H) if kind == "account_link" else timedelta(minutes=CODE_TTL_MIN)
    ats = str(ats or job.get("ats") or "").lower()
    s = {"id": uuid.uuid4().hex[:16], "kind": kind, "ats": ats, "employer": job.get("company") or "", "title": job.get("title") or "",
         "recipient": str(recipient or "").strip().lower(), "employer_host": str(employer_host or "").lower(), "account_approved": bool(account_approved),
         "started_at": now.isoformat(timespec="seconds"), "expires_at": (now + ttl).isoformat(timespec="seconds"), "state": OPEN, "used_at": None}
    pol = vp.classify(kind, ats, account_approved=account_approved, links=["x"] if kind == "account_link" else None)
    if pol["verdict"] != vp.AUTOMATABLE:
        s["state"] = OWNER_STEP
    update_job(store, job["id"], **{FIELD: s})
    _audit(store, job["id"], "verification_requested", session=s["id"], vkind=kind, ats=ats, verdict=pol["verdict"], reasons=pol["reasons"][:3])
    if s["state"] == OWNER_STEP:
        _audit(store, job["id"], "verification_owner_step", session=s["id"], why="; ".join(pol["reasons"])[:200])
    return s


def check(msg: dict, session: dict, job: dict, now: datetime | None = None) -> dict:
    """Does this one message complete this session? msg = {id, from, to, subject, date (iso), text, links}. Returns {ok, link, verdict, reasons}."""
    now = _now(now)
    why: list[str] = []
    if session.get("state") != OPEN:
        why.append(f"the session is {session.get('state')}")
    exp, started, sent = _parse(session.get("expires_at")), _parse(session.get("started_at")), _parse(msg.get("date"))
    if exp is None or now >= exp:
        why.append("the session has expired")
    if b := blocked(job):
        why.append(b)
    if session.get("recipient") and session["recipient"] not in str(msg.get("to") or "").lower():
        why.append("the message was not sent to the address used on this application")
    sdom = _domain(msg.get("from"))
    allowed = set(SENDER_FAMILIES.get(session.get("ats", ""), ())) | ({".".join(session["employer_host"].split(".")[-2:])} if session.get("employer_host") else set())
    if not sdom or not _host_ok(sdom, allowed):
        why.append(f"the sender domain {sdom or 'unknown'} does not belong to {session.get('ats') or 'the ATS'} or the employer")
    words = f"{msg.get('subject') or ''}\n{msg.get('text') or ''}".lower()
    emp = str(session.get("employer") or "").lower().strip()
    if not emp or emp not in words:
        why.append("the message does not name this employer")
    if sent is None or (started and sent < started - CLOCK_SLACK) or (exp and sent > exp):
        why.append("the message is from before this session or after it expired")
    pol = vp.classify(session.get("kind", "unknown"), session.get("ats", ""), text=words, links=msg.get("links") or [], account_approved=session.get("account_approved", False))
    if pol["verdict"] != vp.AUTOMATABLE:
        why += pol["reasons"]
    link = None
    if not why and session.get("kind") == "account_link":
        hosts = allowed | ({session["employer_host"]} if session.get("employer_host") else set())
        for u in msg.get("links") or []:
            if link_problem(u, hosts) is None:
                link = u
                break
        if link is None:
            why.append("no link in the message passes the link checks")
    return {"ok": not why, "link": link if not why else None, "verdict": pol["verdict"], "reasons": why}


def choose(store, job: dict, messages: list[dict], now: datetime | None = None) -> dict:
    """Pick the one message that completes the job's open session. Zero or several qualifying messages = nothing is acted on. Every rejection is logged."""
    s = job.get(FIELD) or {}
    if not s:
        return {"ok": False, "link": None, "reasons": ["no verification session on this job"]}
    good = []
    for m in messages:
        r = check(m, s, job, now)
        _audit(store, job["id"], "verification_mail_seen", session=s.get("id"), msg=_hash(m.get("id")), sender=_domain(m.get("from")))
        if r["ok"]:
            good.append((m, r))
        else:
            _audit(store, job["id"], "verification_mail_rejected", session=s.get("id"), msg=_hash(m.get("id")), reasons=r["reasons"][:4])
    if len(good) != 1:
        why = "no message qualifies" if not good else f"{len(good)} messages qualify: ambiguous, nothing is acted on"
        if good:
            _audit(store, job["id"], "verification_mail_rejected", session=s.get("id"), reasons=[why])
        return {"ok": False, "link": None, "reasons": [why]}
    m, r = good[0]
    return {"ok": True, "link": r["link"], "msg": _hash(m.get("id")), "reasons": []}


def mark_used(store, job_id: str, session_id: str, link: str | None = None, now: datetime | None = None) -> bool:
    """Single use: the session moves to 'used' once, and only if it is still the open session it was. Returns False otherwise."""
    job = store.get_job(job_id) or {}
    s = dict(job.get(FIELD) or {})
    if s.get("id") != session_id or s.get("state") != OPEN:
        return False
    s.update(state=USED, used_at=_now(now).isoformat(timespec="seconds"))
    update_job(store, job_id, **{FIELD: s})
    _audit(store, job_id, "verification_link_followed", session=session_id, host=(urlsplit(link).hostname or "") if link else None)
    return True


def expire_sessions(store, now: datetime | None = None) -> list[str]:
    """Sweep: every open session past its expiry becomes 'expired'. The job's status is not touched (a held job stays held)."""
    now = _now(now)
    out = []
    for j in store.list_jobs():
        s = j.get(FIELD) or {}
        exp = _parse(s.get("expires_at"))
        if s.get("state") == OPEN and exp and now >= exp:
            update_job(store, j["id"], **{FIELD: {**s, "state": EXPIRED}})
            _audit(store, j["id"], "verification_expired", session=s.get("id"))
            out.append(j["id"])
    return out
