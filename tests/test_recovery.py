from __future__ import annotations

import pytest

from jobai import recovery
from jobai.answers import norm_q
from jobai.recovery import classify, classify_fields
from jobai.store import SqliteStore, set_status, update_job


def held(reason, **kw):
    return {"id": "j1", "status": "Held", "ats": "greenhouse", "last_reason": reason, "unanswered": [], **kw}


@pytest.mark.parametrize("reason,cls,retry", [
    ("TimeoutError: Locator.click: Timeout 30000ms exceeded", "technical", True),
    ("no submit button found", "technical", True),
    ("form not recognised (almost nothing could be filled)", "technical", True),
    ("email verification code required", "technical", True),
    ("email verification code could not be read or entered", "technical", True),
    ("validation errors: Phone is invalid", "technical", True),
    ("submit clicked but no confirmation seen; check manually", "confirm_check", False),
    ("captcha challenge after submit", "confirm_check", False),
    ("submit clicked, then error: TimeoutError", "confirm_check", False),
    ("captcha present (needs a human)", "impossible", False),
    ("login or account creation required", "impossible", False),
    ("posting closed (the page says the job is gone)", "impossible", False),
    ("something nobody has seen", "needs_user", False),
])
def test_reason_strings(reason, cls, retry):
    r = classify(held(reason))
    assert r["class"] == cls and r["retry_safe"] is retry
    assert set(r) >= {"class", "retry_safe", "action", "why", "field"}


def test_form_not_recognised_on_unknown_site_is_impossible():
    r = classify(held("form not recognised (almost nothing could be filled)", ats="other"))
    assert r["class"] == "impossible" and not r["retry_safe"]


def test_confirm_check_never_retry_safe_even_fresh():
    for reason in ("submit clicked but no confirmation seen; check manually", "captcha challenge after submit"):
        r = classify(held(reason, recovery_tries=0))
        assert r["retry_safe"] is False and "24h" in r["action"]


def test_recovery_tries_limit():
    assert classify(held("no submit button found", recovery_tries=1))["retry_safe"] is True
    r = classify(held("no submit button found", recovery_tries=2))
    assert r["class"] == "technical" and r["retry_safe"] is False


def test_required_fields_could_not_set_is_technical():
    j = held("required fields with no safe answer", qa=[{"question": "x", "status": "could not set"}])
    assert classify(j)["class"] == "technical"
    assert classify(held("required fields with no safe answer"))["class"] == "needs_user"


@pytest.mark.parametrize("label", [
    "Can we text you with SMS updates about future opportunities?",
    "Do you require relocation assistance?",
    "How did you hear about us?",
    "What is your earliest start date?",
    "Date",
])
def test_answerable_labels(label):
    r = classify_fields([label])[0]
    assert r["class"] == "answerable" and r["needs_rule"] is True and r["retry_safe"] is False and r["why"]


@pytest.mark.parametrize("label", [
    "Please provide two professional references", "Salary history", "Why do you want to work at Acme?",
    "Do you require visa sponsorship?", "Are you legally authorized to work in the US?", "Country of citizenship",
    "Do you have an active security clearance?", "Please confirm you are a U.S. person under ITAR",
    "Link to your portfolio", "Employment history", "Some brand new dropdown", "Have you ever been convicted of a crime?",
])
def test_safety_never_answerable_by_invention(label):
    r = classify_fields([label])[0]
    assert r["class"] == "needs_user" and not r.get("needs_rule") and r["field"] == label and "answer" not in r


def test_sensitive_label_beats_answerable_keyword():
    # contains "relocation" but also visa sponsorship: the sensitive rule must win
    assert classify_fields(["Do you need relocation or visa sponsorship?"])[0]["class"] == "needs_user"


def test_degree_he_lacks_is_impossible():
    assert classify_fields(["Do you have a PhD?"])[0]["class"] == "impossible"
    assert classify(held("required fields with no safe answer", unanswered=["Do you hold a Master's degree?"]))["class"] == "impossible"
    assert classify(held("required fields with no safe answer", title="Research Engineer (PhD required)"))["class"] == "impossible"
    assert classify(held("validation errors: x", title="Engineer, U.S. citizenship required"))["class"] == "impossible"


def test_job_level_precedence_and_field():
    j = held("required fields with no safe answer", unanswered=["How did you hear about us?", "Two references", "SMS opt in"])
    r = classify(j)
    assert r["class"] == "needs_user" and r["field"] == "Two references" and len(r["fields"]) == 3
    only = classify(held("required fields with no safe answer", unanswered=["How did you hear about us?"]))
    assert only["class"] == "answerable" and only["needs_rule"] is True and only["retry_safe"] is False
    assert only["field"] == "How did you hear about us?"


def test_validation_error_with_owner_field_needs_user():
    r = classify(held("validation errors: references", unanswered=["Professional references"]))
    assert r["class"] == "needs_user" and not r["retry_safe"]


# ---- run() / summary() with a real store -------------------------------------------------------------------------
@pytest.fixture
def store(tmp_path):
    return SqliteStore(str(tmp_path / "s.db"))


def add(store, jid, reason, status="Held", **kw):
    store.put_job({"id": jid, "status": status, "company": f"Co{jid}", "title": "SWE", "ats": "greenhouse",
                   "last_reason": reason, "unanswered": [], "attempts": 3, **kw})


def seed(store):
    add(store, "t1", "no submit button found")
    add(store, "t2", "TimeoutError: Locator.click: Timeout 30000ms exceeded")
    add(store, "t3", "no submit button found", recovery_tries=2)
    add(store, "c1", "submit clicked but no confirmation seen; check manually")
    add(store, "i1", "captcha present (needs a human)")
    add(store, "u1", "required fields with no safe answer", unanswered=["Professional references"])
    add(store, "u2", "required fields with no safe answer", unanswered=["Professional References?", "Why Acme?"])
    add(store, "u3", "required fields with no safe answer", unanswered=["professional references"])
    add(store, "a1", "required fields with no safe answer", unanswered=["How did you hear about us?"])
    add(store, "x1", "no submit button found", status="Applied")


def test_run_requeues_only_safe_technical(store):
    seed(store)
    r = recovery.run(store)
    assert r["reviewed"] == 9 and r["requeued"] == 2
    status = {j["id"]: j["status"] for j in store.list_jobs()}
    assert status["t1"] == status["t2"] == "Not applied"
    assert status["t3"] == "Held" and status["c1"] == "Held" and status["i1"] == "Held" and status["u1"] == "Held"
    assert status["x1"] == "Applied"
    t1 = store.get_job("t1")
    assert t1["recovery_tries"] == 1 and t1["attempts"] == 0 and t1["recovery"]["class"] == "technical"
    c1 = store.get_job("c1")
    assert c1["recovery"]["class"] == "confirm_check" and "recovery_tries" not in c1 and c1["attempts"] == 3
    assert store.get_job("t3")["recovery"]["retry_safe"] is False
    assert store.get_job("u2")["recovery"]["field"] == "Professional References?"


def test_run_is_idempotent_and_respects_tries(store):
    seed(store)
    recovery.run(store)
    r2 = recovery.run(store)
    assert r2["requeued"] == 0
    assert store.get_job("t1")["recovery_tries"] == 1
    # the requeued job fails again: back to Held, retried once more, then never again
    for expected_tries, expected_requeue in ((2, 1), (2, 0)):
        set_status(store, "t1", "Held")
        update_job(store, "t1", last_reason="no submit button found")
        assert recovery.run(store)["requeued"] == expected_requeue
        assert store.get_job("t1")["recovery_tries"] == expected_tries


def test_run_max_retry_cap(store):
    for i in range(5):
        add(store, f"t{i}", "no submit button found")
    assert recovery.run(store, max_retry=3)["requeued"] == 3
    assert len(store.list_jobs("Held")) == 2


def test_events(store):
    seed(store)
    recovery.run(store)
    ev = [e for e in store.list_events(50) if e["kind"] == "agent" and e.get("agent") == "Recovery agent"]
    summ = [e for e in ev if e["job_id"] is None]
    assert len(summ) == 1
    assert summ[0]["text"] == ("Reviewed 9 held applications: 2 recoverable technical, 1 need a rule, 3 need you, "
                               "1 impossible, 1 waiting for confirmation. Re-queued 2.")
    assert sorted(e["job_id"] for e in ev if e["job_id"]) == ["t1", "t2"]


def test_recovery_queue_aggregates_by_field(store):
    seed(store)
    recovery.run(store)
    q = store.get_setting("recovery_queue")
    assert q[0]["count"] == 3 and norm_q(q[0]["field"]) == "professional references" and q[0]["class"] == "needs_user"
    assert {"job_id", "company", "title", "field", "class", "action", "count"} <= set(q[0])
    fields = {norm_q(x["field"]): x for x in q}
    assert fields["how did you hear about us"]["class"] == "answerable" and fields["how did you hear about us"]["count"] == 1
    assert fields["why acme"]["count"] == 1
    assert all(x["class"] in ("needs_user", "answerable") for x in q)
    counts = [x["count"] for x in q]
    assert counts == sorted(counts, reverse=True)


def test_recovery_queue_capped(store):
    for i in range(80):
        add(store, f"u{i}", "required fields with no safe answer", unanswered=[f"Strange question number {i}"])
    recovery.run(store)
    assert len(store.get_setting("recovery_queue")) == 60


def test_summary(store):
    seed(store)
    recovery.run(store)
    s = recovery.summary(store)
    assert s["held"] == 7 and s["requeued_total"] == 2
    assert s["by_class"]["needs_user"] == 3 and s["by_class"]["confirm_check"] == 1 and s["by_class"]["impossible"] == 1
    assert s["top_fields"][0][1] == 3 and s["top_fields"][0][2] == "needs_user"
    recovery.run(store)
    assert recovery.summary(store)["requeued_total"] == 2


@pytest.mark.parametrize("label", ["I acknowledge the Privacy Policy", "I agree to the Terms and Conditions", "I certify that the information is accurate",
                                   "May we share your information with our partners?", "Consent to be considered for other openings"])
def test_consent_and_legal_acknowledgements_are_the_owners_to_authorize(label):
    r = classify_fields([label])[0]
    assert r["class"] == "needs_user" and r["retry_safe"] is False and "authoriz" in r["why"]


def test_start_and_graduation_dates_come_from_the_profile_never_a_fixed_date(monkeypatch):
    from jobai import profile as P, recovery
    for label in ("What is your earliest start date?", "Expected graduation date"):
        r = classify_fields([label])[0]
        assert r["class"] == "answerable" and r["answer"] == P.current().edu("grad_date") and r["answer"] in r["why"], r
    monkeypatch.setattr(recovery, "_grad_date", lambda: "December 2031")
    assert classify_fields(["When can you start?"])[0]["answer"] == "December 2031"
    monkeypatch.setattr(recovery, "_grad_date", lambda: None)
    r = classify_fields(["Expected graduation date"])[0]
    assert r["class"] == "needs_user" and "answer" not in r
