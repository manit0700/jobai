"""Phase 8: whole-run behavior against the fake ATS: a run killed right after the submit click can never cause a second submission,
and a normal run leaves no claim behind. Kept apart from the browser-fixture tests (two Playwright sessions cannot share a thread)."""
import pytest

from jobai import alerts, formdiag as fd, pipeline
from jobai.store import SqliteStore, update_job
from datetime import datetime, timedelta, timezone
from tests.tooling import needs_resume_tools    # skipped without tectonic and poppler


def events(st, kind, jid=None):
    return [e for e in st.list_events(500, jid) if e.get("kind") == kind]


def old(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat(timespec="seconds")


@needs_resume_tools
def test_a_run_killed_after_the_click_cannot_cause_a_second_submission(tmp_path, monkeypatch):
    import fake_ats
    from datetime import date
    from jobai.config import load_config
    monkeypatch.setenv("DAILY_CAP", "2"); monkeypatch.setenv("JOBAI_DATA_DIR", str(tmp_path))
    srv, base = fake_ats.serve()
    try:
        s = SqliteStore(str(tmp_path / "k.sqlite"))
        s.put_job({"id": "a", "company": "Coa", "title": "Software Engineer, New Grad", "ats": "greenhouse", "has_jd": True, "match": 95, "sponsorship": "silent",
                   "description": "Build backend services with Python, FastAPI, PostgreSQL, Docker, REST APIs and Git. New grad welcome.",
                   "posted": date.today().isoformat(), "url": base + "/?co=Coa", "apply_url": base + "/?co=Coa", "status": "Not applied", "attempts": 0,
                   "matched": [], "missing": [], "type": "New Grad", "source": "t"})
        s.set_setting("qa_memory", {"are you legally authorized to work in the united states": "No"})
        cfg = load_config()
        monkeypatch.setattr("jobai.answers.consent_authorized", lambda field, p: True)
        real = pipeline._safe_record

        def killed(*a, **k):
            raise SystemExit("the container was killed right after the submit click")
        monkeypatch.setattr(pipeline, "_safe_record", killed)
        fake_ats.SUBMISSIONS.clear()
        with pytest.raises(SystemExit):
            pipeline.run_apply(s, cfg, submit=True, sleep=lambda x: None)
        assert len(fake_ats.SUBMISSIONS) == 1 and s.get_job("a")["status"] != "Applied" and s.get_job("a")["submit_claim"]
        assert events(s, "apply_run_aborted") and any(a["code"] == "RUN_ABORTED" for a in alerts.recent(s))

        monkeypatch.setattr(pipeline, "_safe_record", real)
        pipeline.run_apply(s, cfg, submit=True, sleep=lambda x: None)                  # the next run, claim still young: the job stays out of the pool
        assert len(fake_ats.SUBMISSIONS) == 1
        update_job(s, "a", submit_claim={"token": "t", "at": old(120)})                # the claim is now old: recovery parks the job as uncertain
        pipeline.run_apply(s, cfg, submit=True, sleep=lambda x: None)
        j = s.get_job("a")
        assert len(fake_ats.SUBMISSIONS) == 1 and j["status"] == "Held" and j["last_code"] == fd.SUBMIT_UNCONFIRMED and not j.get("submit_claim")
    finally:
        srv.shutdown()


@needs_resume_tools
def test_a_normal_run_leaves_no_claim_behind_and_logs_its_start(tmp_path, monkeypatch):
    import fake_ats
    from datetime import date
    from jobai.config import load_config
    monkeypatch.setenv("DAILY_CAP", "2"); monkeypatch.setenv("JOBAI_DATA_DIR", str(tmp_path))
    srv, base = fake_ats.serve()
    try:
        s = SqliteStore(str(tmp_path / "n.sqlite"))
        s.put_job({"id": "a", "company": "Coa", "title": "Software Engineer, New Grad", "ats": "greenhouse", "has_jd": True, "match": 95, "sponsorship": "silent",
                   "description": "Build backend services with Python, FastAPI, PostgreSQL, Docker, REST APIs and Git. New grad welcome.",
                   "posted": date.today().isoformat(), "url": base + "/?co=Coa", "apply_url": base + "/?co=Coa", "status": "Not applied", "attempts": 0,
                   "matched": [], "missing": [], "type": "New Grad", "source": "t"})
        s.set_setting("qa_memory", {"are you legally authorized to work in the united states": "No"})
        monkeypatch.setattr("jobai.answers.consent_authorized", lambda field, p: True)
        r = pipeline.run_apply(s, load_config(), submit=True, sleep=lambda x: None)
        j = s.get_job("a")
        assert r["submitted"] == 1 and j["status"] == "Applied" and not j.get("submit_claim")
        assert events(s, "apply_run_start") and events(s, "submit_claim", "a")[0]["ok"] is True
    finally:
        srv.shutdown()
