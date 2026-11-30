"""Gmail health for the dashboard and the status page, and the one skip line every Gmail caller uses. Stored state only: nothing here loads a token,
calls a Google API or sends anything. The codes are gmail_sync's (load_service, plus GMAIL_NO_APPLICANT_EMAIL and GMAIL_API_ERROR from sync)."""
from __future__ import annotations

import os

from .config import Config
from .gmail_sync import (GMAIL_API_ERROR, GMAIL_FIX, GMAIL_NO_APPLICANT_EMAIL, GMAIL_NOT_CONFIGURED, GMAIL_OK, GMAIL_SECRET_ACCESS_DENIED,
                         GMAIL_SECRET_MISSING, GMAIL_TOKEN_EXPIRED_OR_REVOKED, GMAIL_TOKEN_LOAD_ERROR, SYNC_FINISHED_KEY, _iso)

# The plain next step for the owner, per code (the dashboard shows it as the action). Never a token value.
GMAIL_ACTION = {
    GMAIL_OK: "nothing to do",
    GMAIL_NOT_CONFIGURED: "connect Gmail once (read-only): run scripts/gmail_auth.py path/to/client_secret.json --local",
    GMAIL_SECRET_MISSING: "run scripts/gmail_auth.py path/to/client_secret.json --cloud to store the token in Secret Manager",
    GMAIL_SECRET_ACCESS_DENIED: "give the runtime service account the Secret Manager Secret Accessor role on the Gmail token secret",
    GMAIL_TOKEN_EXPIRED_OR_REVOKED: "authorize Gmail again: run scripts/gmail_auth.py path/to/client_secret.json --local (or --cloud)",
    GMAIL_TOKEN_LOAD_ERROR: "save a fresh token: run scripts/gmail_auth.py path/to/client_secret.json --local (or --cloud)",
    GMAIL_NO_APPLICANT_EMAIL: "set applicant_email in config.toml (or APPLICANT_EMAIL), then run jobai sync",
    GMAIL_API_ERROR: "nothing to do now; the next sync retries (run jobai sync to try sooner)",
}
GMAIL_ERROR_CODES = (GMAIL_SECRET_MISSING, GMAIL_SECRET_ACCESS_DENIED, GMAIL_TOKEN_EXPIRED_OR_REVOKED, GMAIL_TOKEN_LOAD_ERROR)   # Gmail was set up and is broken


def skip_message(st: dict, what: str = "nothing was read") -> tuple[str, str]:
    """(code, one line) for a caller that skips because Gmail is unavailable: 'gmail unavailable (CODE): reason; <what>'. The same shape everywhere."""
    code = (st or {}).get("code") or GMAIL_TOKEN_LOAD_ERROR
    return code, f"gmail unavailable ({code}): {(st or {}).get('reason') or GMAIL_FIX.get(code, '')}; {what}"


def token_source() -> str | None:
    """Where a Gmail token would be loaded from ('env', 'local_file', 'secret_manager'), or None. Checks only that one exists; never reads it."""
    if os.getenv("GMAIL_TOKEN_JSON"):
        return "env"
    from . import home
    try:
        if home.gmail_token_path().is_file():
            return "local_file"
    except OSError:
        pass
    return "secret_manager" if os.getenv("GMAIL_TOKEN_SECRET") else None


def health(store, cfg: Config) -> dict:
    """The dashboard's Gmail health, from stored state only (the status the last sync recorded, the last finished sync, the applicant email):
    {connected, code, reason, source, checked_at, last_sync_at, action}. It loads no token and calls no Google API; it never carries a token value.
    code is None only when a token exists but no sync has checked it yet."""
    stored = store.get_setting("gmail_auth_status", None) or {}
    present = token_source()
    last = store.get_setting(SYNC_FINISHED_KEY, None)
    if not last:
        epoch = store.get_setting("gmail_last_sync", None)          # older stores: the sync cursor, saved 10 minutes behind the finish
        last = _iso(int(epoch) + 600) if isinstance(epoch, (int, float)) and epoch > 0 else None
    code, source, reason = stored.get("code"), stored.get("source"), stored.get("reason")
    if not str(getattr(cfg, "applicant_email", "") or "").strip():
        code, reason = GMAIL_NO_APPLICANT_EMAIL, GMAIL_FIX[GMAIL_NO_APPLICANT_EMAIL]
    elif code == GMAIL_NOT_CONFIGURED and present:
        code, source, reason = None, present, "a Gmail token was added after the last check; the next sync checks it"
    elif not code:
        code, source, reason = (None, present, "a Gmail token exists but no sync has checked it yet") if present else (GMAIL_NOT_CONFIGURED, None, GMAIL_FIX[GMAIL_NOT_CONFIGURED])
    action = GMAIL_ACTION.get(code) if code else "run jobai sync to check the Gmail connection"
    return {"connected": code == GMAIL_OK, "code": code, "reason": str(reason or GMAIL_FIX.get(code or "", ""))[:300], "source": source,
            "checked_at": stored.get("at"), "last_sync_at": last, "action": action or GMAIL_ACTION[GMAIL_TOKEN_LOAD_ERROR]}
