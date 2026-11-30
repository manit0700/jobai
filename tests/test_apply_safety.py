"""The daily cap is exact across parallel workers and counts applications that may already exist (Submit pressed, outcome unknown); the same
applications anchor duplicate detection and the per-company limit, so a re-listed role is never applied to twice."""
from datetime import date, datetime, timedelta, timezone

import pytest

from jobai import dedupe, pipeline, reconcile
from jobai.config import load_config
from jobai.store import SqliteStore
import dataclasses

NOW = datetime.now(timezone.utc)
JD = "Build REST APIs in Python with FastAPI and Docker. PostgreSQL and React. Entry level welcome. Visa sponsorship available."


@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "a.sqlite"))


def uncertain(jid, company="Acme", title="Platform Engineer", days_ago=0, **kw):
    t = (NOW - timedelta(days=days_ago)).isoformat(timespec="seconds")
    return {"id": jid, "company": company, "title": title, "status": "Manual", "ats": "greenhouse", "url": f"https://boards.example.test/{company}/{jid}",
            "apply_url": f"https://boards.example.test/{company}/{jid}", "last_reason": "captcha challenge after submit", "recovery_state": "CAPTCHA_REQUIRED",
            "attempt_at": t, "recovery_since": t, **kw}


def open_job(jid, company="Acme", title="Platform Engineer", **kw):
    return {"id": jid, "company": company, "title": title, "description": JD, "ats": "greenhouse", "has_jd": True, "match": 95, "sponsorship": "silent",
            "posted": date.today().isoformat(), "url": f"https://boards.example.test/{company}/{jid}", "apply_url": f"https://boards.example.test/{company}/{jid}",
            "status": "Not applied", "attempts": 0, "matched": [], "missing": [], "type": "New Grad", "source": "t", "location": "Austin, TX", **kw}


# --- the cap is exact across workers ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("cnt", [1, 2, 3, 4])
def test_the_workers_shares_add_up_to_exactly_the_room(cnt):
    for room in range(0, 41):
        shares = [pipeline.worker_share(room, i, cnt) for i in range(cnt)]
        assert sum(shares) == room and min(shares) >= 0 and max(shares) - min(shares) <= 1, (room, shares)


def test_one_application_of_room_is_not_three_attempts():
    assert [pipeline.worker_share(1, i, 3) for i in range(3)] == [1, 0, 0]               # rounding each share up let three workers attempt it
    assert [pipeline.worker_share(14, i, 3) for i in range(3)] == [5, 5, 4]


def test_no_room_or_a_negative_room_means_no_attempts():
    assert [pipeline.worker_share(r, 0, 3) for r in (0, -5)] == [0, 0]


# --- uncertain attempts use up the cap ----------------------------------------------------------------------------------------------------
def test_an_application_whose_outcome_is_unknown_counts_toward_todays_cap(st):
    st.put_job(uncertain("a")); st.put_job(uncertain("b", company="Beta"))
    assert pipeline.attempted_today(st) == 2 and pipeline.cap_used_today(st) == 2 and pipeline.applied_today(st) == 0


def test_yesterdays_attempts_and_ones_the_owner_checked_do_not_count(st):
    st.put_job(uncertain("old", days_ago=2))
    st.put_job(uncertain("checked")); reconcile.owner_not_submitted(st, "checked")
    st.put_job(uncertain("before", reason="x", last_reason="captcha present before submit", recovery_state="CAPTCHA_REQUIRED"))      # nothing was sent
    assert pipeline.attempted_today(st) == 0


def test_a_confirmed_application_is_counted_once(st):
    st.put_job({**uncertain("c"), "status": "Applied", "applied_at": NOW.isoformat(timespec="seconds"), "recovery_state": "SUBMISSION_CONFIRMED"})
    assert pipeline.cap_used_today(st) == 1


def test_the_apply_run_stops_when_attempts_have_used_the_cap(st):
    cfg = dataclasses.replace(load_config(), daily_cap=2)
    st.put_job(uncertain("a")); st.put_job(uncertain("b", company="Beta")); st.put_job(open_job("n1", "Gamma"))
    out = pipeline.run_apply(st, cfg, submit=False)
    assert out["skipped_reason"] == "daily cap 2 reached" and out["attempted"] == 0
    assert st.get_job("n1")["status"] == "Not applied"


# --- the per-company limit ---------------------------------------------------------------------------------------------------------------
def test_two_unknown_attempts_at_a_company_use_up_its_limit(st):
    cfg = load_config()
    st.put_job(uncertain("a", "Tallowbrook", "Engineer A")); st.put_job(uncertain("b", "Tallowbrook", "Engineer B"))
    st.put_job(open_job("w3", "Tallowbrook", "Engineer C")); st.put_job(open_job("o1", "Other Co", "Engineer D"))
    ids = {j["id"] for j in pipeline.pick_candidates(st, cfg, 10)}
    assert "w3" not in ids and "o1" in ids


def test_a_company_with_one_unknown_attempt_still_has_room(st):
    st.put_job(uncertain("a", "Tallowbrook", "Engineer A")); st.put_job(open_job("w2", "Tallowbrook", "Engineer B"))
    assert "w2" in {j["id"] for j in pipeline.pick_candidates(st, load_config(), 10)}


# --- duplicates ------------------------------------------------------------------------------------------------------------------------------
def test_a_relisted_role_is_a_duplicate_of_an_application_that_may_exist(st):
    st.put_job(uncertain("orig", "Tallowbrook", "Software Engineer 1 - Backend"))
    relist = open_job("relist", "Tallowbrook", "Software Engineer 1 - Backend")
    st.put_job(relist)
    dup = dedupe.find_duplicate(st, relist)
    assert dup and dup["id"] == "orig"


def test_the_duplicate_sweep_skips_the_relisted_role(st):
    st.put_job(uncertain("orig", "Tallowbrook", "Software Engineer 1 - Backend")); st.put_job(open_job("relist", "Tallowbrook", "Software Engineer 1 - Backend"))
    dedupe.mark_duplicates(st)
    j = st.get_job("relist")
    assert j["status"] == "Skipped" and "duplicate of" in j["skip_reasons"][0] and st.get_job("orig")["status"] == "Manual"


def test_once_the_owner_says_it_was_not_submitted_the_role_is_no_longer_a_duplicate(st):
    st.put_job(uncertain("orig", "Tallowbrook", "Software Engineer 1 - Backend")); relist = open_job("relist", "Tallowbrook", "Software Engineer 1 - Backend")
    st.put_job(relist); reconcile.owner_not_submitted(st, "orig")
    assert dedupe.find_duplicate(st, relist) is None


def test_a_stop_before_submit_is_not_an_application_so_it_does_not_block_the_role(st):
    st.put_job(uncertain("orig", "Tallowbrook", "Software Engineer 1 - Backend", last_reason="captcha present before submit"))
    relist = open_job("relist", "Tallowbrook", "Software Engineer 1 - Backend")
    st.put_job(relist)
    assert dedupe.find_duplicate(st, relist) is None


def test_the_sent_statuses_still_anchor_duplicates_as_before(st):
    st.put_job({**uncertain("sent"), "status": "Applied", "recovery_state": "SUBMISSION_CONFIRMED", "last_reason": "submitted", "title": "Backend Engineer"})
    relist = open_job("relist", "Acme", "Backend Engineer")
    st.put_job(relist)
    assert dedupe.find_duplicate(st, relist)["id"] == "sent"
