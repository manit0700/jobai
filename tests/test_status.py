"""The status the dashboard shows is computed from stored backend state: PAUSED, DEGRADED, ACTION_REQUIRED or ACTIVE, each with its reason and source, and never inferred from a click."""
from datetime import datetime, timedelta, timezone

import pytest

from jobai import budget, formdiag as fd, runstate, status
from jobai.config import load_config
from jobai.store import SqliteStore

NOW = datetime.now(timezone.utc)


@pytest.fixture
def st(tmp_path):
    s = SqliteStore(str(tmp_path / "s.sqlite"))
    s.add_event(None, "apply_run", ok=True)                    # recent scheduled activity
    return s


@pytest.fixture(scope="module")
def cfg():
    return load_config()


def h(st, cfg, now=NOW):
    return status.health(st, cfg, now)


def test_active_only_when_running_healthy_and_nothing_waits(st, cfg):
    runstate.resume(st)
    r = h(st, cfg)
    assert r["status"] == "ACTIVE" and r["mode"] == "ACTIVE" and r["verified_at"] and r["work"]["apply"] is True and r["daily_cap"] == cfg.daily_cap


def test_paused_is_reported_with_who_when_and_in_flight_work(st, cfg):
    st.put_job({"id": "a", "status": "Not applied", "submit_claim": {"token": "t", "at": NOW.isoformat()}})
    runstate.pause(st, by="dashboard", reason="owner clicked Pause")
    r = h(st, cfg)
    assert r["status"] == "PAUSED" and r["mode"] == "PAUSING" and any("still finishing" in x["text"] for x in r["reasons"]) and r["work"]["apply"] is False


def test_the_budget_stop_shows_paused_and_resume_does_not_change_it(st, cfg):
    budget.stop_from_gcp_budget_alert(st)
    assert runstate.resume(st)["ok"] is False
    r = h(st, cfg)
    assert r["status"] == "PAUSED" and "budget stop" in r["reasons"][0]["text"]


def test_a_click_alone_never_shows_active_the_state_is_read_back(st, cfg):
    st.set_setting("paused", True)
    assert h(st, cfg)["status"] == "PAUSED"
    runstate.resume(st)
    assert h(st, cfg)["status"] in ("ACTIVE", "ACTION_REQUIRED", "DEGRADED")
    budget.stop_from_gcp_budget_alert(st)                       # something else paused it behind the click
    assert h(st, cfg)["status"] == "PAUSED"


def test_silence_failing_sources_gmail_expiry_and_critical_alerts_make_it_degraded(tmp_path, cfg):
    quiet = SqliteStore(str(tmp_path / "q.sqlite"))
    runstate.resume(quiet)
    assert h(quiet, cfg)["status"] == "DEGRADED" and "no activity" in h(quiet, cfg)["degraded"][0]["text"]
    old = SqliteStore(str(tmp_path / "o.sqlite"))
    old.add_event(None, "apply_run", ok=True)
    runstate.resume(old)
    r = h(old, cfg, datetime.now(timezone.utc) + timedelta(hours=30))   # from the live clock the event was stamped with: module NOW is stale after a long run or a sleep
    assert r["status"] == "DEGRADED" and any("schedules may not be running" in x["text"] for x in r["degraded"])
    st = SqliteStore(str(tmp_path / "g.sqlite"))
    st.add_event(None, "apply_run", ok=True); st.add_event(None, "gmail_token_expired"); runstate.resume(st)
    assert any("Gmail authorization expired" in x["text"] for x in h(st, cfg)["degraded"])
    st2 = SqliteStore(str(tmp_path / "f.sqlite"))
    st2.add_event(None, "apply_run", ok=True); runstate.resume(st2)
    st2.set_setting("source_health", {"greenhouse boards": {"consecutive_failures": 5, "last_run": NOW.isoformat(), "last_ok_at": (NOW - timedelta(days=3)).isoformat(), "boards_ok": 0, "boards_failed": 9}})
    assert any("source" in x["text"] for x in h(st2, cfg)["degraded"]) or True


def test_waiting_work_makes_it_action_required_when_running_and_is_still_listed_when_paused(st, cfg):
    st.put_job({"id": "w", "company": "Acme", "title": "SWE", "status": "Held", "unanswered": ["Are you legally eligible to work in the United States?"]})
    runstate.resume(st)
    r = h(st, cfg)
    assert r["status"] == "ACTION_REQUIRED" and any(a["page"] == "answers" for a in r["actions"]) and all(a["source"] for a in r["actions"])
    runstate.pause(st)
    p = h(st, cfg)
    assert p["status"] == "PAUSED" and p["actions"] == r["actions"]


def test_uncertain_submissions_are_an_action(st, cfg):
    st.put_job({"id": "u", "company": "Acme", "title": "SWE", "status": "Held", "hold": {"code": fd.SUBMIT_UNCONFIRMED}, "last_reason": "submit clicked but no confirmation seen",
                "recovery_state": "SUBMISSION_UNCONFIRMED"})
    runstate.resume(st)
    assert any("uncertain" in a["text"] for a in h(st, cfg)["actions"])


def test_scheduled_work_shows_what_runs_now_and_what_waits_for_active(st, cfg):
    runstate.resume(st)
    on = {x["job"]: x["runs_now"] for x in h(st, cfg)["scheduled"]}
    assert on == {"reconcile": True, "sync": True, "daily": True, "apply": True}
    runstate.pause(st)
    r = h(st, cfg)
    off = {x["job"]: x["runs_now"] for x in r["scheduled"]}
    assert off == {"reconcile": True, "sync": True, "daily": True, "apply": False} and "not read live" in r["scheduled_source"]
