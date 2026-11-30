"""LinkedIn safety and concurrency, end to end on the LinkedIn path (linkedin_run.apply_linkedin).

Most tests drive the REAL Easy Apply engine (linkedin.easy_apply, headless Chromium) against the offline fake site in tests/fake_linkedin.py:
every item's URL is rewritten to the fake site before the engine sees it, so nothing ever reaches linkedin.com, and fake_linkedin.SUBMISSIONS
is the ground truth for "Submit was clicked". The run's real gates stay in place: the run lease, the per-job lifecycle.Claim (the last gate
before the click), the exclusions, the caps and the pilot. Only the QA verdict is fixed to PASS (so the claim, not QA, is what is tested) and the
LLM assist is off. Fictional applicant only."""
from __future__ import annotations

import dataclasses
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import fake_linkedin
from jobai import exclusions, lifecycle, linkedin, linkedin_run, pilot, pipeline_record, recovery, reconcile, runlease
from jobai.store import now_iso, set_status, update_job
from tests.test_linkedin import DAYTIME, P, li_store

CONFIRM = {"kind": "page", "phrase": "application sent", "url": "linkedin.com/jobs", "form_gone": True, "at": "2026-11-18T00:00:00Z"}


@pytest.fixture(autouse=True)
def _owner_authorized_the_fixture_consents(monkeypatch):
    """Same as tests/test_linkedin.py: the fake dialog carries a follow box; the owner's per-wording consent is stated explicitly."""
    from jobai import answers
    monkeypatch.setattr(answers, "consent_authorized", lambda field, p: True)
    monkeypatch.delenv("LINKEDIN_DAILY_CAP", raising=False)


@pytest.fixture(scope="module")
def site():
    srv, base = fake_linkedin.serve()
    yield base
    srv.shutdown()


@pytest.fixture(autouse=True)
def clean():
    fake_linkedin.SUBMISSIONS.clear(); fake_linkedin.HITS.clear()


def PASS(page, rows):
    return {"verdict": "PASS", "score": 100, "reasons": []}


def emit(kw, it, res):
    """What an engine stand-in does with one finished job: report it through on_result (as linkedin.easy_apply does), and list it."""
    if kw.get("on_result"):
        kw["on_result"](it, res)
    return [(it, res)]


def engine(site, tmp_path, kind="ok", before_claim=None, intercept=None):
    """The real Easy Apply engine pointed at the fake site. before_claim(item) runs when QA passes, i.e. right before the claim and the click
    (where the owner's mid-run change lands). Each finished job goes to the run's on_result; intercept(item, res), when given, is called instead
    (a process that dies there leaves the job exactly as the click left it, outcome unrecorded)."""
    calls = []

    def easy(items, prof, submit, daily_cap, headless, **kw):
        calls.append({"ids": [i["id"] for i in items], "submit": submit, "cap": daily_cap})
        fake = []
        for n, it in enumerate(items):
            def qa(page, rows, it=it):
                if before_claim:
                    before_claim(it)
                return PASS(page, rows)
            url = f"{site}/job?kind={kind}"
            assert "linkedin.com" not in url
            fake.append({**it, "url": url, "shot": str(tmp_path / f"shot{n}.png"), "assist": None, "qa_fn": qa})
        by_id = {i["id"]: i for i in items}
        report = intercept or kw.get("on_result")
        res = linkedin.easy_apply(fake, P, submit=submit, daily_cap=daily_cap, headless=True, profile_dir=tmp_path / "prof",
                                  state_path=tmp_path / "li_state.json", check_url=site + "/feed/", delay=(0, 0), sleep=lambda s: None, now=DAYTIME,
                                  on_result=(lambda f, r: report(by_id[f["id"]], r)) if report else None)
        return [(by_id[f["id"]], r) for f, r in res]
    easy.calls = calls
    return easy


def one_job_store(tmp_path):
    """tests/test_linkedin.li_store (two sourced LinkedIn jobs) narrowed to one, Acme & Sons, so every count below is about one job."""
    st, cfg, resume_fn = li_store(tmp_path)
    for j in st.list_jobs("Not applied"):
        if j.get("ats") == "linkedin" and j["company"] != "Acme & Sons":
            set_status(st, j["id"], "Skipped", skip_reasons=["test: one job only"])
    return st, cfg, resume_fn


def submit_cfg(cfg):
    return dataclasses.replace(cfg, auto_submit=True)


def the_job(st):
    [j] = [j for j in st.list_jobs() if j.get("ats") == "linkedin" and j["status"] in ("Not applied", "Resume Ready")]
    return j


def add_li_job(st, src, jid, company):
    st.put_job({**{k: v for k, v in src.items() if k not in ("submit_claim", "excluded_skip")}, "id": jid, "company": company, "status": "Not applied",
                "url": f"https://www.linkedin.com/jobs/view/{jid}", "linkedin_id": jid, "li_attempts": 0})


def kinds(st, kind):
    return [e for e in st.list_events(500) if e["kind"] == kind]


# ---------------------------------------------------------------- 1. one run at a time (shared run lease)

def test_a_second_run_linkedin_or_ats_applies_nothing_while_linkedin_holds_the_lease(site, tmp_path):
    from jobai import pipeline
    st, cfg, resume_fn = one_job_store(tmp_path)
    cfg = submit_cfg(cfg)
    seen = {}

    def during(it):                                            # the first run is on the Submit step: two other runs start now
        seen["holder"] = st.get_setting(runlease.KEY)["holder"]
        seen["li"] = linkedin_run.apply_linkedin(st, cfg, submit=True, easy=lambda *a, **k: pytest.fail("second LinkedIn run opened a job"),
                                                 make_resume=resume_fn)
        seen["ats"] = pipeline.run_apply(st, cfg, submit=True)
    out = linkedin_run.apply_linkedin(st, cfg, submit=True, easy=engine(site, tmp_path, before_claim=during), make_resume=resume_fn)
    assert out["submitted"] == 1 and len(fake_linkedin.SUBMISSIONS) == 1
    assert seen["holder"].startswith("local:")
    assert "run lease" in seen["li"]["stopped"] and seen["li"]["attempted"] == 0
    assert "run lease" in seen["ats"]["skipped_reason"] and seen["ats"]["attempted"] == 0
    assert len(kinds(st, "run_lease_refused")) == 2
    assert st.get_setting(runlease.KEY) is None                 # released at the end


def test_linkedin_applies_nothing_while_an_ats_run_holds_the_lease(site, tmp_path):
    st, cfg, resume_fn = one_job_store(tmp_path)
    ats = runlease.Lease(st, holder="cloud:exec-ats")
    assert ats.acquire()
    easy = engine(site, tmp_path)
    out = linkedin_run.apply_linkedin(st, submit_cfg(cfg), easy=easy, make_resume=resume_fn)
    assert "run lease" in out["stopped"] and easy.calls == [] and fake_linkedin.SUBMISSIONS == []
    assert st.get_setting(runlease.KEY)["holder"] == "cloud:exec-ats"


# ---------------------------------------------------------------- 2. atomic claims: two workers, one job, one submit

def test_two_linkedin_workers_on_the_same_job_submit_once_and_the_loser_records_nothing(tmp_path, monkeypatch):
    """Two workers that both hold the lease (two tasks of one execution) pick the same job and reach Submit at the same instant."""
    st, cfg, resume_fn = one_job_store(tmp_path)
    tasks = iter(range(10))
    real = runlease.Lease
    monkeypatch.setattr(runlease, "Lease", lambda store: real(store, holder="cloud:exec-1", task=str(next(tasks))))
    gate, clicks, outs = threading.Barrier(2, timeout=30), [], [None, None]
    # Both workers finish the READY step (one at a time) before either asks for the claim. Without this the loser was refused at whichever
    # step the thread timing put it: at mark_ready ('ready') when the winner's claim was already on the job, else at the claim ('claimed').
    # Here it always reaches the claim, so the claim's compare-and-set alone decides: exactly one click, and the loser says 'claimed'.
    real_mark, ready_turn, both_marked = pipeline_record.mark_ready, threading.Lock(), threading.Barrier(2, timeout=30)

    def mark_in_turn(*a, **kw):
        with ready_turn:
            marked = real_mark(*a, **kw)
        both_marked.wait()
        return marked
    monkeypatch.setattr(pipeline_record, "mark_ready", mark_in_turn)

    def easy(items, prof, submit, daily_cap, headless, **kw):
        it = items[0]
        gate.wait()
        if it["claim_fn"]():
            clicks.append(it["id"])                                 # only the claim winner clicks
            return emit(kw, it, linkedin.LResult("submitted", "LinkedIn confirmed the application was sent", 6, confirmation=CONFIRM))
        return emit(kw, it, linkedin.LResult("failed", "not submitted: the attempt could not be recorded first (or another attempt already holds this job)"))

    def worker(i):
        outs[i] = linkedin_run.apply_linkedin(st, cfg, submit=True, easy=easy, make_resume=resume_fn)
    ts = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    assert len(clicks) == 1
    assert sorted(o["submitted"] for o in outs) == [0, 1] and sorted(o["not_claimed"] for o in outs) == [0, 1]
    j = st.get_job(clicks[0])
    assert j["status"] == "Applied" and j["li_attempts"] == 1 and not j.get("submit_claim")   # the loser neither bumped nor overwrote the record
    assert [e["why"] for e in kinds(st, "linkedin_not_submitted")] == ["claimed"]


def test_a_claim_taken_by_another_worker_mid_form_stops_this_click(site, tmp_path):
    st, cfg, resume_fn = one_job_store(tmp_path)
    other = {}

    def rival(it):                                              # another worker claims the job while this one is on the Review step
        other["claim"] = lifecycle.Claim(st, it["id"])
        assert other["claim"]() is True
    out = linkedin_run.apply_linkedin(st, submit_cfg(cfg), easy=engine(site, tmp_path, before_claim=rival), make_resume=resume_fn)
    assert fake_linkedin.SUBMISSIONS == [] and out["submitted"] == 0 and out["not_claimed"] == 1
    j = st.get_job(other["claim"].job_id)
    assert j["submit_claim"]["token"] == other["claim"].token     # the rival's claim is untouched
    assert j["status"] == "Resume Ready" and not j.get("li_attempts")


# ---------------------------------------------------------------- 3. exclusions: pick, prep, and right before the click

@pytest.mark.parametrize("kind,value", [("company", "  ACME &   sons "), ("host", "WWW.LinkedIn.COM")])
def test_an_excluded_company_or_site_is_never_picked(tmp_path, kind, value):
    st, cfg, _ = one_job_store(tmp_path)
    assert linkedin_run.pick_candidates(st, cfg, 10)
    exclusions.add(st, kind, value, by="owner")
    assert linkedin_run.pick_candidates(st, cfg, 10) == []


def test_an_exclusion_added_after_the_pick_stops_preparation(tmp_path, monkeypatch):
    st, cfg, resume_fn = one_job_store(tmp_path)
    real = linkedin_run.pick_candidates

    def pick_then_exclude(store, c, n):
        got = real(store, c, n)
        exclusions.add(store, "company", "acme & sons", by="owner")   # the owner excludes the company while the run starts
        return got
    monkeypatch.setattr(linkedin_run, "pick_candidates", pick_then_exclude)
    built = []
    out = linkedin_run.apply_linkedin(st, submit_cfg(cfg), easy=lambda *a, **k: pytest.fail("nothing may be opened"),
                                      make_resume=lambda j, c: built.append(j) or resume_fn(j, c))
    j = the_job(st)
    assert built == [] and out["excluded"] == 1 and out["attempted"] == 0
    assert j["status"] == "Not applied" and j["excluded_skip"]["kind"] == "company"
    assert kinds(st, "exclusion_skipped")


@pytest.mark.parametrize("kind,value", [("company", "ACME & SONS"), ("host", "linkedin.com")])
def test_an_exclusion_added_while_the_form_is_filled_stops_the_click(site, tmp_path, kind, value):
    st, cfg, resume_fn = one_job_store(tmp_path)
    jid = the_job(st)["id"]
    out = linkedin_run.apply_linkedin(st, submit_cfg(cfg), make_resume=resume_fn,
                                      easy=engine(site, tmp_path, before_claim=lambda it: exclusions.add(st, kind, value, by="owner")))
    assert fake_linkedin.SUBMISSIONS == []                       # Submit was never pressed
    assert out["submitted"] == 0 and out["excluded"] == 1 and out["failed"] == 0
    j = st.get_job(jid)
    assert j["status"] == "Resume Ready" and not j.get("submit_claim") and not j.get("li_attempts")   # not counted as a failed attempt
    assert j["excluded_skip"]["kind"] == kind
    assert any(e.get("ok") is False and "excluded by the owner" in e.get("why", "") for e in kinds(st, "submit_claim"))


def test_the_claim_itself_refuses_an_excluded_job_and_fails_closed(tmp_path, monkeypatch):
    st, _, _ = one_job_store(tmp_path)
    jid = the_job(st)["id"]
    exclusions.add(st, "company", "Acme & Sons", by="owner")
    c = lifecycle.Claim(st, jid)
    assert c() is False and c.refused == "excluded" and not st.get_job(jid).get("submit_claim")
    exclusions.remove(st, "company", "acme & sons", by="owner")
    monkeypatch.setattr(exclusions, "job_exclusion", lambda store, job: 1 / 0)   # the lists cannot be read: no claim, no click
    c = lifecycle.Claim(st, jid)
    assert c() is False and c.refused == "excluded"
    monkeypatch.undo()
    assert lifecycle.Claim(st, jid)() is True


# ---------------------------------------------------------------- 4. run limits: LINKEDIN_DAILY_CAP, pilot daily/total, paused

def test_linkedin_daily_cap_is_counted_from_the_store_not_only_the_engine_state_file(site, tmp_path, monkeypatch):
    st, cfg, resume_fn = one_job_store(tmp_path)
    cfg = submit_cfg(cfg)
    first = the_job(st)
    add_li_job(st, first, "li-2", "Initech")
    monkeypatch.setenv("LINKEDIN_DAILY_CAP", "1")
    easy = engine(site, tmp_path)
    out = linkedin_run.apply_linkedin(st, cfg, easy=easy, make_resume=resume_fn)
    assert out["submitted"] == 1 and len(fake_linkedin.SUBMISSIONS) == 1 and easy.calls[0]["cap"] == 1 and len(easy.calls[0]["ids"]) == 1
    (tmp_path / "li_state.json").unlink()                        # the engine's own counter is lost (new machine, wiped data dir)
    out = linkedin_run.apply_linkedin(st, cfg, easy=easy, make_resume=resume_fn)
    assert "daily cap of 1 reached" in out["stopped"] and len(easy.calls) == 1 and len(fake_linkedin.SUBMISSIONS) == 1
    assert kinds(st, "linkedin_refused")


def test_an_uncertain_linkedin_submission_today_uses_up_the_cap(tmp_path, monkeypatch):
    st, cfg, resume_fn = one_job_store(tmp_path)
    src = the_job(st)
    add_li_job(st, src, "li-u", "Initech")
    update_job(st, "li-u", status="Held", last_reason="submit clicked, but the outcome is unknown: page crashed", attempt_at=now_iso())
    assert linkedin_run.linkedin_used_today(st) == 1
    monkeypatch.setenv("LINKEDIN_DAILY_CAP", "1")
    out = linkedin_run.apply_linkedin(st, submit_cfg(cfg), easy=lambda *a, **k: pytest.fail("cap reached"), make_resume=resume_fn)
    assert "daily cap" in out["stopped"]


def test_the_pilot_total_and_daily_cap_stop_the_next_linkedin_run(site, tmp_path):
    st, cfg, resume_fn = one_job_store(tmp_path)
    cfg = submit_cfg(cfg)
    add_li_job(st, the_job(st), "li-2", "Initech")
    pilot.start(st, "owner", allowed_ats=["linkedin"], daily_cap=1, total_limit=1)
    easy = engine(site, tmp_path)
    out = linkedin_run.apply_linkedin(st, cfg, easy=easy, make_resume=resume_fn)
    assert out["submitted"] == 1 and len(easy.calls[0]["ids"]) == 1 and easy.calls[0]["cap"] == 1
    assert "pilot" in out["stopped"]                             # re-checked after the record: the pilot's total is used up
    assert linkedin_run.pilot_refusal(st, cfg)                   # and it still refuses on its own (room 0, or the trip it recorded)
    st.set_setting("paused", False)                              # even with the system resumed, the pilot's room is what stops the next run
    out = linkedin_run.apply_linkedin(st, cfg, easy=easy, make_resume=resume_fn)
    assert "pilot" in out["stopped"] and len(easy.calls) == 1 and len(fake_linkedin.SUBMISSIONS) == 1


def test_an_uncertain_linkedin_submission_trips_the_pilot(site, tmp_path):
    """Submit pressed, the dialog never confirmed: before this fix the LinkedIn record had no attempt_at/SUBMIT_UNCONFIRMED, so the pilot did not see it."""
    st, cfg, resume_fn = one_job_store(tmp_path)
    jid = the_job(st)["id"]
    pilot.start(st, "owner", allowed_ats=["linkedin"], daily_cap=3, total_limit=10)
    out = linkedin_run.apply_linkedin(st, submit_cfg(cfg), easy=engine(site, tmp_path, kind="stuck"), make_resume=resume_fn)
    assert len(fake_linkedin.SUBMISSIONS) == 1 and out["submitted"] == 0
    j = st.get_job(jid)
    assert j["status"] == "Held" and j["last_code"] == "SUBMIT_UNCONFIRMED" and reconcile.submission_may_exist(j) and j["attempt_at"]
    assert "pilot paused" in out["stopped"] and pilot.get(st)["tripped"]
    assert "pilot paused" in linkedin_run.pilot_refusal(st, cfg)


def test_pause_before_the_click_stops_it_and_is_not_an_attempt(site, tmp_path):
    st, cfg, resume_fn = one_job_store(tmp_path)
    jid = the_job(st)["id"]
    out = linkedin_run.apply_linkedin(st, submit_cfg(cfg), make_resume=resume_fn,
                                      easy=engine(site, tmp_path, before_claim=lambda it: st.set_setting("paused", True)))
    assert fake_linkedin.SUBMISSIONS == [] and out["stopped"] == "paused" and out["not_claimed"] == 1
    j = st.get_job(jid)
    assert j["status"] == "Resume Ready" and not j.get("li_attempts") and not j.get("submit_claim")


def test_pause_during_preparation_opens_nothing(tmp_path):
    st, cfg, resume_fn = one_job_store(tmp_path)
    add_li_job(st, the_job(st), "li-2", "Initech")
    built = []

    def build(j, c):
        built.append(j["id"])
        st.set_setting("paused", True)                           # Pause lands while the first resume is being tailored
        return resume_fn(j, c)
    out = linkedin_run.apply_linkedin(st, submit_cfg(cfg), easy=lambda *a, **k: pytest.fail("paused: nothing may be opened"), make_resume=build)
    assert out["stopped"] == "paused" and len(built) == 1 and st.get_setting(runlease.KEY) is None


# ---------------------------------------------------------------- 5. lease lost before Submit

def test_losing_the_lease_on_the_submit_step_clicks_nothing(site, tmp_path):
    st, cfg, resume_fn = one_job_store(tmp_path)
    jid = the_job(st)["id"]

    def takeover(it):                                          # the owner force-clears and another run takes the lease
        runlease.clear(st, "owner", "stuck run", force=True)
        assert runlease.Lease(st, holder="cloud:exec-next").acquire()
    out = linkedin_run.apply_linkedin(st, submit_cfg(cfg), easy=engine(site, tmp_path, before_claim=takeover), make_resume=resume_fn)
    assert fake_linkedin.SUBMISSIONS == [] and out["submitted"] == 0 and "run lease" in out["stopped"]
    j = st.get_job(jid)
    assert not j.get("submit_claim") and j["status"] == "Resume Ready" and not j.get("li_attempts")
    assert st.get_setting(runlease.KEY)["holder"] == "cloud:exec-next"    # this run's release never touches the new holder's lease


# ---------------------------------------------------------------- 6. crash recovery: uncertain, never re-queued, never resubmitted

def test_a_crash_after_the_click_leaves_an_uncertain_job_that_restart_never_resubmits(site, tmp_path):
    st, cfg, resume_fn = one_job_store(tmp_path)
    cfg = submit_cfg(cfg)
    jid = the_job(st)["id"]

    def die(it, res):
        raise SystemExit("killed after Submit, before the outcome was recorded")
    with pytest.raises(SystemExit):
        linkedin_run.apply_linkedin(st, cfg, easy=engine(site, tmp_path, intercept=die), make_resume=resume_fn)
    assert len(fake_linkedin.SUBMISSIONS) == 1 and st.get_job(jid)["submit_claim"]
    assert st.get_setting(runlease.KEY) is None                  # the lease is released however the run ends

    easy = engine(site, tmp_path)
    linkedin_run.apply_linkedin(st, cfg, easy=easy, make_resume=resume_fn)    # restart at once: a young claim keeps the job out
    old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
    update_job(st, jid, submit_claim={**st.get_job(jid)["submit_claim"], "at": old})
    linkedin_run.apply_linkedin(st, cfg, easy=easy, make_resume=resume_fn)    # restart later: recovery judges the claim
    j = st.get_job(jid)
    assert j["status"] == "Held" and j["last_code"] == "SUBMIT_UNCONFIRMED" and not j.get("submit_claim")
    assert reconcile.submission_may_exist(j) and kinds(st, "claim_recovered")
    recovery.run(st)                                             # the recovery agent never re-queues a submission that may exist
    assert st.get_job(jid)["status"] == "Held"
    linkedin_run.apply_linkedin(st, cfg, easy=easy, make_resume=resume_fn)
    assert all(jid not in c["ids"] for c in easy.calls) and len(fake_linkedin.SUBMISSIONS) == 1


@pytest.mark.parametrize("res", [
    linkedin.LResult("failed", "TargetClosedError: page crashed"),                           # the engine's catch-all after an exception past the click
    linkedin.LResult("stopped", "LinkedIn redirected to /checkpoint/challenge (after Submit was clicked; the application may have been sent)",
                     maybe_submitted=True),
    linkedin.LResult("submitted", "sent", 6),                                                 # 'submitted' with no recorded confirmation
])
def test_any_outcome_after_the_claim_other_than_a_confirmed_send_is_uncertain_and_never_retried(tmp_path, res):
    st, cfg, resume_fn = one_job_store(tmp_path)
    cfg = submit_cfg(cfg)
    jid = the_job(st)["id"]
    offered = []

    def easy(items, prof, submit, daily_cap, headless, **kw):
        offered.append([i["id"] for i in items])
        assert items[0]["claim_fn"]() is True                   # the claim is taken right before Submit ...
        return emit(kw, items[0], res)                           # ... and then the engine reports something other than a confirmed send
    linkedin_run.apply_linkedin(st, cfg, easy=easy, make_resume=resume_fn)
    j = st.get_job(jid)
    assert j["status"] == "Held" and j["last_code"] == "SUBMIT_UNCONFIRMED" and not j.get("submit_claim")
    assert j["last_reason"].lower().startswith("submit clicked") and reconcile.submission_may_exist(j) and j["attempt_at"]
    assert recovery.classify(j)["class"] == "confirm_check"
    recovery.run(st)
    assert st.get_job(jid)["status"] == "Held"
    linkedin_run.apply_linkedin(st, cfg, easy=easy, make_resume=resume_fn)
    assert offered == [[jid]]                                    # never offered to the engine again
    assert linkedin_run.linkedin_used_today(st) == 1


def test_a_crash_on_job_2_leaves_job_1_recorded_as_confirmed(tmp_path):
    """Each outcome is recorded through on_result as the job finishes, so a process that dies during job 2 cannot erase job 1's confirmation."""
    st, cfg, resume_fn = one_job_store(tmp_path)
    first = the_job(st)
    add_li_job(st, first, "li-2", "Initech")

    def easy(items, prof, submit, daily_cap, headless, **kw):
        a, b = items
        assert a["claim_fn"]() is True
        kw["on_result"](a, linkedin.LResult("submitted", "LinkedIn confirmed the application was sent", 6, confirmation=CONFIRM))
        assert b["claim_fn"]() is True                          # job 2 reaches Submit ...
        raise SystemExit("killed during job 2")                  # ... and the process dies before its outcome
    with pytest.raises(SystemExit):
        linkedin_run.apply_linkedin(st, submit_cfg(cfg), easy=easy, make_resume=resume_fn)
    j1, j2 = st.get_job(first["id"]), st.get_job("li-2")
    assert j1["status"] == "Applied" and j1["confirmation"] == CONFIRM and not j1.get("submit_claim")
    assert j2["submit_claim"] and j2["status"] != "Applied"     # left for crash recovery: an uncertain submission, never a retry
    assert st.get_setting(runlease.KEY) is None
    old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
    update_job(st, "li-2", submit_claim={**j2["submit_claim"], "at": old})
    linkedin_run.apply_linkedin(st, submit_cfg(cfg), easy=lambda *a, **k: [], make_resume=resume_fn)
    assert st.get_job("li-2")["last_code"] == "SUBMIT_UNCONFIRMED" and st.get_job(first["id"])["status"] == "Applied"


def test_each_job_is_recorded_once_even_when_the_engine_also_returns_it(tmp_path):
    st, cfg, resume_fn = one_job_store(tmp_path)
    jid = the_job(st)["id"]

    def easy(items, prof, submit, daily_cap, headless, **kw):
        return emit(kw, items[0], linkedin.LResult("held", "LinkedIn: step did not advance", 3, code="VALIDATION_ERRORS"))
    out = linkedin_run.apply_linkedin(st, submit_cfg(cfg), easy=easy, make_resume=resume_fn)
    assert out["attempted"] == 1 and out["held"] == 1 and st.get_job(jid)["li_attempts"] == 1
    assert len([e for e in kinds(st, "apply") if e.get("site") == "linkedin"]) == 1


# ---------------------------------------------------------------- 7. stuck leases: show / clear

def test_a_killed_linkedin_runs_lease_is_shown_and_cleared_only_safely(tmp_path):
    st, cfg, resume_fn = one_job_store(tmp_path)
    t0 = datetime.now(timezone.utc)
    stuck = runlease.Lease(st, clock=lambda: t0)                 # a LinkedIn run that was killed without releasing
    assert stuck.acquire()
    v = runlease.view(st)
    assert v["holder"] == stuck.holder and v["expired"] is False
    assert "run lease" in linkedin_run.apply_linkedin(st, submit_cfg(cfg), easy=lambda *a, **k: pytest.fail("held"), make_resume=resume_fn)["stopped"]

    r = runlease.clear(st, "owner", "run was killed")
    assert r["ok"] is False and st.get_setting(runlease.KEY) and kinds(st, "run_lease_clear_refused")
    later = t0 + timedelta(minutes=runlease.TTL_MIN + 1)
    assert runlease.view(st, now=later)["expired"] is True
    r = runlease.clear(st, "owner", "run was killed", now=later)
    assert r["ok"] and r["cleared"] and not r["forced"] and "warning" not in r and st.get_setting(runlease.KEY) is None

    assert stuck.acquire()
    r = runlease.clear(st, "owner", "certain it is dead", force=True)
    assert r["forced"] and r["warning"] == runlease.FORCE_WARNING
    [ev] = [e for e in kinds(st, "run_lease_cleared") if e.get("forced")]
    assert ev["by"] == "owner" and ev["previous_holder"] == stuck.holder
    assert any(a.get("code") == "RUN_LEASE_FORCE_CLEARED" for a in kinds(st, "alert"))
    assert stuck.renew() is False                                # the old run, if it were alive, stops before its next claim


# ---------------------------------------------------------------- 8. no Submit without the owner's authorization

def test_auto_submit_off_means_the_engine_never_presses_submit(site, tmp_path):
    st, cfg, resume_fn = one_job_store(tmp_path)
    assert cfg.auto_submit is False                              # the default
    jid = the_job(st)["id"]
    easy = engine(site, tmp_path)
    out = linkedin_run.apply_linkedin(st, cfg, easy=easy, make_resume=resume_fn)     # submit=None: what the CLI passes without --dry-run
    assert easy.calls[0]["submit"] is False and out["dry_run_ok"] == 1 and out["submitted"] == 0
    assert fake_linkedin.SUBMISSIONS == [] and not kinds(st, "submit_claim")
    j = st.get_job(jid)
    assert j["status"] == "Resume Ready" and not j.get("submit_claim")


def test_a_greenhouse_only_pilot_blocks_linkedin_even_with_auto_submit_on(site, tmp_path):
    st, cfg, resume_fn = one_job_store(tmp_path)
    pilot.start(st, "owner")
    easy = engine(site, tmp_path)
    out = linkedin_run.apply_linkedin(st, submit_cfg(cfg), easy=easy, make_resume=resume_fn)
    assert "does not allow LinkedIn" in out["stopped"] and easy.calls == [] and fake_linkedin.SUBMISSIONS == []


def test_no_other_code_path_runs_easy_apply_with_submit():
    """apply_linkedin is the only caller that may pass submit=True (from AUTO_SUBMIT, behind the gates above); localq only dry-runs."""
    src = Path(__file__).parent.parent / "src" / "jobai"
    callers = {p.name: p.read_text(encoding="utf-8") for p in src.rglob("*.py") if "easy_apply(" in p.read_text(encoding="utf-8") and p.name != "linkedin.py"}
    assert set(callers) == {"localq.py"}
    assert callers["localq.py"].count("easy_apply(") == 1 and "easy_apply(li, profile, submit=False" in callers["localq.py"]
    assert "easy=linkedin.easy_apply" in (src / "linkedin_run.py").read_text(encoding="utf-8")       # the run passes the engine in; the gates decide submit
