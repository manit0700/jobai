"""Gmail token loading: each failure has its own code and reason, none of them leaks a token value, and an unusable token still means no Gmail sync."""
import json
import logging

import pytest
from google.api_core import exceptions as gexc
from google.auth.exceptions import RefreshError
from google.cloud import secretmanager

from jobai import gmail_sync
from jobai.config import load_config
from jobai.store import SqliteStore

FAKE_TOKEN = "ya29.FAKE-TOKEN-VALUE-never-logged"           # a made-up value: it must never appear in a status, an event, a setting or the log


@pytest.fixture
def st(tmp_path, monkeypatch):
    monkeypatch.delenv("GMAIL_TOKEN_JSON", raising=False)
    monkeypatch.delenv("GMAIL_TOKEN_SECRET", raising=False)
    return SqliteStore(str(tmp_path / "g.sqlite"))


def _secret_raises(monkeypatch, exc):
    monkeypatch.setenv("GMAIL_TOKEN_SECRET", "gmail-token")

    class Client:
        def access_secret_version(self, name):
            raise exc
    monkeypatch.setattr(secretmanager, "SecretManagerServiceClient", Client)


def _no_leak(st, caplog, *extra):
    blob = json.dumps([st.list_events(50), st.get_setting("gmail_auth_status"), *extra], default=str) + caplog.text
    assert FAKE_TOKEN not in blob and "refresh_token" not in blob


def test_no_token_configured_is_not_configured(st):
    svc, s = gmail_sync.load_service(load_config())
    assert svc is None and s["code"] == gmail_sync.GMAIL_NOT_CONFIGURED and not s["ok"]
    out = gmail_sync.sync(st, load_config())
    assert out == {"skipped": "gmail not authorized (run scripts/gmail_auth.py once)", "code": gmail_sync.GMAIL_NOT_CONFIGURED}
    assert not any(e["kind"] == "gmail_auth_error" for e in st.list_events(20))        # never connected is not an error event


@pytest.mark.parametrize("exc, code", [
    (gexc.NotFound(f"Secret [gmail-token] not found {FAKE_TOKEN}"), gmail_sync.GMAIL_SECRET_MISSING),
    (gexc.PermissionDenied(f"Permission denied on resource {FAKE_TOKEN}"), gmail_sync.GMAIL_SECRET_ACCESS_DENIED),
    (gexc.ServiceUnavailable(f"backend down {FAKE_TOKEN}"), gmail_sync.GMAIL_TOKEN_LOAD_ERROR),
    (RuntimeError(f"something odd {FAKE_TOKEN}"), gmail_sync.GMAIL_TOKEN_LOAD_ERROR),
], ids=["not-found", "permission-denied", "unavailable", "other"])
def test_secret_manager_failures_get_distinct_codes(st, monkeypatch, caplog, exc, code):
    _secret_raises(monkeypatch, exc)
    caplog.set_level(logging.WARNING)
    svc, s = gmail_sync.load_service(load_config())
    assert svc is None and s["code"] == code and s["source"] == "secret_manager" and s["error_type"] == type(exc).__name__
    out = gmail_sync.sync(st, load_config())                                         # no Gmail call is possible: there is no service
    assert out["code"] == code and out["skipped"] == s["reason"]
    saved = st.get_setting("gmail_auth_status")
    assert saved["code"] == code and saved["error_type"] == type(exc).__name__
    assert [e["code"] for e in st.list_events(20) if e["kind"] == "gmail_auth_error"] == [code]
    assert f'"code": "{code}"' in caplog.text
    _no_leak(st, caplog, s, out)


def test_codes_are_distinct_and_have_reasons():
    codes = [gmail_sync.GMAIL_NOT_CONFIGURED, gmail_sync.GMAIL_SECRET_MISSING, gmail_sync.GMAIL_SECRET_ACCESS_DENIED,
             gmail_sync.GMAIL_TOKEN_EXPIRED_OR_REVOKED, gmail_sync.GMAIL_TOKEN_LOAD_ERROR]
    assert len(set(codes)) == len(codes) and len({gmail_sync.GMAIL_FIX[c] for c in codes}) == len(codes)


def test_a_repeated_failure_adds_one_event_but_a_change_adds_another(st, monkeypatch):
    _secret_raises(monkeypatch, gexc.NotFound("missing"))
    for _ in range(3):
        gmail_sync.sync(st, load_config())
    _secret_raises(monkeypatch, gexc.PermissionDenied("denied"))
    gmail_sync.sync(st, load_config())
    assert [e["code"] for e in st.list_events(20) if e["kind"] == "gmail_auth_error"] == [gmail_sync.GMAIL_SECRET_ACCESS_DENIED, gmail_sync.GMAIL_SECRET_MISSING]
    assert st.get_setting("gmail_auth_status")["code"] == gmail_sync.GMAIL_SECRET_ACCESS_DENIED


def test_a_malformed_token_is_a_load_error_not_a_crash(st, monkeypatch, caplog):
    monkeypatch.setenv("GMAIL_TOKEN_JSON", '{"token": "' + FAKE_TOKEN + '", "refresh_token": ')      # truncated JSON
    caplog.set_level(logging.WARNING)
    svc, s = gmail_sync.load_service(load_config())
    assert svc is None and s["code"] == gmail_sync.GMAIL_TOKEN_LOAD_ERROR and s["source"] == "env" and s["error_type"] == "JSONDecodeError"
    out = gmail_sync.sync(st, load_config())
    assert out["code"] == gmail_sync.GMAIL_TOKEN_LOAD_ERROR
    _no_leak(st, caplog, s, out)


def test_a_token_missing_fields_is_a_load_error(st, monkeypatch):
    monkeypatch.setenv("GMAIL_TOKEN_JSON", json.dumps({"token": FAKE_TOKEN}))         # no refresh_token / client_id / client_secret
    svc, s = gmail_sync.load_service(load_config())
    assert svc is None and s["code"] == gmail_sync.GMAIL_TOKEN_LOAD_ERROR and FAKE_TOKEN not in json.dumps(s)


def test_refresh_error_status_tells_invalid_grant_from_other_refresh_failures():
    g = gmail_sync.refresh_error_status(RefreshError("invalid_grant: Token has been expired or revoked.", {"error": "invalid_grant"}))
    o = gmail_sync.refresh_error_status(RefreshError("('Connection aborted.', ...)"))
    assert g["code"] == o["code"] == gmail_sync.GMAIL_TOKEN_EXPIRED_OR_REVOKED
    assert "invalid_grant" in g["reason"] and "invalid_grant" not in o["reason"]


def test_a_revoked_token_during_sync_is_reported_and_stops_the_sync(st, monkeypatch, caplog):
    calls = []

    class Msgs:
        def list(s, **k):
            calls.append("list")
            raise RefreshError(f"invalid_grant: Token has been expired or revoked. {FAKE_TOKEN}")
    class Users:
        def messages(s): return Msgs()
    class Svc:
        def users(s): return Users()
    monkeypatch.setattr(gmail_sync, "_service", lambda cfg: Svc())
    caplog.set_level(logging.WARNING)
    out = gmail_sync.sync(st, load_config())
    assert calls == ["list"] and out["complete"] is False and "expired" in out["skipped"]
    assert out["code"] == gmail_sync.GMAIL_TOKEN_EXPIRED_OR_REVOKED and "invalid_grant" in out["reason"]
    ev = [e for e in st.list_events(20) if e["kind"] == "gmail_token_expired"]
    assert ev and ev[0]["code"] == gmail_sync.GMAIL_TOKEN_EXPIRED_OR_REVOKED                    # the event the status page already reads, now with a code
    assert st.get_setting("gmail_auth_status")["code"] == gmail_sync.GMAIL_TOKEN_EXPIRED_OR_REVOKED
    assert st.get_setting("gmail_last_sync") is None and st.get_setting("gmail_seen") is None    # no progress recorded: nothing was read
    _no_leak(st, caplog, out)


def test_a_working_sync_records_ok_after_use(st, monkeypatch):
    class Exec:
        def __init__(s, v): s.v = v
        def execute(s): return s.v
    class Msgs:
        def list(s, **k): return Exec({"messages": []})
    class Users:
        def messages(s): return Msgs()
    class Svc:
        def users(s): return Users()

    def fake_service(cfg):
        gmail_sync._last.status = gmail_sync._status(gmail_sync.GMAIL_OK, source="env")
        return Svc()
    st.set_setting("gmail_auth_status", {"code": gmail_sync.GMAIL_TOKEN_EXPIRED_OR_REVOKED})
    monkeypatch.setattr(gmail_sync, "_service", fake_service)
    out = gmail_sync.sync(st, load_config())
    assert out["complete"] and st.get_setting("gmail_auth_status")["code"] == gmail_sync.GMAIL_OK
