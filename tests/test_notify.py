"""Notifications: the six triggers, no duplicates, resolution, and the guarantee that nothing leaves the system unless the owner approved it."""
import json
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from jobai import alerts, formdiag as fd, notify
from jobai.config import load_config
from jobai.store import SqliteStore

CFG = load_config()


@pytest.fixture
def st(tmp_path, monkeypatch):
    monkeypatch.delenv("NOTIFY_WEBHOOK_URL", raising=False)

    def no_network(*a, **k):
        raise AssertionError("a notification tried to use the network")
    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    s = SqliteStore(str(tmp_path / "n.sqlite"))
    s.put_job({"id": "cap", "company": "Acme", "title": "SWE", "status": "Held", "last_code": fd.CAPTCHA_PRESENT})
    s.put_job({"id": "unc", "company": "Beta", "title": "SWE", "status": "Held", "last_code": fd.SUBMIT_UNCONFIRMED})
    s.put_job({"id": "imm", "company": "Gamma", "title": "SWE", "status": "Held", "unanswered": ["Are you legally eligible to work in the United States?*"]})
    s.put_job({"id": "ok", "company": "Fine", "title": "SWE", "status": "Applied"})
    return s


def cats(rows):
    return {n["category"] for n in rows}


def test_each_trigger_creates_one_inbox_item(st):
    alerts.alert(st, "critical", "RUN_ABORTED", "The apply run ended early.")
    st.add_event(None, "pilot_tripped", why="1 uncertain submission(s) during the pilot")
    r = notify.scan(st, CFG)
    got = cats(r["new"])
    assert {"captcha_mfa", "uncertain_submission", "immigration_approval", "critical_failure", "pilot_paused"} <= got
    assert "system_health" in got                                         # a critical alert also degrades the status
    assert not any(n.get("job_id") == "ok" for n in r["new"])             # an applied job is never an item


def test_a_second_scan_creates_nothing_and_a_cleared_condition_resolves(st):
    first = notify.scan(st, CFG)
    again = notify.scan(st, CFG)
    assert first["new"] and again["new"] == []
    from jobai.store import update_job
    update_job(st, "cap", status="Skipped", last_code=None)
    r = notify.scan(st, CFG)
    assert r["resolved"] >= 1
    assert all(n["job_id"] != "cap" for n in notify.inbox(st))


def test_acknowledge_removes_from_the_open_list_and_reports_who(st):
    notify.scan(st, CFG)
    nid = notify.inbox(st)[0]["id"]
    assert notify.ack(st, nid, "owner") == 1
    assert nid not in {n["id"] for n in notify.inbox(st)} and any(n["id"] == nid and n["ack"]["by"] == "owner" for n in notify.inbox(st, include_done=True))
    assert notify.ack(st, "all") >= 1 and notify.summary(st)["open"] == 0


def test_a_disabled_category_is_not_notified(st):
    notify.set_config(st, {"categories": {"captcha_mfa": {"enabled": False}}})
    assert "captcha_mfa" not in cats(notify.scan(st, CFG)["new"])


def test_nothing_leaves_the_system_by_default(st):
    """The urlopen stub raises if anything tries the network."""
    assert notify.summary(st)["channels"]["webhook"]["active"] is False
    r = notify.scan(st, CFG)
    assert r["external"]["sent"] is False


def test_the_log_channel_writes_ids_not_names(st, caplog):
    with caplog.at_level("WARNING", logger="jobai.notify"):
        notify.scan(st, CFG)
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "jobai_notification" in text and "Acme" not in text and "Gamma" not in text


@pytest.mark.parametrize("approved,enabled,url", [(False, True, True), (True, False, True), (True, True, False)])
def test_the_webhook_needs_approval_the_channel_and_a_destination(st, monkeypatch, approved, enabled, url):
    if url:
        monkeypatch.setenv("NOTIFY_WEBHOOK_URL", "https://example.invalid/hook")
    if approved:
        notify.approve_external(st, "owner")
    notify.set_config(st, {"channels": {"webhook": {"enabled": enabled}}})
    st.put_job({"id": "late", "company": "Late", "title": "SWE", "status": "Held", "last_code": fd.CAPTCHA_PRESENT})
    assert notify.scan(st, CFG)["external"]["sent"] is False            # and the stub proves no request was attempted


def test_the_dashboard_cannot_grant_external_approval(st):
    notify.set_config(st, {"external_approved": True, "channels": {"webhook": {"enabled": True}}}, "dashboard")
    assert notify.get_config(st)["external_approved"] is False


def test_approved_webhook_sends_a_counts_only_digest_and_never_the_backlog(st, monkeypatch):
    monkeypatch.setenv("NOTIFY_WEBHOOK_URL", "https://example.invalid/hook")
    notify.scan(st, CFG)                                                # the backlog exists before approval
    sent = []

    class R:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: (sent.append(json.loads(req.data)), R())[1])
    notify.approve_external(st, "owner")
    notify.set_config(st, {"channels": {"webhook": {"enabled": True}}, "categories": {"captcha_mfa": {"channels": ["inbox", "log", "webhook"]}}})
    assert notify.scan(st, CFG)["external"]["sent"] is False and sent == []        # nothing from before the approval is sent
    st.put_job({"id": "new", "company": "SecretCo", "title": "Hidden Role", "status": "Held", "last_code": fd.CAPTCHA_PRESENT})
    r = notify.scan(st, CFG)
    assert r["external"]["sent"] is True and len(sent) == 1
    body = json.dumps(sent[0])
    assert "SecretCo" not in body and "Hidden Role" not in body and sent[0]["counts"] == {"captcha_mfa": 1}


def test_a_failing_webhook_never_breaks_the_scan(st, monkeypatch):
    monkeypatch.setenv("NOTIFY_WEBHOOK_URL", "https://example.invalid/hook")
    notify.approve_external(st, "owner")
    notify.set_config(st, {"channels": {"webhook": {"enabled": True}}, "categories": {"captcha_mfa": {"channels": ["inbox", "webhook"]}}})
    st.put_job({"id": "n2", "company": "X", "title": "Y", "status": "Held", "last_code": fd.CAPTCHA_PRESENT})
    r = notify.scan(st, CFG)                                           # urlopen raises: delivery fails quietly, the inbox still has the item
    assert r["external"]["sent"] is False and any(n["job_id"] == "n2" for n in notify.inbox(st))


def test_notifications_count_uncertain_and_waiting_submissions_the_way_the_dashboard_does(tmp_path, monkeypatch):
    """Live data kept most records that may have been submitted in status 'Manual' with a recovery_state, not as Held/SUBMIT_UNCONFIRMED. The inbox must not miss them."""
    from jobai import controlcenter
    monkeypatch.delenv("NOTIFY_WEBHOOK_URL", raising=False)
    s = SqliteStore(str(tmp_path / "u.sqlite"))
    s.put_job({"id": "u1", "company": "A", "title": "SWE", "status": "Manual", "recovery_state": "MANUAL_REVIEW_REQUIRED", "last_reason": "submit clicked but no confirmation seen; check manually"})
    s.put_job({"id": "u2", "company": "B", "title": "SWE", "status": "Manual", "recovery_state": "CAPTCHA_REQUIRED", "last_reason": "captcha challenge after submit"})
    s.put_job({"id": "w1", "company": "C", "title": "SWE", "status": "Manual", "recovery_state": "CAPTCHA_REQUIRED", "last_reason": "captcha on the form"})
    s.put_job({"id": "done", "company": "D", "title": "SWE", "status": "Applied", "recovery_state": "SUBMISSION_CONFIRMED", "last_reason": "submit clicked"})
    s.put_job({"id": "old", "company": "E", "title": "SWE", "status": "Applied", "last_reason": "submit clicked but no confirmation seen; check manually"})   # settled by evidence: no recovery state
    ev = controlcenter.evidence_block(s.list_jobs())
    got = {(n["category"], n["job_id"]) for n in notify.scan(s, CFG)["new"] if n["category"] in ("uncertain_submission", "captcha_mfa")}
    assert ev["uncertain"] == 2 and ev["waiting"] == 1
    assert got == {("uncertain_submission", "u1"), ("uncertain_submission", "u2"), ("captcha_mfa", "w1")}
