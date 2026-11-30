"""Read-only Gmail lookup of verification messages for one employer-account registration, through the authorized connection JobAI already uses (gmail.readonly is enough).
It only LISTS and READS: it never sends, deletes, labels or opens a link. Each message is reduced to {from, to, subject, date, links, body_has_code} and handed to
accounts.match_verification_email, which decides whether it belongs to the registration. Not exercised against real Gmail here (tests use a stand-in service)."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from . import accounts as A, gmail_sync, mail_health

LINK = re.compile(r"https?://[^\s<>\"')\]]+", re.I)
CODE = re.compile(r"(verification|security|one[- ]time|access) code|\b\d{6}\b.{0,20}(is your|code)|code is\s*\d{4,8}", re.I)


def _header(headers: list[dict], name: str) -> str:
    return next((h["value"] for h in headers if h["name"].lower() == name.lower()), "")


def reduce_message(full: dict) -> dict:
    p = full.get("payload", {})
    text = gmail_sync._text(p) or full.get("snippet", "")
    try:
        date = parsedate_to_datetime(_header(p.get("headers", []), "Date")).astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError):
        date = datetime.fromtimestamp(int(full.get("internalDate", 0)) / 1000, timezone.utc).isoformat()
    links = [u.rstrip(".,;") for u in LINK.findall(text)][:12]
    return {"from": _header(p.get("headers", []), "From"), "to": _header(p.get("headers", []), "To"), "subject": _header(p.get("headers", []), "Subject"), "date": date,
            "links": links, "body_has_code": bool(CODE.search(text))}


def lookup(entry: dict, service=None, cfg=None, max_n: int = 10) -> dict:
    """{"messages": [...], "skipped": "", "code": GMAIL_OK}, or, when Gmail cannot be used, no messages and a skipped message naming the
    gmail_sync status code (GMAIL_NOT_CONFIGURED, GMAIL_SECRET_MISSING, GMAIL_SECRET_ACCESS_DENIED, GMAIL_TOKEN_EXPIRED_OR_REVOKED, GMAIL_TOKEN_LOAD_ERROR)."""
    if not _address(entry):
        # no address means no `to:` filter: the search would return every recent verification mail in the box. Nothing is read.
        code = gmail_sync.GMAIL_NO_APPLICANT_EMAIL
        return {"messages": [], "skipped": f"no application address for this registration ({code}); no verification mail read", "code": code}
    svc = service
    if svc is None:
        svc, st = gmail_sync.load_service(cfg)
        if svc is None:
            code, line = mail_health.skip_message(st, "no verification mail read")
            return {"messages": [], "skipped": line, "code": code}
    return {"messages": _read(svc, entry, max_n), "skipped": "", "code": gmail_sync.GMAIL_OK}


def messages_for(entry: dict, service=None, cfg=None, max_n: int = 10) -> list[dict]:
    """Recent messages sent to the application address since this registration started. [] when Gmail is not connected (lookup() says why)."""
    return lookup(entry, service, cfg, max_n)["messages"]


def _address(entry: dict) -> str:
    """The registration's address if it looks like one (no spaces or quotes that would change the Gmail query), else ''."""
    a = str((entry or {}).get("email") or "").strip()
    return a if re.fullmatch(r"[^@\s\"()<>]+@[^@\s\"()<>]+\.[A-Za-z]{2,}", a) else ""


def _read(svc, entry: dict, max_n: int) -> list[dict]:
    started = A._parse(entry.get("creation_started_at"))
    after = int(started.timestamp()) - 60 if started else 0
    q = f'to:{_address(entry)} after:{after} (verify OR confirm OR activate OR "security code" OR "verification code")'
    out = []
    for m in svc.users().messages().list(userId="me", q=q, maxResults=max_n).execute().get("messages", []):
        out.append(reduce_message(svc.users().messages().get(userId="me", id=m["id"], format="full").execute()))
    return out
