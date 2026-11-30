"""Phase 11: optimization learns only from verified outcomes, says "not enough data" until it is, proposes instead of changing, and never moves a
threshold, a skill, an answer or the strategy by itself."""
from datetime import datetime, timedelta, timezone

import pytest

from jobai import optimize, pipeline, strategist
from jobai.config import load_config
from jobai.store import SqliteStore

NOW = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "o.sqlite"))


@pytest.fixture(scope="module")
def cfg():
    return load_config()


def ago(days):
    return (NOW - timedelta(days=days)).isoformat(timespec="seconds")


_n = iter(range(10 ** 6))


def app(status="Applied", days=40, evidence=True, **kw):
    j = {"id": f"j{next(_n)}", "company": "Acme", "title": "SWE", "status": status, "applied_at": ago(days), "track": "SWE", "ats": "greenhouse",
         "source": "SimplifyJobs", "match": 85, **kw}
    if evidence:
        j["confirmation"] = {"kind": "page"}
    return j


def batch(n, replies, **kw):
    """n applications of one kind, `replies` of them answered."""
    return [app("Phone Screen" if i < replies else "Applied", **kw) for i in range(n)]


# --- statistics ----------------------------------------------------------------------------------------------------------------------
def test_the_interval_is_wide_when_the_sample_is_small_and_narrow_when_it_is_large():
    assert optimize.wilson(0, 0) == (0.0, 1.0)
    lo, hi = optimize.wilson(2, 10)
    lo2, hi2 = optimize.wilson(200, 1000)
    assert hi - lo > 0.4 and hi2 - lo2 < 0.06 and lo < 0.2 < hi and lo2 < 0.2 < hi2
    assert optimize.wilson(10, 10)[1] == 1.0 and optimize.wilson(0, 10)[0] == 0.0


# --- which applications count ----------------------------------------------------------------------------------------------------
def test_only_submitted_applications_with_evidence_and_a_date_are_verified():
    assert optimize.verified(app())
    assert optimize.verified(app(evidence=False, mode="manual"))                 # the owner's own mark is evidence
    assert not optimize.verified(app(evidence=False))                            # Applied on the system's word alone
    assert not optimize.verified(app(status="Held"))
    assert not optimize.verified({**app(), "applied_at": None})


def test_a_recent_application_is_not_judged_yet():
    jobs = batch(5, 0, days=3) + batch(4, 1, days=40)
    r = optimize.analyse(jobs, NOW)
    assert r["verified"] == 9 and r["too_recent"] == 5 and r["cohort"]["n"] == 4


def test_unverified_applications_are_counted_but_teach_nothing():
    jobs = [app(evidence=False) for _ in range(40)] + batch(3, 1)
    r = optimize.analyse(jobs, NOW)
    assert r["submitted"] == 43 and r["unverified"] == 40 and r["cohort"]["n"] == 3


def test_replies_and_interviews_are_counted_separately():
    jobs = batch(4, 0) + [app("Rejected"), app("Phone Screen"), app("Offer"), app("Ghosted")]
    c = optimize.analyse(jobs, NOW)["cohort"]
    assert c["n"] == 8 and c["replies"] == 3 and c["interviews"] == 2


def test_applications_are_grouped_by_every_dimension():
    j = app(track="ML", ats="lever", match=92, fit={"total": 70}, posted=ago(41), resume_version={"bank": "abcdef123456"})
    g = optimize.analyse([j], NOW)["groups"]
    assert g["track"]["ML"]["n"] == 1 and g["ats"]["lever"]["n"] == 1 and g["match"]["90+"]["n"] == 1 and g["fit"]["65-74"]["n"] == 1
    assert g["age"]["0-2 days"]["n"] == 1 and g["resume"]["bank abcdef"]["n"] == 1 and g["source"]["SimplifyJobs"]["n"] == 1


# --- what is concluded ---------------------------------------------------------------------------------------------------------------
def test_too_few_verified_applications_means_no_conclusion():
    f = optimize.findings(optimize.analyse(batch(10, 5), NOW))
    assert [p["kind"] for p in f] == ["info"] and "No conclusion" in f[0]["text"]


def test_a_difference_is_proposed_only_when_the_ranges_do_not_overlap():
    jobs = batch(40, 20, track="SWE") + batch(40, 2, track="AI")
    f = optimize.findings(optimize.analyse(jobs, NOW))
    p = next(x for x in f if x["dimension"] == "track")
    assert p["kind"] == "observation" and "'SWE'" in p["text"] and "supported" in p["text"] and "yours to make" in p["text"]


def test_an_overlapping_difference_is_not_proposed():
    jobs = batch(30, 6, track="SWE") + batch(30, 3, track="AI")
    assert not [p for p in optimize.findings(optimize.analyse(jobs, NOW)) if p["dimension"] == "track"]


def test_a_small_group_is_never_compared():
    jobs = batch(60, 3, track="SWE") + batch(5, 5, track="AI")                      # AI looks perfect on five applications
    assert not [p for p in optimize.findings(optimize.analyse(jobs, NOW)) if p["dimension"] == "track"]


def test_a_match_band_difference_is_marked_as_bearing_on_a_threshold():
    jobs = batch(40, 20, match=95) + batch(40, 2, match=72)
    p = next(x for x in optimize.findings(optimize.analyse(jobs, NOW)) if x["dimension"] == "match")
    assert p["kind"] == "threshold" and "bears on a threshold you set" in p["text"]


def test_a_flat_match_score_says_moving_the_threshold_is_not_supported():
    jobs = batch(30, 6, match=95) + batch(30, 3, match=72)
    p = next(x for x in optimize.findings(optimize.analyse(jobs, NOW)) if x["dimension"] == "match")
    assert p["kind"] == "info" and "not supported" in p["text"]


def test_unknown_and_unversioned_groups_are_left_out_of_comparisons():
    jobs = batch(40, 30, resume_version=None) + batch(40, 1, resume_version={"bank": "abcdef123456"}) + batch(40, 1, resume_version={"bank": "fedcba654321"})
    assert not [p for p in optimize.findings(optimize.analyse(jobs, NOW)) if p["dimension"] == "resume"]


# --- proposals are stored, never applied -------------------------------------------------------------------------------------------------
def test_running_it_changes_nothing_but_the_proposals_and_one_log_line(st, cfg):
    for j in batch(40, 20, track="SWE") + batch(40, 2, track="AI"):
        st.put_job(j)
    st.set_setting("strategy", {"min_fit": 70, "min_match": 75})
    st.set_setting("qa_memory", {"q": "a"})
    jobs0, strat0, mem0 = st.list_jobs(), st.get_setting("strategy"), st.get_setting("qa_memory")
    r = optimize.run(st, cfg, NOW)
    assert r["proposals"] and all(p["applied"] is False and p["status"] == "proposed" for p in r["proposals"])
    assert st.list_jobs() == jobs0 and st.get_setting("strategy") == strat0 and st.get_setting("qa_memory") == mem0
    assert [e["kind"] for e in st.list_events(10)] == ["optimize"]


def test_the_owners_decision_is_recorded_without_applying_anything(st, cfg):
    for j in batch(40, 20, track="SWE") + batch(40, 2, track="AI"):
        st.put_job(j)
    pid = optimize.run(st, cfg, NOW)["proposals"][0]["id"]
    st.set_setting("strategy", {"min_match": 75})
    d = optimize.resolve(st, pid, "accepted", "will raise it myself")
    assert d["status"] == "accepted" and d["applied"] is False and d["note"] == "will raise it myself"
    assert st.get_setting("strategy") == {"min_match": 75}                       # untouched
    assert pipeline.strategy(st, cfg)["min_match"] == 75
    again = optimize.run(st, cfg, NOW)["proposals"]
    assert next(p for p in again if p["id"] == pid)["status"] == "accepted"      # a re-run does not reopen it


def test_a_decision_must_be_accepted_or_rejected_and_the_proposal_must_exist(st):
    with pytest.raises(ValueError):
        optimize.resolve(st, "x", "applied")
    with pytest.raises(KeyError):
        optimize.resolve(st, "missing", "accepted")


def test_a_fresh_run_replaces_open_proposals_of_its_own_origin_only(st):
    optimize.set_proposals(st, "supply", [{"id": "s1", "kind": "threshold", "dimension": "min_match", "text": "t", "evidence": {}}])
    optimize.set_proposals(st, "outcomes", [{"id": "o1", "kind": "observation", "dimension": "track", "text": "t", "evidence": {}}])
    optimize.set_proposals(st, "outcomes", [])
    assert [p["id"] for p in optimize.proposals(st)] == ["s1"]


# --- thresholds ------------------------------------------------------------------------------------------------------------------------
def test_a_threshold_that_differs_from_its_default_is_shown_as_drift(st, cfg):
    assert optimize.thresholds(st, cfg)["drifted"] == []
    st.set_setting("strategy", {"min_match": cfg.min_match - 25})
    t = optimize.thresholds(st, cfg)
    assert t["drifted"] == ["min_match"] and {r["name"]: r["now"] for r in t["items"]}["min_match"] == cfg.min_match - 25


# --- the strategist no longer moves thresholds -------------------------------------------------------------------------------------------
def test_the_strategist_proposes_widening_but_leaves_every_threshold_alone(st, cfg):
    before = pipeline.strategy(st, cfg)
    r = strategist.decide(st, cfg)                                                  # an empty queue: far fewer jobs than the daily cap
    assert st.get_setting("strategy") is None and pipeline.strategy(st, cfg) == before
    open_ = [p for p in optimize.proposals(st) if p["origin"] == "supply"]
    assert open_ and open_[0]["applied"] is False and "Not applied" in open_[0]["text"]
    assert any("Not applied" in line for line in r["why"])


def test_the_strategist_marks_ghosted_only_where_there_is_evidence(st, cfg):
    st.put_job(app(days=40, id="seen"))
    st.put_job(app(days=40, evidence=False, id="unproven"))
    strategist.decide(st, cfg)
    assert st.get_job("seen")["status"] == "Ghosted" and st.get_job("unproven")["status"] == "Applied"
