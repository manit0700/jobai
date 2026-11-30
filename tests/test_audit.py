from __future__ import annotations

import pytest

from jobai import audit
from jobai.store import SqliteStore, STATUSES


@pytest.fixture
def store(tmp_path):
    return SqliteStore(str(tmp_path / "s.db"))


def mk(store, i, status="Not applied", **kw):
    store.put_job({"id": f"j{i}", "company": f"C{i}", "title": "SWE", "status": status, **kw})
    return f"j{i}"


def test_state_of_every_status():
    exp = {"Resume Ready": "TAILORED", "Ready to Submit": "READY", "Applied": "SUBMITTED",
           "OA / Assessment": "INTERVIEW", "Phone Screen": "INTERVIEW", "Interviewing": "INTERVIEW",
           "Offer": "OFFER", "Held": "HELD", "Manual": "HELD", "Skipped": "SKIPPED",
           "Rejected": "REJECTED", "Position Closed": "POSITION_CLOSED", "Withdrawn": "WITHDRAWN", "Ghosted": "GHOSTED", "Not applied": "DISCOVERED"}
    assert set(exp) == set(STATUSES)
    for status, state in exp.items():
        assert audit.state_of({"status": status})["state"] == state, status


def test_state_of_details():
    assert audit.state_of({"status": "Not applied", "has_jd": True})["state"] == "VERIFIED"
    assert audit.state_of({"status": "Not applied", "has_jd": True,
                           "capability": {"verdict": "can", "cannot": []}})["state"] == "ELIGIBLE"
    assert audit.state_of({"status": "Not applied", "has_jd": True,
                           "capability": {"verdict": "cannot", "cannot": ["x"]}})["state"] == "VERIFIED"
    assert audit.state_of({"status": "Resume Ready", "fit": {"total": 80}})["state"] == "REVIEWED"
    assert audit.state_of({"status": "Applied"})["state"] == "SUBMITTED"
    assert audit.state_of({"status": "Applied", "confirmed_at": "2026-11-16T00:00:00+00:00"})["state"] == "CONFIRMED"
    h = audit.state_of({"status": "Held", "last_reason": "captcha", "recovery": "retry by hand"})
    assert (h["state"], h["reason"], h["recovery"]) == ("HELD", "captcha", "retry by hand")
    s = audit.state_of({"status": "Skipped", "skip_reasons": ["duplicate of j1", "other"]})
    assert s["reason"] == "duplicate of j1"


def test_transitions():
    assert audit.transition_ok("READY", "SUBMITTED")
    assert audit.transition_ok("SUBMITTED", "CONFIRMED")
    assert audit.transition_ok("HELD", "READY")
    assert not audit.transition_ok("DISCOVERED", "SUBMITTED")
    assert not audit.transition_ok("REJECTED", "INTERVIEW")
    assert not audit.transition_ok("OFFER", "TAILORED")
    assert not audit.transition_ok("NOPE", "READY")
    for a, outs in audit.ALLOWED.items():
        assert a in audit.ALL_STATES and outs <= set(audit.ALL_STATES)


def test_lifecycle_counts(store):
    mk(store, 1); mk(store, 2, "Applied"); mk(store, 3, "Applied", confirmed_at="x"); mk(store, 4, "Held")
    c = audit.lifecycle_counts(store)
    assert (c["DISCOVERED"], c["SUBMITTED"], c["CONFIRMED"], c["HELD"], c["OFFER"]) == (1, 1, 1, 1, 0)


def test_metrics_empty_are_none(store):
    m = audit.metrics(store)
    assert set(m) == {"discovery_precision", "application_completion", "submission_validity", "duplicate_rate",
                      "resume_accuracy", "sponsorship_accuracy", "recruiter_response_rate", "interview_conversion",
                      "cost_per_application", "held_rate", "median_days_to_response"}
    assert all(v["value"] is None and v["n"] == 0 for v in m.values())
    assert m["resume_accuracy"]["note"] == "needs the QA agent data"


def test_tiny_sample_is_none(store):
    for i in range(3):
        mk(store, i, "Applied", last_result="submitted")
    m = audit.metrics(store)
    assert m["submission_validity"]["value"] is None and m["submission_validity"]["n"] == 3
    assert "too small" in m["submission_validity"]["note"]


def test_metrics_fixture(store):
    # 10 submitted: 8 confirmed; 2 replies (1 phone, 1 rejected); 20 ingested total
    for i in range(8):
        mk(store, i, "Applied", last_result="submitted", confirmed_at="t", applied_at="2026-11-01T00:00:00+00:00")
    mk(store, 8, "Phone Screen", last_result="submitted", applied_at="2026-11-01T00:00:00+00:00",
       qa_check={"verdict": "PASS"}, sponsorship_intel={"status": "confirmed"})
    mk(store, 9, "Rejected", last_result="submitted", applied_at="2026-11-01T00:00:00+00:00",
       qa_check={"verdict": "FAIL"}, sponsorship_intel={"status": "unknown"})
    for i in range(10, 14):
        mk(store, i, "Held", last_result="held")
    mk(store, 14, "Skipped", skip_reasons=["duplicate of j1"])
    mk(store, 15, "Skipped", skip_reasons=["fit council"])
    for i in range(16, 20):
        mk(store, i, has_jd=True)
    for jid in ("j8", "j9", "j0"):
        store.add_event(jid, "email", email_kind="interview", subject="s")
    store.add_event("j1", "email", email_kind="received", subject="thanks for applying")
    m = audit.metrics(store)
    assert m["submission_validity"] == {"value": 0.8, "n": 10, "note": m["submission_validity"]["note"]}
    assert m["recruiter_response_rate"]["value"] == 0.2
    assert m["interview_conversion"]["value"] == 0.1
    assert m["held_rate"]["value"] == pytest.approx(4 / 14, abs=1e-3) and m["held_rate"]["n"] == 14
    assert m["application_completion"]["value"] == pytest.approx(10 / 14, abs=1e-3)
    assert m["duplicate_rate"]["value"] == 0.05 and m["duplicate_rate"]["n"] == 20
    assert m["discovery_precision"]["value"] == pytest.approx(14 / 20)
    assert m["resume_accuracy"]["n"] == 2 and m["resume_accuracy"]["value"] is None  # n<5: not concluded
    assert m["sponsorship_accuracy"]["n"] == 2 and m["sponsorship_accuracy"]["value"] is None  # n<5: not concluded
    assert m["cost_per_application"]["n"] == 10 and m["cost_per_application"]["value"] == 0.0
    # 3 real replies; the "received" auto-ack is excluded; days are real (events stamped now)
    assert m["median_days_to_response"]["n"] == 3 and m["median_days_to_response"]["value"] is not None


def test_sponsorship_and_qa_with_enough_data(store):
    for i in range(6):
        mk(store, i, "Applied", sponsorship_intel={"status": "likely" if i < 4 else "no"},
           qa_check={"verdict": "PASS" if i < 3 else "FAIL"})
    m = audit.metrics(store)
    assert m["sponsorship_accuracy"]["value"] == pytest.approx(4 / 6, abs=1e-3)
    assert m["resume_accuracy"]["value"] == 0.5


def test_flags_tiny_sample_and_unmeasured(store):
    mk(store, 1, "Applied")
    f = audit.honesty_flags(store)
    assert any("too few to conclude" in x for x in f)
    assert any("Resume accuracy is unmeasured" in x for x in f)


def test_flag_keyword_coverage_not_hiring_probability(store):
    for i in range(45):
        mk(store, i, "Applied", ats_coverage=100, confirmed_at="t", last_result="submitted")
    assert any("not hiring probability" in x for x in audit.honesty_flags(store))


def test_flag_held_and_confirmation_and_fit(store):
    for i in range(7):
        mk(store, i, "Held", last_result="held")
    for i in range(7, 12):
        mk(store, i, "Applied", last_result="submitted", fit={"total": 80}, confirmed_at="t" if i == 7 else None)
    f = audit.honesty_flags(store)
    assert any("held" in x and "mostly not completing" in x for x in f)
    assert any("confirmed" in x for x in f)
    assert any("calibrate" in x for x in f)


def test_no_fit_flag_once_replies_exist(store):
    mk(store, 1, "Applied", fit={"total": 80}); mk(store, 2, "Rejected", fit={"total": 70})
    assert not any("calibrate" in x for x in audit.honesty_flags(store))


def test_run_persists(store):
    mk(store, 1, "Applied")
    rep = audit.run(store)
    assert store.get_setting("audit_report") == rep
    assert set(rep) == {"lifecycle", "states", "metrics", "flags", "generated_at"}
    assert rep["states"]["total"] == 1 and rep["states"]["counts"]["Applied (unconfirmed)"] == 1     # the explicit state view (state_model)
    ev = [e for e in store.list_events(10) if e.get("agent") == "Auditor"]
    assert len(ev) == 1 and ev[0]["kind"] == "agent" and ev[0]["text"]


def test_submission_validity_counts_any_recorded_receipt_not_only_confirmed_at(store):
    for i in range(2):
        mk(store, i, "Applied", last_result="submitted", confirmed_at="t")
    mk(store, 2, "Applied", last_result="submitted", confirmation={"kind": "email", "subject": "Thanks for applying"})
    mk(store, 3, "Applied", last_result="submitted", confirmation={"kind": "page", "form_gone": True})
    mk(store, 4, "Applied", last_result="submitted", confirmation={"kind": "page", "form_gone": False})   # the form is still there: not a receipt
    mk(store, 5, "Applied", last_result="submitted", human_attested=True)                                   # the owner's word alone: not a receipt
    m = audit.metrics(store)
    assert m["submission_validity"]["n"] == 6 and m["submission_validity"]["value"] == round(4 / 6, 3)


def test_lifecycle_counts_is_the_transition_view_and_report_carries_the_explicit_states(store):
    mk(store, 1, "Applied", confirmation={"kind": "email", "subject": "Thanks"})
    assert audit.lifecycle_counts(store)["SUBMITTED"] == 1                    # state_of keys CONFIRMED on confirmed_at only: the graph's view
    assert audit.report(store)["states"]["counts"]["Applied (confirmed by receipt)"] == 1
