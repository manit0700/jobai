"""LinkedIn run, round 2: hold codes on every non-sent record, the external-Apply hand-off to the ATS engine, the approved resume's hash on each
item, and the explicit READY step (pipeline.ReadyClaim) on LinkedIn and on the owner-approved local submit. Offline: SQLite stores, fake engines,
and the real Easy Apply engine against tests/fake_linkedin.py (never linkedin.com). Fictional applicant only."""
from __future__ import annotations

import pytest

import fake_linkedin
from jobai import dedupe, exclusions, formdiag as fd, linkedin, linkedin_run, localsubmit, pipeline, reconcile
from jobai.pipeline_record import READY_STATUS, mark_ready
from jobai.store import update_job
from tests.test_linkedin_safety import (CONFIRM, _owner_authorized_the_fixture_consents, clean, engine, kinds, one_job_store, site,  # noqa: F401
                                        submit_cfg, the_job)


def returning(res, take_claim=False, seen=None, before=None):
    """A fake engine: optionally take the claim (as the real one does right before Submit), then report res."""
    def easy(items, prof, submit, daily_cap, headless, **kw):
        it = items[0]
        if seen is not None:
            seen.update(item=it, submit=submit)
        if before:
            before(it)
        if take_claim:
            seen_ok = it["claim_fn"]()
            if seen is not None:
                seen["claimed"], seen["status_at_claim"] = seen_ok, linkedin_run_status(it)
        if kw.get("on_result"):
            kw["on_result"](it, res)
        return [(it, res)]
    return easy


_STORE = {}


def linkedin_run_status(it):
    return (_STORE["st"].get_job(it["id"]) or {}).get("status")


@pytest.fixture
def li(tmp_path):
    st, cfg, resume_fn = one_job_store(tmp_path)
    _STORE["st"] = st
    return st, cfg, resume_fn


# ---------------------------------------------------------------- 1. hold code, missing questions and card on every non-sent record

def test_a_held_result_stores_its_code_missing_questions_and_hold_card(li):
    st, cfg, resume_fn = li
    jid = the_job(st)["id"]
    res = linkedin.LResult("held", "LinkedIn: required question(s) with no safe answer", 4, code=fd.MISSING_REQUIRED_ANSWER, missing=["Why Acme?"])
    linkedin_run.apply_linkedin(st, submit_cfg(cfg), easy=returning(res), make_resume=resume_fn)
    j = st.get_job(jid)
    assert j["status"] == "Held" and j["last_code"] == fd.MISSING_REQUIRED_ANSWER and j["missing"] == ["Why Acme?"]
    assert j["hold"]["code"] == fd.MISSING_REQUIRED_ANSWER and j["hold"]["awaiting"] == ["Why Acme?"]


def test_a_dry_run_keeps_its_code_but_shows_no_hold_card(li):
    st, cfg, resume_fn = li
    jid = the_job(st)["id"]
    linkedin_run.apply_linkedin(st, cfg, easy=returning(linkedin.LResult("dry_run_ok", "walked", 6)), make_resume=resume_fn)
    j = st.get_job(jid)
    assert j["status"] == "Resume Ready" and j["last_code"] == "" and j["missing"] == [] and j["hold"] is None


def test_an_uncertain_result_keeps_submit_unconfirmed_as_its_code(li):
    st, cfg, resume_fn = li
    jid = the_job(st)["id"]
    res = linkedin.LResult("held", "Submit clicked but no confirmation seen", 6, code=fd.VALIDATION_ERRORS, maybe_submitted=True)
    linkedin_run.apply_linkedin(st, submit_cfg(cfg), easy=returning(res, take_claim=True), make_resume=resume_fn)
    j = st.get_job(jid)
    assert j["last_code"] == fd.SUBMIT_UNCONFIRMED and j["hold"]["code"] == fd.SUBMIT_UNCONFIRMED and reconcile.submission_may_exist(j)


# ---------------------------------------------------------------- 2. external Apply: handed to the ATS engine, every ATS guard still applies

def test_an_external_apply_on_the_fake_site_is_handed_to_the_ats_engine(site, li, tmp_path):
    st, cfg, resume_fn = li
    jid = the_job(st)["id"]
    out = linkedin_run.apply_linkedin(st, submit_cfg(cfg), easy=engine(site, tmp_path, kind="external_link"), make_resume=resume_fn)
    assert fake_linkedin.SUBMISSIONS == [] and out["skipped"] == 1
    j = st.get_job(jid)
    assert j["status"] == "Not applied" and j["ats"] == "greenhouse" and not j["linkedin_managed"] and j["attempts"] == 0
    assert j["external_apply_url"].startswith("https://boards.greenhouse.io/acme/jobs/42") and j["apply_url"] == j["external_apply_url"]
    assert j["hold"] is None and j["last_code"] == "EXTERNAL_APPLY" and kinds(st, "linkedin_handoff")
    assert jid not in {c["id"] for c in linkedin_run.pick_candidates(st, cfg, 10)}       # LinkedIn never takes it again
    assert jid in {c["id"] for c in pipeline.pick_candidates(st, submit_cfg(cfg), 10)}    # the ATS picker does, through its own guards


def handed_off(li, url="https://boards.greenhouse.io/acme/jobs/42"):
    st, cfg, resume_fn = li
    jid = the_job(st)["id"]
    res = linkedin.LResult("skipped", "external Apply (not Easy Apply): hand off", 0, code="EXTERNAL_APPLY", external_url=url)
    linkedin_run.apply_linkedin(st, submit_cfg(cfg), easy=returning(res), make_resume=resume_fn)
    return st, cfg, st.get_job(jid)


def test_the_ats_pickers_exclusions_and_pilot_still_apply_to_a_handed_off_job(li):
    from jobai import pilot
    st, cfg, j = handed_off(li)
    assert j["status"] == "Not applied"
    exclusions.add(st, "host", "BOARDS.greenhouse.io", by="owner")                     # the employer's host, not LinkedIn's
    assert j["id"] not in {c["id"] for c in pipeline.pick_candidates(st, submit_cfg(cfg), 10)}
    exclusions.remove(st, "host", "boards.greenhouse.io", by="owner")
    pilot.start(st, "owner", allowed_ats=["lever"])
    assert j["id"] not in {c["id"] for c in pipeline.pick_candidates(st, submit_cfg(cfg), 10)}


def test_the_duplicate_guard_sees_a_handed_off_job(li):
    from datetime import datetime, timezone
    st, cfg, j = handed_off(li)
    st.put_job({"id": "gh-old", "company": j["company"], "title": j["title"], "location": j.get("location", ""), "status": "Applied", "ats": "greenhouse",
                "url": "https://boards.greenhouse.io/acme/jobs/42", "applied_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    v = dedupe.check(st, st.get_job(j["id"]))
    assert v and v["kind"] == dedupe.DUPLICATE                                         # run_apply drops it before any page load


@pytest.mark.parametrize("url,why", [("", "could not be read"), ("javascript:alert(1)", "could not be read"),
                                     ("https://www.linkedin.com/jobs/view/9", "back to LinkedIn")])
def test_an_unusable_external_url_keeps_the_job_skipped(li, url, why):
    st, cfg, j = handed_off(li, url)
    assert j["status"] == "Skipped" and why in j["skip_reasons"][0] and j["ats"] == "linkedin"
    assert kinds(st, "linkedin_handoff_refused")


# ---------------------------------------------------------------- 3. the approved resume's hash goes with each item

def test_each_item_carries_the_approved_resumes_hash(li):
    st, cfg, resume_fn = li
    seen = {}
    with_hash = lambda j, c: {**resume_fn(j, c), "version": {"pdf_sha256": "ab" * 32}}     # noqa: E731
    linkedin_run.apply_linkedin(st, cfg, easy=returning(linkedin.LResult("dry_run_ok", "walked", 6), seen=seen), make_resume=with_hash)
    assert seen["item"]["resume_sha256"] == "ab" * 32
    linkedin_run.apply_linkedin(st, cfg, easy=returning(linkedin.LResult("dry_run_ok", "walked", 6), seen=seen), make_resume=resume_fn)
    assert seen["item"]["resume_sha256"] is None                                       # no recorded hash: the engine's check is skipped, not faked


# ---------------------------------------------------------------- 4. the READY step on LinkedIn

def test_a_linkedin_submission_goes_through_ready(site, li, tmp_path):
    st, cfg, resume_fn = li
    jid = the_job(st)["id"]
    seen = {}

    def look(it):
        seen["claim_type"] = type(it["claim_fn"]).__mro__
    out = linkedin_run.apply_linkedin(st, submit_cfg(cfg), easy=engine(site, tmp_path, before_claim=look), make_resume=resume_fn)
    assert out["submitted"] == 1 and len(fake_linkedin.SUBMISSIONS) == 1 and pipeline.ReadyClaim in seen["claim_type"]
    j = st.get_job(jid)
    assert j["status"] == "Applied" and j["ready_check"]["submit"] is True and j["ready_check"]["from"] == "Resume Ready"


def test_a_refused_ready_step_clicks_nothing_and_is_not_an_attempt(site, li, tmp_path):
    st, cfg, resume_fn = li
    jid = the_job(st)["id"]
    stale = lambda it: update_job(st, jid, qa_check={"verdict": "REVIEW", "score": 40})   # noqa: E731 - a stored QA verdict that is not PASS
    out = linkedin_run.apply_linkedin(st, submit_cfg(cfg), easy=engine(site, tmp_path, before_claim=stale), make_resume=resume_fn)
    assert fake_linkedin.SUBMISSIONS == [] and out["not_claimed"] == 1 and out["failed"] == 0
    j = st.get_job(jid)
    assert j["status"] == "Resume Ready" and not j.get("li_attempts") and not j.get("submit_claim")
    assert [e["why"] for e in kinds(st, "linkedin_not_submitted")] == ["ready"]


@pytest.mark.parametrize("res", [linkedin.LResult("dry_run_ok", "walked", 6), linkedin.LResult("stopped", "outside the allowed hours"),
                                 linkedin.LResult("failed", "TimeoutError: page did not load")])
def test_a_job_moved_to_ready_without_a_claim_goes_back_to_resume_ready(li, res):
    """Nothing was clicked (no claim), so a job past READY must not stay where the cloud picker takes Ready to Submit jobs."""
    st, cfg, resume_fn = li
    jid = the_job(st)["id"]
    linkedin_run.apply_linkedin(st, submit_cfg(cfg), easy=returning(res, before=lambda it: mark_ready(st, it["id"])), make_resume=resume_fn)
    j = st.get_job(jid)
    assert j["status"] == "Resume Ready" and not j.get("submit_claim")


def test_a_ready_step_left_by_a_dead_run_is_undone_at_the_next_start(li):
    st, cfg, resume_fn = li
    jid = the_job(st)["id"]
    update_job(st, jid, status=READY_STATUS)                                         # died between READY and the claim: no claim, so no click
    linkedin_run.apply_linkedin(st, cfg, easy=lambda *a, **k: [], make_resume=resume_fn)
    assert st.get_job(jid)["status"] == "Resume Ready" and kinds(st, "linkedin_ready_undone")


# ---------------------------------------------------------------- 5. the READY step on the owner-approved local submit

from tests.test_localsubmit import cfg, engine_returning, job, store  # noqa: E402,F401 - pytest fixtures reused for the local-submit case


def test_a_local_submit_goes_through_ready_and_releases_its_claim(store, cfg, job):  # noqa: F811
    from jobai.applier import Result
    from tests.test_localsubmit import CONFIRM as LS_CONFIRM
    localsubmit.approve(store, "v1", by="owner, in chat")
    seen = {}
    out = localsubmit.submit_one(store, cfg, "v1", apply_fn=engine_returning(Result("submitted", "confirmation page", 20, [], confirmation=LS_CONFIRM), seen))
    assert isinstance(seen["items"][0]["claim_fn"], pipeline.ReadyClaim) and out["outcome"] == "submitted"
    j = store.get_job("v1")
    assert j["status"] == "Applied" and j["ready_check"]["submit"] is True and not j.get("submit_claim")


def test_a_local_submit_that_fails_after_the_claim_is_held_uncertain(store, cfg, job):  # noqa: F811
    from jobai.applier import Result
    localsubmit.approve(store, "v1", by="owner, in chat")
    localsubmit.submit_one(store, cfg, "v1", apply_fn=engine_returning(Result("failed", "TargetClosedError: page crashed", 20, [])))
    j = store.get_job("v1")
    assert j["status"] == "Held" and j["last_code"] == fd.SUBMIT_UNCONFIRMED and reconcile.submission_may_exist(j) and not j.get("submit_claim")
