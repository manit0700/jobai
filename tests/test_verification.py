"""Email-verification plan, Phase 2: which steps are automatable, and strict matching of verification e-mails to one application's session."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from jobai import unresolved, verification_mail as vm, verification_policy as vp
from jobai.store import SqliteStore

T0 = datetime(2026, 11, 26, 15, 0, tzinfo=timezone.utc)
ME = "alex@example.com"
LINK = "https://acme.wd5.myworkdayjobs.com/verify?token=SECRET123"


# --- policy -------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("kind,ats", [("application_code", "greenhouse"), ("login_code", "workday"), ("sms_code", "icims"), ("unknown", "lever")])
def test_codes_and_unknown_steps_are_owner_steps(kind, ats):
    assert vp.classify(kind, ats)["verdict"] == vp.OWNER_STEP


def test_a_greenhouse_application_code_is_a_human_step_with_the_reason_given():
    r = vp.classify("application_code", "greenhouse", text="Security code for your application to Halbrook")
    assert r["verdict"] == vp.OWNER_STEP and "person" in r["reasons"][0]


def test_an_approved_account_link_is_the_only_automatable_action():
    assert vp.classify("account_link", "workday", links=[LINK], account_approved=True)["verdict"] == vp.AUTOMATABLE
    assert vp.classify("account_link", "workday", links=[LINK], account_approved=False)["verdict"] == vp.OWNER_STEP
    assert vp.classify("account_link", "greenhouse", links=[LINK], account_approved=True)["verdict"] == vp.OWNER_STEP
    assert vp.classify("account_link", "workday", links=[], account_approved=True)["verdict"] == vp.OWNER_STEP
    assert vp.classify("account_link", "workday", text="Your verification code is 482913", links=[], account_approved=True)["verdict"] == vp.OWNER_STEP
    assert vp.classify("receipt", "greenhouse")["verdict"] == vp.AUTOMATABLE


@pytest.mark.parametrize("text,links", [("Please confirm you're human to continue", [LINK]), ("Complete the CAPTCHA", [LINK]),
                                        ("Verify your email", ["https://geo.captcha-delivery.com/x"]), ("", [])])
def test_anything_that_asks_for_a_person_is_never_passed(text, links):
    kind = "challenge" if not text and not links else "account_link"
    assert vp.classify(kind, "workday", text=text, links=links, account_approved=True)["verdict"] == vp.NEVER


def test_page_kind_comes_from_the_page_words():
    assert vp.kind_of_page("Enter the security code we emailed you") == "application_code"
    assert vp.kind_of_page("Press & hold to confirm you are a human") == "challenge"
    assert vp.kind_of_page("Thank you for applying") == "unknown"


# --- sessions and matching ----------------------------------------------------------------------------------------------------------
@pytest.fixture
def store(tmp_path):
    return SqliteStore(str(tmp_path / "v.db"))


@pytest.fixture
def job(store):
    j = {"id": "w1", "company": "Acme", "title": "Software Engineer", "ats": "workday", "status": "Not applied", "attempts": 0,
         "url": "https://acme.wd5.myworkdayjobs.com/en-US/careers/job/1"}
    store.put_job(j)
    return j


def session(store, job, **kw):
    args = {"kind": "account_link", "recipient": ME, "ats": "workday", "employer_host": "acme.wd5.myworkdayjobs.com", "account_approved": True, "now": T0, **kw}
    vm.open_session(store, job, **args)
    return store.get_job(job["id"])


def mail(**kw):
    return {"id": "m1", "from": "Acme Careers <no-reply@myworkday.com>", "to": ME, "subject": "Verify your Acme candidate account",
            "date": (T0 + timedelta(minutes=2)).isoformat(), "text": "Welcome to Acme. Click to verify.", "links": [LINK], **kw}


def test_the_right_message_is_accepted_once_and_the_session_is_single_use(store, job):
    j = session(store, job)
    r = vm.choose(store, j, [mail()], now=T0 + timedelta(minutes=3))
    assert r["ok"] and r["link"] == LINK
    sid = j[vm.FIELD]["id"]
    assert vm.mark_used(store, "w1", sid, r["link"], now=T0 + timedelta(minutes=3)) is True
    assert vm.mark_used(store, "w1", sid, r["link"]) is False                       # never twice
    again = vm.choose(store, store.get_job("w1"), [mail()], now=T0 + timedelta(minutes=4))
    assert not again["ok"]


@pytest.mark.parametrize("change,why", [
    ({"to": "someone.else@example.com"}, "address used"),
    ({"from": "Acme <no-reply@acme-careers.example>"}, "sender domain"),
    ({"subject": "Verify your candidate account", "text": "Click to verify."}, "name this employer"),
    ({"date": (T0 - timedelta(minutes=5)).isoformat()}, "before this session"),
    ({"links": ["http://acme.wd5.myworkdayjobs.com/verify?t=1"]}, "link checks"),
    ({"links": ["https://bit.ly/abc"]}, "link checks"),
    ({"links": ["https://93.184.216.34/verify"]}, "link checks"),
    ({"links": ["https://xn--acme-9qa.myworkdayjobs.com/verify"]}, "link checks"),
    ({"links": ["https://acme.wd5.myworkdayjobs.com/go?next=https://evil.example/x"]}, "link checks"),
    ({"text": "Your verification code is 482913", "links": []}, "code"),
])
def test_unrelated_stale_or_unsafe_messages_are_rejected_with_a_reason(store, job, change, why):
    j = session(store, job)
    r = vm.check(mail(**change), j[vm.FIELD], j, now=T0 + timedelta(minutes=3))
    assert not r["ok"] and r["link"] is None and any(why in x for x in r["reasons"]), r["reasons"]


def test_an_expired_session_accepts_nothing_and_the_sweep_marks_it_expired(store, job):
    j = session(store, job)
    late = T0 + timedelta(hours=vm.LINK_TTL_H, minutes=1)
    assert not vm.check(mail(), j[vm.FIELD], j, now=late)["ok"]
    assert vm.expire_sessions(store, now=late) == ["w1"]
    after = store.get_job("w1")
    assert after[vm.FIELD]["state"] == vm.EXPIRED and after["status"] == "Not applied"
    assert vm.expire_sessions(store, now=late) == []


def test_two_qualifying_messages_are_ambiguous_and_nothing_is_acted_on(store, job):
    j = session(store, job)
    r = vm.choose(store, j, [mail(id="m1"), mail(id="m2")], now=T0 + timedelta(minutes=3))
    assert not r["ok"] and r["link"] is None and "ambiguous" in r["reasons"][0]


def test_a_greenhouse_code_session_is_an_owner_step_and_never_yields_a_code(store):
    j = {"id": "g1", "company": "Halbrook Service Partners", "title": "Junior AI Engineer", "ats": "greenhouse", "status": "Not applied", "attempts": 0}
    store.put_job(j)
    vm.open_session(store, j, "application_code", ME, "greenhouse", now=T0)
    g = store.get_job("g1")
    assert g[vm.FIELD]["state"] == vm.OWNER_STEP
    m = {"id": "c1", "from": "no-reply@us.greenhouse-mail.io", "to": ME, "subject": "Security code for your application to Halbrook Service Partners",
         "date": (T0 + timedelta(minutes=1)).isoformat(), "text": "Your security code is aB3dE5gH", "links": []}
    r = vm.choose(store, g, [m], now=T0 + timedelta(minutes=2))
    assert not r["ok"] and "aB3dE5gH" not in repr(r)
    kinds = [e["kind"] for e in store.list_events(50, job_id="g1")]
    assert "verification_owner_step" in kinds


def test_an_account_the_owner_did_not_approve_is_left_for_the_owner(store, job):
    j = session(store, job, account_approved=False)
    assert j[vm.FIELD]["state"] == vm.OWNER_STEP
    assert not vm.choose(store, j, [mail()], now=T0 + timedelta(minutes=3))["ok"]


@pytest.mark.parametrize("change", [{"status": "Applied", "applied_at": "2026-11-20T00:00:00+00:00"}, {"submit_claim": {"token": "x", "at": "2026-11-26T15:00:00+00:00"}},
                                    {"last_code": "SUBMIT_UNCONFIRMED", "recovery_state": "SUBMISSION_UNCONFIRMED", "status": "Held"}])
def test_submitted_claimed_or_uncertain_jobs_are_never_acted_on(store, job, change):
    j = session(store, job)
    store.put_job({**store.get_job("w1"), **change})
    j = store.get_job("w1")
    r = vm.check(mail(), j[vm.FIELD], j, now=T0 + timedelta(minutes=3))
    assert not r["ok"]
    assert store.get_job("w1")["status"] == j["status"]


def test_the_unresolved_applications_are_never_acted_on(store, job, monkeypatch):
    j = session(store, job)
    monkeypatch.setattr(unresolved, "is_unresolved", lambda jj: jj.get("id") == "w1")
    r = vm.check(mail(), j[vm.FIELD], j, now=T0 + timedelta(minutes=3))
    assert not r["ok"] and any("unresolved" in x for x in r["reasons"])


def test_audit_events_never_hold_a_code_a_link_token_or_a_message_body(store, job):
    j = session(store, job)
    msgs = [mail(), mail(id="m2", to="x@y.z", text="Acme: your verification code is 482913, body secret words")]
    vm.choose(store, j, msgs, now=T0 + timedelta(minutes=3))
    vm.mark_used(store, "w1", j[vm.FIELD]["id"], LINK)
    blob = repr(store.list_events(100, job_id="w1"))
    for secret in ("SECRET123", "482913", "body secret words", ME, "m2"):
        assert secret not in blob, secret
    kinds = {e["kind"] for e in store.list_events(100, job_id="w1")}
    assert {"verification_requested", "verification_mail_seen", "verification_mail_rejected", "verification_link_followed"} <= kinds
