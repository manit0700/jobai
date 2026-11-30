"""Phase 9: a job is Applied only on a reliable confirmation. Email rules, the store guard, unverified 'submitted' results."""
from datetime import datetime, timedelta, timezone

import pytest

from jobai import alerts, confirmation, formdiag as fd, pipeline, reconcile
from jobai.applier import Result
from jobai.gmail_sync import apply_signal, classify
from jobai.store import SqliteStore, set_status

T0 = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "c.sqlite"))


def job(st, jid="a", company="Acme", title="Software Engineer, New Grad", status="Held", **kw):
    j = {"id": jid, "company": company, "title": title, "status": status, "attempts": 1, "ats": "lever", "url": "https://x.test/" + jid, "apply_url": "https://x.test/" + jid, **kw}
    st.put_job(j)
    return j


def uncertain(**kw):
    return {"last_reason": "submit clicked but no confirmation seen; check manually", "last_code": fd.SUBMIT_UNCONFIRMED, "attempt_at": T0.isoformat(), **kw}


# --- what is and is not a receipt ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("subject", ["Finish your application to Acme", "Don't forget to complete your application at Acme", "Reminder: your application to Acme is incomplete",
                                     "Your application to Acme was saved as a draft", "Jobs you may like at Acme", "Acme job alert: 5 new roles", "Action required: your application to Acme"])
def test_mail_that_mentions_an_application_without_confirming_one_is_not_a_receipt(subject):
    assert classify(subject, "Your application to Acme is waiting for you.") is None


@pytest.mark.parametrize("subject,body", [("Thank you for applying to Acme", "We have received your application."), ("Your application to Acme", "We've received your application for Software Engineer.")])
def test_a_real_receipt_is_still_a_receipt(subject, body):
    assert classify(subject, body) == "received"


def test_replies_are_not_affected_by_the_receipt_guard():
    assert classify("Reminder: interview with Acme tomorrow", "We would like to schedule an interview with you; here is the calendly.com link.") == "interview"
    assert classify("Update on your application", "Unfortunately we regret to inform you that we are not moving forward.") == "rejected"


# --- which job a mail is about ---------------------------------------------------------------------------------------------------
def test_a_mail_is_matched_to_the_job_whose_title_it_names_not_just_the_company():
    a = {"id": "a", "company": "Acme", "title": "Backend Engineer", "applied_at": "2026-11-17"}
    b = {"id": "b", "company": "Acme", "title": "Data Scientist", "applied_at": "2026-11-18"}
    j, how = confirmation.pick_job([a, b], "jobs@acme.test", "Thank you for applying to Acme", "We received your application for Backend Engineer.")
    assert j["id"] == "a" and how == "title"
    j, how = confirmation.pick_job([a, b], "jobs@acme.test", "Thank you for applying to Acme", "We received your application.")
    assert j is None and how == "ambiguous"                                                      # two applications, nothing tells them apart
    j, how = confirmation.pick_job([a], "jobs@acme.test", "Thank you for applying to Acme", "We received your application.")
    assert j["id"] == "a" and how == "company"
    assert confirmation.pick_job([a], "x@other.test", "Hello", "nothing") == (None, "none")


# --- email evidence for an uncertain submission ----------------------------------------------------------------------------------
def test_a_receipt_from_before_the_submit_does_not_confirm_it(st):
    j = job(st, **uncertain())
    before = (T0 - timedelta(hours=5)).timestamp()
    assert apply_signal(st, j, "received", "Thanks for applying to Acme", "company", before) is None
    assert st.get_job("a")["status"] == "Held"
    assert not st.get_job("a").get("confirmed_at") and not confirmation.has_evidence(st.get_job("a"))     # no evidence stamp either


def test_a_receipt_for_a_job_that_was_never_submitted_stamps_no_evidence(st):
    j = job(st, status="Held", last_reason="required fields with no safe answer")
    assert apply_signal(st, j, "received", "Thanks for applying to Acme", "title", (T0 + timedelta(minutes=2)).timestamp()) is None
    got = st.get_job("a")
    assert got["status"] == "Held" and not got.get("confirmed_at")
    ok, why = reconcile.retry_check(st, got)
    assert "a confirmation already exists" not in why


def test_a_receipt_from_before_an_applied_jobs_submit_stamps_no_evidence(st):
    j = job(st, status="Applied", mode="manual", applied_at=T0.isoformat())
    assert apply_signal(st, j, "received", "Thanks for applying to Acme", "company", (T0 - timedelta(days=3)).timestamp()) is None
    assert not st.get_job("a").get("confirmed_at")
    assert apply_signal(st, st.get_job("a"), "received", "Thanks for applying to Acme", "company", (T0 + timedelta(minutes=3)).timestamp()) is None
    assert st.get_job("a")["confirmed_at"]                                                   # a receipt after the submit is recorded


def test_a_receipt_after_the_submit_confirms_it_and_the_evidence_is_recorded(st):
    j = job(st, **uncertain())
    assert apply_signal(st, j, "received", "Thanks for applying to Acme", "title", (T0 + timedelta(minutes=2)).timestamp()) == "Applied"
    got = st.get_job("a")
    assert got["status"] == "Applied" and got["confirmation"]["kind"] == "received" and got["confirmation"]["strength"] == "title"
    assert got["confirmed_at"]


def test_a_reply_that_does_not_name_the_job_cannot_turn_a_never_submitted_job_into_a_submitted_one(st):
    j = job(st, status="Held", last_reason="required fields with no safe answer")
    assert apply_signal(st, j, "rejected", "Update on your application", "company") is None
    assert apply_signal(st, j, "interview", "Interview with Acme", "company") is None
    assert st.get_job("a")["status"] == "Held"
    assert apply_signal(st, j, "interview", "Interview with Acme", "title") == "Phone Screen"      # a mail naming the role is real evidence


def test_a_submitted_job_still_moves_forward_on_a_company_level_reply(st):
    j = job(st, status="Applied", mode="auto", confirmation={"kind": "page"})
    assert apply_signal(st, j, "interview", "Interview with Acme", "company") == "Phone Screen"


def fetcher(*mails):
    return lambda company, after: list(mails)


def mail(subject, snippet="", mins=5):
    return {"id": "m1", "sender": "jobs@acme.test", "subject": subject, "snippet": snippet or "Acme", "ts": (T0 + timedelta(minutes=mins)).timestamp()}


def test_a_receipt_for_a_different_role_at_the_same_company_does_not_confirm_this_one(st):
    mine = job(st, "a", title="Backend Engineer", **uncertain())
    other = job(st, "b", title="Data Scientist", status="Applied", mode="manual")
    m = mail("Thank you for applying to Acme", "We received your application for Data Scientist at Acme.")
    assert reconcile.find_confirmation(mine, fetcher(m), 0, T0, [mine, other]) is None
    ok = mail("Thank you for applying to Acme", "We received your application for Backend Engineer at Acme.")
    assert reconcile.find_confirmation(mine, fetcher(ok), 0, T0, [mine, other])["strength"] == "title"


def test_a_company_level_mail_confirms_only_when_it_is_a_plain_receipt(st):
    mine = job(st, "a", **uncertain())
    rej = mail("Update on your application", "Unfortunately we regret to inform you that we are not moving forward.")
    assert reconcile.find_confirmation(mine, fetcher(rej), 0, T0, [mine]) is None                  # company-level strength: only a receipt counts
    assert reconcile.find_confirmation(mine, fetcher(mail("Thank you for applying to Acme")), 0, T0, [mine])["kind"] == "received"
    assert reconcile.find_confirmation(mine, fetcher(mail("Finish your application to Acme")), 0, T0, [mine]) is None


# --- the store will not mark Applied without evidence -------------------------------------------------------------------------------
def test_applied_without_a_recorded_confirmation_is_refused_and_alerted(st):
    job(st, status="Resume Ready")
    set_status(st, "a", "Applied", mode="auto")
    assert st.get_job("a")["status"] == "Resume Ready"
    assert any(a["code"] == "APPLIED_WITHOUT_EVIDENCE" for a in alerts.recent(st))


@pytest.mark.parametrize("kw", [{"confirmation": {"kind": "page"}}, {"mode": "manual"}, {"owner": True}])
def test_applied_with_evidence_or_by_the_owner_is_allowed(st, kw):
    job(st, status="Held")
    set_status(st, "a", "Applied", **kw)
    assert st.get_job("a")["status"] == "Applied"


# --- a 'submitted' result without evidence is not trusted ----------------------------------------------------------------------------
def res(**kw):
    return Result("submitted", "confirmation page detected", 6, **kw)


def test_a_submitted_result_with_no_confirmation_evidence_is_parked_as_uncertain_not_applied(st):
    job(st, status="Resume Ready", ats="greenhouse")
    pipeline._record(st, st.get_job("a"), res(), True)
    j = st.get_job("a")
    assert j["status"] != "Applied" and j["last_code"] == fd.SUBMIT_UNCONFIRMED and j["last_reason"].startswith("submit clicked")
    assert j["recovery_state"] == "SUBMISSION_UNCONFIRMED"                                          # enters the Gmail ladder; never retried


def test_a_submitted_result_with_page_evidence_becomes_applied_and_keeps_the_evidence(st):
    job(st, status="Resume Ready", ats="greenhouse")
    ev = confirmation.page_evidence("Thank you for applying", "https://boards.greenhouse.io/acme/jobs/1/confirmation", True)
    pipeline._record(st, st.get_job("a"), res(confirmation=ev), True)
    j = st.get_job("a")
    assert j["status"] == "Applied" and j["confirmation"]["kind"] == "page" and j["confirmation"]["form_gone"] is True


def test_page_evidence_needs_the_form_to_be_gone():
    assert confirmation.page_evidence("Thank you for applying", "https://x.test", False) is None
    assert confirmation.page_evidence("", "https://x.test", True) is None


# --- audit of what is already marked Applied -------------------------------------------------------------------------------------------
def test_the_audit_lists_applied_jobs_that_have_no_evidence_and_changes_nothing(st):
    job(st, "bare", status="Applied", mode="auto")
    job(st, "page", status="Applied", mode="auto", confirmation={"kind": "page"})
    job(st, "mail", status="Applied", mode="auto", confirmed_at="2026-11-18T00:00:00Z")
    job(st, "old", status="Applied", mode="auto", qa_post={"verified": "likely"})
    job(st, "mine", status="Applied", mode="manual")
    assert [x["id"] for x in confirmation.unverified_applied(st)] == ["bare"]
    assert st.get_job("bare")["status"] == "Applied"
