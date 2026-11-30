"""The explicit READY step (pipeline_record.ReadyClaim / mark_ready): every real submission of the apply run is recorded READY -> SUBMITTED, dry runs
end at READY, and with the lifecycle graph in "block" mode the legitimate workflow still runs end to end. Fictional jobs only (fake ATS)."""
import inspect
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from jobai import formdiag as fd, lifecycle, pipeline, reconcile, recovery, state_model as sm, store as store_mod
from jobai.pipeline_record import READY_STATUS, ReadyClaim, mark_ready, unmark_ready
from jobai.store import SqliteStore, set_status, update_job
from tests.tooling import needs_resume_tools    # skipped without tectonic and poppler

JD = "Build backend services with Python, FastAPI, PostgreSQL, Docker, REST APIs and Git. New grad welcome."


@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "ready.sqlite"))


@pytest.fixture
def block(monkeypatch):
    monkeypatch.setattr(store_mod, "GRAPH_MODE", "block")


def put(st, jid="j1", status="Resume Ready", **kw):
    st.put_job({"id": jid, "company": "Example Co", "title": "Software Engineer", "status": status, "attempts": 0, "has_jd": True,
                "capability": {"verdict": "can", "can": ["python"], "cannot": [], "stretch": []}, "fit": {"total": 80}, **kw})
    return jid


def kinds(st, jid="j1"):
    return [e["kind"] for e in st.list_events(500, jid)]


def graph_clean(st, jid="j1"):
    k = kinds(st, jid)
    return "transition_unlisted" not in k and "transition_refused" not in k


class FakeClaim:
    """Stands in for lifecycle.Claim: records what the job looked like when it was called."""
    def __init__(self, st, jid, ok=True, refused="", raises=False, lease=None):
        self.st, self.jid, self.ok, self.refused, self.raises, self.lease, self.seen, self.acquired = st, jid, ok, refused, raises, lease, None, False

    def __call__(self):
        self.seen = dict(self.st.get_job(self.jid))
        if self.raises:
            raise RuntimeError("store down")
        self.acquired = self.ok
        return self.ok

    def release(self):
        self.acquired = False


# --- the READY step itself ---------------------------------------------------------------------------------------------------
def test_the_ready_step_is_written_before_the_claim_and_records_capability_and_qa(st, block):
    put(st, qa_check={"verdict": "PASS", "score": 92})
    claim = FakeClaim(st, "j1")
    rc = ReadyClaim(st, "j1", claim, capability={"verdict": "can", "can": ["python"], "cannot": [], "stretch": []})
    assert rc() is True
    seen = claim.seen                                                   # what the claim saw: the job already at READY
    assert seen["status"] == READY_STATUS and seen["ready_check"]["submit"] is True and seen["ready_check"]["from"] == "Resume Ready"
    assert seen["ready_check"]["qa_verdict"] == "PASS" and seen["ready_check"]["qa_score"] == 92 and seen["capability"]["verdict"] == "can"
    assert graph_clean(st)                                              # REVIEWED -> READY is in the graph


def test_a_real_submission_is_recorded_ready_to_submitted_with_nothing_unlisted(st, block):
    put(st, qa_check={"verdict": "PASS", "score": 90})
    assert ReadyClaim(st, "j1", FakeClaim(st, "j1"))() is True
    res = fd_result("submitted", confirmation={"kind": "page", "form_gone": True})
    pipeline._record(st, st.get_job("j1"), res, True)
    j = st.get_job("j1")
    assert j["status"] == "Applied" and sm.derive(j)["state"] == sm.APPLIED_CONFIRMED and graph_clean(st)
    moves = [(e["frm"], e["to"]) for e in reversed(st.list_events(500, "j1")) if e["kind"] == "status"]
    assert moves == [("Resume Ready", READY_STATUS), (READY_STATUS, "Applied")]


@pytest.mark.parametrize("why", ["paused", "lease"])
def test_paused_or_lost_lease_writes_no_ready_step(st, block, why):
    put(st, qa_check={"verdict": "PASS"})

    class Lease:
        held = True
        def renew(self):
            return why != "lease"
    if why == "paused":
        st.set_setting("paused", True)
    claim = FakeClaim(st, "j1", ok=False, refused=why, lease=Lease())
    assert ReadyClaim(st, "j1", claim)() is False
    j = st.get_job("j1")
    assert j["status"] == "Resume Ready" and "ready_check" not in j and "status" not in kinds(st)


def test_a_claim_not_gated_on_pause_still_gets_its_ready_step(st, block):
    """For localsubmit.ApprovedClaim (follow-up): the owner-approved submit runs while production is paused and checks the approval instead."""
    put(st, qa_check={"verdict": "PASS"})
    st.set_setting("paused", True)
    claim = FakeClaim(st, "j1")
    assert ReadyClaim(st, "j1", claim, pause_gate=False)() is True and claim.seen["status"] == READY_STATUS


@pytest.mark.parametrize("refused", ["", "paused", "lease"])
def test_a_refused_claim_undoes_the_ready_step_and_nothing_is_sent(st, block, refused):
    put(st, qa_check={"verdict": "PASS"})
    rc = ReadyClaim(st, "j1", FakeClaim(st, "j1", ok=False, refused=refused))
    assert rc() is False and rc.refused == refused
    j = st.get_job("j1")
    assert j["status"] == "Resume Ready" and j["ready_check"]["undone"] and graph_clean(st)         # READY -> REVIEWED: back where it was


def test_a_claim_that_raises_undoes_the_ready_step_and_reraises(st, block):
    put(st, "j1", "Resume Ready", qa_check={"verdict": "PASS"}, fit=None)            # TAILORED -> READY is not listed in the graph...
    assert ReadyClaim(st, "j1", FakeClaim(st, "j1"))() is False                       # ...so in block mode no READY step, no claim
    put(st, "j2", "Resume Ready", qa_check={"verdict": "PASS"})
    with pytest.raises(RuntimeError):
        ReadyClaim(st, "j2", FakeClaim(st, "j2", raises=True))()
    assert st.get_job("j2")["status"] == "Resume Ready" and graph_clean(st, "j2")


def test_an_approved_dry_run_stays_ready_when_its_claim_is_refused(st, block):
    put(st, status=READY_STATUS, approved=True, qa_check={"verdict": "PASS"})
    assert ReadyClaim(st, "j1", FakeClaim(st, "j1", ok=False))() is False
    j = st.get_job("j1")
    assert j["status"] == READY_STATUS and j["approved"] and j["ready_check"]["undone"]


def test_the_undo_never_touches_a_job_another_attempt_has_claimed(st, block):
    put(st, qa_check={"verdict": "PASS"})
    before, token = mark_ready(st, "j1")
    update_job(st, "j1", submit_claim={"token": "other", "at": "2026-11-27T00:00:00+00:00"})
    assert unmark_ready(st, "j1", before, token, "test") is False and st.get_job("j1")["status"] == READY_STATUS


# --- invalid moves cannot create a duplicate submission -----------------------------------------------------------------------
@pytest.mark.parametrize("status, extra", [
    ("Applied", {"confirmation": {"kind": "page", "form_gone": True}}),                     # already submitted: never back to READY
    ("Withdrawn", {}),
    ("Held", {"last_code": fd.SUBMIT_UNCONFIRMED, "last_reason": "submit clicked but no confirmation seen; check manually"}),
    ("Resume Ready", {"recovery_state": "SUBMISSION_UNCONFIRMED"}),
    ("Resume Ready", {"submit_claim": {"token": "t", "at": "2026-11-27T00:00:00+00:00"}}),
    ("Resume Ready", {"qa_check": {"verdict": "REVIEW", "score": 40}}),                      # the stored QA verdict is not a PASS
])
@pytest.mark.parametrize("mode", ["record", "block"])
def test_no_ready_step_no_claim_no_click(st, monkeypatch, status, extra, mode):
    monkeypatch.setattr(store_mod, "GRAPH_MODE", mode)
    put(st, status=status, **extra)
    claim = FakeClaim(st, "j1")
    assert ReadyClaim(st, "j1", claim)() is False and claim.seen is None                # the claim is never even asked
    assert st.get_job("j1")["status"] == status


def test_a_graph_blocked_ready_step_means_no_claim(st, block):
    put(st, status="Rejected")                                         # REJECTED -> READY: refusal() and the graph both say no
    claim = FakeClaim(st, "j1")
    assert ReadyClaim(st, "j1", claim)() is False and claim.seen is None


# --- precedence: unresolved and uncertain outrank a READY record, and READY is never a confirmation ---------------------------------
def test_unresolved_and_uncertain_outrank_a_ready_record(monkeypatch):
    from jobai import unresolved
    monkeypatch.setattr(unresolved, "_load", lambda: (frozenset({"unres00000000001"}), frozenset()))
    ready = {"status": READY_STATUS, "approved": True, "ready_check": {"submit": True, "qa_verdict": "PASS"}, "qa_check": {"verdict": "PASS"}}
    assert sm.derive({"id": "x", **ready})["state"] == sm.READY
    assert sm.derive({"id": "unres00000000001", **ready})["state"] == sm.UNRESOLVED
    assert sm.derive({"id": "x", **ready, "last_code": fd.SUBMIT_UNCONFIRMED})["state"] == sm.UNCERTAIN
    assert sm.derive({"id": "x", **ready, "submit_claim": {"token": "t", "at": "x"}})["state"] == sm.SUBMITTING
    applied = {"id": "x", "status": "Applied", "mode": "auto", "ready_check": {"submit": True, "qa_verdict": "PASS"}, "qa_check": {"verdict": "PASS"},
               "qa_post": {"verified": "likely"}}
    assert sm.derive(applied)["state"] == sm.APPLIED_UNCONFIRMED and sm.receipt(applied) is None     # READY + QA PASS is not a receipt


def test_no_submit_or_confirmation_rule_reads_either_interview_set():
    """store.INTERVIEW_STATUSES (what counts as an interview) and state_model.INTERVIEW_STATE_STATUSES (derived from it: which statuses give the
    Interview state) answer different questions. No submit, claim, refusal or confirmation rule may depend on either."""
    assert sm.INTERVIEW_STATE_STATUSES == (store_mod.INTERVIEW_STATUSES - {"Offer"}) | {"OA / Assessment"}
    assert not hasattr(sm, "INTERVIEW_STATUSES")
    for fn in (store_mod.refusal, store_mod.set_status, store_mod.graph_move, sm.receipt, sm._settled, sm._uncertain_markers, reconcile.submission_may_exist,
               reconcile.submit_clicked, reconcile.confirm, mark_ready, unmark_ready, ReadyClaim.__call__, lifecycle.Claim.__call__,
               lifecycle.recover_stale_claims, pipeline._record):
        assert "INTERVIEW_STAT" not in inspect.getsource(fn), fn.__qualname__


# --- whole runs in block mode (fake ATS) ------------------------------------------------------------------------------------------
@pytest.fixture
def ats(tmp_path, monkeypatch):
    import fake_ats
    from jobai.config import load_config
    monkeypatch.setenv("DAILY_CAP", "2"); monkeypatch.setenv("JOBAI_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(store_mod, "GRAPH_MODE", "block")
    monkeypatch.setattr("jobai.answers.consent_authorized", lambda field, p: True)
    srv, base = fake_ats.serve()
    s = SqliteStore(str(tmp_path / "run.sqlite"))
    s.set_setting("qa_memory", {"are you legally authorized to work in the united states": "No"})
    fake_ats.SUBMISSIONS.clear()
    try:
        yield s, load_config(), base, fake_ats
    finally:
        srv.shutdown()


def add(s, base, jid="a", **kw):
    s.put_job({"id": jid, "company": "Coa", "title": "Software Engineer, New Grad", "ats": "greenhouse", "match": 95, "sponsorship": "silent",
               "posted": date.today().isoformat(), "url": base + "/?co=Coa", "apply_url": base + "/?co=Coa", "status": "Not applied", "attempts": 0,
               "matched": [], "missing": [], "type": "New Grad", "source": "t", **kw})


def statuses(s, jid="a"):
    return [(e["frm"], e["to"]) for e in reversed(s.list_events(500, jid)) if e["kind"] == "status"]


@needs_resume_tools
def test_block_mode_full_workflow_discover_qualify_tailor_ready_submit_confirm(ats):
    s, cfg, base, fake = ats
    add(s, base)                                                                       # discovered: no description yet
    assert sm.derive(s.get_job("a"))["state"] == sm.DISCOVERED
    update_job(s, "a", has_jd=True, description=JD)                                    # qualified
    assert sm.derive(s.get_job("a"))["state"] == sm.QUALIFIED
    r = pipeline.run_apply(s, cfg, submit=True, sleep=lambda x: None)                  # tailor -> ready -> submit
    j = s.get_job("a")
    assert r["submitted"] == 1 and len(fake.SUBMISSIONS) == 1 and j["status"] == "Applied" and not j.get("submit_claim")
    assert statuses(s) == [("Not applied", "Resume Ready"), ("Resume Ready", READY_STATUS), (READY_STATUS, "Applied")]
    assert j["ready_check"]["submit"] is True and j["ready_check"]["qa_verdict"] == "PASS" and j["capability"]
    assert sm.derive(j)["state"] == sm.APPLIED_CONFIRMED                                # the confirmation page, form gone
    set_status(s, "a", "Applied", confirmed_at="2026-11-27T00:00:00Z")                  # a receipt email later (SUBMITTED -> CONFIRMED)
    assert graph_clean(s, "a") and s.get_job("a")["confirmed_at"]
    pipeline.run_apply(s, cfg, submit=True, sleep=lambda x: None)
    assert len(fake.SUBMISSIONS) == 1                                                   # never applied twice


@needs_resume_tools
def test_block_mode_dry_run_ends_at_ready_then_owner_approval_submits_it(ats):
    s, cfg, base, fake = ats
    add(s, base, has_jd=True, description=JD)
    r = pipeline.run_apply(s, cfg, submit=False, sleep=lambda x: None)
    j = s.get_job("a")
    assert r["dry_run_ok"] == 1 and fake.SUBMISSIONS == [] and j["status"] == READY_STATUS and j["ready_check"]["submit"] is False
    assert sm.derive(j)["state"] == sm.FORM_PREPARED and graph_clean(s, "a")
    update_job(s, "a", approved=True)                                                    # the owner approves the prepared form
    assert sm.derive(s.get_job("a"))["state"] == sm.READY
    r = pipeline.run_apply(s, cfg, submit=True, sleep=lambda x: None)
    assert r["submitted"] == 1 and len(fake.SUBMISSIONS) == 1 and s.get_job("a")["status"] == "Applied" and graph_clean(s, "a")
    assert statuses(s)[-1] == (READY_STATUS, "Applied")


@needs_resume_tools
def test_block_mode_pause_before_the_click_leaves_no_ready_step_and_returns_the_job(ats, monkeypatch):
    s, cfg, base, fake = ats
    add(s, base, has_jd=True, description=JD)
    real = lifecycle.Claim.__call__

    def pause_then_claim(self):
        s.set_setting("paused", True)                                                  # Pause lands between the READY step and the claim
        return real(self)
    monkeypatch.setattr(lifecycle.Claim, "__call__", pause_then_claim)
    r = pipeline.run_apply(s, cfg, submit=True, sleep=lambda x: None)
    j = s.get_job("a")
    assert r.get("paused_before_submit") == 1 and fake.SUBMISSIONS == [] and j["status"] == "Not applied" and not j.get("submit_claim")
    assert ("Resume Ready", READY_STATUS) in statuses(s) and (READY_STATUS, "Resume Ready") in statuses(s) and graph_clean(s, "a")


@needs_resume_tools
def test_block_mode_crash_after_the_click_is_held_uncertain_and_never_resubmitted(ats, monkeypatch):
    s, cfg, base, fake = ats
    add(s, base, has_jd=True, description=JD)

    def killed(*a, **k):
        raise SystemExit("killed right after the submit click")
    monkeypatch.setattr(pipeline, "_safe_record", killed)
    with pytest.raises(SystemExit):
        pipeline.run_apply(s, cfg, submit=True, sleep=lambda x: None)
    assert len(fake.SUBMISSIONS) == 1 and s.get_job("a")["status"] == READY_STATUS and s.get_job("a")["submit_claim"]
    monkeypatch.undo()
    monkeypatch.setattr(store_mod, "GRAPH_MODE", "block"); monkeypatch.setattr("jobai.answers.consent_authorized", lambda field, p: True)
    monkeypatch.setenv("DAILY_CAP", "2")
    old = (datetime.now(timezone.utc) - timedelta(minutes=120)).isoformat(timespec="seconds")
    update_job(s, "a", submit_claim={**s.get_job("a")["submit_claim"], "at": old})
    pipeline.run_apply(s, cfg, submit=True, sleep=lambda x: None)                      # recovery parks it: READY -> HELD (uncertain)
    j = s.get_job("a")
    assert j["status"] == "Held" and j["last_code"] == fd.SUBMIT_UNCONFIRMED and sm.derive(j)["state"] == sm.UNCERTAIN
    reconcile.run(s, fetch=lambda q, n: [], force=True)                                 # no receipt in the mailbox: still uncertain, never retried
    recovery.run(s)
    assert set_status(s, "a", "Not applied")["status"] != "Not applied"                 # the system cannot requeue it
    for _ in range(2):
        pipeline.run_apply(s, cfg, submit=True, sleep=lambda x: None)
    assert len(fake.SUBMISSIONS) == 1 and s.get_job("a")["status"] in ("Held", "Manual") and sm.derive(s.get_job("a"))["state"] == sm.UNCERTAIN
    assert not any(e["kind"] == "transition_refused" and e.get("graph") for e in s.list_events(500, "a"))


def test_block_mode_hold_then_owner_approval_then_requeue(st, block):
    """A possible-repost hold the owner approves on the dashboard goes back to the pool; a question-only hold is requeued once."""
    from jobai import repost
    put(st, "r1", "Held", hold={"code": fd.POSSIBLE_REPOST, "title": "Possible repost"}, last_code=fd.POSSIBLE_REPOST, repost_from="Not applied",
        repost_of="earlier-1", repost_held_at="2026-11-27T00:00:00+00:00", approved=True, fit=None)
    st.add_event("r1", "owner_approved", by="dashboard", hold_code=fd.POSSIBLE_REPOST)
    assert repost.release_approved_reposts(st) == 1 and st.get_job("r1")["status"] == "Not applied" and graph_clean(st, "r1")
    put(st, "q1", "Held", last_reason="required fields with no safe answer", last_code=fd.MISSING_REQUIRED_ANSWER, llm_retried=0)
    from jobai.config import load_config
    assert pipeline.requeue_unanswered(st, load_config()) == 1 and st.get_job("q1")["status"] == "Not applied" and graph_clean(st, "q1")


def fd_result(outcome, **kw):
    from jobai.applier import Result
    return Result(outcome, "confirmation page detected" if outcome == "submitted" else outcome, 9, [], "", **kw)


# --- D2 round 2: an outcome after an acquired claim is never a retryable failure; the ready pool is for the ATS engine only ---------------------
@pytest.mark.parametrize("outcome", ["failed", "dry_run_ok", "paused", "skipped"])
def test_after_an_acquired_claim_anything_but_submitted_or_held_is_uncertain(outcome):
    taken, free = SimpleNamespace(acquired=True), SimpleNamespace(acquired=False)
    res = fd_result(outcome)
    held = pipeline.after_claim(res, taken)
    assert held.outcome == "held" and held.code == fd.SUBMIT_UNCONFIRMED and held.reason.startswith("submit clicked")
    assert pipeline.after_claim(res, free) is res                                     # before the claim nothing was clicked: unchanged
    for ok in ("submitted", "held"):
        assert pipeline.after_claim(fd_result(ok), taken).outcome == ok


@needs_resume_tools
def test_a_crash_after_the_click_is_one_submission_across_later_runs(ats, monkeypatch):
    import dataclasses
    s, cfg, base, fake = ats
    add(s, base, has_jd=True, description=JD)
    real = pipeline.apply_batch

    def crashed_after_click(items, *a, **k):                                         # the real engine clicks Submit, then the page "crashes"
        for it, res in real(items, *a, **k):
            yield it, dataclasses.replace(res, outcome="failed", code=fd.ENGINE_ERROR, reason="page crashed: TargetClosedError", confirmation=None)
    monkeypatch.setattr(pipeline, "apply_batch", crashed_after_click)
    r = pipeline.run_apply(s, cfg, submit=True, sleep=lambda x: None)
    j = s.get_job("a")
    assert len(fake.SUBMISSIONS) == 1 and r["held"] == 1 and r["failed"] == 0
    assert j["status"] == "Held" and j["last_code"] == fd.SUBMIT_UNCONFIRMED and not j.get("submit_claim")
    assert j["recovery_state"] == reconcile.SUBMISSION_UNCONFIRMED and sm.derive(j)["state"] == sm.UNCERTAIN
    monkeypatch.setattr(pipeline, "apply_batch", real)
    for _ in range(2):
        pipeline.run_apply(s, cfg, submit=True, sleep=lambda x: None)
    recovery.run(s)
    pipeline.run_apply(s, cfg, submit=True, sleep=lambda x: None)
    assert len(fake.SUBMISSIONS) == 1 and sm.derive(s.get_job("a"))["state"] == sm.UNCERTAIN


@needs_resume_tools
def test_a_failure_before_the_claim_stays_an_ordinary_failure(ats, monkeypatch):
    s, cfg, base, fake = ats
    add(s, base, has_jd=True, description=JD)
    monkeypatch.setattr(pipeline, "apply_batch", lambda items, *a, **k: ((it, fd_result("failed", code=fd.SUBMIT_NOT_FOUND)) for it in items))
    r = pipeline.run_apply(s, cfg, submit=True, sleep=lambda x: None)
    j = s.get_job("a")
    assert r["failed"] == 1 and fake.SUBMISSIONS == [] and j["status"] == "Resume Ready" and j["attempts"] == 1 and j["last_code"] == fd.SUBMIT_NOT_FOUND
    assert sm.derive(j)["state"] != sm.UNCERTAIN


def test_the_ready_pool_leaves_out_linkedin_run_and_account_site_jobs(st):
    import dataclasses
    from jobai.config import load_config
    cfg = dataclasses.replace(load_config(), auto_submit=True)
    base = {"title": "Software Engineer, New Grad", "status": READY_STATUS, "has_jd": True, "match": 95, "sponsorship": "silent",
            "posted": date.today().isoformat(), "url": "https://jobs.example.com/x", "attempts": 1, "type": "New Grad", "source": "t"}
    st.put_job({**base, "id": "gh", "company": "Coa", "ats": "greenhouse"})
    st.put_job({**base, "id": "li", "company": "Cob", "ats": "linkedin", "linkedin_managed": True})
    st.put_job({**base, "id": "li2", "company": "Coc", "ats": "greenhouse", "linkedin_managed": True})      # an external Apply LinkedIn handed over
    st.put_job({**base, "id": "wd", "company": "Cod", "ats": "workday"})
    st.put_job({**base, "id": "ap", "company": "Coe", "ats": "icims", "approved": True})                    # even approved
    assert {j["id"] for j in pipeline.pick_candidates(st, cfg, 10)} == {"gh"}
