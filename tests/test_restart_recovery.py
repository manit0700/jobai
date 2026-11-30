"""Persistent Resume/Pause and crash recovery across a process restart: state lives in the database, a run that died mid-attempt becomes an uncertain submission that is never retried, and
Resume after a restart changes none of that."""
from datetime import datetime, timedelta, timezone

import pytest

from jobai import budget, formdiag as fd, lifecycle, pipeline, runstate, status
from jobai.config import load_config
from jobai.store import SqliteStore

CFG = load_config()


def reopen(path):
    return SqliteStore(str(path))                                   # a new process: nothing in memory survives


def test_resume_and_pause_survive_a_restart(tmp_path):
    p = tmp_path / "r.sqlite"
    runstate.resume(reopen(p), by="dashboard")
    assert runstate.get(reopen(p))["mode"] == "ACTIVE" and status.health(reopen(p), CFG)["run_state"]["paused"] is False
    runstate.pause(reopen(p), by="dashboard", reason="stop")
    again = reopen(p)
    assert runstate.get(again)["mode"] == "PAUSED" and runstate.submissions_allowed(again) is False and again.get_setting("run_state")["by"] == "dashboard"


def test_a_budget_stop_survives_a_restart_and_resume_still_refuses(tmp_path):
    p = tmp_path / "b.sqlite"
    budget.stop_from_gcp_budget_alert(reopen(p))
    s = reopen(p)
    assert runstate.resume(s)["ok"] is False and runstate.get(s)["mode"] == "PAUSED" and status.health(s, CFG)["status"] == "PAUSED"


def test_a_run_that_died_after_claiming_becomes_an_uncertain_submission_and_is_never_picked_again(tmp_path):
    p = tmp_path / "c.sqlite"
    st = reopen(p)
    old = (datetime.now(timezone.utc) - timedelta(minutes=40)).isoformat(timespec="seconds")
    st.put_job({"id": "j1", "company": "Acme", "title": "SWE", "status": "Not applied", "ats": "greenhouse", "url": "https://boards.greenhouse.io/acme/jobs/1", "has_jd": True,
                "match": 90, "submit_claim": {"token": "dead-run", "at": old}})
    st.put_job({"id": "j2", "company": "Beta", "title": "SWE", "status": "Not applied", "ats": "greenhouse", "url": "https://boards.greenhouse.io/beta/jobs/2", "has_jd": True, "match": 90})
    # ... the process dies here. A new process starts, resumes, and the next apply run begins with claim recovery:
    s2 = reopen(p)
    runstate.resume(s2)
    recovered = lifecycle.recover_stale_claims(s2)
    j = s2.get_job("j1")
    assert recovered == ["j1"] and j["status"] == "Held" and j["last_code"] == fd.SUBMIT_UNCONFIRMED and not j.get("submit_claim")
    ids = [x["id"] for x in pipeline.pick_candidates(s2, CFG, 10)]
    assert "j1" not in ids                                                       # an uncertain submission is never a candidate again
    assert any(e["kind"] == "alert" for e in s2.list_events(50))                 # and it raised an alert (CLAIM_RECOVERED)


def test_a_claim_that_is_still_fresh_is_left_alone_by_a_restart(tmp_path):
    p = tmp_path / "f.sqlite"
    st = reopen(p)
    st.put_job({"id": "j1", "company": "Acme", "status": "Not applied", "submit_claim": {"token": "live", "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}})
    assert lifecycle.recover_stale_claims(reopen(p)) == [] and reopen(p).get_job("j1")["submit_claim"]["token"] == "live"
    r = runstate.pause(reopen(p))
    assert r["mode"] == "PAUSING" and r["in_flight"] == 1


def test_pausing_stops_the_apply_run_before_any_candidate_is_processed(tmp_path):
    st = reopen(tmp_path / "p.sqlite")
    st.put_job({"id": "j1", "company": "Acme", "title": "SWE", "status": "Not applied", "ats": "greenhouse", "url": "https://boards.greenhouse.io/acme/jobs/1", "has_jd": True, "match": 95})
    runstate.pause(st)
    out = pipeline.run_apply(st, CFG, limit=3, submit=True)
    assert out.get("skipped_reason") == "paused" and st.get_job("j1")["status"] == "Not applied" and not st.get_job("j1").get("submit_claim")
