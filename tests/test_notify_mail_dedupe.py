"""Employer-reply notifications are deduplicated by message hash across a re-sync, an acknowledgement, a process restart (a new store object on the
same database), a notification scan, and the trimming of old items. Fakes only; nothing is sent."""
import urllib.request

import pytest

from jobai import gmail_sync, notify
from jobai.store import SqliteStore
from test_gmail_recruiter import _cfg, _job, _msg
from test_interview_notify import BODY, SUBJECT, _fake_gmail


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.delenv("NOTIFY_WEBHOOK_URL", raising=False)
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: pytest.fail("a notification tried to use the network"))
    path = str(tmp_path / "d.sqlite")
    SqliteStore(path).put_job(_job("a", "Example Co"))
    return path


def _mail(st, done=True):
    return [n for n in notify.inbox(st, include_done=done) if n["category"] == "employer_reply"]


def _sync(st, monkeypatch, msgs):
    monkeypatch.setattr(gmail_sync, "_service", lambda cfg: _fake_gmail(msgs, []))
    return gmail_sync.sync(st, _cfg())


MSGS = {"m-1": _msg("m-1", "jobs@example.com", SUBJECT, BODY, ts_ms=1795000000000)}


def test_a_restart_with_a_reset_mailbox_cursor_never_notifies_twice(db, monkeypatch):
    _sync(SqliteStore(db), monkeypatch, MSGS)
    again = SqliteStore(db)                                       # a new process on the same database
    again.set_setting("gmail_seen", []); again.set_setting("gmail_last_sync", 0)
    _sync(again, monkeypatch, MSGS)
    assert len(_mail(again)) == 1
    assert [e["kind"] for e in again.list_events(100)].count("notify_employer_reply") == 1


def test_an_acknowledged_item_stays_acknowledged_after_restart_resync_and_scan(db, monkeypatch):
    st = SqliteStore(db)
    _sync(st, monkeypatch, MSGS)
    assert notify.ack(st, _mail(st)[0]["id"]) == 1
    st2 = SqliteStore(db)
    st2.set_setting("gmail_seen", [])
    _sync(st2, monkeypatch, MSGS)
    notify.scan(st2); notify.scan(st2)
    assert _mail(st2, done=False) == [] and len(_mail(st2)) == 1 and _mail(st2)[0]["ack"]


def test_a_trimmed_item_is_still_never_renotified(db, monkeypatch):
    monkeypatch.setattr(notify, "MAX_MAIL_ITEMS", 1)
    st = SqliteStore(db)
    job = st.get_job("a")
    first = notify.record_employer_reply(st, job, "interview", "m-1")
    notify.ack(st, first["id"])
    notify.record_employer_reply(st, job, "offer", "m-2")          # pushes the acknowledged m-1 item out of the box
    assert [n["message_hash"] for n in _mail(st)] == [notify.message_hash("m-2")]
    assert notify.record_employer_reply(SqliteStore(db), job, "interview", "m-1") is None       # its hash is still remembered


def test_distinct_messages_each_notify_once(db, monkeypatch):
    st = SqliteStore(db)
    msgs = {**MSGS, "m-2": _msg("m-2", "jobs@example.com", "Your offer from Example Co", "We are pleased to offer you the position.", ts_ms=1795000100000)}
    _sync(st, monkeypatch, msgs)
    st.set_setting("gmail_seen", [])
    _sync(st, monkeypatch, msgs)
    assert sorted(n["kind"] for n in _mail(st)) == ["interview", "offer"]
