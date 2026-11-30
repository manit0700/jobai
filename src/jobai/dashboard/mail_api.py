"""Mail JSON API for the dashboard: Gmail health and the mail found for applications.

Registered on the dashboard app by app.py (`register`, like owner_api). Every route needs the dashboard login (`authed`). Both routes are read-only
and are computed from stored state only: no token is loaded, no Google API is called, and nothing is sent.

  GET /api/mail/health        mail_health.health(): {connected, code, reason, source, checked_at, last_sync_at, action}. Never a token value.
  GET /api/mail/events?limit  the mail Gmail sync recorded, newest first: {items: [{job_id, company, kind, received_at, matched, message_hash}]}.
                              kind is receipt | interview | offer | rejection | other (an assessment is 'other'; `email_kind` keeps the classifier's word).
                              Extra fields: unresolved (matched, but the mail changed nothing), email_kind, recorded_at (when sync logged it).
                              Never a subject, a body, a sender or a Gmail message id."""
from __future__ import annotations

from typing import Callable

from fastapi import Depends, FastAPI, Query

from .. import mail_health

KINDS = {"received": "receipt", "interview": "interview", "offer": "offer", "rejected": "rejection"}
SOURCES = ("email", "email_ambiguous")          # gmail_sync.sync writes one 'email' event per matched message, 'email_ambiguous' when it refused to match
MAX_LIMIT, SCAN = 500, 3000


def _item(e: dict) -> dict:
    raw = e.get("email_kind")
    return {"job_id": e.get("job_id") if e.get("kind") == "email" else None,
            "company": str(e.get("company") or "")[:80] or None,
            "kind": KINDS.get(raw, "other"),
            "received_at": e.get("received_at"),
            "matched": e.get("kind") == "email",
            "unresolved": bool(e.get("unresolved")),          # matched, but on the owner's unresolved list: the mail changed nothing
            "message_hash": e.get("message_hash"),
            "email_kind": raw if isinstance(raw, str) else None,
            "recorded_at": e.get("ts")}


def events(store, limit: int = 50) -> dict:
    """Mail events from the events collection, one per message (a re-read message is listed once, by its hash). Older events written before the hash
    was recorded have message_hash None and received_at None. Only the fields above are copied: the subject stored on the event is never returned."""
    limit = max(1, min(int(limit), MAX_LIMIT))
    out, seen = [], set()
    for e in store.list_events(SCAN):
        if e.get("kind") not in SOURCES:
            continue
        mh = e.get("message_hash")
        if mh and mh in seen:
            continue
        if mh:
            seen.add(mh)
        out.append(_item(e))
        if len(out) >= limit:
            break
    return {"items": out}


def register(app: FastAPI, get_store: Callable, authed: Callable, cfg) -> None:
    """Add the mail routes to `app`. `get_store` returns the dashboard's store at call time; `cfg` is the dashboard's Config (applicant email)."""
    auth = [Depends(authed)]

    @app.get("/api/mail/health", dependencies=auth)
    def mail_health_view():
        return mail_health.health(get_store(), cfg)

    @app.get("/api/mail/events", dependencies=auth)
    def mail_events(limit: int = Query(50, ge=1, le=MAX_LIMIT)):
        return events(get_store(), limit)
