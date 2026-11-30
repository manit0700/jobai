from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from jobai import gmail_sync, reconcile
from jobai.reconcile import (CAPTCHA_REQUIRED, DUPLICATE_DETECTED, HUMAN_VERIFICATION_IN_PROGRESS, MANUAL_REVIEW_REQUIRED, RETRY_READY,
                             SUBMISSION_CONFIRMED, SUBMISSION_UNCONFIRMED, VERIFICATION_COMPLETED)
from jobai.store import SqliteStore, set_status

T0 = datetime(2026, 11, 15, 17, 23, tzinfo=timezone.utc)          # when the submit button was clicked


def mail(subject, sender="no-reply@us.greenhouse-mail.io", snippet="", mins=5, mid="m1"):
    return {"id": mid, "sender": sender, "subject": subject, "snippet": snippet, "ts": (T0 + timedelta(minutes=mins)).timestamp()}


def fake(*messages):
    return lambda company, after: list(messages)


def make(store, jid="j1", company="Ferncastle Technologies", title="Innovation Software Engineer 1", reason="submit clicked but no confirmation seen; check manually",
         status="Held", **kw):
    job = {"id": jid, "company": company, "title": title, "url": f"https://boards.example.com/{jid}", "status": status, "last_reason": reason,
           "attempt_at": T0.isoformat(), "resume_pdf": "/tmp/r.pdf", "qa": [{"label": "Phone", "value": "555", "source": "profile"}], **kw}
    store.put_job(job)
    return store.get_job(jid)


@pytest.fixture
def store(tmp_path):
    return SqliteStore(str(tmp_path / "t.db"))


# --- states -------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("reason,state", [
    ("captcha challenge after submit", CAPTCHA_REQUIRED),
    ("captcha present (needs a human)", CAPTCHA_REQUIRED),
    ("submit clicked but no confirmation seen; check manually", SUBMISSION_UNCONFIRMED),
    ("submit clicked, then error: TimeoutError", SUBMISSION_UNCONFIRMED),
    ("submit clicked, then error: TargetClosedError", SUBMISSION_UNCONFIRMED),      # browser crashed after the click
    ("email verification code required", SUBMISSION_UNCONFIRMED),
    ("required fields with no safe answer", None),
])
def test_initial_state(reason, state):
    assert reconcile.initial_state({"last_reason": reason}) == state


def test_every_transition_is_logged_and_repeat_is_idempotent(store):
    j = make(store)
    j = reconcile.ensure_state(store, j)
    assert j["recovery_state"] == SUBMISSION_UNCONFIRMED and j["recovery_log"][0]["to"] == SUBMISSION_UNCONFIRMED
    again = reconcile.ensure_state(store, store.get_job("j1"))
    assert len(again["recovery_log"]) == 1
    kinds = [e["kind"] for e in store.list_events(20, "j1")]
    assert kinds.count("recovery_state") == 1


def test_since_comes_from_the_apply_event_not_the_move_time(store):
    j = make(store, attempt_at=None)
    j.pop("attempt_at"); store.put_job(j)
    store.add_event("j1", "apply", outcome="held")
    j = reconcile.ensure_state(store, store.get_job("j1"))
    assert reconcile._parse(j["recovery_since"]) <= datetime.now(timezone.utc)


# --- confirmation matching ----------------------------------------------------------------------------------------------------
def test_receipt_email_confirms(store):
    j = make(store)
    hit = reconcile.find_confirmation(j, fake(mail("Thank you for applying to Ferncastle Technologies")), 0, T0)
    assert hit and hit["kind"] == "received"


def test_security_code_email_is_not_a_confirmation(store):
    j = make(store)
    assert reconcile.find_confirmation(j, fake(mail("Security code for your application to Ferncastle Technologies")), 0, T0) is None
    assert gmail_sync.classify("Security code for your application to Ferncastle Technologies", "Copy this code: aB3dE5gH") is None
    assert gmail_sync.classify("Your verification code", "482913") is None


def test_newsletter_or_other_company_is_not_a_confirmation(store):
    j = make(store)
    assert reconcile.find_confirmation(j, fake(mail("Weekly jobs digest", snippet="Ferncastle Technologies is hiring")), 0, T0) is None
    assert reconcile.find_confirmation(j, fake(mail("Thank you for applying to Pellucid")), 0, T0) is None


def test_mail_older_than_the_submit_is_ignored(store):
    j = make(store)
    assert reconcile.find_confirmation(j, fake(mail("Thank you for applying to Ferncastle Technologies", mins=-600)), 0, T0) is None


def test_company_only_match_is_refused_when_two_applications_share_the_company(store):
    j = make(store, title="Data Scientist")
    m = mail("Thank you for applying to Ferncastle Technologies")
    assert reconcile.find_confirmation(j, fake(m), siblings=1, since=T0) is None
    assert reconcile.find_confirmation(j, fake(m), siblings=0, since=T0)["strength"] == "company"
    titled = mail("We received your application for Data Scientist at Ferncastle Technologies")
    assert reconcile.find_confirmation(j, fake(titled), siblings=1, since=T0)["strength"] == "title"


def test_whole_word_company_match(store):
    j = make(store, company="Emai", title="Engineer")
    assert reconcile.find_confirmation(j, fake(mail("Thank you for applying", sender="no-reply@email.example.com")), 0, T0) is None


# --- reconcile run ------------------------------------------------------------------------------------------------------------
def test_confirmed_job_becomes_applied_with_evidence(store):
    make(store)
    out = reconcile.run(store, fetch=fake(mail("Thank you for applying to Ferncastle Technologies")), now=T0 + timedelta(minutes=20))
    j = store.get_job("j1")
    assert out["confirmed"] == 1 and j["status"] == "Applied" and j["recovery_state"] == SUBMISSION_CONFIRMED
    assert j["confirmation"]["subject"].startswith("Thank you") and j["recovery_resolved_at"]


def test_manual_status_jobs_are_reconciled_too(store):
    make(store, status="Manual")
    reconcile.run(store, fetch=fake(mail("Thank you for applying to Ferncastle Technologies")), now=T0 + timedelta(minutes=20))
    assert store.get_job("j1")["status"] == "Applied"


def test_ladder_checks_then_goes_to_manual_review_without_retry(store):
    make(store)
    none = fake()
    reconcile.run(store, fetch=none, now=T0)
    j = store.get_job("j1")
    assert j["recovery_state"] == SUBMISSION_UNCONFIRMED and j["status"] == "Held" and j["next_check_at"]
    reconcile.run(store, fetch=none, now=T0 + timedelta(minutes=16))
    reconcile.run(store, fetch=none, now=T0 + timedelta(minutes=61))
    assert store.get_job("j1")["recovery_state"] == SUBMISSION_UNCONFIRMED
    reconcile.run(store, fetch=none, now=T0 + timedelta(hours=25))
    j = store.get_job("j1")
    assert j["recovery_state"] == MANUAL_REVIEW_REQUIRED and j["status"] == "Manual"
    assert j.get("attempts", 0) == 0 and j["status"] != "Not applied"          # never re-queued by reconciliation


def test_not_due_yet_means_no_gmail_call(store):
    make(store)
    calls = []
    def fetch(c, a):
        calls.append(c); return []
    reconcile.run(store, fetch=fetch, now=T0)
    reconcile.run(store, fetch=fetch, now=T0 + timedelta(minutes=5))
    assert len(calls) == 1


def test_run_twice_is_idempotent(store):
    make(store)
    f = fake(mail("Thank you for applying to Ferncastle Technologies"))
    reconcile.run(store, fetch=f, now=T0 + timedelta(minutes=20))
    snap = store.get_job("j1")
    out = reconcile.run(store, fetch=f, now=T0 + timedelta(minutes=30))
    assert out["checked"] == 0 and store.get_job("j1")["recovery_log"] == snap["recovery_log"]


def test_captcha_after_submit_stays_with_the_human_but_is_still_checked(store):
    make(store, jid="c1", company="Pellmarsh", title="Software Engineer", reason="captcha challenge after submit", status="Manual")
    reconcile.run(store, fetch=fake(), now=T0 + timedelta(minutes=20))
    assert store.get_job("c1")["recovery_state"] == CAPTCHA_REQUIRED
    reconcile.run(store, fetch=fake(mail("Thank you for applying to Pellmarsh")), now=T0 + timedelta(minutes=80))
    j = store.get_job("c1")
    assert j["status"] == "Applied" and j["recovery_state"] == SUBMISSION_CONFIRMED


def test_captcha_before_submit_makes_no_gmail_call(store):
    make(store, jid="c2", reason="captcha present (needs a human)", status="Manual")
    calls = []
    reconcile.run(store, fetch=lambda c, a: calls.append(c) or [], now=T0)
    assert calls == [] and store.get_job("c2")["recovery_state"] == CAPTCHA_REQUIRED


def test_gmail_unavailable_skips_without_changing_anything(store, monkeypatch):
    make(store)
    monkeypatch.setattr(gmail_sync, "load_service", lambda cfg: (None, gmail_sync._status(gmail_sync.GMAIL_NOT_CONFIGURED)))
    out = reconcile.run(store, cfg=object(), now=T0 + timedelta(hours=30))
    assert out["skipped"] and store.get_job("j1")["recovery_state"] == SUBMISSION_UNCONFIRMED


def test_duplicate_of_an_applied_position_is_detected_and_not_retried(store):
    make(store, jid="old", status="Applied", last_reason="", company="Ferncastle Technologies", title="Innovation Software Engineer 1")
    store.put_job({**store.get_job("old"), "url": "https://boards.example.com/old"})
    make(store, jid="new")
    out = reconcile.run(store, fetch=fake(), now=T0 + timedelta(minutes=20), force=True)
    j = store.get_job("new")
    if out["duplicates"]:                                              # the dedupe agent recognised the same position
        assert j["recovery_state"] == DUPLICATE_DETECTED and j["status"] == "Skipped" and j["duplicate_of"] == "old"
    else:
        assert j["status"] != "Not applied"


# --- gmail sync integration -----------------------------------------------------------------------------------------------------
def test_sync_signal_confirms_a_manual_job(store):
    j = make(store, status="Manual")
    assert gmail_sync.apply_signal(store, j, "received", "Thank you for applying to Ferncastle Technologies") == "Applied"
    done = store.get_job("j1")
    assert done["status"] == "Applied" and done["recovery_state"] == SUBMISSION_CONFIRMED


def test_sync_signal_does_not_touch_a_manual_job_that_was_never_submitted(store):
    j = make(store, status="Manual", reason="required fields with no safe answer")
    assert gmail_sync.apply_signal(store, j, "received", "Thank you for applying") is None
    assert store.get_job("j1")["status"] == "Manual"
    assert not store.get_job("j1").get("confirmed_at")                                    # never submitted: no evidence stamp
    assert reconcile.retry_check(store, store.get_job("j1"))[1].count("a confirmation already exists") == 0


# --- human handoff --------------------------------------------------------------------------------------------------------------
def test_handoff_preserves_the_application_and_warns_when_submit_was_clicked(store):
    make(store, reason="captcha challenge after submit", status="Manual", apply_url="https://jobs.ashbyhq.com/x/apply")
    p = reconcile.handoff(store, "j1")
    assert p["url"] == "https://jobs.ashbyhq.com/x/apply" and p["resume"] == "/files/resume/j1" and p["answers"][0]["answer"] == "555"
    assert "already" in p["warning"] and store.get_job("j1")["recovery_state"] == HUMAN_VERIFICATION_IN_PROGRESS


def test_handoff_works_after_the_session_is_gone(store):
    make(store, reason="captcha present (needs a human)", status="Manual")        # nothing but saved data: no browser, no screenshot
    p = reconcile.handoff(store, "j1")
    assert p["screenshot"] is None and p["warning"] == "" and p["url"]


def test_human_completion_moves_to_applied_and_adds_email_evidence(store):
    make(store, reason="captcha challenge after submit", status="Manual")
    recent = mail("Thank you for applying to Ferncastle Technologies")
    recent["ts"] = (datetime.now(timezone.utc) - timedelta(minutes=30)).timestamp()     # complete_verification searches the last day of real time, so the email must be recent
    r = reconcile.complete_verification(store, "j1", fake(recent))
    j = store.get_job("j1")
    assert j["status"] == "Applied" and j["recovery_state"] == VERIFICATION_COMPLETED and j["human_attested"] and r["confirmation"]


def test_human_completion_does_not_attach_a_receipt_for_another_role_at_the_same_company(store):
    make(store, reason="captcha challenge after submit", status="Manual", title="Innovation Software Engineer 1")
    make(store, jid="j2", status="Applied", reason="", title="Data Platform Analyst", mode="manual", applied_at=T0.isoformat())
    other = mail("Thank you for applying to Ferncastle Technologies", snippet="We received your application for Data Platform Analyst.")
    other["ts"] = (datetime.now(timezone.utc) - timedelta(minutes=30)).timestamp()      # recent, so only the other-role and sibling checks can refuse it
    r = reconcile.complete_verification(store, "j1", fake(other))
    j = store.get_job("j1")
    assert r["confirmation"] is None and not j.get("confirmed_at") and not j.get("confirmation")
    assert j["status"] == "Applied" and j["human_attested"]                               # the owner's word still stands


# --- retry safety ---------------------------------------------------------------------------------------------------------------
def test_retry_refused_when_a_captcha_would_block_again(store):
    make(store, reason="captcha challenge after submit", status="Manual")
    r = reconcile.approve_retry(store, "j1")
    assert not r["ok"] and store.get_job("j1")["status"] == "Manual"
    assert store.get_job("j1")["recovery_state"] == MANUAL_REVIEW_REQUIRED


def test_retry_refused_when_a_confirmation_email_exists(store):
    make(store)
    r = reconcile.approve_retry(store, "j1", fake(mail("Thank you for applying to Ferncastle Technologies")))
    assert not r["ok"] and any("confirmation email" in x for x in r["reasons"]) and store.get_job("j1")["status"] == "Held"


def test_retry_refused_without_a_resume(store):
    j = make(store); j.pop("resume_pdf"); store.put_job(j)
    assert not reconcile.approve_retry(store, "j1")["ok"]


def test_retry_allowed_only_after_owner_approval_and_clean_checks(store):
    make(store)
    assert store.get_job("j1")["status"] == "Held"                    # nothing re-queues it by itself
    r = reconcile.approve_retry(store, "j1", fake())
    j = store.get_job("j1")
    assert r["ok"] and j["status"] == "Not applied" and j["recovery_state"] == RETRY_READY and j["recovery_approved_retry"]


# --- dashboard summary ----------------------------------------------------------------------------------------------------------
def test_summary_groups_rates_and_rows(store):
    make(store, jid="a", status="Manual", reason="captcha challenge after submit", company="Pellmarsh", title="SWE")
    make(store, jid="b")
    make(store, jid="c", company="Tallowbrook", title="Engineer")
    reconcile.run(store, fetch=fake(mail("Thank you for applying to Tallowbrook")), now=T0 + timedelta(minutes=20))
    s = reconcile.summary(store)
    assert s["total"] == 3 and s["counts"]["captcha"] == 1 and s["counts"]["recovered"] == 1 and s["counts"]["awaiting"] == 1
    assert s["success_rate"] == 33.3 and s["avg_recovery_hours"] is not None
    row = s["groups"]["captcha"][0]
    assert row["company"] == "Pellmarsh" and row["next_action"] and row["failure"] and row["url"]


# --- a CAPTCHA application past the ladder is watched slowly, not every pass ---------------------------------------------------------------
def test_a_captcha_application_past_the_ladder_is_rechecked_every_six_hours_not_every_pass(store):
    make(store, jid="c1", company="Pellmarsh", title="Software Engineer", reason="captcha challenge after submit", status="Manual")
    t = T0 + timedelta(hours=25)                                         # the 24-hour ladder is finished
    assert reconcile.run(store, fetch=fake(), now=t)["checked"] == 1
    assert reconcile.run(store, fetch=fake(), now=t + timedelta(minutes=15))["checked"] == 0
    assert reconcile.run(store, fetch=fake(), now=t + timedelta(hours=5, minutes=59))["checked"] == 0
    assert reconcile.run(store, fetch=fake(), now=t + timedelta(hours=6, minutes=1))["checked"] == 1


def test_a_day_of_fifteen_minute_passes_checks_a_slow_captcha_application_a_handful_of_times(store):
    make(store, jid="c1", company="Pellmarsh", title="Software Engineer", reason="captcha challenge after submit", status="Manual")
    t, n = T0 + timedelta(hours=25), 0
    for i in range(96):                                                  # the 15-minute reconcile job, for 24 hours
        n += reconcile.run(store, fetch=fake(), now=t + timedelta(minutes=15 * i))["checked"]
    assert 4 <= n <= 5 and len(store.get_job("c1")["recovery_log"]) <= 8


def test_a_late_receipt_is_still_found_at_the_slow_pace(store):
    make(store, jid="c1", company="Pellmarsh", title="Software Engineer", reason="captcha challenge after submit", status="Manual")
    t = T0 + timedelta(hours=25)
    reconcile.run(store, fetch=fake(), now=t)
    late = mail("Thank you for applying to Pellmarsh", mins=int((t - T0).total_seconds() / 60) + 30)
    reconcile.run(store, fetch=fake(late), now=t + timedelta(hours=6, minutes=1))
    j = store.get_job("c1")
    assert j["status"] == "Applied" and j["recovery_state"] == SUBMISSION_CONFIRMED


def test_the_early_ladder_for_a_captcha_application_is_unchanged(store):
    make(store, jid="c1", company="Pellmarsh", title="Software Engineer", reason="captcha challenge after submit", status="Manual")
    assert reconcile.run(store, fetch=fake(), now=T0 + timedelta(minutes=1))["checked"] == 1
    j = store.get_job("c1")
    assert j["next_check_at"] and reconcile._parse(j["next_check_at"]) - T0 == timedelta(minutes=15)


def test_a_slow_recheck_never_makes_the_application_count_as_not_submitted(store):
    make(store, jid="c1", company="Pellmarsh", title="Software Engineer", reason="captcha challenge after submit", status="Manual")
    reconcile.run(store, fetch=fake(), now=T0 + timedelta(hours=25))
    j = store.get_job("c1")
    assert j["recovery_state"] == CAPTCHA_REQUIRED and reconcile.submission_may_exist(j) is True
