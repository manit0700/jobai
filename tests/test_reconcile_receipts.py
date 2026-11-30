"""Receipt safety in reconcile (found by E2): an undated mail never confirms, a company-only receipt must name the employer in the sender or subject,
and without an applicant email nothing is searched. Fictional companies and addresses only."""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from jobai import gmail_sync, reconcile
from jobai.reconcile import SUBMISSION_UNCONFIRMED
from test_reconcile import T0, fake, mail, make, store  # noqa: F401 - shared fixtures


@pytest.mark.parametrize("ts", [None, 0, "", "not a date"])
def test_an_undated_message_never_confirms(store, ts):
    j = make(store)
    m = {**mail("Thank you for applying to Ferncastle Technologies for Innovation Software Engineer 1"), "ts": ts}
    if ts is None:
        m.pop("ts")
    assert reconcile.find_confirmation(j, fake(m), 0, T0) is None


def test_a_dated_title_receipt_still_confirms_and_carries_its_time(store):
    j = make(store)
    hit = reconcile.find_confirmation(j, fake(mail("Thank you for applying to Ferncastle Technologies for Innovation Software Engineer 1")), 0, T0)
    assert hit["strength"] == "title" and hit["at"].startswith("2026-11-15T17:28")


def test_an_undated_message_does_not_confirm_through_a_run(store):
    make(store)
    m = mail("Thank you for applying to Ferncastle Technologies"); m["ts"] = 0
    out = reconcile.run(store, fetch=fake(m), now=T0 + timedelta(minutes=20))
    assert out["confirmed"] == 0 and store.get_job("j1")["status"] == "Held"


def test_a_company_only_receipt_must_name_the_employer_in_sender_or_subject(store):
    j = make(store, title="Platform Engineer")
    body_only = mail("Thank you for applying", sender="no-reply@us.greenhouse-mail.io", snippet="Your application to Ferncastle Technologies was received.")
    assert reconcile.find_confirmation(j, fake(body_only), 0, T0) is None                           # the company is only in the body
    in_subject = mail("Thank you for applying to Ferncastle Technologies", snippet="We received it.")
    assert reconcile.find_confirmation(j, fake(in_subject), 0, T0)["strength"] == "company"
    in_sender = mail("Thank you for applying", sender="Ferncastle Technologies Recruiting <no-reply@us.greenhouse-mail.io>", snippet="We received it.")
    assert reconcile.find_confirmation(j, fake(in_sender), 0, T0)["strength"] == "company"


def test_a_title_receipt_may_name_the_company_in_the_body(store):
    j = make(store)
    m = mail("Your application: Innovation Software Engineer 1", snippet="Thanks for applying to Ferncastle Technologies.")
    assert reconcile.find_confirmation(j, fake(m), 0, T0)["strength"] == "title"


@pytest.mark.parametrize("email", ["", "   ", None])
def test_no_applicant_email_skips_before_any_search(store, monkeypatch, email):
    make(store)
    called = []
    monkeypatch.setattr(gmail_sync, "load_service", lambda cfg: called.append(cfg) or (object(), gmail_sync._status(gmail_sync.GMAIL_OK)))
    monkeypatch.setattr(reconcile, "gmail_fetcher", lambda *a, **k: called.append("fetch") or (lambda c, after: []))
    out = reconcile.run(store, cfg=SimpleNamespace(applicant_email=email), now=T0 + timedelta(hours=30))
    assert called == [] and out["gmail_code"] == gmail_sync.GMAIL_NO_APPLICANT_EMAIL and out["checked"] == 0
    assert out["skipped"].startswith(f"gmail unavailable ({gmail_sync.GMAIL_NO_APPLICANT_EMAIL}): ") and out["skipped"].endswith("; nothing checked")
    assert store.get_job("j1")["recovery_state"] == SUBMISSION_UNCONFIRMED
    ev = next(e for e in store.list_events(20) if e.get("agent") == reconcile.AGENT and e.get("gmail_code"))
    assert ev["gmail_code"] == gmail_sync.GMAIL_NO_APPLICANT_EMAIL


def test_the_skip_line_is_mail_healths(store, monkeypatch):
    from jobai import mail_health
    make(store)
    st = gmail_sync._status(gmail_sync.GMAIL_TOKEN_EXPIRED_OR_REVOKED)
    monkeypatch.setattr(gmail_sync, "load_service", lambda cfg: (None, st))
    out = reconcile.run(store, cfg=SimpleNamespace(applicant_email="alex@example.com"), now=T0 + timedelta(hours=30))
    assert (out["gmail_code"], out["skipped"]) == mail_health.skip_message(st, "nothing checked")


def test_with_an_applicant_email_the_search_runs(store, monkeypatch):
    make(store)
    monkeypatch.setattr(gmail_sync, "load_service", lambda cfg: (object(), gmail_sync._status(gmail_sync.GMAIL_OK)))
    monkeypatch.setattr(reconcile, "gmail_fetcher", lambda svc, applicant: fake(mail("Thank you for applying to Ferncastle Technologies")))
    out = reconcile.run(store, cfg=SimpleNamespace(applicant_email="alex@example.com"), now=T0 + timedelta(minutes=20))
    assert out["confirmed"] == 1 and store.get_job("j1")["status"] == "Applied"
