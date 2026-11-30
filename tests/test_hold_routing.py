"""Hold routing: structured hold codes on the job, the login handoff, missing-answer resume, preflight routing and duplicate protection.
No browser: results and preflight verdicts are built by hand, so these run in milliseconds."""
import importlib
from datetime import date, datetime, timedelta, timezone

import pytest

from jobai import formdiag as fd, pipeline, preflight, reconcile
from jobai.applier import Result
from jobai.config import load_config
from jobai.store import SqliteStore, update_job
from tests.devdata import needs_evidence_folder    # skipped without the evidence folder (JOBAI_REF_DIR)

JD = "Build backend services with Python, FastAPI, PostgreSQL, Docker, REST APIs and Git. New grad welcome."



@pytest.fixture(autouse=True)
def _owner_authorized_the_fixture_consents(monkeypatch, request):
    """These fixtures carry consent boxes. Production has no global switch, so the tests state the owner's per-wording authorization explicitly."""
    if "consent" in request.node.name and "authorized" not in request.node.name and "explicit" not in request.node.name:
        return                                   # the consent-safety tests exercise the real, strict function
    from jobai import answers
    monkeypatch.setattr(answers, "consent_authorized", lambda field, p: True)

def job(i="a", company="Acme", ats="other", status="Not applied", **kw):
    return {"id": i, "company": company, "title": "Software Engineer, New Grad", "description": JD, "ats": ats, "has_jd": True, "match": 90,
            "sponsorship": "silent", "posted": date.today().isoformat(), "url": f"https://jobs.{company.lower()}.test/{i}",
            "apply_url": f"https://jobs.{company.lower()}.test/{i}", "status": status, "attempts": 0, "matched": [], "missing": [],
            "type": "New Grad", "source": "t", **kw}


@pytest.fixture
def st(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBAI_DATA_DIR", str(tmp_path))
    return SqliteStore(str(tmp_path / "t.sqlite"))


def record(st, j, res):
    st.put_job(j)
    pipeline._record(st, j, res, True, None)
    return st.get_job(j["id"])


# ---- Lakeview: a login wall becomes a safe, saved application for the owner ------------------------------------------

def test_login_wall_is_parked_for_the_owner_with_a_handoff_and_no_password_handling(st):
    j = record(st, job("i", "Lakeview"), Result("held", "login or account creation required", code=fd.AUTH_REQUIRED, diag={"password_field": True}))
    assert j["status"] == "Manual" and j["recovery_state"] == reconcile.MANUAL_REVIEW_REQUIRED
    assert j["hold"]["code"] == "AUTH_REQUIRED" and j["hold"]["who"] == "you" and j["last_code"] == "AUTH_REQUIRED"
    h = reconcile.handoff(st, "i")
    text = " ".join(h["steps"])
    assert "log in" in text.lower() and "never sees or stores your password" in text
    assert reconcile.row(st.get_job("i"))["next_action"].startswith("Open the application, log in")
    # the owner logs in by hand and says so: the job is Applied (owner-attested) and the hold is cleared
    reconcile.complete_verification(st, "i")
    done = st.get_job("i")
    assert done["status"] == "Applied" and done["hold"] is None and done["human_attested"]


def test_login_wall_is_never_retried_automatically(st):
    record(st, job("i", "Lakeview"), Result("held", "login or account creation required", code=fd.AUTH_REQUIRED))
    assert "i" not in {j["id"] for j in pipeline.pick_candidates(st, load_config(), 10)}


def test_a_reason_without_a_code_still_gets_a_hold_card(st):
    j = record(st, job("q"), Result("held", "login or account creation required"))      # older result paths carry only a reason
    assert j["hold"]["code"] == "AUTH_REQUIRED" and j["status"] == "Manual"


# ---- Harborview: a required answer nobody can verify -----------------------------------------------------------------------

def test_missing_required_answer_is_listed_and_the_owner_answer_resumes_the_job(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "d.sqlite")); monkeypatch.setenv("DASHBOARD_PASSWORD", "pw"); monkeypatch.setenv("SESSION_SECRET", "s")
    import jobai.dashboard.app as app_mod
    from fastapi.testclient import TestClient
    app_mod = importlib.reload(app_mod)
    s = app_mod.store
    s.put_job(job("r", "Harborview", "workable"))
    pipeline._record(s, s.get_job("r"), Result("held", "required fields with no safe answer", 5, ["* What is your favourite colour?"], code=fd.MISSING_REQUIRED_ANSWER,
                                              missing=["* What is your favourite colour?"]), True, None)
    j = s.get_job("r")
    assert j["status"] == "Held" and j["hold"]["awaiting"] == ["What is your favourite colour?"] or j["hold"]["awaiting"] == ["* What is your favourite colour?"]
    c = TestClient(app_mod.app, follow_redirects=False)
    r = c.post("/login", data={"password": "pw"}); c.cookies.set("jobai_session", r.cookies["jobai_session"])
    holds = c.get("/api/holds").json()
    assert holds["by_code"][0]["code"] == "MISSING_REQUIRED_ANSWER" and holds["awaiting_answers"][0]["question"] == "What is your favourite colour?"
    assert c.get("/api/jobs/r").json()["hold"]["who"] == "you"
    # the owner answers once: stored in the approved-answer bank and the held job resumes
    assert c.post("/api/qa/teach", json={"question": "What is your favourite colour?", "answer": "Blue"}).json() == {"saved": True, "requeued": 1}
    assert s.get_setting("qa_memory")["what is your favourite colour"] == "Blue"
    assert s.get_job("r")["status"] == "Not applied"
    assert c.get("/api/holds").json()["awaiting_answers"] == []


# ---- preflight routing ----------------------------------------------------------------------------------------------

def res(cls, code="", **diag):
    return {"class": cls, "code": code, "diag": {"fields": 5, "followed": [], **diag}, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def test_ready_form_goes_ahead(st):
    j = job(); st.put_job(j)
    assert pipeline._route_preflight(st, load_config(), j, res(fd.AUTOMATION_READY)) is True
    assert st.get_job("a")["preflight"]["class"] == "AUTOMATION_READY"


def test_auth_and_human_verification_are_parked_before_any_tailoring(st, monkeypatch):
    called = []
    monkeypatch.setattr(pipeline, "tailor", lambda j, cfg: called.append(j["id"]) or (_ for _ in ()).throw(RuntimeError("no latex in test")))
    a, b = job("a", "Lakeview"), job("b", "NorthwindLabs", "smartrecruiters")
    st.put_job(a); st.put_job(b)
    assert pipeline._route_preflight(st, load_config(), a, res(fd.AUTH_REQUIRED_PF, fd.AUTH_REQUIRED, password_field=True)) is False
    assert pipeline._route_preflight(st, load_config(), b, res(fd.HUMAN_VERIFICATION_REQUIRED, fd.BOT_PROTECTION)) is False
    assert st.get_job("a")["status"] == "Manual" and st.get_job("a")["hold"]["code"] == "AUTH_REQUIRED"
    assert st.get_job("b")["status"] == "Manual" and st.get_job("b")["hold"]["code"] == "BOT_PROTECTION"
    assert st.get_job("b")["recovery_state"] == reconcile.CAPTCHA_REQUIRED
    assert called == ["a", "b"]                         # only the cheap resume is built, never the council or the cover letter
    assert st.get_job("a")["attempts"] == 0              # a preflight is not an application attempt


def test_unsupported_form_waits_then_is_looked_at_again(st):
    j = job(); st.put_job(j)
    assert pipeline._route_preflight(st, load_config(), j, res(fd.UNSUPPORTED_FORM, fd.NO_APPLY_ENTRY)) is False
    after = st.get_job("a")
    assert after["status"] == "Not applied" and after["preflight_next_check"]
    assert preflight.deferred(after) and "a" not in {x["id"] for x in pipeline.pick_candidates(st, load_config(), 10)}
    later = datetime.now(timezone.utc) + timedelta(hours=25)
    assert not preflight.deferred(after, later)         # never permanently shelved


def test_closed_posting_is_skipped(st):
    j = job(); st.put_job(j)
    assert pipeline._route_preflight(st, load_config(), j, res(fd.UNSUPPORTED_FORM, fd.POSTING_CLOSED)) is False
    assert st.get_job("a")["status"] == "Skipped"


def test_fresh_ready_verdict_is_not_rechecked():
    j = {"preflight": res(fd.AUTOMATION_READY)}
    assert preflight.fresh_ready(j)
    assert not preflight.fresh_ready({"preflight": {**j["preflight"], "at": (datetime.now(timezone.utc) - timedelta(hours=13)).isoformat()}})


# ---- duplicate prevention -------------------------------------------------------------------------------------------

def test_a_duplicate_is_dropped_before_preflight_or_any_page_load(st, monkeypatch):
    monkeypatch.setenv("DAILY_CAP", "5")
    st.put_job(job("done", "Acme", status="Applied", applied_at=datetime.now(timezone.utc).isoformat(timespec="seconds")))
    st.put_job(job("dup", "Acme", url="https://jobs.acme.test/other", apply_url="https://jobs.acme.test/other"))
    loaded = []
    monkeypatch.setattr(preflight, "check_many", lambda cands, **k: loaded.extend(c["id"] for c in cands) or {})
    monkeypatch.setattr(pipeline, "apply_batch", lambda items, prof, submit, **kw: iter(()))
    pipeline.run_apply(st, load_config(), submit=True, sleep=lambda s: None)
    assert "dup" not in loaded
    assert st.get_job("dup")["status"] == "Skipped" and "duplicate" in st.get_job("dup")["skip_reasons"][0]


def test_uncertain_submit_is_never_retried_and_never_double_counted(st):
    j = record(st, job("u", "Acme"), Result("held", "submit clicked but no confirmation seen; check manually", code=fd.SUBMIT_UNCONFIRMED))
    assert j["recovery_state"] == reconcile.SUBMISSION_UNCONFIRMED and j["hold"]["code"] == "SUBMIT_UNCONFIRMED"
    ok, why = reconcile.retry_check(st, st.get_job("u"), fetch=lambda q, since: [])
    assert not ok or why == []                           # retry is only ever offered after the safety checks, never automatically
    assert "u" not in {x["id"] for x in pipeline.pick_candidates(st, load_config(), 10)}


# ---- reprocess: re-look at held jobs, never submit ----------------------------------------------------------------

@needs_evidence_folder
def test_reprocess_fills_and_qa_checks_held_jobs_but_never_submits(tmp_path, monkeypatch):
    import fake_ats
    from jobai import reprocess
    monkeypatch.setenv("JOBAI_DATA_DIR", str(tmp_path))
    srv, base = fake_ats.serve()
    try:
        s = SqliteStore(str(tmp_path / "t.sqlite"))
        s.put_job(job("h", "Acme", "greenhouse", "Held", url=base + "/?co=Acme", apply_url=base + "/?co=Acme", last_reason="form not recognised (almost nothing could be filled)"))
        s.put_job(job("t", "Beta", "greenhouse", "Held", url=base + "/unknown?co=Beta", apply_url=base + "/unknown?co=Beta", last_reason="required fields with no safe answer"))
        s.put_job(job("done", "Gamma", "greenhouse", "Applied", url=base + "/?co=Gamma", apply_url=base + "/?co=Gamma"))
        fake_ats.SUBMISSIONS.clear()
        s.set_setting("qa_memory", {"are you legally authorized to work in the united states": "No"})      # the owner's confirmed answer, saved once
        out = reprocess.run(s, load_config(), ["h", "t", "done", "missing-id"])
        assert fake_ats.SUBMISSIONS == []                                            # nothing was submitted, whatever happened
        assert out["submitted"] == 0 and set(out["skipped"]) == {"done", "missing-id"}
        assert out["recognised"] == 2 and out["filled_ok"] == 1 and out["needs_answer"] == 1 and out["qa_pass"] == 1, out
        h, t = s.get_job("h"), s.get_job("t")
        assert h["status"] == "Held" and h["hold"]["code"] == "READY_FOR_REVIEW" and h["reprocessed_at"]
        assert t["hold"]["code"] == "MISSING_REQUIRED_ANSWER" and t["hold"]["awaiting"]
        assert s.get_job("done")["status"] == "Applied"                              # untouched
    finally:
        srv.shutdown()


def test_approving_a_ready_for_review_job_queues_it_for_submission_through_qa(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "d.sqlite")); monkeypatch.setenv("DASHBOARD_PASSWORD", "pw"); monkeypatch.setenv("SESSION_SECRET", "s")
    import jobai.dashboard.app as app_mod
    from fastapi.testclient import TestClient
    app_mod = importlib.reload(app_mod)
    app_mod.store.put_job(job("h", "Acme", status="Held", hold=fd.hold_card(fd.READY_FOR_REVIEW)))
    c = TestClient(app_mod.app, follow_redirects=False)
    r = c.post("/login", data={"password": "pw"}); c.cookies.set("jobai_session", r.cookies["jobai_session"])
    assert c.post("/api/jobs/h/approve").json()["ok"] is True
    j = app_mod.store.get_job("h")
    assert j["status"] == "Ready to Submit" and j["approved"] and j["hold"] is None


def test_one_resume_that_will_not_build_does_not_abort_the_batch(monkeypatch, tmp_path):
    """The fourth local rerun died when pdfinfo gave no page count for one job: the whole batch was lost."""
    from jobai import reprocess
    from jobai.config import load_config
    from jobai.store import SqliteStore
    s = SqliteStore(str(tmp_path / "r.sqlite"))
    for i in ("a", "b"):
        s.put_job({"id": i, "company": f"Co{i}", "title": "Engineer", "status": "Held", "url": f"https://x.test/{i}", "apply_url": f"https://x.test/{i}", "ats": "other",
                   "description": "d", "match": 90, "attempts": 1})
    monkeypatch.setattr(reprocess.apply_url, "upgrade", lambda st, jobs, say: jobs)
    monkeypatch.setattr(reprocess.preflight, "check_many", lambda jobs: {j["id"]: {"class": "AUTOMATION_READY", "code": ""} for j in jobs})
    monkeypatch.setattr(reprocess, "_route_preflight", lambda *a, **k: True)
    monkeypatch.setattr(reprocess, "tailor", lambda j, cfg: (_ for _ in ()).throw(AttributeError("no page count")))
    monkeypatch.setattr(reprocess, "apply_batch", lambda items, prof, submit=False: [])
    out = reprocess.run(s, load_config(), ["a", "b"])
    assert out["jobs"] == 2 and out["resume_errors"] == 2 and out["submitted"] == 0
