"""Gmail health for the dashboard (mail_health.health) and the missing-email safeguards. Stored state only: no token is loaded and no Google API is
called by health(); fakes stand in for Gmail during sync. No status, event, setting or response ever carries a token value."""
import dataclasses
import json

import pytest

from jobai import account_mail, gmail_sync, mail_health, notify, status
from jobai.store import SqliteStore
from test_gmail_recruiter import _cfg, _fake_gmail, _job, _msg

FAKE_TOKEN = "ya29.FAKE-HEALTH-TOKEN-never-shown"
KEYS = {"connected", "code", "reason", "source", "checked_at", "last_sync_at", "action"}


@pytest.fixture
def st(tmp_path, monkeypatch):
    monkeypatch.delenv("GMAIL_TOKEN_JSON", raising=False)
    monkeypatch.delenv("GMAIL_TOKEN_SECRET", raising=False)
    monkeypatch.setenv("JOBAI_HOME", str(tmp_path / "home"))          # no local token file
    return SqliteStore(str(tmp_path / "h.sqlite"))


def _no_email():
    return dataclasses.replace(_cfg(), applicant_email="")


def test_never_connected_is_not_configured_with_the_auth_command(st):
    h = mail_health.health(st, _cfg())
    assert set(h) == KEYS and h["connected"] is False and h["code"] == gmail_sync.GMAIL_NOT_CONFIGURED
    assert "scripts/gmail_auth.py" in h["action"] and "--local" in h["action"] and h["last_sync_at"] is None


def test_a_token_that_no_sync_has_checked_yet_has_no_code(st, monkeypatch):
    monkeypatch.setenv("GMAIL_TOKEN_JSON", json.dumps({"token": FAKE_TOKEN}))
    h = mail_health.health(st, _cfg())
    assert h["code"] is None and h["connected"] is False and h["source"] == "env" and "jobai sync" in h["action"]
    st.set_setting("gmail_auth_status", {"code": gmail_sync.GMAIL_NOT_CONFIGURED, "reason": "x", "source": None, "at": "2026-11-20T00:00:00Z"})
    assert mail_health.health(st, _cfg())["code"] is None                       # added after the last check: not reported as missing
    assert FAKE_TOKEN not in json.dumps(mail_health.health(st, _cfg()))


@pytest.mark.parametrize("code", [gmail_sync.GMAIL_SECRET_MISSING, gmail_sync.GMAIL_SECRET_ACCESS_DENIED,
                                  gmail_sync.GMAIL_TOKEN_EXPIRED_OR_REVOKED, gmail_sync.GMAIL_TOKEN_LOAD_ERROR])
def test_the_stored_status_is_reused_with_a_plain_next_step(st, code):
    gmail_sync.record_auth_status(st, gmail_sync._status(code, "FakeError", source="secret_manager"))
    h = mail_health.health(st, _cfg())
    assert h["code"] == code and h["connected"] is False and h["source"] == "secret_manager" and h["checked_at"]
    assert h["action"] == mail_health.GMAIL_ACTION[code] and h["reason"] == gmail_sync.GMAIL_FIX[code]
    s = status.health(st, _cfg())
    assert s["mail"]["code"] == code and any(code in d["text"] for d in s["degraded"])          # the dashboard status shows it as degraded


def test_every_code_has_a_reason_and_an_action():
    codes = [gmail_sync.GMAIL_OK, gmail_sync.GMAIL_NOT_CONFIGURED, gmail_sync.GMAIL_SECRET_MISSING, gmail_sync.GMAIL_SECRET_ACCESS_DENIED,
             gmail_sync.GMAIL_TOKEN_EXPIRED_OR_REVOKED, gmail_sync.GMAIL_TOKEN_LOAD_ERROR, gmail_sync.GMAIL_NO_APPLICANT_EMAIL, gmail_sync.GMAIL_API_ERROR]
    assert len(set(codes)) == len(codes) and all(mail_health.GMAIL_ACTION[c] for c in codes)
    assert all(gmail_sync.GMAIL_FIX[c] for c in codes if c != gmail_sync.GMAIL_OK)


def test_a_working_sync_is_connected_and_records_when_it_finished(st, monkeypatch):
    def svc(cfg):
        gmail_sync._last.status = gmail_sync._status(gmail_sync.GMAIL_OK, source="local_file")
        return _fake_gmail({})
    monkeypatch.setattr(gmail_sync, "_service", svc)
    gmail_sync.sync(st, _cfg())
    h = mail_health.health(st, _cfg())
    assert h["connected"] is True and h["code"] == gmail_sync.GMAIL_OK and h["source"] == "local_file" and h["last_sync_at"]
    assert h["action"] == "nothing to do"
    assert status.health(st, _cfg())["mail"]["connected"] is True


def test_last_sync_falls_back_to_the_older_cursor(st):
    st.set_setting("gmail_last_sync", 1795000000)
    assert mail_health.health(st, _cfg())["last_sync_at"].startswith("2026-")


# --- missing applicant email ---------------------------------------------------------------------------------------------------------------
def test_no_applicant_email_skips_the_sync_matches_nothing_and_notifies_nothing(st, monkeypatch):
    st.put_job(_job("a", "Example Co"))
    msgs = {"1": _msg("1", "jobs@example.com", "Interview invitation", "We'd like to schedule a call. Please share your availability.", to="", ts_ms=1795000000000)}
    calls = []
    monkeypatch.setattr(gmail_sync, "_service", lambda cfg: calls.append(1) or _fake_gmail(msgs))
    out = gmail_sync.sync(st, _no_email())
    assert out["code"] == gmail_sync.GMAIL_NO_APPLICANT_EMAIL and "skipped" in out
    assert st.get_job("a")["status"] == "Applied" and not st.get_job("a").get("reply_draft")
    assert st.get_setting("gmail_seen") is None and st.get_setting("gmail_last_sync") is None       # the same mail is read once the address is set
    assert [n for n in notify.inbox(st, include_done=True) if n["category"] == "employer_reply"] == []
    gmail_sync.sync(st, _no_email())
    assert [e["kind"] for e in st.list_events(20)].count("gmail_sync_skipped") == 1                  # one event, not one per run
    h = mail_health.health(st, _no_email())
    assert h["code"] == gmail_sync.GMAIL_NO_APPLICANT_EMAIL and h["connected"] is False and "applicant_email" in h["action"]
    assert status.health(st, _no_email())["mail"]["code"] == gmail_sync.GMAIL_NO_APPLICANT_EMAIL
    msgs["1"] = _msg("1", "jobs@example.com", "Interview invitation", "We'd like to schedule a call. Please share your availability.", ts_ms=1795000000000)
    gmail_sync.sync(st, _cfg())                                                                       # address set: the held-back mail is read now
    assert st.get_job("a")["status"] == "Phone Screen" and st.get_setting("gmail_sync_skip") is None


def test_no_gmail_skips_the_sync_with_its_code(st):
    st.put_job(_job("a", "Example Co"))
    out = gmail_sync.sync(st, _cfg())
    assert out["code"] == gmail_sync.GMAIL_NOT_CONFIGURED and st.get_setting("gmail_seen") is None
    assert mail_health.health(st, _cfg())["code"] == gmail_sync.GMAIL_NOT_CONFIGURED


def test_account_mail_reads_nothing_without_a_registration_address(monkeypatch):
    monkeypatch.setattr(gmail_sync, "load_service", lambda cfg: pytest.fail("no Gmail call without an address"))
    for bad in ("", None, "not an address", 'x@example.com OR from:"y"'):
        r = account_mail.lookup({"email": bad}, cfg=object())
        assert r["messages"] == [] and r["code"] == gmail_sync.GMAIL_NO_APPLICANT_EMAIL


def test_skip_message_has_one_shape():
    code, line = mail_health.skip_message(gmail_sync._status(gmail_sync.GMAIL_SECRET_MISSING), "nothing checked")
    assert code == gmail_sync.GMAIL_SECRET_MISSING and line.startswith(f"gmail unavailable ({code}): ") and line.endswith("; nothing checked")
    assert mail_health.skip_message({}, "x")[0] == gmail_sync.GMAIL_TOKEN_LOAD_ERROR


# --- Gmail API errors during a sync ----------------------------------------------------------------------------------------------------------
class _Resp(dict):
    def __init__(self, status):
        super().__init__(status=str(status)); self.status = status; self.reason = "fake"


def _failing(status_code):
    from googleapiclient.errors import HttpError

    class Msgs:
        def list(s, **k):
            raise HttpError(_Resp(status_code), b'{"error": "' + FAKE_TOKEN.encode() + b'"}')
    class Users:
        def messages(s): return Msgs()
    class Svc:
        def users(s): return Users()
    return Svc()


def test_a_401_during_sync_is_reported_as_expired_or_revoked(st, monkeypatch):
    monkeypatch.setattr(gmail_sync, "_service", lambda cfg: _failing(401))
    out = gmail_sync.sync(st, _cfg())
    assert out["code"] == gmail_sync.GMAIL_TOKEN_EXPIRED_OR_REVOKED and out["complete"] is False
    assert mail_health.health(st, _cfg())["code"] == gmail_sync.GMAIL_TOKEN_EXPIRED_OR_REVOKED
    assert any(e["kind"] == "gmail_token_expired" for e in st.list_events(20))
    assert FAKE_TOKEN not in json.dumps([out, st.list_events(50), st.get_setting("gmail_auth_status")])


def test_a_persistent_rate_limit_keeps_the_token_status_and_names_the_api_code(st, monkeypatch):
    monkeypatch.setattr(gmail_sync.time, "sleep", lambda s: None)
    monkeypatch.setattr(gmail_sync, "_service", lambda cfg: _failing(429))
    out = gmail_sync.sync(st, _cfg())
    assert out["code"] == gmail_sync.GMAIL_API_ERROR and out["complete"] is False and out["stopped"] == "gmail api 429"
    assert st.get_setting("gmail_last_sync") is None
