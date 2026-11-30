"""The explicit application state model (state_model.derive) and the lifecycle-graph check on status moves (store.set_status vs audit.ALLOWED)."""
import pytest

from jobai import audit, state_model as sm, store as store_mod, unresolved
from jobai.store import SqliteStore, set_status

UNRES, WEAK = "unres00000000001", "weak000000000001"


@pytest.fixture(autouse=True)
def listed(monkeypatch):
    monkeypatch.setattr(unresolved, "_load", lambda: (frozenset({UNRES}), frozenset({WEAK})))


@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "s.sqlite"))


def job(status="Not applied", jid="j1", **kw):
    return {"id": jid, "company": "Acme", "title": "Software Engineer", "status": status, **kw}


def state(j, **kw):
    return sm.derive(j, **kw)["state"]


CLICKED = {"last_reason": "submit clicked, no confirmation seen", "last_code": "SUBMIT_UNCONFIRMED"}


# --- every state -----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("j, want", [
    (job(), sm.DISCOVERED),
    (job(has_jd=True), sm.QUALIFIED),
    (job("Skipped", skip_reasons=["duplicate of x"]), sm.FILTERED_OUT),
    (job(has_jd=True, capability={"verdict": "cannot", "cannot": ["needs a PhD"]}), sm.FILTERED_OUT),
    (job("Resume Ready", resume_key="r"), sm.ANSWERS_PREPARED),
    (job("Ready to Submit"), sm.FORM_PREPARED),
    (job("Ready to Submit", approved=True), sm.READY),
    (job("Held", last_code="ELIGIBILITY_REVIEW", hold={"code": "ELIGIBILITY_REVIEW", "title": "Eligibility review"}), sm.HELD),
    (job("Manual", manual_note="apply by hand"), sm.HELD),
    (job("Held", last_code="CAPTCHA_PRESENT", last_reason="captcha present (needs a human)"), sm.VERIFICATION_REQUIRED),
    (job("Manual", hold={"code": "AUTH_REQUIRED"}, recovery_state="MANUAL_REVIEW_REQUIRED"), sm.VERIFICATION_REQUIRED),
    (job("Not applied", has_jd=True, verification_session={"state": "open", "kind": "email_code"}), sm.VERIFICATION_REQUIRED),
    (job(has_jd=True, submit_claim={"token": "t", "at": "2026-11-26T00:00:00+00:00"}), sm.SUBMITTING),
    (job("Held", **CLICKED, recovery_state="SUBMISSION_UNCONFIRMED"), sm.UNCERTAIN),
    (job("Applied", mode="auto", qa_post={"verified": "likely"}), sm.APPLIED_UNCONFIRMED),
    (job("Applied", confirmation={"kind": "page", "form_gone": True}), sm.APPLIED_CONFIRMED),
    (job("Applied", confirmed_at="2026-11-20T00:00:00Z"), sm.APPLIED_CONFIRMED),
    (job("Applied", jid=UNRES, confirmed_at="2026-11-20T00:00:00Z"), sm.UNRESOLVED),
    (job("Rejected"), sm.CLOSED), (job("Ghosted"), sm.CLOSED), (job("Withdrawn"), sm.CLOSED),
    (job("OA / Assessment"), sm.INTERVIEW), (job("Phone Screen"), sm.INTERVIEW), (job("Interviewing"), sm.INTERVIEW),
    (job("Offer"), sm.OFFER),
])
def test_each_state(j, want):
    d = sm.derive(j)
    assert d["state"] == want and d["state"] in sm.STATES
    assert d["reasons"] and all(isinstance(r, str) and r for r in d["reasons"])
    assert d["blocking"] == (want in sm.BLOCKING)


def test_every_state_is_reachable_and_closed_set():
    assert len(set(sm.STATES)) == len(sm.STATES) == 16
    assert sm.BLOCKING <= set(sm.STATES)


def test_auto_submit_makes_ready():
    assert state(job("Ready to Submit"), auto_submit=True) == sm.READY


def test_derive_is_pure():
    j = job("Held", **CLICKED, recovery_state="SUBMISSION_UNCONFIRMED", hold={"code": "SUBMIT_UNCONFIRMED"})
    before = repr(j)
    sm.derive(j)
    assert repr(j) == before


# --- precedence --------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("extra", [
    {"status": "Applied", "confirmed_at": "x", "confirmation": {"kind": "received", "subject": "Thanks"}},
    {"status": "Offer"}, {"status": "Interviewing"}, {"status": "Ready to Submit", "approved": True},
    {"submit_claim": {"token": "t", "at": "now"}}, {"status": "Held", **CLICKED, "recovery_state": "SUBMISSION_UNCONFIRMED"},
    {"status": "Manual", "last_reason": "captcha challenge after submit", "recovery_state": "CAPTCHA_REQUIRED"},
    {"status": "Skipped"}, {"status": "Applied", "mode": "manual"},
])
def test_unresolved_beats_everything(extra):
    for jid in (UNRES, WEAK):
        d = sm.derive({**job(jid=jid), **extra})
        assert d["state"] == sm.UNRESOLVED and d["blocking"]


def test_unresolved_resolved_by_owner_falls_through():
    assert state(job("Manual", jid=UNRES, owner_checked={"outcome": "not_submitted"})) == sm.HELD
    assert state(job("Applied", jid=WEAK, human_attested=True)) == sm.APPLIED_UNCONFIRMED


@pytest.mark.parametrize("status, extra", [
    ("Not applied", {"has_jd": True}), ("Resume Ready", {}), ("Ready to Submit", {"approved": True}),
    ("Held", {"hold": {"code": "ELIGIBILITY_REVIEW"}}), ("Skipped", {"skip_reasons": ["duplicate"]}),
    ("Applied", {"mode": "auto"}), ("Ghosted", {}), ("Not applied", {"submit_claim": {"token": "t", "at": "now"}}),
    ("Manual", {"verification_session": {"state": "open"}}),
])
def test_uncertain_beats_everything_but_unresolved(status, extra):
    d = sm.derive(job(status, **CLICKED, **extra))
    assert d["state"] == sm.UNCERTAIN and d["blocking"]


@pytest.mark.parametrize("marker", [{"last_code": "SUBMIT_UNCONFIRMED"}, {"recovery_state": "RECONCILIATION_IN_PROGRESS"},
                                    {"last_reason": "captcha challenge after submit"}, {"last_reason": "email verification code after submit"}])
def test_each_uncertain_marker_alone(marker):
    assert state(job("Held", **marker)) == sm.UNCERTAIN


@pytest.mark.parametrize("rs", ["RETRY_READY", "DUPLICATE_DETECTED"])
def test_retry_or_duplicate_does_not_settle_uncertainty(rs):
    assert state(job("Not applied", last_reason="submit clicked, unconfirmed", recovery_state=rs)) == sm.UNCERTAIN


def test_settled_uncertainty():
    confirmed = job("Applied", **CLICKED, recovery_state="SUBMISSION_CONFIRMED", confirmed_at="x", confirmation={"kind": "received", "subject": "Thanks"})
    assert state(confirmed) == sm.APPLIED_CONFIRMED
    attested = job("Applied", **CLICKED, recovery_state="VERIFICATION_COMPLETED", human_attested=True, mode="manual")
    assert state(attested) == sm.APPLIED_UNCONFIRMED                # the owner's word settles it, but is not a receipt
    assert state(job("Manual", **CLICKED, owner_checked={"outcome": "not_submitted"})) == sm.HELD
    assert state(job("Phone Screen", **CLICKED)) == sm.INTERVIEW    # the employer replied
    assert any("settled" in r for r in sm.derive(confirmed)["reasons"])


def test_claim_on_submitted_job_is_not_submitting():
    d = sm.derive(job("Applied", confirmed_at="x", submit_claim={"token": "t", "at": "now"}))
    assert d["state"] == sm.APPLIED_CONFIRMED and any("claim" in r for r in d["reasons"])


@pytest.mark.parametrize("extra", [{"mode": "manual"}, {"human_attested": True}, {"qa_post": {"verified": "confirmed"}},
                                   {"confirmation": {"kind": "page", "form_gone": False}}, {"confirmation": {}}, {"last_email": "Thanks for applying"}])
def test_never_confirmed_without_evidence_fields(extra):
    assert state(job("Applied", **extra)) == sm.APPLIED_UNCONFIRMED


def test_offer_beats_interview_beats_closed():
    assert state(job("Offer", confirmed_at="x")) == sm.OFFER
    assert state(job("Interviewing", confirmed_at="x")) == sm.INTERVIEW
    assert state(job("Rejected", confirmed_at="x")) == sm.CLOSED


def test_unknown_status_is_discovered_with_reason():
    d = sm.derive(job("Weird"))
    assert d["state"] == sm.DISCOVERED and "unknown status" in d["reasons"][-1]


def test_state_counts(st):
    for i, j in enumerate([job(), job(has_jd=True), job("Held", **CLICKED), job("Applied", confirmed_at="x"), job("Offer"),
                           job("Applied", jid=UNRES)]):
        st.put_job({**j, "id": j["id"] if j["id"] != "j1" else f"j{i}"})
    before = st.list_jobs()
    c = sm.state_counts(st)
    assert c["total"] == 6 and sum(c["counts"].values()) == 6 and set(c["counts"]) == set(sm.STATES)
    assert (c["counts"][sm.DISCOVERED], c["counts"][sm.QUALIFIED], c["counts"][sm.UNCERTAIN], c["counts"][sm.APPLIED_CONFIRMED],
            c["counts"][sm.OFFER], c["counts"][sm.UNRESOLVED]) == (1, 1, 1, 1, 1, 1)
    assert c["blocking"] == 2
    assert st.list_jobs() == before and st.list_events() == []      # read-only


# --- the lifecycle graph on status moves ---------------------------------------------------------------------------------------
@pytest.fixture
def block(monkeypatch):
    monkeypatch.setattr(store_mod, "GRAPH_MODE", "block")


def kinds(st, jid="j1"):
    return [e["kind"] for e in st.list_events(job_id=jid)]


def test_default_mode_is_record_only():
    assert store_mod.GRAPH_MODE == "record"


def test_record_mode_lets_unlisted_move_through_and_audits_it(st):
    st.put_job(job("Rejected"))
    out = set_status(st, "j1", "Phone Screen")                      # REJECTED -> INTERVIEW is not in audit.ALLOWED
    assert out["status"] == "Phone Screen"
    ev = next(e for e in st.list_events(job_id="j1") if e["kind"] == "transition_unlisted")
    assert (ev["frm_state"], ev["to_state"], ev["mode"]) == ("REJECTED", "INTERVIEW", "record")
    assert kinds(st)[0] == "status"                                 # the status event stays the latest


@pytest.mark.parametrize("frm, to, extra", [("Rejected", "Phone Screen", {}), ("Not applied", "Ready to Submit", {}),
                                            ("Offer", "Interviewing", {}), ("Withdrawn", "Offer", {})])
def test_block_mode_refuses_and_audits(st, block, frm, to, extra):
    st.put_job(job(frm, **extra))
    out = set_status(st, "j1", to)
    assert out["status"] == frm and st.get_job("j1")["status"] == frm
    ev = st.list_events(job_id="j1")
    refused = next(e for e in ev if e["kind"] == "transition_refused")
    assert refused["graph"] is True and "audit.ALLOWED" in refused["why"]
    assert any(e["kind"] == "alert" and e["code"] == "TRANSITION_NOT_IN_GRAPH" for e in ev)
    assert "status" not in kinds(st)


@pytest.mark.parametrize("frm, to, extra", [
    ("Not applied", "Resume Ready", {"has_jd": True}), ("Not applied", "Skipped", {}), ("Resume Ready", "Ready to Submit", {"fit": {"total": 80}}),
    ("Ready to Submit", "Held", {}), ("Held", "Not applied", {}), ("Held", "Manual", {}), ("Applied", "Phone Screen", {}),
    ("Phone Screen", "Interviewing", {}), ("Interviewing", "Offer", {}), ("Applied", "Ghosted", {}), ("Ghosted", "Rejected", {}),
    ("Skipped", "Not applied", {}), ("Resume Ready", "Not applied", {"has_jd": True}),
])
def test_block_mode_allowed_moves_still_work(st, block, frm, to, extra):
    st.put_job(job(frm, **extra))
    assert set_status(st, "j1", to)["status"] == to
    assert "transition_refused" not in kinds(st) and "transition_unlisted" not in kinds(st)


def test_block_mode_never_refuses_a_recorded_submission_or_a_hold(st, block):
    st.put_job(job("Not applied", has_jd=True))                     # VERIFIED -> SUBMITTED: a path that skips READY (LinkedIn, localsubmit), not listed
    assert set_status(st, "j1", "Applied", mode="auto", confirmation={"kind": "page", "form_gone": True})["status"] == "Applied"
    assert "transition_unlisted" in kinds(st)
    st.put_job(job("Ready to Submit", jid="j2", approved=True))
    assert set_status(st, "j2", "Held")["status"] == "Held"


def test_block_mode_owner_moves_are_recorded_not_refused(st, block):
    st.put_job(job("Rejected"))
    assert set_status(st, "j1", "Phone Screen", owner=True)["status"] == "Phone Screen"
    ev = next(e for e in st.list_events(job_id="j1") if e["kind"] == "transition_unlisted")
    assert ev["owner"] is True


@pytest.mark.parametrize("mode", ["record", "block"])
def test_graph_check_opens_no_new_path_to_applied(st, monkeypatch, mode):
    monkeypatch.setattr(store_mod, "GRAPH_MODE", mode)
    st.put_job(job("Not applied", has_jd=True))
    assert set_status(st, "j1", "Applied", mode="auto")["status"] == "Not applied"           # still refused: no confirmation
    st.put_job(job("Held", jid="j2", **CLICKED))
    assert set_status(st, "j2", "Not applied")["status"] == "Held"                           # still refused: uncertain submission


def test_graph_additions_present():
    for a, b in [("DISCOVERED", "HELD"), ("VERIFIED", "HELD"), ("VERIFIED", "TAILORED"), ("VERIFIED", "REVIEWED"), ("ELIGIBLE", "REVIEWED"),
                 ("TAILORED", "VERIFIED"), ("TAILORED", "ELIGIBLE"), ("REVIEWED", "VERIFIED"), ("REVIEWED", "ELIGIBLE"),
                 ("HELD", "DISCOVERED"), ("HELD", "VERIFIED"), ("HELD", "CONFIRMED"), ("HELD", "INTERVIEW"), ("HELD", "OFFER"),
                 ("HELD", "REJECTED"), ("SKIPPED", "DISCOVERED"),
                 ("READY", "REVIEWED"), ("READY", "TAILORED"), ("READY", "ELIGIBLE"), ("READY", "VERIFIED")]:       # 2026-11-27: a READY step undone
        assert audit.transition_ok(a, b), (a, b)
    for a, b in [("VERIFIED", "SUBMITTED"), ("ELIGIBLE", "SUBMITTED"), ("TAILORED", "SUBMITTED"), ("REVIEWED", "SUBMITTED"),
                 ("DISCOVERED", "CONFIRMED"), ("REJECTED", "INTERVIEW"), ("TAILORED", "READY"), ("ELIGIBLE", "READY")]:
        assert not audit.transition_ok(a, b), (a, b)                 # submission edges stay out of the graph: recorded, not listed
