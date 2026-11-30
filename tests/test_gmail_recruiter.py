from jobai.gmail_sync import classify, apply_signal
from jobai.recruiter import compose, draft_outreach
from jobai.store import SqliteStore, set_status


def test_classify():
    assert classify("Update on your application", "Unfortunately, we will not be moving forward.") == "rejected"
    assert classify("Thank you for applying to Acme", "We've received your application.") == "received"
    assert classify("Next steps", "Please complete the HackerRank assessment within 7 days") == "oa"
    assert classify("Interview", "We'd like to schedule a call. Please share your availability.") == "interview"
    assert classify("Thanks for applying", "Thank you for your interest. Unfortunately we are pursuing other candidates") == "rejected"
    assert classify("Newsletter", "Our weekly digest") is None


def _job(id, company, status="Applied", applied="2026-11-15T10:00:00+00:00"):
    return {"id": id, "company": company, "title": "Software Engineer", "status": status, "applied_at": applied,
            "ats": "greenhouse", "match": 90, "sponsorship": "silent", "track": "AI"}


def test_status_moves_forward_only(tmp_path):
    st = SqliteStore(str(tmp_path / "t.sqlite")); j = _job("a", "Northwind"); st.put_job(j)
    assert apply_signal(st, j, "interview", "s") == "Phone Screen"
    j = st.get_job("a"); assert apply_signal(st, j, "oa", "s") is None          # does not go backward
    assert apply_signal(st, j, "rejected", "s") == "Rejected"


def test_outreach_drafts_fit_linkedin_limit_and_dedupe(tmp_path):
    st = SqliteStore(str(tmp_path / "t.sqlite")); st.put_job(_job("a", "Northwind"))
    from jobai.config import load_config
    assert draft_outreach(st, load_config(), per_day=8)["drafted"] == 1
    assert draft_outreach(st, load_config(), per_day=8)["drafted"] == 0          # not drafted twice
    o = st.get_job("a")["outreach"]
    assert len(o["linkedin_note"]) <= 300 and o["status"] == "draft" and "linkedin.com/search" in o["search_recruiter"]


def test_confirmation_email_upgrades_unconfirmed_hold(tmp_path):
    st = SqliteStore(str(tmp_path / "t.sqlite"))
    j = _job("a", "Northwind", status="Held"); j["last_reason"] = "submit clicked but no confirmation seen; check manually"
    st.put_job(j)
    assert apply_signal(st, j, "received", "Thanks for applying to Northwind") == "Applied"
    assert st.get_job("a")["status"] == "Applied"


APPLICANT = "applicant@example.test"                     # a fake address: tests never use a real mailbox


def _cfg():
    import dataclasses
    from jobai.config import load_config
    return dataclasses.replace(load_config(), applicant_email=APPLICANT)


def _msg(mid, sender, subject, body, to=APPLICANT, ts_ms=0):
    import base64
    headers = [{"name": "From", "value": sender}, {"name": "Subject", "value": subject}] + ([{"name": "To", "value": to}] if to is not None else [])
    return {"id": mid, "snippet": body, "internalDate": str(ts_ms), "payload": {"headers": headers, "mimeType": "text/plain",
            "body": {"data": base64.urlsafe_b64encode(body.encode()).decode()}}}


def _now_ms():
    import time
    return int(time.time() * 1000)


def _fake_gmail(msgs, asked=None):
    """A mocked Gmail service: list returns every message, get returns it (and records which headers were asked for)."""
    class Exec:
        def __init__(s, v): s.v = v
        def execute(s): return s.v
    class Msgs:
        def list(s, **k): return Exec({"messages": [{"id": i} for i in msgs]})
        def get(s, userId, id, format, metadataHeaders=None):
            if asked is not None and metadataHeaders is not None:
                asked.append(list(metadataHeaders))
            return Exec(msgs[id])
    class Users:
        def messages(s): return Msgs()
    class Svc:
        def users(s): return Users()
    return Svc()


def test_sync_end_to_end_with_fake_gmail(tmp_path, monkeypatch):
    """Regression: events logged by sync must not collide with add_event's own arguments."""
    from jobai import gmail_sync
    msgs = {"1": _msg("1", "Northwind Recruiting <jobs@northwind.test>", "Interview", "We'd like to schedule a call. Share your availability.", to=f"Applicant <{APPLICANT}>"),
            "2": _msg("2", "noreply@unknownco.example", "Update", "Unfortunately we will not be moving forward."),
            "3": _msg("3", "news@example.org", "Digest", "weekly newsletter")}
    asked = []
    st = SqliteStore(str(tmp_path / "g.sqlite")); st.put_job(_job("a", "Northwind, Inc."))
    monkeypatch.setattr(gmail_sync, "_service", lambda cfg: _fake_gmail(msgs, asked))
    stats = gmail_sync.sync(st, _cfg())
    assert stats["messages"] == 3 and stats["matched"] == 1 and stats["unmatched"] == 2 and stats["updated"] == 1 and stats["complete"]
    assert st.get_job("a")["status"] == "Phone Screen" and st.get_job("a")["needs_reply"] is True
    assert asked and all("To" in h for h in asked)                                       # the recipient header is fetched with the metadata


def test_sync_ignores_mail_not_addressed_to_the_applicant(tmp_path, monkeypatch):
    from jobai import gmail_sync
    j = _job("a", "Northwind", status="Held"); j["last_reason"] = "submit clicked but no confirmation seen; check manually"
    msgs = {"1": _msg("1", "jobs@northwind.test", "Thank you for applying to Northwind", "We received your application.", to="someone.else@example.test"),
            "2": _msg("2", "jobs@northwind.test", "Thank you for applying to Northwind", "We received your application.", to=None),
            "3": _msg("3", "jobs@northwind.test", "Thank you for applying to Northwind", "We received your application.", to="not" + APPLICANT)}
    st = SqliteStore(str(tmp_path / "t.sqlite")); st.put_job(j)
    monkeypatch.setattr(gmail_sync, "_service", lambda cfg: _fake_gmail(msgs))
    stats = gmail_sync.sync(st, _cfg())
    got = st.get_job("a")
    assert stats["not_to_applicant"] == 3 and stats["matched"] == 0
    assert got["status"] == "Held" and not got.get("confirmed_at") and not got.get("confirmation")
    msgs["4"] = _msg("4", "jobs@northwind.test", "Thank you for applying to Northwind", "We received your application.", to=f"Me <{APPLICANT.upper()}>, hr@northwind.test",
                     ts_ms=_now_ms())                                                    # Gmail dates every message; an undated receipt is no evidence
    gmail_sync.sync(st, _cfg())
    assert st.get_job("a")["status"] == "Applied" and st.get_job("a")["confirmed_at"]     # the same receipt, addressed to the applicant, confirms


def test_sync_company_level_receipt_naming_another_role_does_not_stamp_this_job(tmp_path, monkeypatch):
    from jobai import gmail_sync
    mine = {**_job("a", "Northwind", status="Applied"), "title": "Backend Engineer", "mode": "manual"}
    other = {**_job("b", "Northwind", status="Skipped"), "title": "Data Scientist"}         # not a sync candidate, so the match is company-level
    msgs = {"1": _msg("1", "jobs@northwind.test", "Thank you for applying to Northwind", "We received your application for Data Scientist.")}
    st = SqliteStore(str(tmp_path / "t.sqlite")); st.put_job(mine); st.put_job(other)
    monkeypatch.setattr(gmail_sync, "_service", lambda cfg: _fake_gmail(msgs))
    stats = gmail_sync.sync(st, _cfg())
    assert stats["matched"] == 0 and not st.get_job("a").get("confirmed_at")
    msgs["2"] = _msg("2", "jobs@northwind.test", "Thank you for applying to Northwind", "We received your application.", ts_ms=_now_ms())
    gmail_sync.sync(st, _cfg())
    assert st.get_job("a")["confirmed_at"]                                               # a plain company-level receipt still counts


def test_reconcile_fetcher_asks_for_the_recipient_and_drops_mail_to_someone_else():
    from jobai import reconcile
    msgs = {"1": _msg("1", "jobs@northwind.test", "Thank you for applying to Northwind", "x", ts_ms=1_790_000_000_000),
            "2": _msg("2", "jobs@northwind.test", "Thank you for applying to Northwind", "x", to="other@example.test"),
            "3": _msg("3", "jobs@northwind.test", "Thank you for applying to Northwind", "x", to=None)}
    asked = []
    out = reconcile.gmail_fetcher(_fake_gmail(msgs, asked), APPLICANT)("Northwind", 0)
    assert [m["id"] for m in out] == ["1"] and out[0]["to"] == APPLICANT and out[0]["ts"] == 1_790_000_000
    assert asked and all("To" in h for h in asked)


def test_sync_survives_rate_limit_and_keeps_progress(tmp_path, monkeypatch):
    from googleapiclient.errors import HttpError
    from jobai import gmail_sync
    from jobai.config import load_config

    class Resp:
        status = 403
        reason = "quota"
    class Exec:
        def execute(s): raise HttpError(Resp(), b"quota")
    class Msgs:
        def list(s, **k):
            class L:
                def execute(self): return {"messages": [{"id": "1"}]}
            return L()
        def get(s, **k): return Exec()
    class Users:
        def messages(s): return Msgs()
    class Svc:
        def users(s): return Users()

    st = SqliteStore(str(tmp_path / "r.sqlite")); st.put_job(_job("a", "Northwind"))
    monkeypatch.setattr(gmail_sync, "_service", lambda cfg: Svc())
    monkeypatch.setattr(gmail_sync.time, "sleep", lambda s: None)
    stats = gmail_sync.sync(st, load_config())            # must not raise
    assert stats["complete"] is False and "403" in stats["stopped"]
    assert st.get_setting("gmail_last_sync") is None       # progress marker not advanced, next run retries


def test_expired_gmail_token_does_not_crash(tmp_path, monkeypatch):
    from google.auth.exceptions import RefreshError
    from jobai import gmail_sync
    from jobai.config import load_config

    class Msgs:
        def list(s, **k): raise RefreshError("invalid_grant: Token has been expired or revoked.")
    class Users:
        def messages(s): return Msgs()
    class Svc:
        def users(s): return Users()
    st = SqliteStore(str(tmp_path / "x.sqlite"))
    monkeypatch.setattr(gmail_sync, "_service", lambda cfg: Svc())
    out = gmail_sync.sync(st, load_config())
    assert "expired" in out["skipped"]
    assert any(e["kind"] == "gmail_token_expired" for e in st.list_events(5))


def test_confirmation_upgrades_verification_code_hold(tmp_path):
    st = SqliteStore(str(tmp_path / "v.sqlite"))
    j = _job("a", "Cinderhaul", status="Held"); j["last_reason"] = "email verification code required"
    st.put_job(j)
    assert apply_signal(st, j, "received", "Thank you for applying to Cinderhaul") == "Applied"


def test_acknowledgment_boilerplate_is_not_an_interview_or_rejection():
    ack = ("Hi Alex, thank you for applying to Acme. If your background is a match, we will reach out to schedule a call. "
           "Unfortunately we are unable to respond to every applicant individually.")
    assert classify("Thank you for applying to Acme", ack) == "received"
    assert classify("Security code for your application to Acme", "Copy this code: aB3dE5gH") is None      # sent before acceptance: not a receipt
    assert classify("Update on your application", "After careful review we will not be moving forward with your application.") == "rejected"
    assert classify("Next steps", "We'd like to schedule a call with you on Tuesday. Please share your availability.") == "interview"
    assert classify("Update", "If selected, we will schedule an interview with you.") is None
