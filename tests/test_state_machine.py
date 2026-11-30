"""Phase 8: job state machine guard, attempt claim ("no claim, no click"), stale-claim recovery, run checkpoints and alerts."""
from datetime import datetime, timedelta, timezone

import pytest

from jobai import alerts, formdiag as fd, lifecycle, pipeline
from jobai.store import SqliteStore, set_status, update_job
from test_ats_matrix import P, page
from test_form_recovery import PASS_QA, browser, mount, resume, run  # noqa: F401 - shared fixtures


@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "sm.sqlite"))


def put(st, jid="j1", status="Not applied", **kw):
    st.put_job({"id": jid, "company": "Acme", "title": "Software Engineer", "status": status, "attempts": 0, **kw})
    return jid


def events(st, kind, jid=None):
    return [e for e in st.list_events(500, jid) if e.get("kind") == kind]


# --- transition rules ----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("to", ["Not applied", "Resume Ready", "Ready to Submit", "Held", "Manual", "Skipped"])
def test_a_submitted_application_never_moves_back_to_a_pre_submit_status(st, to):
    jid = put(st, status="Applied")
    set_status(st, jid, to)
    assert st.get_job(jid)["status"] == "Applied"
    ev = events(st, "transition_refused", jid)
    assert ev and "never moves back" in ev[0]["why"]
    assert any(a["code"] == "TRANSITION_REFUSED" for a in alerts.recent(st))


@pytest.mark.parametrize("frm,to", [("Applied", "OA / Assessment"), ("Applied", "Interviewing"), ("Interviewing", "Offer"), ("Applied", "Rejected"),
                                    ("Applied", "Ghosted"), ("Applied", "Withdrawn"), ("Not applied", "Resume Ready"), ("Resume Ready", "Ready to Submit"),
                                    ("Ready to Submit", "Applied"), ("Held", "Manual"), ("Held", "Applied"), ("Manual", "Applied"), ("Not applied", "Skipped")])
def test_the_normal_forward_moves_are_allowed(st, frm, to):
    jid = put(st, status=frm)
    set_status(st, jid, to, confirmation={"kind": "page", "form_gone": True})          # Applied needs evidence (Phase 9); the move itself is what is tested here
    assert st.get_job(jid)["status"] == to and not events(st, "transition_refused")


@pytest.mark.parametrize("marker", [{"last_code": "SUBMIT_UNCONFIRMED"}, {"recovery_state": "SUBMISSION_UNCONFIRMED"},
                                    {"recovery_state": "RECONCILIATION_IN_PROGRESS"}, {"submit_claim": {"token": "x", "at": "2026-11-18T00:00:00+00:00"}}])
def test_an_uncertain_submission_is_never_queued_for_another_attempt_automatically(st, marker):
    for to in ("Not applied", "Resume Ready", "Ready to Submit"):
        jid = put(st, jid=f"u-{to}", status="Held", **marker)
        set_status(st, jid, to)
        assert st.get_job(jid)["status"] == "Held", (marker, to)
    assert len(events(st, "transition_refused")) == 3


def test_an_uncertain_submission_can_still_be_parked_resolved_or_closed_by_the_system(st):
    for to in ("Manual", "Applied", "Skipped", "Withdrawn"):
        jid = put(st, jid=f"p-{to}", status="Held", last_code="SUBMIT_UNCONFIRMED")
        set_status(st, jid, to, confirmation={"kind": "received", "strength": "title"})
        assert st.get_job(jid)["status"] == to


def test_the_owner_can_requeue_an_uncertain_submission_and_even_correct_a_submitted_status(st):
    jid = put(st, status="Held", last_code="SUBMIT_UNCONFIRMED")
    set_status(st, jid, "Not applied", owner=True)
    assert st.get_job(jid)["status"] == "Not applied"
    jid2 = put(st, jid="j2", status="Applied")
    set_status(st, jid2, "Not applied", owner=True)                                    # a mistaken mark, corrected by the owner themselves
    assert st.get_job("j2")["status"] == "Not applied"


def test_a_resolved_retry_state_does_not_block_the_normal_flow(st):
    jid = put(st, status="Held", recovery_state="RETRY_READY", last_code="")
    set_status(st, jid, "Not applied")
    assert st.get_job(jid)["status"] == "Not applied"


# --- the claim ----------------------------------------------------------------------------------------------------------------
def test_a_claim_is_acquired_once_and_only_its_owner_can_release_it(st):
    jid = put(st)
    c1, c2 = lifecycle.Claim(st, jid), lifecycle.Claim(st, jid)
    assert c1() is True and st.get_job(jid)["submit_claim"]["token"] == c1.token
    assert c2() is False                                                              # a second attempt on the same job is refused
    c2.release()
    assert st.get_job(jid)["submit_claim"]                                            # the loser cannot clear the winner's claim
    c1.release()
    assert not st.get_job(jid)["submit_claim"]
    assert c2() is True                                                               # once released it can be claimed again


def test_a_claim_on_a_missing_job_is_refused(st):
    assert lifecycle.Claim(st, "nope")() is False


# --- no claim, no click ------------------------------------------------------------------------------------------------------
URL = "https://jobs.lever.co/acme/abc/apply"


def submit(mount, resume, tmp_path, claim_fn):
    m = mount([(URL, page("lever"))])
    return m, run(m, URL, resume, tmp_path, profile=P, submit=True, qa_fn=PASS_QA, claim_fn=claim_fn)


def test_the_claim_is_taken_before_the_submit_click(mount, resume, tmp_path):
    order = []
    m = mount([(URL, page("lever"))])
    orig = m._handle

    def handle(route):
        if route.request.url.split("?")[0].endswith("/submit"):          # the synthetic form submits by GET
            order.append("submit-request")
        return orig(route)
    m.ctx.unroute("**/*"); m.ctx.route("**/*", handle)
    r = run(m, URL, resume, tmp_path, profile=P, submit=True, qa_fn=PASS_QA, claim_fn=lambda: order.append("claim") or True)
    assert order[:1] == ["claim"] and "submit-request" in order, order


@pytest.mark.parametrize("claim", [lambda: False, lambda: (_ for _ in ()).throw(RuntimeError("store down"))])
def test_without_a_claim_nothing_is_submitted(mount, resume, tmp_path, claim):
    m, r = submit(mount, resume, tmp_path, claim)
    assert r.outcome == "failed" and r.code == fd.ENGINE_ERROR and "could not be recorded" in r.reason
    assert not [h for h in m.hits if h.endswith("/submit")]                           # the form was never submitted, by any method


def test_a_dry_run_takes_no_claim(mount, resume, tmp_path):
    called = []
    m = mount([(URL, page("lever"))])
    r = run(m, URL, resume, tmp_path, profile=P, submit=False, qa_fn=PASS_QA, claim_fn=lambda: called.append(1) or True)
    assert r.outcome == "dry_run_ok" and called == []


# --- recovery of a run that died -----------------------------------------------------------------------------------------------
def old(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat(timespec="seconds")


def test_a_stale_claim_turns_the_job_into_an_uncertain_submission_that_is_never_retried(st):
    jid = put(st, status="Resume Ready", submit_claim={"token": "t", "at": old(60)})
    assert lifecycle.recover_stale_claims(st) == [jid]
    j = st.get_job(jid)
    assert j["status"] == "Held" and j["last_code"] == fd.SUBMIT_UNCONFIRMED and not j.get("submit_claim") and j["attempts"] == 1
    assert j["last_reason"].startswith("submit clicked") and j["recovery_state"] == "SUBMISSION_UNCONFIRMED"      # enters the Gmail reconciliation ladder
    assert events(st, "claim_recovered", jid) and any(a["severity"] == "critical" and a["code"] == "CLAIM_RECOVERED" for a in alerts.recent(st))
    set_status(st, jid, "Not applied")
    assert st.get_job(jid)["status"] == "Held"                                        # and cannot be requeued by the system


def test_a_young_claim_may_belong_to_a_live_run_and_is_left_alone(st):
    jid = put(st, status="Resume Ready", submit_claim={"token": "t", "at": old(2)})
    assert lifecycle.recover_stale_claims(st) == []
    assert st.get_job(jid)["status"] == "Resume Ready" and st.get_job(jid)["submit_claim"]


def test_a_stale_claim_on_an_already_recorded_application_is_just_cleared(st):
    jid = put(st, status="Applied", submit_claim={"token": "t", "at": old(60)})
    assert lifecycle.recover_stale_claims(st) == []
    assert st.get_job(jid)["status"] == "Applied" and not st.get_job(jid)["submit_claim"]


def test_a_claimed_job_is_not_picked_for_another_attempt(st):
    from jobai.config import load_config
    from datetime import date
    base = {"company": "Acme", "title": "Software Engineer, New Grad", "description": "Python APIs", "ats": "greenhouse", "has_jd": True, "match": 95,
            "sponsorship": "silent", "posted": date.today().isoformat(), "url": "https://x.test/a", "apply_url": "https://x.test/a", "status": "Not applied",
            "attempts": 0, "matched": [], "missing": [], "type": "New Grad", "source": "t"}
    st.put_job({**base, "id": "free"})
    st.put_job({**base, "id": "claimed", "company": "Beta", "submit_claim": {"token": "t", "at": old(1)}})
    ids = {j["id"] for j in pipeline.pick_candidates(st, load_config(), 5)}
    assert "claimed" not in ids


# --- audit 2026-11-26: Withdrawn counts as submitted, and every "submission may exist" case blocks a re-queue --------------------------------------------
@pytest.mark.parametrize("to", ["Not applied", "Resume Ready", "Ready to Submit", "Held", "Manual", "Skipped"])
def test_a_withdrawn_application_never_moves_back_to_a_pre_submit_status_without_the_owner(st, to):
    jid = put(st, status="Withdrawn")
    set_status(st, jid, to)
    assert st.get_job(jid)["status"] == "Withdrawn" and "never moves back" in events(st, "transition_refused", jid)[0]["why"]
    set_status(st, jid, to, owner=True)                                         # the owner can still move it
    assert st.get_job(jid)["status"] == to


@pytest.mark.parametrize("marker", [{"last_reason": "captcha challenge after submit", "recovery_state": "CAPTCHA_REQUIRED"},
                                    {"last_reason": "email verification code required after submit"},
                                    {"last_reason": "submit clicked, but no verifiable confirmation was recorded"}])
def test_any_possible_submission_blocks_a_requeue_but_not_the_owner(st, marker):
    for to in ("Not applied", "Resume Ready", "Ready to Submit"):
        jid = put(st, jid=f"m-{to}", status="Held", **marker)
        set_status(st, jid, to)
        assert st.get_job(jid)["status"] == "Held", (marker, to)
        set_status(st, jid, to, owner=True)
        assert st.get_job(jid)["status"] == to


def test_once_the_owner_checked_it_was_not_submitted_a_captcha_after_submit_no_longer_blocks(st):
    jid = put(st, status="Manual", last_reason="captcha challenge after submit", owner_checked={"outcome": "not_submitted", "at": "2026-11-25T00:00:00+00:00"})
    set_status(st, jid, "Not applied")
    assert st.get_job(jid)["status"] == "Not applied"
