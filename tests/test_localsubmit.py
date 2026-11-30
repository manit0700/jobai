"""One owner-approved local submission (localsubmit.py): only with a fresh, unused approval for that exact job, only while production is paused,
only after a clean local-prepare, through the cloud's own QA, claim and record-keeping, and never twice."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from jobai import cli, evidence_store, localsubmit, pipeline
from jobai.applier import Result
from jobai.config import load_config
from jobai.store import SqliteStore

CONFIRM = {"kind": "confirmation_page", "text": "Thank you for applying", "form_gone": True}


@pytest.fixture
def store(tmp_path):
    s = SqliteStore(str(tmp_path / "t.db"))
    s.set_setting("paused", True)
    return s


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBAI_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("JOBAI_BUCKET", raising=False)
    monkeypatch.setattr(evidence_store, "ensure", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "make_qa", lambda store_, job_, prof, resume: (lambda page, rows: {"verdict": "PASS"}))
    return load_config()


@pytest.fixture
def job(store, tmp_path):
    from tests.test_apply_safety import open_job
    pdf = tmp_path / "r.pdf"; pdf.write_bytes(b"%PDF-1.4 t")
    j = {**open_job("v1", company="Halbrook"), "resume_pdf": str(pdf),
         "local_prep": {"outcome": "dry_run_ok", "qa_verdict": "PASS", "at": "2026-11-25T20:30:49+00:00"}}
    store.put_job(j)
    return j


def engine_returning(res, seen=None):
    def engine(items, prof, submit, headless=True):
        if seen is not None:
            seen.update(submit=submit, items=items)
        it = items[0]
        if it["claim_fn"]() is False:                         # the engine takes the claim right before the click
            return [(it, Result("failed", "not submitted: the attempt could not be recorded first", 20, []))]
        return [(it, res)]
    return engine


def test_without_an_owner_approval_nothing_is_attempted(store, cfg, job):
    called = []
    out = localsubmit.submit_one(store, cfg, "v1", apply_fn=lambda *a, **k: called.append(1) or [])
    assert out["refused"] == "no owner approval to submit is recorded" and not called and out["submit"] is False
    assert store.get_job("v1")["status"] == "Not applied"


def test_an_approval_for_another_job_or_an_expired_one_is_refused(store, cfg, job):
    localsubmit.approve(store, "other", by="owner, in chat")
    assert "different job" in localsubmit.submit_one(store, cfg, "v1", apply_fn=lambda *a, **k: [])["refused"]
    localsubmit.approve(store, "v1", by="owner, in chat", now=datetime.now(timezone.utc) - timedelta(minutes=localsubmit.APPROVAL_TTL_MIN + 1))
    assert "expired" in localsubmit.submit_one(store, cfg, "v1", apply_fn=lambda *a, **k: [])["refused"]


def test_it_runs_only_while_production_is_paused(store, cfg, job):
    store.set_setting("paused", False)
    localsubmit.approve(store, "v1", by="owner, in chat")
    out = localsubmit.submit_one(store, cfg, "v1", apply_fn=lambda *a, **k: [])
    assert "not paused" in out["refused"]


def test_it_needs_a_clean_local_prepare_with_a_qa_pass_first(store, cfg, job):
    store.put_job({**job, "local_prep": {"outcome": "held", "qa_verdict": "NOT_RUN"}})
    localsubmit.approve(store, "v1", by="owner, in chat")
    assert "clean dry run" in localsubmit.submit_one(store, cfg, "v1", apply_fn=lambda *a, **k: [])["refused"]


def test_an_already_submitted_or_uncertain_job_is_never_submitted_again(store, cfg, job):
    localsubmit.approve(store, "v1", by="owner, in chat")
    store.put_job({**job, "status": "Applied", "applied_at": "2026-11-25T00:00:00+00:00"})
    assert "does not allow applying" in localsubmit.submit_one(store, cfg, "v1", apply_fn=lambda *a, **k: [])["refused"]
    store.put_job({**job, "submit_claim": {"token": "x", "at": "2026-11-25T00:00:00+00:00"}})
    assert "claim" in localsubmit.submit_one(store, cfg, "v1", apply_fn=lambda *a, **k: [])["refused"]


def test_a_confirmed_submission_is_recorded_as_applied_with_the_cloud_record_and_the_approval_is_spent(store, cfg, job):
    localsubmit.approve(store, "v1", by="owner, in chat")
    seen = {}
    out = localsubmit.submit_one(store, cfg, "v1", apply_fn=engine_returning(Result("submitted", "confirmation page detected", 27, [], confirmation=CONFIRM), seen))
    assert seen["submit"] is True and len(seen["items"]) == 1 and seen["items"][0]["id"] == "v1"
    j = store.get_job("v1")
    assert out["outcome"] == "submitted" and out["status"] == "Applied" and j["applied_at"] and j["confirmation"] == CONFIRM
    assert j["submit_claim"] is None and j["attempts"] == 1
    assert store.get_setting(localsubmit.SETTING)["run"]                       # the approval is used up
    again = localsubmit.submit_one(store, cfg, "v1", apply_fn=lambda *a, **k: pytest.fail("must not run twice"))
    assert again["refused"]


def test_a_submit_with_no_confirmation_is_held_as_uncertain_never_applied(store, cfg, job):
    localsubmit.approve(store, "v1", by="owner, in chat")
    out = localsubmit.submit_one(store, cfg, "v1", apply_fn=engine_returning(Result("submitted", "looked fine", 27, [])))
    j = store.get_job("v1")
    assert out["status"] == "Held" and j["last_code"] == "SUBMIT_UNCONFIRMED" and not j.get("applied_at")


def test_revoking_the_approval_before_the_click_stops_the_attempt(store, cfg, job):
    localsubmit.approve(store, "v1", by="owner, in chat")

    def engine(items, prof, submit, headless=True):
        localsubmit.revoke(store)                             # the owner changes their mind while the form is being filled
        claimed = items[0]["claim_fn"]()
        assert claimed is False and items[0]["claim_fn"].refused == "approval"
        return [(items[0], Result("failed", "not submitted: the attempt could not be recorded first", 20, []))]
    out = localsubmit.submit_one(store, cfg, "v1", apply_fn=engine)
    j = store.get_job("v1")
    assert out["outcome"] == "failed" and j["status"] == "Not applied" and not j.get("submit_claim") and not j.get("applied_at")


def test_an_engine_crash_after_the_claim_leaves_the_claim_for_the_stale_claim_recovery(store, cfg, job):
    localsubmit.approve(store, "v1", by="owner, in chat")

    def engine(items, prof, submit, headless=True):
        assert items[0]["claim_fn"]() is True
        raise RuntimeError("browser died after the click")
    out = localsubmit.submit_one(store, cfg, "v1", apply_fn=engine)
    assert out["outcome"] == "error" and store.get_job("v1")["submit_claim"]        # never silently 'Not applied': recovery holds it as uncertain


def test_the_cli_takes_exactly_one_id_and_approval_needs_who_approved(store, cfg, job, monkeypatch, capsys):
    monkeypatch.setattr(cli, "open_store", lambda c: store, raising=False)
    assert cli.main(["jobai", "local-submit", "--id=a,b"]) == 2
    assert cli.main(["jobai", "local-submit-approve", "--id=v1"]) == 2
    assert store.get_setting(localsubmit.SETTING, None) is None


def test_a_visible_window_waits_for_the_owner_at_a_code_prompt_and_headless_does_not(store, cfg, job):
    for headless in (True, False):
        store.put_job({**job, "status": "Not applied", "submit_claim": None, "applied_at": None})
        localsubmit.approve(store, "v1", by="owner, in chat")
        seen = {}
        localsubmit.submit_one(store, cfg, "v1", headless=headless, apply_fn=engine_returning(Result("held", "email verification code required", 27, [], code="EMAIL_CODE_REQUIRED"), seen))
        code_fn = seen["items"][0].get("code_fn")
        if headless:
            assert code_fn is None
        else:
            assert code_fn.owner_types is True and code_fn() is None and code_fn.timeout_s == localsubmit.OWNER_CODE_TIMEOUT_S


def test_a_job_the_owner_found_not_submitted_waits_in_manual_and_can_be_submitted_once_approved(store, cfg, job):
    store.put_job({**job, "status": "Manual", "owner_checked": {"outcome": "not_submitted", "at": "2026-11-25T21:34:21+00:00"}})
    localsubmit.approve(store, "v1", by="owner, in chat")
    out = localsubmit.submit_one(store, cfg, "v1", headless=False, apply_fn=engine_returning(Result("submitted", "confirmation page detected", 27, [], confirmation=CONFIRM)))
    assert out["status"] == "Applied", out


def test_the_code_alert_only_shows_a_notification_and_never_raises(monkeypatch):
    import subprocess
    import sys
    calls = []
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(subprocess, "run", lambda args, **k: calls.append(args))
    localsubmit.OwnerCode().on_prompt()
    assert calls and calls[0][0] == "osascript" and "display notification" in calls[0][2] and "keystroke" not in calls[0][2]


# --- audit 2026-11-26: an active pilot's limits apply to an owner-approved local submit too --------------------------------------------------------------------
def test_an_active_pilot_refuses_a_platform_it_does_not_allow(store, cfg, job):
    from jobai import pilot
    pilot.start(store, "owner", allowed_ats=["lever"])
    localsubmit.approve(store, "v1", by="owner, in chat")
    out = localsubmit.submit_one(store, cfg, "v1", apply_fn=lambda *a, **k: pytest.fail("must not run"))
    assert "does not allow the platform 'greenhouse'" in out["refused"] and out["submit"] is False
    assert any(e["kind"] == "local_submit_refused" for e in store.list_events(20, "v1"))
    assert store.get_setting(localsubmit.SETTING)["run"] is None                 # the approval is not spent by a refusal


def test_an_active_pilot_refuses_when_its_daily_cap_is_used(store, cfg, job):
    from jobai import pilot
    from datetime import datetime, timezone
    store.put_job({"id": "t1", "company": "Other", "title": "SWE", "status": "Applied", "ats": "greenhouse", "confirmation": {"kind": "page"},
                   "applied_at": (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat(timespec="seconds")})     # applied today, before the pilot: uses today's cap only
    pilot.start(store, "owner", daily_cap=1)
    localsubmit.approve(store, "v1", by="owner, in chat")
    out = localsubmit.submit_one(store, cfg, "v1", apply_fn=lambda *a, **k: pytest.fail("must not run"))
    assert out["refused"] == "the pilot's daily cap is reached"


def test_an_active_pilot_refuses_when_its_total_is_used(store, cfg, job):
    from jobai import pilot
    pilot.start(store, "owner", total_limit=1)
    p = pilot.get(store)
    store.put_job({"id": "t1", "company": "Other", "title": "SWE", "status": "Held", "ats": "greenhouse", "last_reason": "submit clicked, no confirmation",
                   "attempt_at": p["started_at"], "attempts": 1})
    localsubmit.approve(store, "v1", by="owner, in chat")
    out = localsubmit.submit_one(store, cfg, "v1", apply_fn=lambda *a, **k: pytest.fail("must not run"))
    assert "pilot" in out["refused"]


def test_an_active_pilot_with_room_lets_the_approved_submit_go_ahead(store, cfg, job):
    from jobai import pilot
    pilot.start(store, "owner")
    localsubmit.approve(store, "v1", by="owner, in chat")
    out = localsubmit.submit_one(store, cfg, "v1", apply_fn=engine_returning(Result("submitted", "confirmation page detected", 27, [], confirmation=CONFIRM)))
    assert out["status"] == "Applied", out


def test_a_possible_repost_is_refused_with_the_reason_until_the_owner_approves_it(store, cfg, job):
    from jobai import repost
    gh = "https://boards.greenhouse.io/halbrook/jobs/{}"
    store.put_job({**job, "url": gh.format(222), "apply_url": gh.format(222)})
    store.put_job({**job, "id": "sent", "url": gh.format(111), "apply_url": gh.format(111), "status": "Applied",
                   "applied_at": (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(), "confirmation": CONFIRM})
    localsubmit.approve(store, "v1", by="owner, in chat")
    out = localsubmit.submit_one(store, cfg, "v1", apply_fn=lambda *a, **k: pytest.fail("a possible repost must not be attempted"))
    assert out["refused"].startswith("possible repost, not approved") and "repost-approve --id=v1 --anchor=sent" in out["refused"]
    assert store.get_setting(localsubmit.SETTING)["run"] is None                       # the submit approval was not used up
    repost.approve_repost(store, "v1", by="owner, in chat", anchors=["sent"])
    seen = {}
    out = localsubmit.submit_one(store, cfg, "v1", apply_fn=engine_returning(Result("submitted", "confirmation page detected", 27, [], confirmation=CONFIRM), seen))
    assert out["outcome"] == "submitted" and seen["items"][0]["id"] == "v1"


def test_the_repost_approve_cli_needs_who_approved_and_records_the_anchor(store, cfg, job, monkeypatch, capsys):
    monkeypatch.setattr(cli, "open_store", lambda c: store, raising=False)
    assert cli.main(["jobai", "repost-approve", "--id=v1"]) == 2 and not store.get_job("v1").get("repost_cleared")
    assert cli.main(["jobai", "repost-approve", "--id=v1", "--by=owner, in chat", "--anchor=sent"]) == 0
    assert store.get_job("v1")["repost_cleared"]["anchors"] == ["sent"] and store.get_job("v1")["status"] == "Not applied"


# --- owner decisions 2026-11-28: exclusions win over approvals; SmartRecruiters is manual-only ------------------------------------------------------

def test_an_excluded_company_cannot_be_approved(store, cfg, job):
    from jobai import exclusions
    exclusions.add(store, "company", "halbrook", by="owner")
    with pytest.raises(ValueError, match="excluded by the owner"):
        localsubmit.approve(store, "v1", by="owner, in chat")
    assert not store.get_setting(localsubmit.SETTING, None)


def test_an_exclusion_added_after_the_approval_refuses_the_submit_before_any_page_opens(store, cfg, job):
    from jobai import exclusions, localq
    localsubmit.approve(store, "v1", by="owner, in chat")
    exclusions.add(store, "host", "boards.example.test", by="owner")
    out = localsubmit.submit_one(store, cfg, "v1", apply_fn=lambda *a, **k: pytest.fail("an excluded job must never be opened"))
    assert "excluded by the owner" in out["refused"] and out["submit"] is False
    assert store.get_job("v1")["status"] == "Not applied" and not store.get_job("v1").get("applied_at")
    [row] = [r for r in localq.build(store, cfg) if r["id"] == "v1"] or [None]
    assert row is None or (row["readiness"] == localq.BLOCKED and row["blocker"] == "EXCLUDED")


def test_an_exclusion_added_while_the_form_is_filled_stops_the_approved_click(store, cfg, job):
    from jobai import exclusions
    localsubmit.approve(store, "v1", by="owner, in chat")

    def engine(items, prof, submit, headless=True):
        exclusions.add(store, "company", "HALBROOK", by="owner")          # the owner excludes it mid-run, any case
        assert items[0]["claim_fn"]() is False
        return [(items[0], Result("failed", "not submitted: the attempt could not be recorded first", 20, []))]
    out = localsubmit.submit_one(store, cfg, "v1", apply_fn=engine)
    j = store.get_job("v1")
    assert out["outcome"] == "failed" and not j.get("applied_at") and not j.get("submit_claim")
    assert any(e["kind"] == "submit_claim" and "excluded" in str(e.get("why", "")) for e in store.list_events(50))


def test_unreadable_exclusion_lists_fail_closed_for_an_approved_submit(store, cfg, job, monkeypatch):
    from jobai import exclusions
    localsubmit.approve(store, "v1", by="owner, in chat")
    monkeypatch.setattr(exclusions, "matcher", lambda s: 1 / 0)
    out = localsubmit.submit_one(store, cfg, "v1", apply_fn=lambda *a, **k: pytest.fail("must not open"))
    assert "could not be read" in out["refused"]


def test_a_smartrecruiters_job_is_manual_only_and_never_prepared_or_submitted_locally(store, cfg, tmp_path):
    from jobai import localq
    from tests.test_apply_safety import open_job
    pdf = tmp_path / "s.pdf"; pdf.write_bytes(b"%PDF-1.4 s")
    store.put_job({**open_job("s1", company="Orbit", ats="smartrecruiters", url="https://jobs.smartrecruiters.com/Orbit/1",
                              apply_url="https://jobs.smartrecruiters.com/Orbit/1"), "status": "Manual", "resume_pdf": str(pdf),
                   "local_prep": {"outcome": "dry_run_ok", "qa_verdict": "PASS"}})
    [row] = [r for r in localq.build(store, cfg) if r["id"] == "s1"]
    assert row["readiness"] == localq.BLOCKED and row["blocker"] == "MANUAL_ONLY" and "by hand" in row["next_action"]
    prep = localq.prepare(store, cfg, ["s1"], apply_fn=lambda *a, **k: pytest.fail("must not fill a manual-only form"))
    assert prep["refused"] and "MANUAL_ONLY" in prep["refused"][0]["reason"]
    localsubmit.approve(store, "s1", by="owner, in chat")
    out = localsubmit.submit_one(store, cfg, "s1", apply_fn=lambda *a, **k: pytest.fail("must not submit a manual-only form"))
    assert "MANUAL_ONLY" in out["refused"]
