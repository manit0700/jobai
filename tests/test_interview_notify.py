"""An interview invitation or an offer found by Gmail sync becomes one in-app notification per message: no body, no subject, no reply to the employer,
and nothing external unless the owner explicitly enabled it."""
import json
import urllib.request

import pytest

from jobai import gmail_sync, notify
from jobai.store import SqliteStore
from test_gmail_recruiter import APPLICANT, _cfg, _job, _msg

SUBJECT, BODY = "Interview invitation: Backend role", "We'd like to schedule a call with you. Please share your availability. Ref ZX-SECRET-BODY-42."
OFFER_SUBJECT, OFFER_BODY = "Your offer", "We are pleased to offer you the position. OFFER-BODY-TEXT-77"


def _fake_gmail(msgs, calls):
    """A fake mailbox with only list and get: any attempt to send, reply, draft or modify fails loudly."""
    class Exec:
        def __init__(s, v): s.v = v
        def execute(s): return s.v
    class Msgs:
        def list(s, **k):
            calls.append("list"); return Exec({"messages": [{"id": i} for i in msgs]})
        def get(s, userId, id, format, metadataHeaders=None):
            calls.append("get"); return Exec(msgs[id])
    class Users:
        def messages(s): return Msgs()
    class Svc:
        def users(s): return Users()
    return Svc()


@pytest.fixture
def st(tmp_path, monkeypatch):
    monkeypatch.delenv("NOTIFY_WEBHOOK_URL", raising=False)

    def no_network(*a, **k):
        raise AssertionError("a notification tried to use the network")
    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    s = SqliteStore(str(tmp_path / "n.sqlite"))
    s.put_job(_job("a", "Northwind"))
    return s


def _sync(st, monkeypatch, msgs, calls=None):
    calls = [] if calls is None else calls
    monkeypatch.setattr(gmail_sync, "_service", lambda cfg: _fake_gmail(msgs, calls))
    return gmail_sync.sync(st, _cfg())


def _mail(rows):
    return [n for n in rows if n["category"] == "employer_reply"]


def test_an_interview_invitation_creates_one_in_app_notification_without_the_message(st, monkeypatch):
    calls = []
    msgs = {"m-1": _msg("m-1", "Northwind Recruiting <jobs@northwind.test>", SUBJECT, BODY, ts_ms=1795000000000)}
    _sync(st, monkeypatch, msgs, calls)
    rows = _mail(notify.inbox(st))
    assert len(rows) == 1
    n = rows[0]
    assert n["kind"] == "interview" and n["company"] == "Northwind" and n["job_id"] == "a" and n["received_at"].startswith("2026-")
    assert n["message_hash"] == notify.message_hash("m-1") and "m-1" not in json.dumps(n)
    stored = json.dumps([st.get_setting(notify.MAIL_KEY), [e for e in st.list_events(50) if e["kind"].startswith("notify")]])
    assert "ZX-SECRET-BODY-42" not in stored and SUBJECT not in stored and "schedule a call" not in stored
    assert set(calls) <= {"list", "get"}                                    # read-only: nothing was sent to the employer
    assert any(e["kind"] == "notify_employer_reply" and e["reply_kind"] == "interview" and e["message_hash"] == n["message_hash"] for e in st.list_events(20))


def test_a_resync_never_notifies_twice(st, monkeypatch):
    msgs = {"m-1": _msg("m-1", "jobs@northwind.test", SUBJECT, BODY)}
    _sync(st, monkeypatch, msgs)
    st.set_setting("gmail_seen", [])                                        # the mail is read again (a reset, a trimmed seen list)
    st.set_setting("gmail_last_sync", 0)
    _sync(st, monkeypatch, msgs)
    assert len(_mail(notify.inbox(st, include_done=True))) == 1
    notify.ack(st, _mail(notify.inbox(st))[0]["id"])
    st.set_setting("gmail_seen", [])
    _sync(st, monkeypatch, msgs)
    assert _mail(notify.inbox(st)) == [] and len(_mail(notify.inbox(st, include_done=True))) == 1      # acknowledged stays acknowledged


def test_an_offer_is_notified_and_other_kinds_are_not(st, monkeypatch):
    st.put_job(_job("b", "Contoso")); st.put_job(_job("c", "Fabrikam")); st.put_job(_job("d", "Tailspin"))
    msgs = {"o": _msg("o", "talent@northwind.test", OFFER_SUBJECT, OFFER_BODY),
            "r": _msg("r", "jobs@contoso.test", "Update on your application", "Unfortunately, we will not be moving forward."),
            "k": _msg("k", "jobs@fabrikam.test", "Thank you for applying to Fabrikam", "We've received your application."),
            "t": _msg("t", "jobs@tailspin.test", "Next steps", "Please complete the HackerRank assessment within 7 days")}
    _sync(st, monkeypatch, msgs)
    rows = _mail(notify.inbox(st))
    assert [(n["kind"], n["company"]) for n in rows] == [("offer", "Northwind")]
    assert "OFFER-BODY-TEXT-77" not in json.dumps(st.get_setting(notify.MAIL_KEY))


def test_nothing_external_is_sent_by_default_even_with_a_destination_set(st, monkeypatch):
    monkeypatch.setenv("NOTIFY_WEBHOOK_URL", "https://example.invalid/hook")
    posted = []
    monkeypatch.setattr(notify, "_post", lambda url, body: posted.append(body) or True)
    _sync(st, monkeypatch, {"m-1": _msg("m-1", "jobs@northwind.test", SUBJECT, BODY)})
    assert posted == [] and len(_mail(notify.inbox(st))) == 1
    assert notify.get_config(st)["categories"]["employer_reply"]["channels"] == ["inbox", "log"]
    assert notify.get_config(st)["channels"]["webhook"]["enabled"] is False


def test_approval_and_webhook_on_still_need_this_category_to_list_the_webhook(st, monkeypatch):
    monkeypatch.setenv("NOTIFY_WEBHOOK_URL", "https://example.invalid/hook")
    posted = []
    monkeypatch.setattr(notify, "_post", lambda url, body: posted.append(body) or True)
    notify.approve_external(st, "owner")
    notify.set_config(st, {"channels": {"webhook": {"enabled": True}}})
    _sync(st, monkeypatch, {"m-1": _msg("m-1", "jobs@northwind.test", SUBJECT, BODY)})
    assert posted == []                                                     # the category itself was never routed to the webhook
    notify.set_config(st, {"categories": {"employer_reply": {"channels": ["inbox", "log", "webhook"]}}})
    st.put_job(_job("b", "Contoso"))
    _sync(st, monkeypatch, {"m-2": _msg("m-2", "jobs@contoso.test", OFFER_SUBJECT, OFFER_BODY)})
    assert len(posted) == 1                                                 # present, and works only once every switch is on
    body = json.dumps(posted[0])
    assert "Contoso" not in body and "OFFER-BODY" not in body and posted[0]["counts"] == {"employer_reply": 1}


def test_the_category_can_be_turned_off(st, monkeypatch):
    notify.set_config(st, {"categories": {"employer_reply": {"enabled": False}}})
    _sync(st, monkeypatch, {"m-1": _msg("m-1", "jobs@northwind.test", SUBJECT, BODY)})
    assert _mail(notify.inbox(st, include_done=True)) == []


def test_record_employer_reply_directly(st):
    job = {"id": "a", "company": "Northwind"}
    assert notify.record_employer_reply(st, job, "rejected", "x") is None
    assert notify.record_employer_reply(st, job, "interview", "") is None
    first = notify.record_employer_reply(st, job, "interview", "x", received_at="2026-11-20T10:00:00Z", match="title")
    assert first and first["external"]["sent"] is False and first["detail"].startswith("Received 2026-11-20")
    assert notify.record_employer_reply(st, job, "offer", "x") is None       # the same message, whatever kind, is notified once
    assert notify.summary(st)["by_category"]["employer_reply"] == 1
    assert notify.ack(st, "all") == 1 and notify.summary(st)["open"] == 0


def test_a_scan_keeps_mail_notifications(st):
    notify.record_employer_reply(st, {"id": "a", "company": "Northwind"}, "interview", "x")
    notify.scan(st)
    notify.scan(st)
    assert len(_mail(notify.inbox(st))) == 1


def test_a_notification_failure_never_breaks_the_sync(st, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("store down")
    monkeypatch.setattr(notify, "record_employer_reply", boom)
    stats = _sync(st, monkeypatch, {"m-1": _msg("m-1", "jobs@northwind.test", SUBJECT, BODY)})
    assert stats["matched"] == 1 and st.get_job("a")["status"] == "Phone Screen"


def test_the_applicant_address_rule_still_applies(st, monkeypatch):
    _sync(st, monkeypatch, {"m-1": _msg("m-1", "jobs@northwind.test", SUBJECT, BODY, to="someone.else@example.test")})
    assert _mail(notify.inbox(st, include_done=True)) == [] and st.get_job("a")["status"] == "Applied"
    assert APPLICANT
