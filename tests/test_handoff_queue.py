"""Phase 14: the hand-off queue lists applications where Submit was pressed and no confirmation was seen, grouped by portal with what to check, and the
owner can record what they find. It never submits, retries or approves a retry."""
import importlib
import inspect
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jobai import controlcenter, handoff_queue, reconcile
from jobai.store import SqliteStore

NOW = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
EMAIL = "owner@example.test"


@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "q.sqlite"))


def ago(days):
    return (NOW - timedelta(days=days)).isoformat(timespec="seconds")


def job(i, company="Acme", state="CAPTCHA_REQUIRED", reason="captcha challenge after submit", days=4, ats="greenhouse", status="Manual", **kw):
    return {"id": i, "company": company, "title": f"Engineer {i}", "status": status, "ats": ats, "recovery_state": state, "last_reason": reason,
            "recovery_since": ago(days), "apply_url": f"https://boards.example.test/{company.lower()}/{i}", **kw}


def ids(q):
    return [i["id"] for g in q["groups"] for i in g["items"]]


# --- who is in the queue ----------------------------------------------------------------------------------------------------------------------
def test_only_applications_where_submit_was_pressed_are_in_the_queue(st):
    st.put_job(job("after", reason="captcha challenge after submit"))
    st.put_job(job("clicked", state="SUBMISSION_UNCONFIRMED", reason="submit clicked, no confirmation"))
    st.put_job(job("code", state="MANUAL_REVIEW_REQUIRED", reason="email verification code needed"))
    st.put_job(job("before", reason="captcha present before submit"))                    # nothing was sent
    st.put_job(job("login", state="MANUAL_REVIEW_REQUIRED", reason="login required before the form"))
    st.put_job(job("done", state="SUBMISSION_CONFIRMED", status="Applied"))
    st.put_job(job("settled", state="VERIFICATION_COMPLETED", status="Applied"))
    assert sorted(ids(handoff_queue.build(st, EMAIL, NOW))) == ["after", "clicked", "code"]


def test_an_application_the_owner_said_was_not_submitted_leaves_the_queue(st):
    st.put_job(job("a")); st.put_job(job("b"))
    reconcile.owner_not_submitted(st, "a")
    q = handoff_queue.build(st, EMAIL, NOW)
    assert ids(q) == ["b"] and q["checked_not_submitted"] == 1 and q["total"] == 1


# --- order ---------------------------------------------------------------------------------------------------------------------------------------
def test_applications_at_one_portal_sit_together_and_the_busiest_portal_comes_first(st):
    st.put_job(job("w1", "Tallowbrook", days=5, ats="ashby")); st.put_job(job("x", "Solo", days=9, ats="lever"))
    st.put_job(job("w2", "Tallowbrook2", days=7, ats="ashby")); st.put_job(job("w3", "Tallowbrook3", days=3, ats="ashby"))
    g = handoff_queue.build(st, EMAIL, NOW)["groups"]
    assert [(x["portal"], x["count"]) for x in g] == [("ashby", 3), ("lever", 1)]
    assert [i["id"] for i in g[0]["items"]] == ["w2", "w1", "w3"]                               # oldest first within a portal


def test_a_company_site_is_grouped_by_its_host_when_there_is_no_known_ats(st):
    st.put_job(job("a", ats="other", apply_url="https://careers.acme.test/job/1")); st.put_job(job("b", ats="other", apply_url="https://careers.acme.test/job/2"))
    g = handoff_queue.build(st, EMAIL, NOW)["groups"]
    assert [(x["portal"], x["count"]) for x in g] == [("careers.acme.test", 2)]


# --- what each item says ---------------------------------------------------------------------------------------------------------------------
def test_each_item_says_what_happened_and_where_to_look(st):
    st.put_job(job("a", "Tallowbrook", days=5))
    i = handoff_queue.build(st, EMAIL, NOW)["groups"][0]["items"][0]
    assert "CAPTCHA appeared after Submit" in i["what_happened"] and i["days"] == 5 and i["state"] == "CAPTCHA_REQUIRED"
    assert i["gmail_query"] == '"Tallowbrook"' and i["gmail_link"].startswith("https://mail.google.com/mail/?authuser=owner%40example.test#search/")
    assert i["apply_url"].startswith("https://boards.example.test/")


def test_after_the_24_hour_ladder_the_item_says_gmail_found_nothing(st):
    st.put_job(job("a", state="MANUAL_REVIEW_REQUIRED", reason="submit clicked, no confirmation"))
    assert "found nothing" in handoff_queue.build(st, EMAIL, NOW)["groups"][0]["items"][0]["what_happened"]


def test_the_steps_tell_the_owner_to_look_before_doing_anything(st):
    s = " ".join(handoff_queue.build(st, EMAIL, NOW)["steps"]).lower()
    assert "inbox" in s and "portal" in s and "nothing is retried" in s


# --- it can never submit ----------------------------------------------------------------------------------------------------------------------
def test_the_queue_module_cannot_submit_or_retry_anything():
    src = inspect.getsource(handoff_queue)
    assert not re.search(r"^\s*(from|import)\s.*\b(applier|pipeline|linkedin_run|reprocess)\b", src, re.M)
    assert "approve_retry" not in src and "approve-retry" not in src and "run_apply" not in src and "set_status" not in src


def test_the_queue_page_offers_no_retry_or_resubmit_action():
    page = Path(handoff_queue.__file__).parent / "dashboard" / "handoff.html"               # not "/"-joined: Windows paths use backslashes
    html = open(page, encoding="utf-8").read().lower()
    assert "approve-retry" not in html and "retry" not in html.replace("nothing is retried", "").replace("or retries", "") and "/approve" not in html


def test_building_the_queue_changes_nothing(st):
    st.put_job(job("a")); st.put_job(job("b", state="SUBMISSION_UNCONFIRMED", reason="submit clicked"))
    before = (st.list_jobs(), st.list_events(50))
    handoff_queue.build(st, EMAIL, NOW)
    assert (st.list_jobs(), st.list_events(50)) == before


# --- the owner's answers ---------------------------------------------------------------------------------------------------------------------
def test_not_submitted_is_recorded_keeps_the_gmail_watch_and_moves_a_held_job_to_the_manual_queue(st):
    st.put_job(job("a", status="Held"))
    r = reconcile.owner_not_submitted(st, "a")
    j = st.get_job("a")
    assert r["status"] == "Manual" and j["status"] == "Manual" and j["owner_checked"]["outcome"] == "not_submitted"
    assert j["recovery_state"] == "CAPTCHA_REQUIRED" and "Not retried" in j["recovery_log"][-1]["text"]              # state unchanged: a late receipt is still caught
    assert reconcile.submission_may_exist(j) is False


def test_not_submitted_on_an_unknown_job_is_an_error(st):
    with pytest.raises(KeyError):
        reconcile.owner_not_submitted(st, "nope")


def test_the_control_page_stops_counting_a_checked_application_as_uncertain(st):
    st.put_job(job("a")); st.put_job(job("b"))
    assert controlcenter.build(st, NOW)["evidence"]["uncertain"] == 2
    reconcile.owner_not_submitted(st, "a")
    ev = controlcenter.build(st, NOW)["evidence"]
    assert ev["uncertain"] == 1 and ev["waiting"] == 1


def test_a_receipt_found_later_still_confirms_an_application_the_owner_called_not_submitted(st):
    st.put_job(job("a", status="Held"))
    reconcile.owner_not_submitted(st, "a")
    hit = {"subject": "Thanks for applying to Acme", "strength": "strong", "kind": "email", "from": "jobs@acme.test", "at": ago(1)}
    reconcile.confirm(st, st.get_job("a"), hit)
    assert st.get_job("a")["status"] in ("Applied", "Manual") and st.get_job("a")["recovery_state"] == "SUBMISSION_CONFIRMED"


# --- the routes ---------------------------------------------------------------------------------------------------------------------------------
@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "d.sqlite")); monkeypatch.setenv("DASHBOARD_PASSWORD", "pw"); monkeypatch.setenv("SESSION_SECRET", "s")
    import jobai.dashboard.app as m
    m = importlib.reload(m)
    c = TestClient(m.app, follow_redirects=False)
    return c, m


def test_the_queue_routes_need_the_login(client):
    c, _ = client
    assert c.get("/api/handoff-queue").status_code == 401 and c.post("/api/jobs/x/not-submitted").status_code == 401
    assert c.get("/handoff").status_code in (302, 307)


def test_the_page_and_data_load_and_an_answer_is_recorded(client):
    c, m = client
    m.store.put_job(job("a", "Tallowbrook", status="Held"))
    c.cookies.set("jobai_session", c.post("/login", data={"password": "pw"}).cookies["jobai_session"])
    assert c.get("/handoff").status_code == 200 and "Hand-off" in c.get("/handoff").text
    q = c.get("/api/handoff-queue").json()
    assert q["total"] == 1 and q["groups"][0]["items"][0]["company"] == "Tallowbrook"
    assert c.post("/api/jobs/a/not-submitted").json()["status"] == "Manual"
    assert c.get("/api/handoff-queue").json()["total"] == 0
    assert c.post("/api/jobs/missing/not-submitted").status_code == 404


def test_it_was_submitted_uses_the_owners_attestation_as_evidence(client):
    c, m = client
    m.store.put_job(job("a", "Tallowbrook"))
    c.cookies.set("jobai_session", c.post("/login", data={"password": "pw"}).cookies["jobai_session"])
    assert c.post("/api/jobs/a/verification-complete").json()["status"] == "Applied"
    j = m.store.get_job("a")
    assert j["status"] == "Applied" and j["mode"] == "manual"
    assert c.get("/api/handoff-queue").json()["total"] == 0
