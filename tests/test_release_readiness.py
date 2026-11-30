"""Phase 12: the self-test run before a release is read-only and catches a broken image, and the eligibility-review queue can be drained by the
owner (it shows why a job is held, and approving it is remembered so the job is not held again)."""
import importlib
from datetime import date

import pytest
from fastapi.testclient import TestClient

from jobai import budget, decision, formdiag, pipeline, selftest
from jobai.config import load_config
from jobai.filters import check_eligibility
from jobai.store import SqliteStore
from tests.devdata import needs_evidence    # needs the developer's evidence folder: skipped without it

JD = "Build REST APIs in Python with FastAPI and Docker. PostgreSQL and React. Entry level. "
UNCLEAR = JD + "Security clearance preferred."


@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "r.sqlite"))


@pytest.fixture(scope="module")
def cfg():
    return load_config()


def queued(st, jid, desc=JD, **kw):
    st.put_job({"id": jid, "company": jid.title(), "title": "Software Engineer, New Grad", "description": desc, "ats": "greenhouse", "has_jd": True,
                "match": 95, "sponsorship": "silent", "posted": date.today().isoformat(), "url": f"https://x.test/{jid}",
                "apply_url": f"https://x.test/{jid}", "status": "Not applied", "attempts": 0, "matched": [], "missing": [], "type": "New Grad",
                "source": "t", "location": "Austin, TX", **kw})


# --- the self-test -----------------------------------------------------------------------------------------------------------------------
@needs_evidence
def test_a_healthy_image_passes_every_check_that_needs_no_browser(st, cfg):
    queued(st, "a")
    r = selftest.run(cfg, st, skip=("browser",))
    assert r["ok"], r
    assert {c["name"] for c in r["checks"]} == {"config", "live_data", "bank", "resume_compile", "environment", "applicant_evidence"}
    assert "1 jobs read" in next(c for c in r["checks"] if c["name"] == "live_data")["detail"]


def test_the_self_test_never_writes(st, cfg):
    queued(st, "a")
    before = (st.list_jobs(), st.list_events(100), st.get_setting("strategy"))
    selftest.run(cfg, st, skip=("browser",))
    assert (st.list_jobs(), st.list_events(100), st.get_setting("strategy")) == before


def test_any_attempt_to_write_is_refused_and_fails_the_check(st):
    ro = selftest.ReadOnly(st)
    for name in ("put_job", "set_setting", "add_event"):
        with pytest.raises(PermissionError):
            getattr(ro, name)
    assert ro.list_jobs() == []


def test_a_check_that_writes_fails_instead_of_changing_live_data(st, cfg, monkeypatch):
    monkeypatch.setitem(selftest._FN, "config", lambda cfg, store: store.set_setting("x", 1))
    r = selftest.run(cfg, st, skip=("browser", "resume_compile", "live_data", "bank", "environment"))
    assert not r["ok"] and "read-only" in r["checks"][0]["detail"] and st.get_setting("x") is None


def test_a_missing_browser_fails_the_self_test(st, cfg, monkeypatch):
    def boom():
        raise RuntimeError("Executable doesn't exist")
    monkeypatch.setattr(selftest, "_launch", boom)
    r = selftest.run(cfg, st, skip=("resume_compile", "live_data", "bank", "environment", "config"))
    assert not r["ok"] and "Executable" in r["checks"][0]["detail"]


def test_a_missing_resume_compiler_fails_the_self_test(st, cfg, monkeypatch):
    from jobai import resume
    monkeypatch.setattr(resume.shutil, "which", lambda n: None)
    r = selftest.run(cfg, st, skip=("browser", "live_data", "bank", "environment", "config"))
    assert not r["ok"] and "tectonic" in r["checks"][0]["detail"]


@needs_evidence
def test_an_image_whose_resumes_a_parser_cannot_read_fails_the_self_test(st, cfg, monkeypatch):
    """The blocking readability check runs inside the image under test, so different LaTeX or pdftotext versions there stop the release, not the pilot."""
    from jobai import resume_parse_check
    ok = selftest.run(cfg, st, skip=("browser", "live_data", "bank", "environment", "config", "applicant_evidence"))
    assert ok["ok"] and "readability" in ok["checks"][0]["detail"]
    monkeypatch.setattr(resume_parse_check, "check", lambda *a, **k: [{"name": "headings", "ok": False, "critical": True, "detail": "not found"}])
    r = selftest.run(cfg, st, skip=("browser", "live_data", "bank", "environment", "config", "applicant_evidence"))
    assert not r["ok"] and "ats_parse" in r["checks"][0]["detail"]


def test_a_damaged_bank_fails_the_self_test(st, cfg, monkeypatch):
    from jobai import resume_check
    monkeypatch.setattr(resume_check, "bank_report", lambda: {"problems": ["a bullet is over 115 characters"], "conflicts": []})
    r = selftest.run(cfg, st, skip=("browser", "live_data", "resume_compile", "environment", "config"))
    assert not r["ok"] and "bank problems" in r["checks"][0]["detail"]


@needs_evidence
def test_a_job_the_old_code_wrote_with_odd_fields_does_not_break_the_new_code(st, cfg):
    st.put_job({"id": "old", "status": "Applied", "company": "Old Co", "title": "SWE", "resume_version": "not-a-dict", "provenance": None,
                "eligibility": None, "fit": "n/a", "confirmation": "yes", "applied_at": "garbage"})
    assert selftest.run(cfg, st, skip=("browser", "resume_compile"))["ok"]


def test_the_command_returns_failure_without_touching_the_budget_ledger(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "c.sqlite"))
    from jobai import cli
    monkeypatch.setattr(selftest, "run", lambda cfg, store, skip=(): {"ok": False, "checks": [{"name": "x", "ok": False, "detail": "d"}]})
    assert cli.main(["jobai", "selftest"]) == 1
    from jobai.store import SqliteStore as S
    assert S(str(tmp_path / "c.sqlite")).get_setting(budget.KEY) is None


# --- the eligibility review queue --------------------------------------------------------------------------------------------------------
def test_a_held_review_job_carries_a_card_that_says_who_acts_and_why(st):
    e = check_eligibility("Software Engineer, New Grad", UNCLEAR, "New Grad", "", "Acme", "Austin, TX")
    f = decision.initial_fields(e)
    assert f["status"] == "Held" and f["hold"]["code"] == formdiag.ELIGIBILITY_REVIEW and f["hold"]["who"] == "you" and "clearance" in f["hold"]["detail"]


def test_picking_holds_an_unclear_job_with_a_card_and_not_twice_once_cleared(st, cfg):
    queued(st, "unclear", UNCLEAR)
    pipeline.pick_candidates(st, cfg, 10)
    j = st.get_job("unclear")
    assert j["status"] == "Held" and j["hold"]["code"] == formdiag.ELIGIBILITY_REVIEW
    st.put_job({**j, "status": "Not applied", "hold": None, "review_cleared": True})
    ids = {x["id"] for x in pipeline.pick_candidates(st, cfg, 10)}
    assert "unclear" in ids and st.get_job("unclear")["status"] == "Not applied"


def test_a_later_description_clears_the_old_review_card(st):
    queued(st, "r", UNCLEAR, status="Held", last_code=decision.REVIEW_CODE, hold=formdiag.hold_card(decision.REVIEW_CODE, "x"))
    ok = check_eligibility("Software Engineer, New Grad", JD, "New Grad", "", "R", "Austin, TX")
    decision.settle(st, "r", ok)
    assert st.get_job("r")["hold"] is None


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "d.sqlite"))
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "s3cret")
    import jobai.dashboard.app as m
    m = importlib.reload(m)
    c = TestClient(m.app, follow_redirects=False)
    c.cookies.set("jobai_session", c.post("/login", data={"password": "pw"}).cookies["jobai_session"])
    return c, m


def test_the_owner_can_approve_an_eligibility_review_and_it_is_remembered(client, cfg):
    c, m = client
    queued(m.store, "u", UNCLEAR)
    pipeline.pick_candidates(m.store, cfg, 10)
    assert m.store.get_job("u")["status"] == "Held"
    assert [g["code"] for g in c.get("/api/holds").json()["by_code"]] == [formdiag.ELIGIBILITY_REVIEW]        # it shows under "why held"
    assert c.post("/api/jobs/u/approve").status_code == 200
    j = m.store.get_job("u")
    assert j["status"] == "Not applied" and j["review_cleared"] is True and j["hold"] is None
    pipeline.pick_candidates(m.store, cfg, 10)
    assert m.store.get_job("u")["status"] == "Not applied"                                                     # not held again
