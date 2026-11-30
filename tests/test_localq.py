from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from jobai import cli, linkedin, localq
from jobai.applier import Result
from jobai.config import load_config
from jobai.localq import BLOCKED, NEEDS_SESSION, READY
from jobai.store import SqliteStore

TODAY = date(2026, 11, 17)


@pytest.fixture
def store(tmp_path):
    return SqliteStore(str(tmp_path / "t.db"))


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBAI_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("JOBAI_BUCKET", raising=False)
    return load_config()


@pytest.fixture
def auth(tmp_path, monkeypatch):
    d = tmp_path / "auth"
    d.mkdir()
    monkeypatch.setenv("JOBAI_AUTH_DIR", str(d))
    return d


@pytest.fixture(autouse=True)
def no_linkedin_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(linkedin, "PROFILE_DIR", tmp_path / "no-linkedin-profile")


def make(store, tmp_path, jid, company=None, title="Software Engineer", ats="workday", status="Manual", match=80, fit=80, age=5, **kw):
    company = company or f"Co{jid}"
    pdf = tmp_path / f"{jid}.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")
    job = {"id": jid, "company": company, "title": title, "ats": ats, "status": status, "match": match, "fit": {"total": fit},
           "url": f"https://{company.lower()}.wd5.myworkdayjobs.com/en-US/careers/job/{jid}",
           "posted": (TODAY - timedelta(days=age)).isoformat(), "resume_pdf": str(pdf), "attempts": 0, **kw}
    store.put_job(job)
    return job


def by_id(rows):
    return {r["id"]: r for r in rows}


def session_for(auth, job):
    host = job["url"].split("/")[2]
    (auth / f"{host}.json").write_text("{}", encoding="utf-8")


# --- ranking --------------------------------------------------------------------------------------------------------------------
def test_groups_rank_linkedin_then_recovered_then_other(store, cfg, tmp_path, auth):
    make(store, tmp_path, "other-hi", fit=99, match=99)
    make(store, tmp_path, "rec-lo", fit=70, match=70, jd_source="workday-api", eligibility_preview={"ok": True})
    make(store, tmp_path, "li-lo", ats="linkedin", fit=50, match=60, linkedin_managed=True, url="https://www.linkedin.com/jobs/view/1")
    make(store, tmp_path, "rec-hi", fit=90, match=90, jd_source="workday-api", eligibility_preview={"ok": True})
    rows = localq.build(store, cfg, TODAY)
    assert [r["id"] for r in rows] == ["li-lo", "rec-hi", "rec-lo", "other-hi"]
    assert [r["group"] for r in rows] == ["linkedin", "recovered", "recovered", "other"]
    assert rows == sorted(rows, key=lambda r: -r["priority"])
    assert set(rows[0]) >= {"id", "company", "title", "ats", "host", "group", "priority", "readiness", "blocker", "next_action", "match", "fit_total"}


def test_recovered_group_needs_match_65_and_jd_source(store, cfg, tmp_path):
    make(store, tmp_path, "a", match=64, jd_source="x", eligibility_preview={"ok": True})
    make(store, tmp_path, "b", match=90, eligibility_preview={"ok": True})                       # no jd_source
    make(store, tmp_path, "c", match=65, jd_source="x", eligibility_preview={"ok": True})
    g = {r["id"]: r["group"] for r in localq.build(store, cfg, TODAY)}
    assert g == {"a": "other", "b": "other", "c": "recovered"}


def test_within_group_fit_then_match_then_freshness(store, cfg, tmp_path):
    make(store, tmp_path, "f1", fit=80, match=70, age=9)
    make(store, tmp_path, "f2", fit=80, match=70, age=2)
    make(store, tmp_path, "f3", fit=80, match=75, age=30)
    make(store, tmp_path, "f4", fit=85, match=60, age=50)
    assert [r["id"] for r in localq.build(store, cfg, TODAY)] == ["f4", "f3", "f2", "f1"]


def test_only_manual_and_linkedin_resume_ready_are_listed(store, cfg, tmp_path):
    make(store, tmp_path, "m")
    make(store, tmp_path, "li", ats="linkedin", status="Resume Ready", linkedin_managed=True, url="https://www.linkedin.com/jobs/view/2")
    make(store, tmp_path, "rr", status="Resume Ready")                                          # not LinkedIn: cloud owns it
    make(store, tmp_path, "ap", status="Applied")
    assert {r["id"] for r in localq.build(store, cfg, TODAY)} == {"m", "li"}


# --- blockers -------------------------------------------------------------------------------------------------------------------
def test_blocked_when_preview_says_ineligible(store, cfg, tmp_path):
    make(store, tmp_path, "x", eligibility_preview={"ok": False, "reasons": ["requires US citizenship"]})
    r = by_id(localq.build(store, cfg, TODAY))["x"]
    assert r["readiness"] == BLOCKED and r["blocker"] == "INELIGIBLE" and "citizenship" in r["next_action"]


@pytest.mark.parametrize("status,extra", [("Applied", {}), ("Held", {"last_code": "SUBMIT_UNCONFIRMED"}),
                                          ("Held", {"hold": {"code": "QA_BLOCKED"}})])
def test_blocked_when_same_company_and_title_already_sent_or_unconfirmed(store, cfg, tmp_path, status, extra):
    make(store, tmp_path, "old", company="Acme", title="Software Engineer I", status=status, **extra)
    make(store, tmp_path, "new", company="Acme Inc.", title="Software Engineer")
    r = by_id(localq.build(store, cfg, TODAY))["new"]
    assert r["readiness"] == BLOCKED and r["blocker"] == "DUPLICATE" and "old" in r["next_action"]


def test_held_for_another_reason_is_not_a_duplicate(store, cfg, tmp_path):
    make(store, tmp_path, "old", company="Acme", status="Held", last_code="AUTH_REQUIRED")
    make(store, tmp_path, "new", company="Acme")
    assert by_id(localq.build(store, cfg, TODAY))["new"]["blocker"] != "DUPLICATE"


def test_blocked_inside_company_cooldown(store, cfg, tmp_path):
    now = datetime(2026, 11, 10, tzinfo=timezone.utc).isoformat()
    make(store, tmp_path, "a1", company="Acme", title="Data Engineer", status="Applied", applied_at=now)
    make(store, tmp_path, "a2", company="Acme", title="Backend Engineer", status="Applied", applied_at=now)
    make(store, tmp_path, "new", company="Acme", title="Platform Engineer")
    r = by_id(localq.build(store, cfg, TODAY))["new"]
    assert r["readiness"] == BLOCKED and r["blocker"] == "COOLDOWN"


def test_old_applications_do_not_trigger_cooldown(store, cfg, tmp_path):
    old = datetime(2026, 8, 1, tzinfo=timezone.utc).isoformat()
    make(store, tmp_path, "a1", company="Acme", title="Data Engineer", status="Applied", applied_at=old)
    make(store, tmp_path, "a2", company="Acme", title="Backend Engineer", status="Applied", applied_at=old)
    make(store, tmp_path, "new", company="Acme", title="Platform Engineer")
    assert by_id(localq.build(store, cfg, TODAY))["new"]["blocker"] == ""


def test_blocked_when_posting_older_than_60_days(store, cfg, tmp_path):
    make(store, tmp_path, "old", age=61)
    make(store, tmp_path, "edge", age=60)
    make(store, tmp_path, "undated", posted=None)
    r = by_id(localq.build(store, cfg, TODAY))
    assert r["old"]["blocker"] == "STALE" and r["old"]["readiness"] == BLOCKED
    assert r["edge"]["blocker"] == "" and r["undated"]["blocker"] == ""


def test_blocked_rows_sink_below_actionable_rows(store, cfg, tmp_path, auth):
    make(store, tmp_path, "bad", fit=100, match=100, age=70, jd_source="x", eligibility_preview={"ok": True})
    j = make(store, tmp_path, "good", fit=10, match=10)
    session_for(auth, j)
    assert [r["id"] for r in localq.build(store, cfg, TODAY)] == ["good", "bad"]


# --- sessions -------------------------------------------------------------------------------------------------------------------
def test_account_site_needs_session_until_storage_state_exists(store, cfg, tmp_path, auth):
    j = make(store, tmp_path, "w")
    r = by_id(localq.build(store, cfg, TODAY))["w"]
    assert r["readiness"] == NEEDS_SESSION and "scripts/auth_login.py" in r["next_action"] and j["url"] in r["next_action"]
    assert "local-prepare --ids=w" in r["next_action"]
    session_for(auth, j)
    assert by_id(localq.build(store, cfg, TODAY))["w"]["readiness"] == READY


def test_missing_auth_dir_env_means_needs_session(store, cfg, tmp_path, monkeypatch):
    monkeypatch.delenv("JOBAI_AUTH_DIR", raising=False)
    make(store, tmp_path, "w")
    r = by_id(localq.build(store, cfg, TODAY))["w"]
    assert r["readiness"] == NEEDS_SESSION and "JOBAI_AUTH_DIR" in r["next_action"]


def test_session_file_is_per_host(store, cfg, tmp_path, auth):
    a = make(store, tmp_path, "a", company="Alpha")
    make(store, tmp_path, "b", company="Beta")
    session_for(auth, a)
    r = by_id(localq.build(store, cfg, TODAY))
    assert r["a"]["readiness"] == READY and r["b"]["readiness"] == NEEDS_SESSION


def test_plain_site_without_login_wall_is_ready_without_a_session(store, cfg, tmp_path, auth):
    make(store, tmp_path, "g", ats="greenhouse", url="https://boards.greenhouse.io/acme/jobs/1234567")
    assert by_id(localq.build(store, cfg, TODAY))["g"]["readiness"] == READY


def test_linkedin_needs_login_profile(store, cfg, tmp_path, monkeypatch):
    make(store, tmp_path, "li", ats="linkedin", linkedin_managed=True, url="https://www.linkedin.com/jobs/view/3")
    r = by_id(localq.build(store, cfg, TODAY))["li"]
    assert r["readiness"] == NEEDS_SESSION and "linkedin-login" in r["next_action"]
    prof = tmp_path / "profile"
    (prof / "Default").mkdir(parents=True)
    monkeypatch.setattr(linkedin, "PROFILE_DIR", prof)
    assert by_id(localq.build(store, cfg, TODAY))["li"]["readiness"] == READY


# --- prepare --------------------------------------------------------------------------------------------------------------------
class Engine:
    def __init__(self, outcome="dry_run_ok"):
        self.calls, self.outcome = [], outcome

    def __call__(self, items, profile, submit=False, headless=False):
        self.calls.append({"ids": [i["id"] for i in items], "submit": submit, "headless": headless, "urls": [i["url"] for i in items],
                           "has_qa": all(callable(i.get("qa_fn")) for i in items)})
        return [(it, Result(self.outcome, "filled; not submitted (dry run)", 14, ["Q1", "Q2", "Q3", "Q4", "Q5", "Q6"], "/tmp/s.png",
                            diag={"qa_verdict": "REVIEW", "qa_reasons": ["a", "b", "c", "d"]})) for it in items]


def test_prepare_refuses_anything_not_ready_and_never_calls_the_engine(store, cfg, tmp_path, auth):
    make(store, tmp_path, "nosess")
    make(store, tmp_path, "stale", age=90)
    make(store, tmp_path, "done", status="Applied")
    eng = Engine()
    out = localq.prepare(store, cfg, ["nosess", "stale", "done", "ghost"], apply_fn=eng)
    assert eng.calls == [] and out["prepared"] == [] and out["submit"] is False
    why = {r["id"]: r["reason"] for r in out["refused"]}
    assert set(why) == {"nosess", "stale", "done", "ghost"}
    assert why["nosess"].startswith("NEEDS_SESSION") and why["stale"].startswith("BLOCKED (STALE)") and "not in the local queue" in why["done"]
    assert "local_prep" not in store.get_job("nosess")


def test_prepare_records_local_prep_and_leaves_status_and_attempts(store, cfg, tmp_path, auth):
    j = make(store, tmp_path, "w", attempts=1, last_reason="login or account creation required")
    session_for(auth, j)
    make(store, tmp_path, "blocked", age=99)
    eng = Engine()
    out = localq.prepare(store, cfg, ["w", "blocked"], headless=True, apply_fn=eng)
    assert eng.calls == [{"ids": ["w"], "submit": False, "headless": True, "urls": [j["url"]], "has_qa": True}]
    assert [r["id"] for r in out["refused"]] == ["blocked"]
    after = store.get_job("w")
    assert after["status"] == "Manual" and after["attempts"] == 1 and after["last_reason"] == j["last_reason"]
    lp = after["local_prep"]
    assert lp["outcome"] == "dry_run_ok" and lp["filled"] == 14 and lp["qa_verdict"] == "REVIEW" and lp["screenshot"] == "/tmp/s.png"
    assert lp["qa_reasons"] == ["a", "b", "c"] and lp["unanswered"] == ["Q1", "Q2", "Q3", "Q4", "Q5"] and lp["at"]
    assert store.get_job("blocked").get("local_prep") is None


def test_prepare_has_no_submit_path(store, cfg, tmp_path, auth):
    import inspect
    assert "submit" not in inspect.signature(localq.prepare).parameters
    with pytest.raises(ValueError):
        localq.default_engine([], {}, submit=True)
    j = make(store, tmp_path, "w")
    session_for(auth, j)
    eng = Engine()
    localq.prepare(store, cfg, ["w"], apply_fn=eng)
    assert all(c["submit"] is False for c in eng.calls)


def test_prepare_survives_engine_crash_without_touching_the_job(store, cfg, tmp_path, auth):
    j = make(store, tmp_path, "w")
    session_for(auth, j)

    def boom(items, profile, submit=False, headless=False):
        raise RuntimeError("browser died")
    out = localq.prepare(store, cfg, ["w"], apply_fn=boom)
    assert out["prepared"] == [] and "engine error" in out["refused"][0]["reason"]
    assert store.get_job("w")["status"] == "Manual" and "local_prep" not in store.get_job("w")


def test_prepare_refuses_when_no_resume_file(store, cfg, tmp_path, auth):
    j = make(store, tmp_path, "w", resume_pdf=str(tmp_path / "missing.pdf"))
    session_for(auth, j)
    eng = Engine()
    out = localq.prepare(store, cfg, ["w"], apply_fn=eng, make_resume=lambda j, c: {"ok": False, "problems": ["no page fit"]})
    assert eng.calls == [] and "resume" in out["refused"][0]["reason"]


# --- CLI ------------------------------------------------------------------------------------------------------------------------
def test_cli_queue_is_read_only_and_prints_json_and_table(store, cfg, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "t.db"))
    make(store, tmp_path, "w")
    before = json.dumps(store.get_job("w"), sort_keys=True)
    assert cli.main(["x", "local-queue", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["counts"]["total"] == 1 and data["queue"][0]["id"] == "w"
    assert cli.main(["x", "local-queue"]) == 0
    assert "local queue: 1 jobs" in capsys.readouterr().out
    assert json.dumps(store.get_job("w"), sort_keys=True) == before


def test_cli_prepare_has_no_submit_option(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "t.db"))
    assert cli.main(["x", "local-prepare", "--ids=a", "--" + "submit"]) == 2
    assert "unknown option" in capsys.readouterr().out
    assert cli.main(["x", "local-prepare", "--ids=ghost"]) == 0
    assert json.loads(capsys.readouterr().out)["refused"][0]["id"] == "ghost"


def test_uncertain_submission_and_bot_check_jobs_are_never_ready(store, tmp_path, cfg, auth):
    make(store, tmp_path, "u1", status="Manual", last_reason="submit clicked but no confirmation seen; check manually")
    make(store, tmp_path, "b1", status="Manual", last_code="BOT_PROTECTION")
    make(store, tmp_path, "c1", status="Manual", last_reason="captcha challenge after submit")
    rows = by_id(localq.build(store, cfg, TODAY))
    assert rows["u1"]["readiness"] == BLOCKED and rows["u1"]["blocker"] == "UNCERTAIN_SUBMISSION"
    assert rows["b1"]["blocker"] == "BOT_CHECK"
    # a CAPTCHA that appeared AFTER Submit means the application may exist: never "apply by hand", which could send it twice (owner decision 2026-11-23)
    assert rows["c1"]["blocker"] == "UNCERTAIN_SUBMISSION" and "apply by hand" not in rows["c1"]["next_action"].lower()


def test_recovered_eligible_jobs_join_the_queue_without_changing_their_status(store, tmp_path, cfg, auth):
    job = make(store, tmp_path, "r1", status="Not applied", ats="oracle", match=85, jd_source={"endpoint": "x"},
               eligibility_preview={"ok": True, "reasons": []})
    make(store, tmp_path, "r2", status="Not applied", ats="oracle", match=85, jd_source={"endpoint": "x"}, eligibility_preview={"ok": False, "reasons": ["blocked: 'security clearance'"]})
    make(store, tmp_path, "r3", status="Not applied", ats="oracle", match=40, jd_source={"endpoint": "x"}, eligibility_preview={"ok": True, "reasons": []})
    rows = by_id(localq.build(store, cfg, TODAY))
    assert rows["r1"]["group"] == "recovered" and "r2" not in rows and "r3" not in rows
    assert store.get_job("r1")["status"] == "Not applied"
    session_for(auth, job)
    assert by_id(localq.build(store, cfg, TODAY))["r1"]["readiness"] == READY


def test_prepare_tailors_a_missing_resume_locally_and_still_never_submits(store, tmp_path, cfg, auth):
    job = make(store, tmp_path, "r9", status="Not applied", ats="oracle", match=85, jd_source={"endpoint": "x"}, eligibility_preview={"ok": True, "reasons": []})
    store.put_job({**job, "resume_pdf": None})
    session_for(auth, job)
    pdf = tmp_path / "tailored.pdf"; pdf.write_bytes(b"%PDF-1.4 t")
    seen = {}

    def engine(items, prof, submit=False, headless=False):
        seen["submit"], seen["resume"] = submit, items[0]["resume"]
        return [(items[0], Result("dry_run_ok", "filled; not submitted (dry run)", 12, []))]
    out = localq.prepare(store, cfg, ["r9"], apply_fn=engine, make_resume=lambda j, c: {"ok": True, "pdf": str(pdf), "tex": "", "coverage": 90, "edits": {}, "problems": []})
    assert out["prepared"] and seen == {"submit": False, "resume": str(pdf)}
    assert store.get_job("r9")["status"] == "Not applied" and store.get_job("r9")["local_prep"]["outcome"] == "dry_run_ok"


# --- owner decision 2026-11-23: Greenhouse jobs still "Not applied" that the pipeline's own picker would choose join the queue ---------------------------------------------
def gh_job(store, jid, company, **kw):
    from tests.test_apply_safety import open_job
    j = {**open_job(jid, company=company), **kw}
    store.put_job(j)
    return j


def test_a_picked_greenhouse_job_joins_the_queue_without_changing_its_status(store, cfg):
    gh_job(store, "g1", "Acme")
    rows = by_id(localq.build(store, cfg, date.today()))
    assert rows["g1"]["group"] == "greenhouse" and rows["g1"]["readiness"] == READY and "local-prepare --ids=g1" in rows["g1"]["next_action"]
    assert store.get_job("g1")["status"] == "Not applied"


def test_greenhouse_path_keeps_every_existing_gate(store, cfg):
    gh_job(store, "ok", "Acme")
    gh_job(store, "low", "Beta", match=40)                                            # under the match floor
    gh_job(store, "inel", "Gamma", eligibility_preview={"ok": False, "reasons": ["blocked: 'security clearance'"]})
    gh_job(store, "lever", "Delta", ats="lever")                                      # not Greenhouse
    gh_job(store, "twin", "Acme", title="Platform Engineer", id2="x")                 # re-listing of a sent role
    store.put_job({**gh_job(store, "sent", "Acme", title="Platform Engineer"), "status": "Applied", "applied_at": datetime.now(timezone.utc).isoformat(), "confirmed_at": "2026-11-20T00:00:00+00:00"})
    rows = by_id(localq.build(store, cfg, date.today()))
    assert "low" not in rows and "inel" not in rows and "lever" not in rows
    assert rows.get("twin", {}).get("readiness", BLOCKED) == BLOCKED                   # a duplicate is never READY


def test_prepare_accepts_a_greenhouse_job_and_never_submits_or_changes_status(store, tmp_path, cfg):
    gh_job(store, "g9", "Acme")
    pdf = tmp_path / "t.pdf"; pdf.write_bytes(b"%PDF-1.4 t")
    seen = {}

    def engine(items, prof, submit=False, headless=False):
        seen["submit"] = submit
        return [(items[0], Result("dry_run_ok", "filled; not submitted (dry run)", 12, []))]
    out = localq.prepare(store, cfg, ["g9"], apply_fn=engine, make_resume=lambda j, c: {"ok": True, "pdf": str(pdf), "tex": "", "coverage": 90, "edits": {}, "problems": []})
    assert out["prepared"] and not out["refused"] and seen["submit"] is False
    j = store.get_job("g9")
    assert j["status"] == "Not applied" and j["attempts"] == 0 and j["local_prep"]["outcome"] == "dry_run_ok"


def test_a_greenhouse_job_the_picker_would_not_choose_is_refused(store, cfg):
    gh_job(store, "g8", "Acme", status="Skipped")
    out = localq.prepare(store, cfg, ["g8"], apply_fn=lambda *a, **k: [])
    assert out["refused"] and not out["prepared"]


def test_field_diagnostics_keep_how_each_field_was_handled_but_never_the_answers():
    from jobai.localq import field_diagnostics
    rows = [{"question": "Email*", "type": "text", "required": True, "answer": "alex@example.com", "source": "email", "status": "filled", "pass": 0, "key": "k3"},
            {"question": "Gender", "type": "combobox", "required": False, "answer": "Male", "source": "owner-approved-self-id", "status": "filled", "pass": 0, "key": "k9", "readback": "exact"},
            {"question": "Will you require sponsorship?*", "type": "combobox", "required": True, "answer": "Yes", "source": "immigration-engine", "status": "filled", "pass": 0, "key": "k5"},
            {"question": "How does this position fit your goals?*", "type": "textarea", "required": True, "answer": "My approved essay text.", "source": "owner-approved-essay", "status": "filled", "pass": 0, "key": "k7"},
            {"question": "Please identify your race", "type": "combobox", "required": False, "answer": "", "source": "none", "status": "skipped", "pass": 2, "key": "k12"},
            {"question": "Resume/CV", "type": "file", "required": True, "answer": "(tailored resume PDF uploaded)", "source": "resume", "status": "filled", "file_sha256": "ab" * 32, "file_name": "Alex Example - X.pdf", "key": "k4", "pass": 0}]
    d = field_diagnostics(rows)
    blob = repr(d)
    for secret in ("alex@example", "Male", "My approved essay", "Alex Example - X.pdf"):
        assert secret not in blob, secret
    assert all("answer" not in r and "answer_len" not in r for r in d)
    by = {r["question"][:6]: r for r in d}
    assert by["Gender"]["readback"] == "exact" and by["Gender"]["answered"] is True and "answer_sha12" not in by["Gender"]
    assert "answer_sha12" not in by["Will y"] and len(by["How do"]["answer_sha12"]) == 12           # only the approved essay is fingerprinted
    assert by["Please"]["status"] == "skipped" and by["Please"]["pass"] == 2 and by["Resume"]["file_sha12"] == "ab" * 6


# --- 2026-11-25 live run: the resume gate blocked with "the posting text changed" because local-prepare dropped the resume's build stamp --------
def test_prepare_hands_the_resume_build_stamp_to_the_pre_submission_check(store, tmp_path, cfg, auth, monkeypatch):
    import hashlib

    from jobai import pipeline, resume_gate
    from jobai.resume import detect_track
    job = make(store, tmp_path, "r9", status="Not applied", ats="oracle", match=85, jd_source={"endpoint": "x"}, eligibility_preview={"ok": True, "reasons": []})
    store.put_job({**job, "resume_pdf": None})
    session_for(auth, job)
    pdf = tmp_path / "tailored.pdf"; pdf.write_bytes(b"%PDF-1.4 t")
    j = store.get_job("r9")
    stamp = {"job_id": "r9", "jd_sha": hashlib.sha256(f"{j.get('title', '')}\n{j.get('description', '')}".encode()).hexdigest()[:12],
             "track": detect_track(j.get("title", ""), j.get("description", "")), "pdf_sha256": "x"}
    seen = []
    monkeypatch.setattr(pipeline, "make_qa", lambda store_, job_, prof, resume: seen.append(resume) or (lambda page, rows: {"verdict": "PASS"}))
    engine = lambda items, prof, submit=False, headless=False: [(items[0], Result("dry_run_ok", "filled; not submitted (dry run)", 12, []))]   # noqa: E731
    localq.prepare(store, cfg, ["r9"], apply_fn=engine, make_resume=lambda j_, c: {"ok": True, "pdf": str(pdf), "tex": "", "coverage": 90, "edits": {}, "problems": [], "version": stamp})
    assert seen and seen[0]["version"] == stamp                                    # locally tailored: its own stamp
    job_check = next(c for c in resume_gate.verify(j, {"pdf": str(pdf), "version": stamp}, cfg) if c["name"] == "job")
    assert job_check["ok"], job_check                                              # same job, same posting text, same track: no false "posting changed"

    store.put_job({**store.get_job("r9"), "resume_pdf": str(pdf), "resume_version": stamp})          # a resume already built and stamped by the pipeline
    seen.clear()
    localq.prepare(store, cfg, ["r9"], apply_fn=engine)
    assert seen and seen[0]["version"] == stamp


def test_a_possible_repost_is_blocked_for_the_owner_to_decide_and_approval_lifts_only_that(store, cfg, tmp_path):
    from jobai import repost
    sent_at = datetime(2026, 11, 16, 12, tzinfo=timezone.utc).isoformat()
    wd = "https://acme.wd5.myworkdayjobs.com/en-US/careers/job/Austin-TX/Software-Engineer_R-{}"
    make(store, tmp_path, "old", company="Acme", status="Applied", applied_at=sent_at, url=wd.format(11111))
    make(store, tmp_path, "new", company="Acme", url=wd.format(22222))
    r = by_id(localq.build(store, cfg, TODAY))["new"]
    assert r["readiness"] == BLOCKED and r["blocker"] == "POSSIBLE_REPOST"
    assert "repost-approve --id=new --anchor=old" in r["next_action"] and "Your decision" in r["next_action"]
    assert store.get_job("new")["status"] == "Manual"                                    # build is a pure read
    repost.approve_repost(store, "new", by="owner, in chat", anchors=["old"])
    assert by_id(localq.build(store, cfg, TODAY))["new"]["blocker"] not in ("POSSIBLE_REPOST", "DUPLICATE")
    make(store, tmp_path, "same", company="Acme", url=wd.format(11111), repost_cleared={"anchors": ["old"]})     # same requisition id
    assert by_id(localq.build(store, cfg, TODAY))["same"]["blocker"] == "DUPLICATE"
