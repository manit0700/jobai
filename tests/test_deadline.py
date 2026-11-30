"""Deadline detection from a posting's own words: tied to deadline language, never a posted or start date, years inferred and marked, rolling postings have none."""
from datetime import date

import pytest

from jobai import deadline as D

TODAY = date(2026, 11, 21)


@pytest.mark.parametrize("text,iso", [
    ("Apply by December 15, 2026 to be considered.", "2026-12-15"),
    ("Application deadline: Dec 15 2026", "2026-12-15"),
    ("Applications close on 15 December 2026.", "2026-12-15"),
    ("Deadline to apply: 12/15/2026", "2026-12-15"),
    ("Apply before 2026-12-15", "2026-12-15"),
    ("We are accepting applications until January 9th, 2027", "2027-01-09"),
    ("Open until Dec. 1, 2026", "2026-12-01"),
    ("Closing date: 3/1/27", "2027-03-01"),
    ("This role closes on Nov 30, 2026", "2026-11-30"),
    ("Applications are due Feb 14, 2027", "2027-02-14"),
])
def test_dates_tied_to_deadline_wording_are_found(text, iso):
    r = D.find_deadline(text, TODAY)
    assert r["deadline"] == iso and r["evidence"] and not r["year_inferred"]


@pytest.mark.parametrize("text", [
    "Posted on December 1, 2026. Start date: January 5, 2027.",
    "Join our open house on Dec 3, 2026 to meet the team.",
    "Founded in 2019. Series B closed on March 2, 2026.",
    "Build APIs in Python. No deadline information here.",
    "",
])
def test_a_posted_date_start_date_or_unrelated_date_is_never_a_deadline(text):
    assert D.find_deadline(text, TODAY)["deadline"] is None


def test_a_date_without_a_year_gets_the_next_sensible_year_and_says_so():
    a = D.find_deadline("Apply by December 15", TODAY)
    assert a["deadline"] == "2026-12-15" and a["year_inferred"] and a["days_left"] == 24
    b = D.find_deadline("Apply by January 10", TODAY)
    assert b["deadline"] == "2027-01-10" and b["year_inferred"]
    c = D.find_deadline("Apply by November 1", TODAY)                       # 20 days ago: most likely this year's date, so it is past
    assert c["deadline"] == "2026-11-01" and c["past"] and c["year_inferred"]
    e = D.find_deadline("Apply by September 15", TODAY)                     # over a month ago: read as next year's, marked as inferred
    assert e["deadline"] == "2027-09-15" and e["year_inferred"] and not e["past"]


def test_past_deadlines_are_flagged_and_only_a_stated_passed_deadline_counts_as_closed():
    r = D.find_deadline("Apply by October 1, 2026.", TODAY)
    assert r["past"] and r["days_left"] < 0
    assert D.closed("Apply by October 1, 2026.", TODAY) is True
    assert D.closed("Apply by December 15, 2026.", TODAY) is False
    assert D.closed("Apply by October 1, 2026. Applications are reviewed on a rolling basis.", TODAY) is False


def test_rolling_and_until_filled_postings_have_no_deadline_and_say_so():
    r = D.find_deadline("We review applications on a rolling basis until the position is filled.", TODAY)
    assert r["deadline"] is None and r["rolling"] and r["evidence"]


def test_several_dates_pick_the_nearest_upcoming_and_list_all():
    r = D.find_deadline("Early deadline: Nov 25, 2026. Final application deadline: Jan 15, 2027.", TODAY)
    assert r["deadline"] == "2026-11-25" and r["all"] == ["2026-11-25", "2027-01-15"]


def test_impossible_dates_are_ignored():
    assert D.find_deadline("Apply by February 31, 2027", TODAY)["deadline"] is None


# --- end to end through ingestion --------------------------------------------------------------------------------------------------------------------
def test_ingestion_records_the_deadline_and_skips_only_a_posting_that_says_it_has_closed(tmp_path):
    from jobai import deadline as Dm
    from jobai.config import load_config
    from jobai.sourcing import ingest
    from jobai.store import SqliteStore

    class NoNet:                                              # ingest must not need the network for postings that already carry a description
        def get(self, *a, **k): raise AssertionError("no network in this test")
    st = SqliteStore(str(tmp_path / "d.sqlite"))
    today = date.today()
    fut, past = today.replace(year=today.year + 1).isoformat(), today.replace(year=today.year - 1).isoformat()
    base = {"company": "Acme", "ats": "greenhouse", "location": "Austin, TX", "posted": today.isoformat(), "source": "greenhouse board", "category": "Software Engineering", "sponsorship_hint": ""}
    posts = [
        {**base, "url": "https://boards.greenhouse.io/acme/jobs/1", "title": "Software Engineer, New Grad", "description": f"Build REST APIs in Python and FastAPI. Entry level. Apply by {fut}."},
        {**base, "url": "https://boards.greenhouse.io/acme/jobs/2", "title": "Data Engineer, New Grad", "location": "Denver, CO", "description": f"Build REST APIs in Python and FastAPI. Entry level. Apply by {past}."},
        {**base, "url": "https://boards.greenhouse.io/acme/jobs/3", "title": "Backend Engineer, New Grad", "location": "Boston, MA", "description": f"Build REST APIs in Python. Entry level. Apply by {past}. We review applications on a rolling basis until filled."},
        {**base, "url": "https://boards.greenhouse.io/acme/jobs/4", "title": "Platform Engineer, New Grad", "location": "Seattle, WA", "description": "Build REST APIs in Python. Entry level. Posted December 1, 2026. Start date January 5, 2027."},
    ]
    stats = ingest(st, load_config(), posts, NoNet(), {})
    jobs = {j["url"].rsplit("/", 1)[-1]: j for j in st.list_jobs()}
    assert jobs["1"]["deadline"]["deadline"] == fut and jobs["1"]["status"] == "Not applied"
    assert jobs["2"]["status"] == "Skipped" and "deadline passed" in jobs["2"]["skip_reasons"][0] and jobs["2"]["deadline"]["past"]
    assert jobs["3"]["deadline"]["deadline"] is None or jobs["3"]["status"] != "Skipped"          # rolling review: never skipped on a date
    assert jobs["4"]["deadline"]["deadline"] is None and jobs["4"]["status"] == "Not applied"      # a posted date and a start date are not deadlines
    assert stats["deadline_closed"] == 1 and stats["new"] == 4
