"""/api/mail/health and /api/mail/events (dashboard/mail_api.register) on a small FastAPI app: login required, the contract shapes, events from
stored state only, one row per message, and never a subject, body, sender, message id or token value."""
import dataclasses
import json

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from jobai import gmail_sync
from jobai.dashboard import mail_api
from jobai.store import SqliteStore
from test_gmail_recruiter import _cfg, _fake_gmail, _job, _msg

SECRET_SUBJECT, SECRET_BODY = "Interview invitation ZQ-SUBJECT-91", "We'd like to schedule a call. Please share your availability. ZQ-BODY-17"
HEALTH_KEYS = {"connected", "code", "reason", "source", "checked_at", "last_sync_at", "action"}
ITEM_KEYS = {"job_id", "company", "kind", "received_at", "matched", "message_hash"}


def _authed(request: Request):
    if request.headers.get("x-test-login") != "yes":
        raise HTTPException(401)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.delenv("GMAIL_TOKEN_JSON", raising=False)
    monkeypatch.delenv("GMAIL_TOKEN_SECRET", raising=False)
    monkeypatch.setenv("JOBAI_HOME", str(tmp_path / "home"))
    st = SqliteStore(str(tmp_path / "m.sqlite"))
    st.put_job(_job("a", "Example Co"))
    holder = {"cfg": _cfg()}
    app = FastAPI()
    mail_api.register(app, lambda: st, _authed, holder["cfg"])
    c = TestClient(app)
    c.headers["x-test-login"] = "yes"
    return c, st, app


def _sync(st, monkeypatch, msgs):
    def svc(cfg):
        gmail_sync._last.status = gmail_sync._status(gmail_sync.GMAIL_OK, source="env")
        return _fake_gmail(msgs)
    monkeypatch.setattr(gmail_sync, "_service", svc)
    return gmail_sync.sync(st, _cfg())


def test_both_routes_need_the_login(env):
    c, _, _ = env
    anon = TestClient(c.app)
    assert anon.get("/api/mail/health").status_code == 401 and anon.get("/api/mail/events").status_code == 401


def test_health_has_the_contract_shape(env, monkeypatch):
    c, st, _ = env
    h = c.get("/api/mail/health").json()
    assert set(h) == HEALTH_KEYS and h["connected"] is False and h["code"] == gmail_sync.GMAIL_NOT_CONFIGURED and h["action"]
    _sync(st, monkeypatch, {})
    h = c.get("/api/mail/health").json()
    assert h["connected"] is True and h["code"] == gmail_sync.GMAIL_OK and h["last_sync_at"] and h["checked_at"]


def test_health_reports_a_missing_applicant_email(tmp_path, monkeypatch):
    monkeypatch.delenv("GMAIL_TOKEN_JSON", raising=False)
    st = SqliteStore(str(tmp_path / "x.sqlite"))
    app = FastAPI()
    mail_api.register(app, lambda: st, lambda: None, dataclasses.replace(_cfg(), applicant_email=""))
    h = TestClient(app).get("/api/mail/health").json()
    assert h["code"] == gmail_sync.GMAIL_NO_APPLICANT_EMAIL and h["connected"] is False and "applicant_email" in h["action"]


def test_events_come_from_stored_sync_events_without_the_message(env, monkeypatch):
    c, st, _ = env
    st.put_job({**_job("b", "Other Example"), "title": "Data Engineer"})
    st.put_job({**_job("b2", "Other Example"), "title": "Platform Engineer"})
    msgs = {"m-1": _msg("m-1", "Example Co Recruiting <jobs@example.com>", SECRET_SUBJECT, SECRET_BODY, ts_ms=1795000000000),
            "m-2": _msg("m-2", "jobs@example.com", "Your application to Example Co", "Unfortunately, we won't be moving forward.", ts_ms=1795000100000),
            "m-3": _msg("m-3", "hr@otherexample.test", "Other Example: next steps", "Please complete the HackerRank assessment.", ts_ms=1795000200000)}
    _sync(st, monkeypatch, msgs)
    r = c.get("/api/mail/events?limit=10")
    assert r.status_code == 200
    items = r.json()["items"]
    assert all(ITEM_KEYS <= set(i) for i in items)
    by = {i["message_hash"]: i for i in items}
    from jobai import notify
    inv, rej = by[notify.message_hash("m-1")], by[notify.message_hash("m-2")]
    assert (inv["job_id"], inv["company"], inv["kind"], inv["matched"]) == ("a", "Example Co", "interview", True) and inv["received_at"].startswith("2026-")
    assert rej["kind"] == "rejection" and rej["matched"] is True
    amb = by[notify.message_hash("m-3")]                          # two applications at Other Example, the mail names neither: left unmatched
    assert amb["matched"] is False and amb["job_id"] is None and amb["kind"] == "other"
    blob = r.text
    for secret in ("ZQ-SUBJECT-91", "ZQ-BODY-17", "jobs@example.com", "m-1", "won't be moving", "HackerRank"):
        assert secret not in blob


def test_a_reread_message_is_listed_once_and_limit_is_validated(env, monkeypatch):
    c, st, _ = env
    msgs = {"m-1": _msg("m-1", "jobs@example.com", SECRET_SUBJECT, SECRET_BODY, ts_ms=1795000000000)}
    _sync(st, monkeypatch, msgs)
    st.set_setting("gmail_seen", [])
    _sync(st, monkeypatch, msgs)
    assert len([e for e in st.list_events(100) if e["kind"] == "email"]) == 2
    assert len(c.get("/api/mail/events").json()["items"]) == 1
    assert c.get("/api/mail/events?limit=0").status_code == 422 and c.get("/api/mail/events?limit=abc").status_code == 422
    assert c.get("/api/mail/events?limit=501").status_code == 422


def test_older_events_without_a_hash_are_still_listed(env):
    c, st, _ = env
    st.add_event("a", "email", email_kind="oa", subject="OLD-SUBJECT", company="Example Co", new_status="OA / Assessment", match="company")
    st.add_event("a", "email", email_kind="received", subject="OLD-SUBJECT-2", company="Example Co", new_status=None, match="title", unresolved=True)
    items = c.get("/api/mail/events?limit=1").json()["items"]
    assert len(items) == 1 and items[0]["kind"] == "receipt" and items[0]["unresolved"] is True and items[0]["message_hash"] is None
    items = c.get("/api/mail/events").json()["items"]
    assert [i["kind"] for i in items] == ["receipt", "other"] and items[1]["email_kind"] == "oa"
    assert "OLD-SUBJECT" not in json.dumps(items)
