from __future__ import annotations

import pytest

from jobai import dedupe
from jobai.dedupe import (build_index, find_duplicate, find_in_index, fingerprint, mark_duplicates, norm_company,
                          norm_title, req_id, same_position, stats, url_key)
from jobai.store import SqliteStore, job_id_for

UUID = "3f2a9c1e-5b7d-4e8a-9c0f-1a2b3c4d5e6f"


@pytest.mark.parametrize("url,expected", [
    ("https://boards.greenhouse.io/acme/jobs/1000000002", "greenhouse:1000000002"),
    ("https://job-boards.greenhouse.io/acme/jobs/1000000002?gh_src=abc", "greenhouse:1000000002"),
    ("https://acme.com/careers/open?gh_jid=1000000002&utm_source=x", "greenhouse:1000000002"),
    ("https://boards.greenhouse.io/embed/job_app?for=acme&token=1000000002", "greenhouse:1000000002"),
    (f"https://jobs.lever.co/acme/{UUID}", f"lever:{UUID}"),
    (f"https://jobs.lever.co/acme/{UUID.upper()}/apply", f"lever:{UUID}"),
    (f"https://jobs.ashbyhq.com/acme/{UUID}", f"ashby:{UUID}"),
    (f"https://acme.com/careers?ashby_jid={UUID}", f"ashby:{UUID}"),
    ("https://acme.wd5.myworkdayjobs.com/en-US/External/job/Austin-TX/Software-Engineer_R-12345-1", "workday:acme:r-12345"),
    ("https://acme.wd1.myworkdayjobs.com/External/job/Remote/Engineer_JR98765", "workday:acme:jr98765"),
    ("https://careers-acme.icims.com/jobs/12345/software-engineer/job", "icims:careers-acme:12345"),
    ("https://jobs.smartrecruiters.com/Acme/743999876543210-software-engineer", "smartrecruiters:743999876543210"),
    ("https://apply.workable.com/acme/j/A1B2C3D4E5/", "workable:a1b2c3d4e5"),
    ("https://www.acme.com/job?req=ABC-77", "generic:acme.com:abc-77"),
    ("https://acme.com/job?jobId=555&x=1", "generic:acme.com:555"),
    ("https://acme.com/job?Requisition=R9", "generic:acme.com:r9"),
    ("https://acme.com/careers/software-engineer", None),
    ("", None),
])
def test_req_id(url, expected):
    assert req_id(url) == expected


def test_url_key_strips_tracking_only():
    a = url_key("https://www.Acme.com/careers/swe/?utm_source=li&gclid=1#top")
    assert a == "acme.com/careers/swe"
    assert url_key("https://jobs.lever.co/acme/x/apply") == url_key("https://jobs.lever.co/acme/x")
    assert url_key("https://acme.com/c?id=1") != url_key("https://acme.com/c?id=2")
    assert url_key("https://acme.com") is None


def test_norm_company():
    assert norm_company("Acme, Inc.") == norm_company("ACME Technologies LLC") == "acme"
    assert norm_company("The Trade Desk Co") == "tradedesk"
    assert norm_company("Labs") == "labs"


def test_norm_title_variants():
    base = norm_title("Software Engineer I")
    assert base == "software engineer"
    assert norm_title("Software Engineer I (Remote)") == base
    assert norm_title("Software Engineer I - Remote Eligible") == base
    assert norm_title("Software Engineer 1 | Austin, TX") == base
    assert norm_title("Software Engineer, New Grad (2026)") == "software engineer"
    assert norm_title("Software Engineer - San Francisco") == "software engineer"
    assert norm_title("Software Engineer Level 1") == base
    assert norm_title("Software Engineer - Plano, TX") == "software engineer"


def test_norm_title_keeps_levels_and_specialty():
    assert norm_title("Software Engineer II") == "software engineer ii"
    assert norm_title("Software Engineer 2") == "software engineer ii"
    assert norm_title("Software Engineer III (Remote)") == "software engineer iii"
    assert norm_title("Sr. Software Engineer") == "senior software engineer"
    assert norm_title("Software Engineer - Backend") == "software engineer backend"
    assert norm_title("C++ Developer") == "c++ developer"


def job(company="Acme", title="Software Engineer I", url="https://acme.com/careers/1", location="Austin, TX", **kw):
    d = {"id": job_id_for(url), "company": company, "title": title, "url": url, "apply_url": url, "location": location,
         "posted": "2026-11-01", "ats": "other", "status": "Not applied", "description": "", "source": "t"}
    d.update(kw)
    return d


def test_fingerprint_shape():
    fp = fingerprint(job(url="https://acme.com/c?gh_jid=42&utm_source=x", location="Remote - US"))
    assert fp == {"company": "acme", "title": "software engineer", "req": "greenhouse:42",
                  "url_key": "acme.com/c?gh_jid=42", "loc": "remote"}
    assert fingerprint(job(location="Austin, Texas, United States"))["loc"] == "austin,tx"
    assert fingerprint(job(location=""))["loc"] == ""


def test_greenhouse_vs_company_site_same_req():
    gh = job(url="https://boards.greenhouse.io/acme/jobs/1000000002", location="Austin, TX")
    own = job(url="https://acme.com/careers/open?gh_jid=1000000002", location="Remote", title="SWE I")
    ok, why = same_position(gh, own)
    assert ok and "greenhouse:1000000002" in why


def test_same_url_with_tracking_params():
    a = job(url="https://acme.com/careers/swe", apply_url="https://acme.com/careers/swe?utm_source=a")
    b = job(url="https://acme.com/careers/other", apply_url="https://acme.com/careers/swe?gh_src=zzz&utm_medium=b",
            title="Totally Different", location="Berlin")
    ok, why = same_position(a, b)
    assert ok and why.startswith("same posting url")


def test_different_query_ids_not_same_url():
    a = job(url="https://acme.com/careers?id=1", title="Data Analyst", location="Austin, TX", id="a")
    b = job(url="https://acme.com/careers?id=2", title="Backend Engineer", location="Austin, TX", id="b")
    assert not same_position(a, b)[0]


def test_remote_variants_same_title():
    a = job(title="Software Engineer I (Remote)", url="https://acme.com/a", location="")
    b = job(title="Software Engineer I - Remote Eligible", url="https://other.com/b", location="United States")
    ok, why = same_position(a, b)
    assert ok and "title" in why


def test_level_i_vs_ii_not_duplicate():
    a = job(title="Software Engineer I", url="https://acme.com/a")
    b = job(title="Software Engineer II", url="https://acme.com/b")
    assert not same_position(a, b)[0]
    assert not same_position(job(title="Senior Software Engineer", url="https://acme.com/c"), a)[0]


def test_same_title_different_cities_not_duplicate():
    a = job(company="Saltmere", title="Software Engineer", url="https://s.com/1", location="San Francisco, CA")
    b = job(company="Saltmere", title="Software Engineer", url="https://s.com/2", location="Raleigh, NC")
    ok, why = same_position(a, b)
    assert not ok and "location" in why


def test_same_city_state_formats_match():
    a = job(url="https://s.com/1", location="San Francisco, CA, United States")
    b = job(url="https://s.com/2", location="San Francisco, California")
    c = job(url="https://s.com/3", location="Sunnyvale, CA")
    assert same_position(a, b)[0]
    assert not same_position(a, c)[0]


def test_same_title_one_remote_one_city_is_duplicate():
    a = job(url="https://s.com/1", location="Remote")
    b = job(url="https://s.com/2", location="Boston, MA")
    assert same_position(a, b)[0]


def test_different_company_never_duplicate():
    a = job(company="Acme", url="https://acme.com/1")
    b = job(company="Globex", url="https://globex.com/1")
    ok, why = same_position(a, b)
    assert not ok and why == "different company"


def test_company_suffix_is_same_company():
    assert same_position(job(company="Acme Inc.", url="https://a.com/1"), job(company="ACME", url="https://b.com/2"))[0]


def test_dissimilar_titles_not_duplicate():
    a = job(title="Software Engineer", url="https://a.com/1")
    b = job(title="Software Engineer - Backend", url="https://a.com/2")
    assert not same_position(a, b)[0]


def test_index_and_find_in_index_ignores_self():
    a = job(url="https://acme.com/1")
    b = job(url="https://other.com/2")
    idx = build_index([a, b])
    assert find_in_index(idx, a)["id"] == b["id"]
    assert find_in_index(build_index([a]), a) is None
    assert find_in_index(idx, job(company="Zed", url="https://zed.com/1")) is None


def test_find_duplicate_uses_sent_statuses(tmp_path):
    s = SqliteStore(str(tmp_path / "s.db"))
    applied = job(url="https://boards.greenhouse.io/acme/jobs/1", status="Applied")
    unsent = job(url="https://acme.com/x", title="Data Engineer", status="Not applied")
    skipped = job(url="https://acme.com/y", title="QA Engineer", status="Skipped")
    for j in (applied, unsent, skipped):
        s.put_job(j)
    new = job(url="https://acme.com/careers?gh_jid=1", title="Different Words", location="Paris")
    assert find_duplicate(s, new)["id"] == applied["id"]
    assert find_duplicate(s, job(url="https://q.com/1", title="Data Engineer")) is None          # Not applied is not "sent"
    assert find_duplicate(s, job(url="https://q.com/2", title="QA Engineer")) is None
    assert find_duplicate(s, new, statuses=["Rejected"]) is None
    assert find_duplicate(s, applied) is None                                                     # never itself


def test_mark_duplicates_and_idempotent(tmp_path):
    s = SqliteStore(str(tmp_path / "s.db"))
    applied = job(url="https://boards.greenhouse.io/acme/jobs/9", status="Applied", applied_at="2026-11-10T00:00:00+00:00")
    copy1 = job(url="https://acme.com/careers?gh_jid=9", title="SWE")
    copy2 = job(url="https://jobs.example.com/swe-i", title="Software Engineer I (Remote)", location="Remote")
    other = job(url="https://acme.com/careers/ml", title="ML Engineer")
    for j in (applied, copy1, copy2, other):
        s.put_job(j)
    r = mark_duplicates(s)
    assert r["duplicates"] == 2 and r["checked"] == 3 and len(r["examples"]) == 2
    assert s.get_job(applied["id"])["status"] == "Applied"
    assert s.get_job(other["id"])["status"] == "Not applied"
    for j in (copy1, copy2):
        got = s.get_job(j["id"])
        assert got["status"] == "Skipped"
        assert got["skip_reasons"][0].startswith("duplicate of Acme Software Engineer I (")
    evs = [e for e in s.list_events(50) if e.get("agent") == "Duplicate agent"]
    assert len(evs) == 2
    again = mark_duplicates(s)
    assert again["duplicates"] == 0 and again["checked"] == 1
    assert stats(s)["duplicates_skipped"] == 2


def test_mark_duplicates_keeps_earliest_among_unsent(tmp_path):
    s = SqliteStore(str(tmp_path / "s.db"))
    old = job(url="https://a.com/1", posted="2026-10-01")
    new = job(url="https://b.com/2", posted="2026-11-05")
    third = job(url="https://c.com/3", posted="2026-11-09")
    for j in (new, third, old):
        s.put_job(j)
    r = mark_duplicates(s)
    assert r["duplicates"] == 2
    assert s.get_job(old["id"])["status"] == "Not applied"
    assert s.get_job(new["id"])["status"] == s.get_job(third["id"])["status"] == "Skipped"


def test_mark_duplicates_prefers_resume_ready_and_respects_cap(tmp_path):
    s = SqliteStore(str(tmp_path / "s.db"))
    ready = job(url="https://a.com/1", posted="2026-11-09", status="Resume Ready")
    older = job(url="https://b.com/2", posted="2026-10-01")
    for j in (ready, older):
        s.put_job(j)
    mark_duplicates(s)
    assert s.get_job(ready["id"])["status"] == "Resume Ready"
    assert s.get_job(older["id"])["status"] == "Skipped"
    # cap
    t = SqliteStore(str(tmp_path / "t.db"))
    t.put_job(job(url="https://a.com/1", status="Applied"))
    for i in range(5):
        t.put_job(job(url=f"https://x{i}.com/p"))
    assert mark_duplicates(t, max_updates=2)["duplicates"] == 2


def test_mark_duplicates_does_not_cross_locations(tmp_path):
    s = SqliteStore(str(tmp_path / "s.db"))
    s.put_job(job(company="Saltmere", url="https://s.com/1", location="San Francisco, CA", status="Applied"))
    s.put_job(job(company="Saltmere", url="https://s.com/2", location="Raleigh, NC"))
    assert mark_duplicates(s)["duplicates"] == 0


def test_stats_empty(tmp_path):
    s = SqliteStore(str(tmp_path / "s.db"))
    assert stats(s)["duplicates_skipped"] == 0
    assert dedupe.SENT_STATUSES[0] == "Applied"


# --- level tokens mid-title -------------------------------------------------------------------------------------------------------------
def test_level_tokens_mid_title_are_the_same_title():
    assert norm_title("Software Engineer 1 - Backend") == norm_title("Software Engineer I, Backend") == "software engineer backend"
    assert norm_title("Software Engineer Level 1 - Backend") == norm_title("Software Engineer L1, Backend") == "software engineer backend"
    assert norm_title("Software Engineer 2 - Backend") == norm_title("Software Engineer II, Backend") == "software engineer ii backend"
    assert norm_title("Software Engineer III, Backend") == norm_title("Software Engineer 3 - Backend") == "software engineer iii backend"
    a = job(title="Software Engineer 1 - Backend", url="https://acme.com/a")
    b = job(title="Software Engineer I, Backend", url="https://acme.com/b")
    assert same_position(a, b)[0]


def test_genuinely_different_levels_mid_title_stay_different():
    a = job(title="Software Engineer I, Backend", url="https://acme.com/a")
    b = job(title="Software Engineer II - Backend", url="https://acme.com/b")
    c = job(title="Software Engineer 3 - Backend", url="https://acme.com/c")
    assert not same_position(a, b)[0] and not same_position(b, c)[0] and not same_position(a, c)[0]
    assert norm_title("Tier 1 Support Engineer") == "tier 1 support engineer"          # a number that is not a level after a role word stays as written


# --- possible reposts -----------------------------------------------------------------------------------------------------------------
from datetime import datetime, timedelta, timezone  # noqa: E402

from jobai import formdiag, repost, unresolved  # noqa: E402

NOW = datetime(2026, 11, 26, 18, 0, tzinfo=timezone.utc)


def gh(company, jid, title="Software Engineer New Grad", location="Austin, TX", **kw):
    return job(company=company, title=title, url=f"https://boards.greenhouse.io/{company.lower()}/jobs/{jid}", location=location, **kw)


def ago(**kw):
    return (NOW - timedelta(**kw)).isoformat()


def store_with(tmp_path, *jobs, name="s"):
    s = SqliteStore(str(tmp_path / f"{name}.db"))
    for j in jobs:
        s.put_job(j)
    return s


def test_saltmere_same_title_new_posting_id_hours_later_is_a_possible_repost_not_a_skip(tmp_path):
    first = gh("Saltmere", 1001, status="Applied", applied_at=ago(hours=1, minutes=42))
    second = gh("Saltmere", 1002)
    s = store_with(tmp_path, first, second)
    v = dedupe.check(s, second, now=NOW)
    assert v["kind"] == dedupe.POSSIBLE_REPOST and v["job"]["id"] == first["id"]
    assert "different requisition id" in v["reason"] and "compatible location" in v["reason"]


def test_pellucid_same_title_in_another_city_is_a_possible_repost_not_a_pass(tmp_path):
    sf = gh("Pellucid", 2001, title="Software Engineer, Early Career", location="San Francisco, CA", status="Applied", applied_at=ago(days=3))
    nyc = gh("Pellucid", 2002, title="Software Engineer, Early Career", location="New York, NY")
    s = store_with(tmp_path, sf, nyc)
    assert not same_position(sf, nyc)[0]                                    # still not the same position by the old rule
    v = dedupe.check(s, nyc, now=NOW)
    assert v["kind"] == dedupe.POSSIBLE_REPOST and "different location" in v["reason"]


def test_anchors_older_than_60_days_keep_the_existing_behaviour(tmp_path):
    old = gh("Saltmere", 1001, status="Applied", applied_at=ago(days=dedupe.REPOST_DAYS + 1))
    same_city = gh("Saltmere", 1002)
    other_city = gh("Saltmere", 1003, location="Raleigh, NC")
    s = store_with(tmp_path, old)
    assert dedupe.check(s, same_city, now=NOW)["kind"] == dedupe.DUPLICATE   # skipped, as before
    assert dedupe.check(s, other_city, now=NOW) is None                    # applied to, as before


def test_the_same_requisition_id_is_always_a_duplicate(tmp_path):
    first = gh("Saltmere", 1001, status="Applied", applied_at=ago(hours=2))
    copy = job(company="Saltmere", title="Software Engineer New Grad", url="https://saltmere.example/careers?gh_jid=1001")
    s = store_with(tmp_path, first)
    assert dedupe.check(s, copy, now=NOW)["kind"] == dedupe.DUPLICATE
    assert dedupe.check(s, {**copy, "repost_cleared": {"anchors": [first["id"]]}}, now=NOW)["kind"] == dedupe.DUPLICATE   # approval never lifts it


def test_only_sent_uncertain_or_unresolved_applications_anchor_a_repost(tmp_path, monkeypatch):
    cand = gh("Acme", 9002)
    resume_ready = gh("Acme", 9001, status="Ready to Submit", attempt_at=ago(days=1))
    s = store_with(tmp_path, resume_ready)
    assert dedupe.check(s, cand, now=NOW)["kind"] == dedupe.DUPLICATE        # not sent: the existing rule (skip) applies
    uncertain = gh("Acme", 9003, status="Held", last_code="SUBMIT_UNCONFIRMED", recovery_state="SUBMISSION_UNCONFIRMED",
                   last_reason="submit clicked, but no confirmation was seen", attempt_at=ago(days=5))
    s2 = store_with(tmp_path, uncertain, name="u")
    assert dedupe.check(s2, cand, now=NOW)["kind"] == dedupe.POSSIBLE_REPOST
    listed = gh("Acme", 9004, status="Skipped", attempt_at=ago(days=10))
    monkeypatch.setattr(unresolved, "_load", lambda: (frozenset({listed["id"]}), frozenset()))
    s3 = store_with(tmp_path, listed, name="l")
    v = dedupe.check(s3, cand, now=NOW)
    assert v["kind"] == dedupe.POSSIBLE_REPOST and v["job"]["id"] == listed["id"]
    assert s3.get_job(listed["id"]) == listed                               # the unresolved record is only read


def test_the_sweep_leaves_a_possible_repost_for_the_owner_instead_of_skipping_it(tmp_path):
    first = gh("Saltmere", 1001, status="Applied", applied_at=(datetime.now(timezone.utc) - timedelta(hours=2)).isoformat())
    second = gh("Saltmere", 1002)
    s = store_with(tmp_path, first, second)
    r = mark_duplicates(s)
    assert r["duplicates"] == 0 and r["possible_reposts"] == 1 and s.get_job(second["id"])["status"] == "Not applied"


def test_hold_card_approval_and_release(tmp_path):
    first = gh("Saltmere", 1001, status="Applied", applied_at=(datetime.now(timezone.utc) - timedelta(hours=2)).isoformat())
    second = gh("Saltmere", 1002, approved=True)                       # approved earlier for something else: that never clears the hold
    s = store_with(tmp_path, first, second)
    v = dedupe.check(s, second)
    held = repost.hold_repost(s, second, v)
    assert held["status"] == "Held" and held["last_code"] == formdiag.POSSIBLE_REPOST and held["repost_of"] == first["id"]
    assert held["hold"]["code"] == "POSSIBLE_REPOST" and held["hold"]["who"] == "you" and "owner decides" in held["hold"]["next_action"].lower()
    assert repost.release_approved_reposts(s) == 0 and s.get_job(second["id"])["status"] == "Held"
    s.add_event(second["id"], "owner_approved", by="dashboard", status="Held", hold_code="POSSIBLE_REPOST")      # what the dashboard's Approve writes
    assert repost.release_approved_reposts(s) == 1
    got = s.get_job(second["id"])
    assert got["status"] == "Not applied" and got["hold"] is None and got["repost_cleared"]["anchors"] == [first["id"]]
    assert dedupe.check(s, got) is None and dedupe.find_duplicate(s, got) is None
    assert s.get_job(first["id"])["status"] == "Applied"


def test_approve_repost_needs_who_and_an_anchor(tmp_path):
    s = store_with(tmp_path, gh("Acme", 1))
    jid = gh("Acme", 1)["id"]
    with pytest.raises(ValueError):
        repost.approve_repost(s, jid, by="")
    with pytest.raises(ValueError):
        repost.approve_repost(s, jid, by="owner, in chat")              # nothing recorded to approve against
    assert repost.approve_repost(s, jid, by="owner, in chat", anchors=["x"])["anchors"] == ["x"]
