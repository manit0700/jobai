"""The owner's 30 unresolved applications (pilot_unresolved.json): never counted as confirmed, always duplicate anchors, never changed by an
automatic job, resolved only by the owner's own mark. Built from the live shapes: CAPTCHA-after-submit records in Manual, Skipped-after-submit, and
Applied on a security-code email. The ids come from the list the session actually loads (the fictional applicant's by default)."""
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from jobai import (audit, backfill, confirmation, controlcenter, dedupe, followup, gmail_sync, localq, optimize, outcome_learning, pilot, reconcile,
                   recovery, unresolved)
from jobai.store import SqliteStore

_LIST = json.loads(unresolved.FILE.read_text(encoding="utf-8"))
UNCERTAIN = _LIST["uncertain"][0]       # CAPTCHA after Submit, Manual
SKIPPED = _LIST["uncertain"][1]         # Skipped after Submit
ANOTHER = _LIST["uncertain"][2]         # a third listed id
WEAK = _LIST["weak_evidence"][0]        # Applied on a security-code email
OLD = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(timespec="seconds")


@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "u.sqlite"))


def captcha_job(jid=UNCERTAIN, company="Example Robotics", title="Software Engineer 1", **kw):
    return {"id": jid, "company": company, "title": title, "ats": "ashby", "status": "Manual", "url": f"https://jobs.ashbyhq.com/{company}/{jid}",
            "last_reason": "captcha challenge after submit", "recovery_state": "CAPTCHA_REQUIRED", "recovery_since": OLD, "attempt_at": OLD,
            "attempts": 1, "match": 90, "posted": date.today().isoformat(), **kw}


def weak_job(jid=WEAK, company="Example Health", title="Software Engineer", **kw):
    return {"id": jid, "company": company, "title": title, "ats": "ashby", "status": "Applied", "applied_at": OLD, "confirmed_at": OLD,
            "last_reason": "captcha challenge after submit", "last_email": "Security code for your application", "match": 90, **kw}


def twin(of: dict, jid="new1", status="Not applied"):
    return {**{k: of[k] for k in ("company", "title", "ats")}, "id": jid, "status": status, "url": of.get("url", "") + "-relisted", "attempts": 0,
            "match": 90, "posted": date.today().isoformat()}


def snapshot(st, jid):
    j = dict(st.get_job(jid))
    j.pop("updated_at", None)
    return j


# --- the list ---------------------------------------------------------------------------------------------------------------------
def test_the_list_is_the_owners_30_and_the_pilots_own_list():
    assert len(unresolved.ids()) == 30 and unresolved.ids() == pilot.unresolved_ids()
    assert unresolved.ids() == frozenset(_LIST["uncertain"]) | frozenset(_LIST["weak_evidence"])
    assert unresolved.kind_of({"id": UNCERTAIN}) == "uncertain" and unresolved.kind_of({"id": WEAK}) == "weak_evidence" and unresolved.kind_of({"id": "x"}) is None


def test_only_an_owner_mark_resolves_a_record():
    assert unresolved.is_unresolved(captcha_job())
    assert not unresolved.is_unresolved(captcha_job(owner_checked={"outcome": "not_submitted", "at": OLD}))
    assert not unresolved.is_unresolved(captcha_job(human_attested=True))
    assert not unresolved.is_unresolved(captcha_job(jid="someone-else"))
    assert unresolved.is_unresolved(captcha_job(recovery_state="SUBMISSION_CONFIRMED"))        # a system state change is not the owner's word


# --- 1. never a confirmed success -------------------------------------------------------------------------------------------------
def test_a_weak_evidence_record_is_not_confirmed_anywhere_but_an_identical_unlisted_one_is(st, monkeypatch):
    seen = {}
    real = audit._ratio
    monkeypatch.setattr(audit, "_ratio", lambda num, den, note, **kw: seen.setdefault(note, (num, den)) and real(num, den, note, **kw))
    w, other = weak_job(), weak_job(jid="unlisted", company="Other")
    assert confirmation.has_evidence(w) is False and confirmation.has_evidence(other) is True
    assert outcome_learning.submission_state(w) == "uncertain" and outcome_learning.submission_state(other) == "confirmed"
    assert optimize.verified(w) is False and optimize.verified(other) is True
    assert controlcenter.evidence_kind(w) == "unresolved" and controlcenter.evidence_kind(other) == "email"
    st.put_job(w); st.put_job(other)
    audit.metrics(st)
    assert seen["submitted applications with independent confirmation"] == (1, 2)
    assert {u["id"] for u in confirmation.unverified_applied(st)} == {WEAK}
    f = outcome_learning.funnel(st.list_jobs())
    assert f["counts"]["confirmed"] == 1 and f["counts"]["uncertain"] == 1


def test_uncertain_records_never_count_as_confirmed():
    for j in (captcha_job(), captcha_job(jid=SKIPPED, company="Example Talent", status="Skipped", recovery_state="MANUAL_REVIEW_REQUIRED")):
        assert outcome_learning.submission_state(j) == "uncertain" and not optimize.verified(j)


def test_once_the_owner_attests_it_counts_again():
    w = weak_job(human_attested=True)
    assert confirmation.has_evidence(w) and outcome_learning.submission_state(w) == "confirmed"


# --- 2 and 6. duplicate anchors; matching jobs blocked until resolved ----------------------------------------------------------------
def test_a_matching_posting_is_blocked_even_after_the_stored_reason_changes(st):
    j = captcha_job(last_reason="posting closed", recovery_state="MANUAL_REVIEW_REQUIRED")        # the text no longer says Submit was pressed
    assert not reconcile.submission_may_exist(j)
    st.put_job(j)
    new = twin(j)
    st.put_job(new)
    assert dedupe.find_duplicate(st, new)["id"] == UNCERTAIN
    st.put_job({**j, "owner_checked": {"outcome": "not_submitted", "at": OLD}})                 # the owner looked: not submitted
    assert dedupe.find_duplicate(st, new) is None


def test_skipped_and_weak_records_are_anchors_too(st):
    s = captcha_job(jid=SKIPPED, company="Example Talent", title="Junior Software Engineer", status="Skipped", recovery_state="MANUAL_REVIEW_REQUIRED")
    w = weak_job()
    st.put_job(s); st.put_job(w)
    assert dedupe.find_duplicate(st, twin(s, "n1"))["id"] == SKIPPED and dedupe.find_duplicate(st, twin(w, "n2"))["id"] == WEAK


def test_the_local_queue_never_suggests_reapplying_and_blocks_a_twin(st, tmp_path, monkeypatch):
    monkeypatch.setenv("JOBAI_DATA_DIR", str(tmp_path / "data"))
    from jobai.config import load_config
    j = captcha_job()
    tw = {**twin(j, "tw1", status="Manual"), "last_reason": "login or account creation required"}
    generic = captcha_job(jid="g1", company="Generic Co")                                         # not on the list, same shape: also never re-applied
    for x in (j, tw, generic):
        st.put_job(x)
    rows = {r["id"]: r for r in localq.build(st, load_config())}
    for jid in (UNCERTAIN, "g1"):
        assert rows[jid]["blocker"] == "UNCERTAIN_SUBMISSION" and rows[jid]["readiness"] == localq.BLOCKED
        assert "apply by hand" not in rows[jid]["next_action"].lower() and "do not apply again" in rows[jid]["next_action"].lower()
    assert rows["tw1"]["blocker"] == "DUPLICATE" and rows["tw1"]["readiness"] == localq.BLOCKED


# --- 3 and 4. no automatic job changes them ------------------------------------------------------------------------------------------
def receipt_fetch(company="Example Robotics", title="Software Engineer 1"):
    ts = datetime.now(timezone.utc).timestamp() - 3600
    return lambda name, after: [{"id": "m1", "sender": f"no-reply@ashbyhq.com", "subject": f"Thank you for applying to {company}",
                                 "snippet": f"We received your application for {title} at {company}.", "ts": ts}]


def test_reconciliation_leaves_them_untouched_but_still_works_for_others(st):
    j = captcha_job()
    other = captcha_job(jid="o1", company="Northwind", title="Backend Engineer")
    st.put_job(j); st.put_job(other)
    before = snapshot(st, UNCERTAIN)
    fetch = lambda name, after: receipt_fetch(name, "Backend Engineer" if name == "Northwind" else "Software Engineer 1")(name, after)
    out = reconcile.run(st, fetch=fetch, force=True)
    assert snapshot(st, UNCERTAIN) == before and out["unresolved_left_alone"] == 1
    assert st.get_job("o1")["recovery_state"] == reconcile.SUBMISSION_CONFIRMED
    assert reconcile.reconcile_one(st, st.get_job(UNCERTAIN), fetch) == "CAPTCHA_REQUIRED" and snapshot(st, UNCERTAIN) == before


def test_two_listed_records_never_close_each_other_as_duplicates(st):
    a = captcha_job(jid=UNCERTAIN)
    b = captcha_job(jid=ANOTHER)                                 # another listed id, same company and title
    st.put_job(a); st.put_job(b)
    before = (snapshot(st, a["id"]), snapshot(st, b["id"]))
    reconcile.run(st, fetch=lambda n, t: [], force=True)
    assert (snapshot(st, a["id"]), snapshot(st, b["id"])) == before


@pytest.mark.parametrize("kind", ["received", "rejected", "interview", "offer"])
def test_mail_never_changes_them(st, kind):
    for j in (captcha_job(), weak_job()):
        st.put_job(j)
        before = snapshot(st, j["id"])
        assert gmail_sync.apply_signal(st, st.get_job(j["id"]), kind, f"About your application to {j['company']}", "title") is None
        assert snapshot(st, j["id"]) == before


def test_no_follow_up_is_drafted_for_them(st):
    w, other = weak_job(last_email=None), weak_job(jid="unlisted", company="Other", last_email=None)
    assert followup.due(w) is None and followup.due(other) is not None
    st.put_job(w); st.put_job(other)
    followup.run(st)
    assert not st.get_job(WEAK).get("followup_draft") and st.get_job("unlisted").get("followup_draft")


def test_recovery_never_requeues_or_writes_them(st):
    j = captcha_job(status="Held", last_reason="no submit button found")                     # a 'technical' reason that is normally re-queued
    other = captcha_job(jid="o1", company="Northwind", status="Held", last_reason="no submit button found")
    st.put_job(j); st.put_job(other)
    before = snapshot(st, UNCERTAIN)
    recovery.run(st)
    assert snapshot(st, UNCERTAIN) == before and st.get_job("o1")["status"] == "Not applied"


def test_backfill_never_attaches_evidence_to_them(st):
    w = weak_job(confirmed_at=None, last_email=None)
    st.put_job(w)
    assert backfill.candidates(st) == []
    before = snapshot(st, WEAK)
    backfill.apply(st, {"attach": [{"id": WEAK, "hit": {"subject": "Thanks", "at": OLD, "strength": "title"}}], "ambiguous": [], "none": []})
    assert snapshot(st, WEAK) == before


# --- the read-only evidence search -----------------------------------------------------------------------------------------------------
def test_the_evidence_search_reports_hits_and_writes_nothing(st):
    j, done = captcha_job(), captcha_job(jid=ANOTHER, company="Example Motors", owner_checked={"outcome": "not_submitted", "at": OLD})
    st.put_job(j); st.put_job(done)
    before = (snapshot(st, j["id"]), snapshot(st, done["id"]), len(st.list_events(1000)))
    rows = unresolved.evidence_search(st.list_jobs(), receipt_fetch())
    assert [r["id"] for r in rows] == [UNCERTAIN] and rows[0]["hit"]["kind"] == "received"
    assert (snapshot(st, j["id"]), snapshot(st, done["id"]), len(st.list_events(1000))) == before


def test_the_search_script_refuses_without_gmail_or_with_another_mailbox(monkeypatch, capsys):
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("ues", Path(__file__).resolve().parents[1] / "scripts" / "unresolved_evidence_search.py")
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    monkeypatch.setattr(gmail_sync, "_service", lambda cfg: None)
    assert mod.main([]) == 2

    class Svc:
        def users(self):
            return self

        def getProfile(self, userId):
            return self

        def execute(self):
            return {"emailAddress": "someone.else@example.com"}
    monkeypatch.setattr(gmail_sync, "_service", lambda cfg: Svc())
    monkeypatch.setattr(reconcile, "gmail_fetcher", lambda svc, applicant=None: pytest.fail("must not search another mailbox"))
    assert mod.main([]) == 3 and "Refusing" in capsys.readouterr().out
