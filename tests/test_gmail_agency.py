"""Mail from a third party (a recruiting agency, a job-board message) that names an employer never changes that employer's application by
itself. It is offered to the owner as a suggested match. Platform addresses use a no-reply local part: only the domain and the display name
are judged, and the release scan allows no other address on a real domain. A status change needs mail whose sender ties it to the employer: the employer's own
name or domain, or the employer's hiring system with the employer named in the sender or subject. Fictional companies and addresses only."""
import pytest

from jobai import confirmation, gmail_sync
from jobai.confirmation import EMPLOYER, HIRING_SYSTEM, THIRD_PARTY, sender_link
from jobai.store import SqliteStore
from test_gmail_recruiter import _cfg, _fake_gmail, _job, _msg

JOB = {"company": "Example Co", "title": "Software Engineer"}


@pytest.mark.parametrize("sender,subject,kind,want", [
    ("Example Co Recruiting <jobs@mailer.test>", "Interview", "interview", EMPLOYER),             # the employer's name as the sender
    ("Sam Lee <sam@example.com>", "Quick chat", "interview", EMPLOYER),                           # the employer's own domain
    ("Sam Lee <sam@mail.example.test>", "Quick chat", "interview", EMPLOYER),
    ("Sam Lee <sam@examplehq.test>", "Quick chat", "interview", EMPLOYER),
    ("Sam Lee <sam@joinexample.test>", "Quick chat", "interview", EMPLOYER),
    ("no-reply@us.greenhouse-mail.io", "Thank you for applying to Example Co", "received", HIRING_SYSTEM),
    ("Example Co <no-reply@ashbyhq.com>", "Interview", "interview", EMPLOYER),
    ("no-reply@greenhouse.io", "Your application", "interview", THIRD_PARTY),                    # a hiring system that names no employer
    ("Pat Kim <pat@talentbridge-staffing.test>", "Software Engineer role at Example Co", "interview", THIRD_PARTY),   # an agency
    ("Pat Kim <pat@examplestaffing.test>", "Software Engineer role at Example Co", "interview", THIRD_PARTY),          # a name that only contains it
    ("Agency Recruiter <no-reply@workable.com>", "Software Engineer at Example Co: next steps", "interview", HIRING_SYSTEM),
    ("TalentBridge <no-reply@workable.com>", "Your application", "rejected", THIRD_PARTY),         # an agency's own hiring-system account
    ("Pat Kim via LinkedIn <no-reply@linkedin.com>", "Example Co opportunity", "interview", THIRD_PARTY),
    ("Example Co via LinkedIn <noreply@linkedin.com>", "Interview", "interview", THIRD_PARTY),
    ("LinkedIn <no-reply@linkedin.com>", "Your application was sent to Example Co", "received", HIRING_SYSTEM),
    ("LinkedIn <no-reply@linkedin.com>", "Your application to Example Co", "rejected", THIRD_PARTY),
])
def test_only_the_sender_ties_a_mail_to_the_employer(sender, subject, kind, want):
    assert sender_link(JOB, sender, subject, kind) == want


def _sync(tmp_path, monkeypatch, sender, subject, body, status="Applied"):
    st = SqliteStore(str(tmp_path / "a.sqlite"))
    st.put_job(_job("a", "Example Co", status=status))
    msgs = {"m": _msg("m", sender, subject, body, ts_ms=1795000000000)}
    monkeypatch.setattr(gmail_sync, "_service", lambda cfg: _fake_gmail(msgs))
    stats = gmail_sync.sync(st, _cfg())
    return st, stats


@pytest.mark.parametrize("subject,body", [
    ("Software Engineer role at Example Co", "Example Co would like to schedule an interview with you for the Software Engineer role. "
                                             "Please share your availability."),
    ("Example Co - Software Engineer", "Unfortunately Example Co has decided to move forward with other candidates for the Software Engineer role."),
    ("Example Co - Software Engineer", "Great news! Example Co would like to extend you an offer for the Software Engineer role."),
    ("Example Co update", "The Software Engineer position at Example Co has been filled."),
])
def test_agency_mail_naming_the_employer_and_the_role_is_a_suggestion_not_a_status_change(tmp_path, monkeypatch, subject, body):
    st, stats = _sync(tmp_path, monkeypatch, "Pat Kim <pat@talentbridge-staffing.test>", subject, body)
    job = st.get_job("a")
    assert job["status"] == "Applied" and not job.get("confirmed_at") and not job.get("closure") and not job.get("reply_draft")
    assert stats["suggested"] == 1 and stats["updated"] == 0 and stats["matched"] == 0
    ev = [e for e in st.list_events(30) if e["kind"] == "email_match_suggested"]
    assert len(ev) == 1 and ev[0]["job_id"] == "a" and ev[0]["company"] == "Example Co" and "status not changed" in ev[0]["note"]
    assert body not in str(ev[0])                                                       # the suggestion carries the subject and a hash, never the body
    from jobai import notify
    assert [n for n in notify.inbox(st, include_done=True) if n["category"] == "employer_reply"] == []


def test_an_agency_receipt_is_never_confirmation_evidence(tmp_path, monkeypatch):
    st, stats = _sync(tmp_path, monkeypatch, "Pat Kim <pat@talentbridge-staffing.test>", "Thank you for applying to Example Co",
                      "We have received your application for the Software Engineer role at Example Co.")
    assert not st.get_job("a").get("confirmed_at") and stats["suggested"] == 1


def test_the_same_mail_from_the_employer_does_change_the_status(tmp_path, monkeypatch):
    st, stats = _sync(tmp_path, monkeypatch, "Sam Lee <sam@example.com>", "Software Engineer role at Example Co",
                      "We would like to schedule an interview with you for the Software Engineer role. Please share your availability.")
    assert st.get_job("a")["status"] == "Phone Screen" and stats["updated"] == 1 and stats["suggested"] == 0


def test_a_hiring_system_mail_that_names_the_employer_changes_the_status(tmp_path, monkeypatch):
    st, _ = _sync(tmp_path, monkeypatch, "Example Co <no-reply@us.greenhouse-mail.io>", "Your application to Example Co",
                  "Unfortunately, we have decided to move forward with other candidates for the Software Engineer role.")
    assert st.get_job("a")["status"] == "Rejected"


def test_a_job_board_message_from_a_recruiter_is_a_suggestion(tmp_path, monkeypatch):
    st, stats = _sync(tmp_path, monkeypatch, "Pat Kim via LinkedIn <no-reply@linkedin.com>", "Software Engineer at Example Co",
                      "Hi! Example Co would like to set up a call about the Software Engineer role. Are you available for a chat this week?")
    assert st.get_job("a")["status"] == "Applied" and stats["suggested"] == 1


def test_a_short_or_missing_company_name_is_never_strong_evidence():
    assert sender_link({"company": "AB"}, "AB <ab@ab.test>", "AB", "interview") == THIRD_PARTY
    assert sender_link({"company": ""}, "x@y.test", "", "interview") == THIRD_PARTY
    assert confirmation.THIRD_PARTY == THIRD_PARTY
