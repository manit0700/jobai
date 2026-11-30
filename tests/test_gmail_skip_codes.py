"""Callers that need Gmail (backfill-evidence, reconcile.run, account_mail) report the specific gmail_sync status code when they skip, not a generic
"not authorized". Fakes only: load_service is replaced, no token is read and no network is used."""
from __future__ import annotations

from datetime import timedelta

import pytest

from jobai import account_mail, gmail_sync, reconcile
from jobai.store import SqliteStore
from tests.test_reconcile import T0, make

CODES = [gmail_sync.GMAIL_NOT_CONFIGURED, gmail_sync.GMAIL_SECRET_MISSING, gmail_sync.GMAIL_SECRET_ACCESS_DENIED,
         gmail_sync.GMAIL_TOKEN_EXPIRED_OR_REVOKED, gmail_sync.GMAIL_TOKEN_LOAD_ERROR]


def unavailable(monkeypatch, code):
    calls = []
    monkeypatch.setattr(gmail_sync, "load_service", lambda cfg: calls.append(cfg) or (None, gmail_sync._status(code, "FakeError")))
    return calls


@pytest.mark.parametrize("code", CODES)
def test_reconcile_skip_names_the_code(tmp_path, monkeypatch, code):
    st = SqliteStore(str(tmp_path / "r.sqlite"))
    make(st)
    calls = unavailable(monkeypatch, code)
    out = reconcile.run(st, cfg=object(), now=T0 + timedelta(hours=30))
    assert calls and code in out["skipped"] and out["gmail_code"] == code and "not authorized; nothing" not in out["skipped"]
    assert any(code in (e.get("text") or "") and e.get("gmail_code") == code for e in st.list_events(20))
    assert out["checked"] == 0


@pytest.mark.parametrize("code", CODES)
def test_account_mail_lookup_names_the_code(monkeypatch, code):
    unavailable(monkeypatch, code)
    entry = {"email": "jobs@example.com", "creation_started_at": "2026-11-21T12:00:00+00:00"}
    r = account_mail.lookup(entry, cfg=object())
    assert r["messages"] == [] and r["code"] == code and code in r["skipped"]
    assert account_mail.messages_for(entry, cfg=object()) == []


def test_account_mail_with_a_service_reads_without_loading_one(monkeypatch):
    monkeypatch.setattr(gmail_sync, "load_service", lambda cfg: pytest.fail("a supplied service must be used as is"))

    class Svc:
        def users(self): return self
        def messages(self): return self
        def list(self, **kw): return type("X", (), {"execute": lambda s: {"messages": []}})()
    r = account_mail.lookup({"email": "jobs@example.com"}, service=Svc())
    assert r == {"messages": [], "skipped": "", "code": gmail_sync.GMAIL_OK}


@pytest.mark.parametrize("code", CODES)
def test_backfill_evidence_prints_the_code(tmp_path, monkeypatch, capsys, code):
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "c.sqlite"))
    from jobai import cli
    unavailable(monkeypatch, code)
    assert cli.main(["jobai", "backfill-evidence", "--apply"]) == 2
    out = capsys.readouterr().out
    assert code in out and "nothing was searched" in out and "not authorized;" not in out
