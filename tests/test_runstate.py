"""Persistent Resume and Pause: ACTIVE survives restarts, Pause keeps everything and lets in-flight work finish, the budget stop is never lifted by Resume,
learning keeps working while paused, and Resume changes no cap or policy."""
import importlib

import pytest
from fastapi.testclient import TestClient

from jobai import budget, outcome_learning, runstate
from jobai.store import SqliteStore


@pytest.fixture
def path(tmp_path):
    return str(tmp_path / "r.sqlite")


def test_resume_persists_active_across_a_restart(path):
    runstate.resume(SqliteStore(path), by="dashboard", reason="owner clicked Resume")
    again = SqliteStore(path)                                          # a new process, a closed laptop, a restarted job
    s = runstate.get(again)
    assert s["mode"] == runstate.ACTIVE and s["paused"] is False and s["by"] == "dashboard" and s["drift"] is False
    assert runstate.submissions_allowed(again) is True


def test_pause_stops_new_submissions_and_keeps_every_record(path):
    st = SqliteStore(path)
    st.put_job({"id": "a", "status": "Applied", "company": "Acme"})
    st.put_job({"id": "b", "status": "Held", "company": "B", "hold": {"code": "CAPTCHA_PRESENT"}})
    st.set_setting("improvement_history", {"k": {"key": "k", "status": "proposed", "log": []}})
    runstate.resume(st)
    r = runstate.pause(st, reason="owner clicked Pause")
    assert r["mode"] == runstate.PAUSED and runstate.submissions_allowed(st) is False
    assert {j["id"]: j["status"] for j in st.list_jobs()} == {"a": "Applied", "b": "Held"}
    assert st.get_setting("improvement_history")["k"]["status"] == "proposed"


def test_an_attempt_in_flight_is_left_alone_and_reported_as_pausing(path):
    st = SqliteStore(path)
    st.put_job({"id": "a", "status": "Not applied", "submit_claim": {"token": "t", "at": "2026-11-21T12:00:00+00:00"}})
    runstate.resume(st)
    r = runstate.pause(st)
    assert r["mode"] == runstate.PAUSING and r["in_flight"] == 1
    assert st.get_job("a")["submit_claim"]["token"] == "t"             # untouched: the claim protocol resolves it, never this module


def test_resume_never_lifts_the_budget_stop(path):
    st = SqliteStore(path)
    budget.stop_from_gcp_budget_alert(st)
    r = runstate.resume(st)
    assert r["ok"] is False and "budget stop" in r["refused"]
    assert st.get_setting("paused") is True and runstate.submissions_allowed(st) is False


def test_resume_changes_no_cap_threshold_or_policy(path):
    st = SqliteStore(path)
    st.set_setting("strategy", {"min_fit": 70, "min_match": 70})
    st.set_setting("daily_cap", 15)
    runstate.resume(st)
    assert st.get_setting("strategy") == {"min_fit": 70, "min_match": 70} and st.get_setting("daily_cap") == 15


def test_learning_and_discovery_work_whatever_the_state(path):
    st = SqliteStore(path)
    for state in (runstate.pause, runstate.resume):
        state(st)
        assert runstate.learning_allowed(st) is True
        assert set(runstate.ALWAYS) >= {"source", "reconcile", "learn", "optimize", "sync"}
    runstate.pause(st)
    st.put_job({"id": "a", "status": "Applied", "confirmation": {"kind": "page"}, "applied_at": "2026-10-01T00:00:00+00:00"})
    r = outcome_learning.run(st)
    assert st.get_setting("paused") is True and r["metrics"]["counts"]["confirmed"] == 1
    assert runstate.allowed_work(st)["apply"] is False and "learn" in runstate.allowed_work(st)["always"]


def test_a_record_that_disagrees_with_the_switch_is_reported_and_the_switch_wins(path):
    st = SqliteStore(path)
    runstate.resume(st)
    st.set_setting("paused", True)                                     # something else paused it (the budget code does this)
    s = runstate.get(st)
    assert s["mode"] == runstate.PAUSED and s["drift"] is True and runstate.submissions_allowed(st) is False


def test_the_events_record_who_and_why(path):
    st = SqliteStore(path)
    runstate.resume(st, by="dashboard", reason="go")
    runstate.pause(st, by="dashboard", reason="stop")
    kinds = [e["kind"] for e in st.list_events(20)]
    assert "run_resume" in kinds and "run_pause" in kinds


# --- the dashboard endpoint ----------------------------------------------------------------------------------------------------------------------
@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "d.sqlite"))
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "s3cret")
    import jobai.dashboard.app as app_mod
    app_mod = importlib.reload(app_mod)
    c = TestClient(app_mod.app, follow_redirects=False)
    r = c.post("/login", data={"password": "pw"})
    c.cookies.set("jobai_session", r.cookies["jobai_session"])
    return c, app_mod


def test_the_dashboard_buttons_persist_the_state_and_report_it(client):
    c, m = client
    r = c.post("/api/pause", json={"paused": False}).json()
    assert r["paused"] is False and r["state"] == "ACTIVE" and m.store.get_setting("run_state")["mode"] == "ACTIVE"
    r = c.post("/api/pause", json={"paused": True}).json()
    assert r["paused"] is True and r["state"] == "PAUSED"


def test_the_dashboard_refuses_to_resume_through_a_budget_stop(client):
    c, m = client
    budget.stop_from_gcp_budget_alert(m.store)
    r = c.post("/api/pause", json={"paused": False}).json()
    assert r["paused"] is True and r["refused"]
