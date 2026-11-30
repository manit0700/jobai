"""Phase 10: the control center shows what needs the owner, reads only, and never shows a credential."""
import importlib
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from jobai import alerts, bank, controlcenter, decision, provenance
from jobai.store import SqliteStore

NOW = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
SECRETS = ["hunter2", "sk-" + "live-abcdefghijklmnopqrstuvwxyz0123456789", "eyJhbGciOiJIUzI1NiJ9abcdefghijklmnop12345"]


@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "c.sqlite"))


def job(i="j1", **kw):
    return {"id": i, "company": "Acme", "title": "Software Engineer", "status": "Not applied", **kw}


def iso(**delta):
    return (NOW - timedelta(**delta)).isoformat(timespec="seconds")


# --- an empty system is calm, not broken ------------------------------------------------------------------------------------------
def test_an_empty_store_builds_and_asks_for_nothing(st):
    d = controlcenter.build(st, NOW)
    assert d["attention"] == [] and d["alerts"]["total"] == 0 and d["sources"]["items"] == [] and d["evidence"]["submitted"] == 0


# --- alerts and refused moves -------------------------------------------------------------------------------------------------------
def test_alerts_are_counted_shown_and_lifted_to_the_top(st):
    alerts.alert(st, "critical", "RECORD_FAILED", "The outcome could not be recorded.", job())
    alerts.alert(st, "warning", "SOURCE_FAILED", "Greenhouse boards failed")
    a = controlcenter.build(st, NOW)["alerts"]
    assert a["by_severity"] == {"critical": 1, "warning": 1} and a["by_code"]["RECORD_FAILED"] == 1
    assert a["items"][0]["code"] == "SOURCE_FAILED" and a["items"][1]["company"] == "Acme"
    assert controlcenter.build(st, NOW)["attention"][0]["level"] == "critical"


def test_refused_moves_are_listed_on_their_own(st):
    alerts.alert(st, "warning", "TRANSITION_REFUSED", "Applied -> Not applied refused", job())
    alerts.alert(st, "warning", "ATS_CIRCUIT_OPEN", "5 failures on lever")
    d = controlcenter.build(st, NOW)["alerts"]
    assert [r["code"] for r in d["refused"]] == ["TRANSITION_REFUSED"] and d["total"] == 2


# --- source health --------------------------------------------------------------------------------------------------------------------
def test_each_source_is_ok_failing_stale_or_empty(st):
    st.set_setting("source_health", {
        "good": {"last_run": iso(hours=2), "last_ok_at": iso(hours=2), "last_count": 120, "consecutive_failures": 0},
        "broken": {"last_run": iso(hours=2), "last_ok_at": iso(days=3), "last_count": 80, "consecutive_failures": 3, "last_error": "HTTPError: 503"},
        "silent": {"last_run": iso(days=5), "last_ok_at": iso(days=5), "last_count": 50, "consecutive_failures": 0},
        "hollow": {"last_run": iso(hours=1), "last_ok_at": iso(hours=1), "last_count": 0, "consecutive_failures": 0},
    })
    s = controlcenter.build(st, NOW)["sources"]
    assert {r["name"]: r["status"] for r in s["items"]} == {"good": "ok", "broken": "failing", "silent": "stale", "hollow": "empty"}
    assert [r["name"] for r in s["items"]] == ["broken", "silent", "hollow", "good"]          # worst first
    assert s["by_status"]["failing"] == 1
    assert any("source(s) failing" in a["text"] for a in controlcenter.build(st, NOW)["attention"])


def test_a_source_that_never_ran_is_stale_not_ok():
    assert controlcenter.source_status({}, NOW) == "stale"


# --- listings -----------------------------------------------------------------------------------------------------------------------------
def test_a_queued_job_the_employer_took_down_is_counted_and_listed(st):
    st.put_job(job("gone", listing_gone_at=iso(hours=3), identity_key="k", provenance={"source": "s"}))
    st.put_job(job("gone-applied", status="Applied", listing_gone_at=iso(days=1), identity_key="k2", provenance={"source": "s"}))
    st.put_job(job("live", identity_key="k3", provenance={"source": "s"}))
    ls = controlcenter.build(st, NOW)["listings"]
    assert ls["gone"] == 2 and ls["gone_in_queue"] == 1 and [j["id"] for j in ls["items"]] == ["gone"]
    assert ls["gaps"] == {} and ls["by_source"] == {"s": 3}


def test_a_job_without_identity_or_provenance_shows_as_a_gap(st):
    st.put_job(job("old"))
    assert controlcenter.build(st, NOW)["listings"]["gaps"] == {"identity": 1, "provenance": 1}


# --- eligibility ---------------------------------------------------------------------------------------------------------------------
def test_jobs_held_for_an_eligibility_question_are_listed_with_their_reason(st):
    st.put_job(job("r", status="Held", last_code=decision.REVIEW_CODE, last_reason="needs clarification: security clearance preferred",
                   eligibility={"state": "needs_review"}))
    st.put_job(job("h", status="Held", last_code="CAPTCHA_REQUIRED"))
    st.put_job(job("s", status="Skipped", skip_reasons=["requires 5+ years", "other"], eligibility={"state": "ineligible"}))
    st.put_job(job("e", eligibility={"state": "eligible"}))
    el = controlcenter.build(st, NOW)["eligibility"]
    assert el["by_state"] == {"needs_review": 1, "ineligible": 1, "eligible": 1, "unrecorded": 1}
    assert el["review_total"] == 1 and el["review"][0]["id"] == "r" and "clearance" in el["review"][0]["reason"]
    assert el["top_skip_reasons"] == [("requires 5+ years", 1)]


# --- evidence ---------------------------------------------------------------------------------------------------------------------------
def test_applied_without_evidence_is_flagged_and_the_kinds_are_counted(st):
    st.put_job(job("page", status="Applied", confirmation={"kind": "page"}))
    st.put_job(job("mail", status="Applied", confirmed_at=iso(days=1)))
    st.put_job(job("mine", status="Applied", mode="manual"))
    st.put_job(job("bare", status="Applied", applied_at=iso(days=2)))
    ev = controlcenter.build(st, NOW)["evidence"]
    assert ev["by_evidence"] == {"page": 1, "email": 1, "owner": 1, "none": 1} and ev["submitted"] == 4
    assert ev["unverified"] == 1 and ev["unverified_items"][0]["id"] == "bare"
    assert any("no recorded evidence" in a["text"] for a in controlcenter.build(st, NOW)["attention"])


def test_a_stop_before_submit_is_waiting_for_the_owner_not_an_uncertain_submission(st):
    st.put_job(job("c1", status="Held", recovery_state="CAPTCHA_REQUIRED", last_reason="captcha present before submit", recovery_since=iso(days=1)))
    st.put_job(job("m1", status="Held", recovery_state="MANUAL_REVIEW_REQUIRED", last_reason="login required before the form"))
    st.put_job(job("c2", status="Held", recovery_state="CAPTCHA_REQUIRED", last_reason="captcha challenge after submit", recovery_since=iso(days=1)))
    st.put_job(job("m2", status="Held", recovery_state="MANUAL_REVIEW_REQUIRED", last_reason="submit clicked, no confirmation"))
    st.put_job(job("u1", status="Held", recovery_state="SUBMISSION_UNCONFIRMED", last_reason="the run ended during the submit attempt"))
    d = controlcenter.build(st, NOW)
    ev = d["evidence"]
    assert {j["id"] for j in ev["uncertain_items"]} == {"c2", "m2", "u1"} and ev["uncertain"] == 3
    assert {j["id"] for j in ev["waiting_items"]} == {"c1", "m1"} and ev["waiting"] == 2
    levels = {a["text"]: a["level"] for a in d["attention"]}
    assert levels["3 submission(s) uncertain: check before anything is retried"] == "critical"
    assert levels["2 application(s) stopped before Submit (CAPTCHA or login) and are waiting for you; none was sent"] == "warning"


def test_only_waiting_applications_raise_no_critical_alert(st):
    for i in range(5):
        st.put_job(job(f"c{i}", status="Held", recovery_state="CAPTCHA_REQUIRED", last_reason="captcha present before submit"))
    d = controlcenter.build(st, NOW)
    assert d["evidence"]["uncertain"] == 0 and not [a for a in d["attention"] if a["level"] == "critical"]


def test_an_uncertain_submission_is_critical_and_a_settled_one_is_not(st):
    st.put_job(job("u", status="Held", recovery_state="SUBMISSION_UNCONFIRMED", recovery_since=iso(hours=5)))
    st.put_job(job("d", status="Applied", recovery_state="SUBMISSION_CONFIRMED", confirmation={"kind": "email"}))
    ev = controlcenter.build(st, NOW)
    assert ev["evidence"]["uncertain"] == 1 and ev["evidence"]["uncertain_items"][0]["id"] == "u"
    assert {"level": "critical", "text": "1 submission(s) uncertain: check before anything is retried"} in ev["attention"]


# --- resumes -----------------------------------------------------------------------------------------------------------------------------
def test_resumes_are_grouped_by_whether_they_match_the_current_bank(st):
    st.put_job(job("a", has_resume=True, resume_version={"bank": bank.fingerprint()}))
    st.put_job(job("b", has_resume=True, resume_version={"bank": "0000000000000000"}))
    st.put_job(job("c", has_resume=True))
    st.put_job(job("d"))
    r = controlcenter.build(st, NOW)["resumes"]
    assert r["by_version"] == {"current": 1, "older_bank": 1, "unversioned": 1} and r["bank"] == bank.fingerprint()


# --- no credentials ----------------------------------------------------------------------------------------------------------------------
def test_free_text_is_scrubbed_of_secrets_and_query_strings():
    assert "hunter2" not in controlcenter.scrub("login failed password=hunter2 for user")
    assert "abc" not in controlcenter.scrub("Authorization: Bearer abc123def")
    assert controlcenter.scrub("see https://x.test/apply?token=zzz&id=4#frag") == "see https://x.test/apply"
    assert SECRETS[1] not in controlcenter.scrub(f"key {SECRETS[1]} rejected")
    assert controlcenter.scrub("The session expired, try again") == "The session expired, try again"      # ordinary words stay
    assert len(controlcenter.scrub("word " * 100, 50)) == 50
    assert controlcenter.scrub("x" * 500) == "[hidden]"                                                   # one opaque run is never shown


def test_no_secret_reaches_the_output_from_any_field(st):
    leak = f"password=hunter2 token={SECRETS[2]} https://x.test/a?key={SECRETS[1]}"
    alerts.alert(st, "critical", "RECORD_FAILED", leak, job(company=f"Acme {SECRETS[1]}"))
    st.set_setting("source_health", {"src": {"last_run": iso(hours=1), "consecutive_failures": 1, "last_error": leak}})
    st.put_job(job("r", status="Held", last_code=decision.REVIEW_CODE, last_reason=leak))
    st.put_job(job("g", listing_gone_at=iso(hours=1), title=f"Engineer {SECRETS[1]}"))
    st.set_setting("dashboard_password", "hunter2")
    out = json.dumps(controlcenter.build(st, NOW))
    for s in SECRETS:
        assert s not in out


def test_jobs_are_reduced_to_a_fixed_set_of_fields(st):
    st.put_job(job("r", status="Held", last_code=decision.REVIEW_CODE, last_reason="x", password="hunter2", cookie="c", qa_answers={"ssn": "1"}))
    row = controlcenter.build(st, NOW)["eligibility"]["review"][0]
    assert set(row) == {"id", "company", "title", "status", "reason"}


# --- read-only ---------------------------------------------------------------------------------------------------------------------------
def test_building_the_view_changes_nothing(st):
    st.put_job(job("a", status="Applied"))
    alerts.alert(st, "warning", "X", "y")
    st.set_setting("source_health", {"s": {"last_run": iso(hours=1)}})
    before = (st.list_jobs(), st.list_events(100), st.get_setting("source_health"))
    controlcenter.build(st, NOW)
    assert (st.list_jobs(), st.list_events(100), st.get_setting("source_health")) == before


# --- the dashboard routes ----------------------------------------------------------------------------------------------------------------
@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "d.sqlite"))
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "s3cret")
    import jobai.dashboard.app as m
    m = importlib.reload(m)
    return TestClient(m.app, follow_redirects=False), m


def test_the_control_routes_need_a_login(client):
    c, _ = client
    assert c.get("/api/control").status_code == 401
    assert c.get("/control").status_code in (302, 307)


def test_the_control_page_and_data_load_after_login_and_show_no_password(client):
    c, m = client
    m.store.put_job(job("a", status="Held", last_code=decision.REVIEW_CODE, last_reason="needs clarification: clearance preferred"))
    r = c.post("/login", data={"password": "pw"})
    c.cookies.set("jobai_session", r.cookies["jobai_session"])
    page = c.get("/control")
    assert page.status_code == 200 and "Control" in page.text and "/api/control" in page.text
    d = c.get("/api/control").json()
    assert d["eligibility"]["review_total"] == 1 and set(d) >= {"attention", "alerts", "sources", "listings", "eligibility", "evidence", "resumes"}
    assert "pw" not in json.dumps(d).replace("password", "")
    assert c.post("/api/control").status_code == 405                           # it only reads


# --- Phase 11 block ----------------------------------------------------------------------------------------------------------------------
def test_the_optimization_block_reports_evidence_gaps_and_open_suggestions(st):
    from jobai import optimize
    for i in range(40):
        st.put_job(job(f"a{i}", status="Phone Screen" if i < 20 else "Applied", applied_at=iso(days=40), confirmation={"kind": "page"}, track="SWE"))
        st.put_job(job(f"b{i}", status="Phone Screen" if i < 2 else "Applied", applied_at=iso(days=40), confirmation={"kind": "page"}, track="AI"))
    st.put_job(job("bare", status="Applied", applied_at=iso(days=40)))
    optimize.run(st, None, NOW)
    d = controlcenter.build(st, NOW)
    op = d["optimization"]
    assert op["verified"] == 80 and op["unverified"] == 1 and op["cohort"]["n"] == 80
    assert any(p["dimension"] == "track" for p in op["proposals"]) and "evidence" not in op["proposals"][0]
    assert any("suggestion(s) waiting for your decision; none is applied" in a["text"] for a in d["attention"])


def test_a_threshold_that_drifted_from_its_default_is_raised_with_the_owner_in_charge(st):
    cfg = controlcenter.load_config()
    st.set_setting("strategy", {"min_match": cfg.min_match - 25})
    d = controlcenter.build(st, NOW, cfg)
    assert d["optimization"]["thresholds"]["drifted"] == ["min_match"]
    assert any("Nothing changes them but you" in a["text"] for a in d["attention"])
