from datetime import date

import pytest

import fake_ats
from jobai import budget
from jobai.config import load_config
from jobai.pipeline import LLM_VERSION, applied_today, run_apply
from jobai.store import SqliteStore
from tests.devdata import needs_evidence_folder    # skipped without the evidence folder (JOBAI_REF_DIR)
from tests.tooling import needs_resume_tools    # skipped without tectonic and poppler

JD = "Build backend services with Python, FastAPI, PostgreSQL, Docker, REST APIs and Git. New grad welcome."



@pytest.fixture(autouse=True)
def _owner_authorized_the_fixture_consents(monkeypatch, request):
    """These fixtures carry consent boxes. Production has no global switch, so the tests state the owner's per-wording authorization explicitly."""
    if "consent" in request.node.name and "authorized" not in request.node.name and "explicit" not in request.node.name:
        return                                   # the consent-safety tests exercise the real, strict function
    from jobai import answers
    monkeypatch.setattr(answers, "consent_authorized", lambda field, p: True)

@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DAILY_CAP", "2")
    monkeypatch.setenv("JOBAI_DATA_DIR", str(tmp_path))
    srv, base = fake_ats.serve()
    st = SqliteStore(str(tmp_path / "t.sqlite"))
    st.set_setting("qa_memory", {"are you legally authorized to work in the united states": "No"})     # F-1, no CPT/OPT: never auto-answered, the owner's confirmed answer

    def add(i, path, match):
        st.put_job({"id": i, "company": f"Co{i}", "title": "Software Engineer, New Grad", "description": JD, "ats": "greenhouse",
                    "has_jd": True, "match": match, "sponsorship": "silent", "posted": date.today().isoformat(),
                    "url": base + path + f"?co=Co{i}", "apply_url": base + path + f"?co=Co{i}", "status": "Not applied", "attempts": 0,
                    "matched": [], "missing": [], "type": "New Grad", "source": "t"})
    add("a", "/", 95); add("b", "/unknown", 94); add("c", "/", 93); add("d", "/", 92)
    yield load_config(), st
    srv.shutdown()


@needs_resume_tools
@needs_evidence_folder
def test_cap_held_and_pause_budget(env):
    cfg, st = env
    r = run_apply(st, cfg, submit=True, sleep=lambda s: None)
    assert r["attempted"] == 2 and r["submitted"] == 1 and r["held"] == 1, r        # cap=2: a (applied), b (a required question nobody can safely answer: held)
    assert st.get_job("a")["status"] == "Applied" and st.get_job("a")["mode"] == "auto"
    assert st.get_job("b")["status"] == "Held" and st.get_job("b")["unanswered"]
    assert st.get_job("a")["resume_pdf"].endswith(".pdf") and st.get_job("a")["ats_coverage"] >= 60
    assert applied_today(st) == 1

    from jobai.store import update_job
    update_job(st, "b", llm_retried=LLM_VERSION)                                           # b already had its one LLM retry
    r = run_apply(st, cfg, submit=True, sleep=lambda s: None)                       # room for exactly 1 more
    assert r["attempted"] == 1 and st.get_job("c")["status"] == "Applied"

    r = run_apply(st, cfg, submit=True, sleep=lambda s: None)
    assert r["attempted"] == 0 and "daily cap" in r["skipped_reason"]


def test_pause_stops_everything(env):
    cfg, st = env
    st.set_setting("paused", True)
    r = run_apply(st, cfg, submit=True, sleep=lambda s: None)
    assert r["attempted"] == 0 and r["skipped_reason"] == "paused"


def test_budget_stop_at_200_dollars(env):
    cfg, st = env
    assert budget.HARD_CAP == 200 and budget.TOTAL_CREDIT - budget.HARD_CAP == 100    # stops with $100 left
    budget.add_llm(st, 199.0)                                                        # x1.5 safety -> over cap
    assert budget.summary(st)["stopped"] and st.get_setting("paused") is True
    r = run_apply(st, cfg, submit=True, sleep=lambda s: None)
    assert r["attempted"] == 0
    assert not budget.can_spend(st)


@needs_resume_tools
def test_dry_run_never_submits(env):
    cfg, st = env
    fake_ats.SUBMISSIONS.clear()
    r = run_apply(st, cfg, submit=False, sleep=lambda s: None)
    assert fake_ats.SUBMISSIONS == [] and r["dry_run_ok"] >= 1
    assert st.get_job("a")["status"] == "Ready to Submit"


def test_gcp_budget_notifications_only_stop_at_the_limit(tmp_path):
    from jobai import budget
    from jobai.store import SqliteStore
    st = SqliteStore(str(tmp_path / "b.sqlite"))
    assert budget.from_gcp_notification(st, {"costAmount": 12.5, "budgetAmount": 200.0}) is False   # routine update
    assert st.get_setting("paused", False) is False
    assert budget.from_gcp_notification(st, {"costAmount": 200.0, "budgetAmount": 200.0}) is True    # real limit
    assert st.get_setting("paused") is True and budget.summary(st)["stopped"]


def test_requeue_only_unanswered_holds_and_only_once(env):
    from jobai.pipeline import requeue_unanswered
    from jobai.store import set_status
    cfg, st = env
    set_status(st, "a", "Held", last_reason="required fields with no safe answer")
    set_status(st, "b", "Held", last_reason="captcha present (needs a human)")
    assert requeue_unanswered(st, cfg) == 1
    assert st.get_job("a")["status"] == "Not applied" and st.get_job("b")["status"] == "Held"
    set_status(st, "a", "Held", last_reason="required fields with no safe answer")
    assert requeue_unanswered(st, cfg) == 0                 # already retried at this version: never loops


def test_an_emailed_code_hold_is_a_human_step_and_is_never_requeued(env):
    from jobai.pipeline import requeue_unanswered
    from jobai.store import set_status
    cfg, st = env
    set_status(st, "a", "Held", last_reason="email verification code required (a person must enter it)", last_code="EMAIL_CODE_REQUIRED")
    set_status(st, "b", "Held", last_reason="email verification code required", last_code="EMAIL_CODE_REQUIRED")      # older wording
    assert requeue_unanswered(st, cfg) == 0
    assert st.get_job("a")["status"] == "Held" and st.get_job("b")["status"] == "Held" and not st.get_job("a").get("fix_retried")


@needs_resume_tools
def test_the_cloud_apply_run_attaches_no_email_code_reader(env, monkeypatch):
    from jobai import pipeline
    cfg, st = env
    seen = []
    monkeypatch.setattr(pipeline, "apply_batch", lambda items, prof, submit, **kw: seen.extend(items) or iter(()))
    pipeline.run_apply(st, cfg, submit=True, sleep=lambda s: None)
    assert seen and all("code_fn" not in it for it in seen)
    assert not hasattr(__import__("jobai.gmail_sync", fromlist=["x"]), "fetch_security_code")


@needs_resume_tools
def test_council_runs_in_the_main_apply_path_and_blocks_bad_fits(env):
    """Regression: the council must veto BEFORE any form is touched, not only in the manual queue."""
    import fake_ats
    cfg, st = env
    from jobai.store import update_job
    # job 'a' now demands skills they lack: must be skipped by the council and never submitted
    update_job(st, "a", description="Requirements\n- Experience with Go, AWS, Kafka and Kubernetes in production\n- Must have Rust\nPython a plus.")
    fake_ats.SUBMISSIONS.clear()
    r = run_apply(st, cfg, submit=True, sleep=lambda s: None)
    a = st.get_job("a")
    assert a["status"] == "Skipped" and a.get("skip_reasons")            # vetoed before any form is touched (Capability agent or fit council)
    assert fake_ats.SUBMISSIONS == [] or all(b"Go, AWS" not in x for x in fake_ats.SUBMISSIONS)     # the vetoed job was never sent
    # a job the council approved carries its verdict, and the agent journal exists
    assert st.get_job("b")["fit"]["verdict"] == "apply"
    journal = [e for e in st.list_events(200) if e["kind"] == "agent"]
    assert any(e["agent"] == "Fit council" for e in journal) and any(e["agent"] == "Resume tailor" for e in journal)
    # (the Capability agent now vetoes a role with unmet hard requirements before the council is consulted, so no fit_skip event here)


def test_parallel_workers_take_disjoint_slices_and_split_the_cap(env, monkeypatch):
    from jobai.pipeline import pick_candidates
    cfg, st = env
    for i in range(12):                       # more jobs so every slice has some
        st.put_job({"id": f"{i:08x}{'0'*8}", "company": f"X{i}", "title": "Software Engineer, New Grad", "description": JD, "ats": "greenhouse",
                    "has_jd": True, "match": 80, "sponsorship": "silent", "posted": date.today().isoformat(), "url": f"http://x/{i}",
                    "apply_url": f"http://x/{i}", "status": "Not applied", "attempts": 0, "matched": [], "missing": [], "type": "New Grad", "source": "t"})
    seen = []
    for idx in range(3):
        monkeypatch.setenv("CLOUD_RUN_TASK_INDEX", str(idx)); monkeypatch.setenv("CLOUD_RUN_TASK_COUNT", "3")
        seen.append({j["id"] for j in pick_candidates(st, cfg, 50)})
    assert not (seen[0] & seen[1]) and not (seen[0] & seen[2]) and not (seen[1] & seen[2])     # nothing is picked twice
    assert sum(len(x) for x in seen) >= 12


@needs_resume_tools
def test_one_job_whose_preparation_crashes_does_not_stop_the_batch(env, monkeypatch):
    from jobai import pipeline
    cfg, st = env
    real = pipeline.review

    def flaky(job, r, bar):
        if job["id"] == "a":
            raise RuntimeError("council exploded")
        return real(job, r, bar)
    monkeypatch.setattr(pipeline, "review", flaky)
    r = run_apply(st, cfg, submit=False, sleep=lambda s: None)
    assert r["attempted"] >= 1                                           # the other jobs were still prepared and tried
    assert st.get_job("a")["status"] == "Not applied" and not st.get_job("a").get("applied_at")
    assert any(e["kind"] == "prep_failed" and e["job_id"] == "a" for e in st.list_events(200))


@needs_resume_tools
def test_a_storage_error_after_an_attempt_parks_the_job_as_uncertain_never_as_not_applied(env, monkeypatch):
    from jobai import pipeline
    cfg, st = env
    calls = {"n": 0}
    real_record = pipeline._record

    def broken(store, job, res, submitted_mode, cfg_=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("firestore unavailable")
        return real_record(store, job, res, submitted_mode, cfg_)
    monkeypatch.setattr(pipeline, "_record", broken)
    r = run_apply(st, cfg, submit=True, sleep=lambda s: None)
    first = [j for j in st.list_jobs() if j.get("last_code") == "SUBMIT_UNCONFIRMED" and "recording the outcome failed" in str(j.get("last_reason"))]
    assert len(first) == 1 and first[0]["status"] == "Held"             # parked, so no later run applies to it again
    assert r["attempted"] >= 2                                           # and the batch carried on


# --- possible reposts at apply time ------------------------------------------------------------------------------------------------------
@needs_resume_tools
def test_a_possible_repost_is_held_for_the_owner_never_applied_or_skipped(env, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from jobai import pipeline
    from jobai.store import update_job
    cfg, st = env
    a = st.get_job("a")
    url = a["url"].split("?")[0]
    st.put_job({**a, "id": "sent", "url": url + "?co=Coa&gh_jid=111", "apply_url": url + "?co=Coa&gh_jid=111", "status": "Applied",
                "applied_at": (datetime.now(timezone.utc) - timedelta(hours=1, minutes=42)).isoformat(), "confirmation": {"kind": "confirmation_page"}})
    update_job(st, "a", url=url + "?co=Coa&gh_jid=222", apply_url=url + "?co=Coa&gh_jid=222")
    seen = []
    monkeypatch.setattr(pipeline, "apply_batch", lambda items, prof, submit, **kw: seen.extend(items) or iter(()))
    r = run_apply(st, cfg, submit=True, sleep=lambda s: None)
    got = st.get_job("a")
    assert got["status"] == "Held" and got["last_code"] == "POSSIBLE_REPOST" and got["hold"]["code"] == "POSSIBLE_REPOST"
    assert got["repost_of"] == "sent" and "possible repost" in got["last_reason"] and r["possible_reposts"] == 1
    assert "a" not in {it["id"] for it in seen} and st.get_job("sent")["status"] == "Applied"
    # the owner presses Approve on the dashboard (approved flag + owner_approved event): the next run puts it back in the pool and applies
    update_job(st, "a", approved=True)
    st.add_event("a", "owner_approved", by="dashboard", status="Held", hold_code="POSSIBLE_REPOST")
    seen.clear()
    r = run_apply(st, cfg, submit=True, sleep=lambda s: None)
    assert r["reposts_released"] == 1 and "a" in {it["id"] for it in seen}
    assert st.get_job("a")["repost_cleared"]["anchors"] == ["sent"]


# --- cover letters follow the writing policy ---------------------------------------------------------------------------------------------
def _capture(monkeypatch):
    from jobai import coverletter, pipeline
    seen, drafted = [], []
    monkeypatch.setattr(pipeline, "apply_batch", lambda items, prof, submit, **kw: seen.extend(items) or iter(()))
    monkeypatch.setattr(coverletter, "draft", lambda store, cfg, job, edits: drafted.append(job["id"]) or coverletter.fallback_text(job, edits))
    return seen, drafted


@needs_resume_tools
def test_no_generated_cover_letter_is_attached_without_an_approved_policy(env, monkeypatch):
    cfg, st = env
    seen, drafted = _capture(monkeypatch)
    run_apply(st, cfg, submit=False, sleep=lambda s: None)
    assert seen and all(it["cover"] is None for it in seen)
    assert drafted == []                                                     # not even drafted: no model call is spent on it
    assert st.get_job(seen[0]["id"])["cover_withheld"] == "no writing policy approved by the owner"


@needs_resume_tools
def test_a_cover_letter_is_attached_only_when_the_policy_sets_it_to_auto_and_the_text_fits(env, monkeypatch, tmp_path):
    from jobai import coverletter, writing_policy
    cfg, st = env
    seen, drafted = _capture(monkeypatch)
    fake = tmp_path / "letter.pdf"; fake.write_bytes(b"%PDF-1.4 letter")
    monkeypatch.setattr(coverletter, "_pdf", lambda cfg_, job, body, workdir=None: str(fake), raising=False)
    writing_policy.approve(st, {"routine_textarea": "auto"}, 200, by="owner, in a test")              # approved, but cover_letter stays hold
    run_apply(st, cfg, submit=False, sleep=lambda s: None)
    assert all(it["cover"] is None for it in seen) and drafted == []
    assert st.get_job(seen[0]["id"])["cover_withheld"] == "the writing policy holds cover_letter"
    writing_policy.approve(st, {"cover_letter": "auto"}, 20, by="owner, in a test")                    # auto, but the letter is longer than allowed
    seen.clear(); drafted.clear()
    run_apply(st, cfg, submit=False, sleep=lambda s: None)
    assert seen and all(it["cover"] is None for it in seen) and drafted
    assert "over the policy limit" in st.get_job(seen[0]["id"])["cover_withheld"]
    writing_policy.approve(st, {"cover_letter": "auto"}, 400, by="owner, in a test")
    seen.clear()
    run_apply(st, cfg, submit=False, sleep=lambda s: None)
    assert seen and all(it["cover"] == str(fake) for it in seen)
    assert st.get_job(seen[0]["id"])["cover_withheld"] is None


def test_a_form_that_requires_a_cover_letter_is_held_with_the_writing_policy_reason(env):
    from jobai import formdiag as fd
    from jobai.applier import Result
    from jobai.pipeline import _record, requeue_unanswered
    from jobai import writing_policy
    cfg, st = env
    j = {**st.get_job("a"), "cover_withheld": "no writing policy approved by the owner"}
    res = Result("held", "required fields with no safe answer", 9, ["Cover Letter *"], code=fd.MISSING_REQUIRED_ANSWER, missing=["Cover Letter *"])
    _record(st, j, res, True, None)
    got = st.get_job("a")
    assert got["status"] == "Held" and got["last_code"] == fd.WRITING_POLICY and got["hold"]["code"] == fd.WRITING_POLICY
    assert got["last_reason"].startswith("writing_policy: a required cover letter was not attached (no writing policy approved by the owner)")
    assert not got.get("applied_at")
    assert requeue_unanswered(st, cfg) == 0 and st.get_job("a")["status"] == "Held"       # nothing changes until the owner allows a letter
    writing_policy.approve(st, {"cover_letter": "auto"}, 300, by="owner, in a test")
    assert requeue_unanswered(st, cfg) == 1 and st.get_job("a")["status"] == "Not applied"
    assert requeue_unanswered(st, cfg) == 0                                                  # one more try only
    # a missing question that is not the cover letter keeps its own code
    _record(st, {**st.get_job("b"), "cover_withheld": "no writing policy approved by the owner"},
            Result("held", "required fields with no safe answer", 9, ["Pet name *"], code=fd.MISSING_REQUIRED_ANSWER, missing=["Pet name *"]), True, None)
    assert st.get_job("b")["last_code"] == fd.MISSING_REQUIRED_ANSWER
