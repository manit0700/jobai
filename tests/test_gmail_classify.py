"""Interview, assessment, offer and rejection detection on fictional sample mail (Example Co). A rejection that mentions an interview or an offer is a
rejection; bulk mail is never an interview; an interview mail alone never turns a never-submitted application into a submitted one."""
import pytest

from jobai.gmail_sync import apply_signal, classify
from jobai.store import SqliteStore
from test_gmail_recruiter import _cfg, _fake_gmail, _job, _msg

REJECTIONS = [
    ("Your application to Example Co", "Thank you for taking the time to interview with us. Unfortunately, we won't be moving forward."),
    ("Update from Example Co", "Thank you for interviewing with our team. We have decided to move forward with other candidates."),
    ("Example Co update", "Unfortunately, we are unable to extend an offer at this time."),
    ("Example Co update", "We will not be extending an offer."),
    ("Example Co application", "After careful consideration we have chosen to pursue other applicants."),
    ("Example Co application", "We won't be moving forward with your candidacy, but we will keep your resume on file should a role open up."),
    ("Example Co application", "We are moving forward with candidates whose experience more closely matches the role."),
    ("Example Co application", "We have decided not to advance your application."),
    ("Example Co application", "Unfortunately, we are unable to move forward with your application."),
    ("Example Co update", "We've decided to go in a different direction."),
    ("Example Co", "Unfortunately, after your interview, the team has decided to proceed with another candidate."),
    ("Example Co", "The hiring team will not be proceeding with your application at this time."),
    # an explicit rejection that also says the role was filled is still a rejection (checked before a closure)
    ("Example Co update", "We have decided to move forward with other candidates, and the position has been filled."),
]
# The employer closed, filled or cancelled the position: "closed", a distinct outcome, never "rejected".
CLOSURES = [
    ("Example Co update", "This position has been filled."),
    ("Example Co application update", "We wanted to let you know that the role you applied for has been closed."),
    ("Update on the Software Engineer opening", "The requisition was cancelled due to a change in hiring plans."),
    ("Example Co", "We are no longer hiring for this position. Thank you for your interest."),
    ("Example Co", "The team has decided not to fill this position at this time."),
    ("Example Co careers", "The job posting you applied to is no longer available."),
]
INTERVIEWS = [
    ("Example Co interview", "Please pick a time: https://calendly.com/example/30min"),
    ("Next steps with Example Co", "We'd love to set up a 30 minute phone screen. Use this link to book a time: https://app.goodtime.io/x"),
    ("Interview invitation - Example Co", "We would like to invite you to an interview."),
    ("Example Co: schedule your interview", "Please use the link below to schedule your interview."),
    ("Re: Example Co role", "Are you available for a quick chat next week?"),
    ("Example Co interview", "We would like to move forward with you and schedule an interview. Please share your availability."),
    ("Example Co interview", "Thanks for applying! We'd like to invite you to a virtual onsite."),
]
ASSESSMENTS = [
    ("Next steps", "Here are the next steps: please complete the online assessment on HackerRank."),
    ("Example Co coding challenge", "Your CodeSignal assessment invitation is ready."),
    ("Your Example Co assessment", "Reminder: your assessment expires soon. Complete your assessment."),
    ("Thanks for applying to Example Co", "Next, please complete the online assessment within 5 days."),
]
OFFERS = [
    ("Your offer from Example Co", "We are thrilled to extend you an offer for the Software Engineer role. Your offer letter is attached."),
    ("Example Co - Offer Letter", "Please find your offer letter attached."),
    ("Example Co", "Congratulations! We're excited to offer you the position of Software Engineer."),
    ("Your offer from Example Co", "We're pleased to offer you the role. Unfortunately we are unable to offer you relocation assistance."),
]
NOTHING = [
    ("Recruiters at Example Co would like to connect", "Jobs you may like: Software Engineer at Example Co"),
    ("Example Co weekly newsletter", "Hear from our engineers. Join a webinar to speak with one of our recruiters."),
    ("Example Co: job alert", "New jobs at Example Co you may like. Book a time with our recruiters at our webinar."),
    ("Next steps", "Next steps will be shared once the team reviews applications."),
    ("Example Co", "Our offer: 20% off conference tickets"),
    ("Finish your application to Example Co", "You haven't submitted your application yet."),
    ("Example Co verification code", "Your verification code is 123456"),
]
RECEIPTS = [
    ("Thank you for applying to Example Co", "Candidates who are not selected will not be contacted."),
    ("Thank you for applying to Example Co", "We review every application. If we decide not to move forward, we will let you know by email."),
    ("Thank you for applying to Example Co", "Should you not be selected, we will keep your resume on file."),
    ("Thank you for applying to Example Co", "Due to the volume of applications, we are unable to respond to everyone. If your experience matches, "
                                             "a recruiter will reach out to schedule a call."),
    ("Your application to Example Co", "We have received your application for the Software Engineer role."),
]


@pytest.mark.parametrize("subject,body", REJECTIONS)
def test_rejections_including_ones_that_mention_an_interview_or_an_offer(subject, body):
    assert classify(subject, body) == "rejected"


@pytest.mark.parametrize("subject,body", INTERVIEWS)
def test_interview_invitations_and_scheduling_links(subject, body):
    assert classify(subject, body) == "interview"


@pytest.mark.parametrize("subject,body", ASSESSMENTS)
def test_assessments(subject, body):
    assert classify(subject, body) == "oa"


@pytest.mark.parametrize("subject,body", OFFERS)
def test_offers(subject, body):
    assert classify(subject, body) == "offer"


@pytest.mark.parametrize("subject,body", NOTHING)
def test_bulk_mail_reminders_codes_and_vague_next_steps_are_nothing(subject, body):
    assert classify(subject, body) is None


@pytest.mark.parametrize("subject,body", RECEIPTS)
def test_receipts_with_conditional_boilerplate_stay_receipts(subject, body):
    assert classify(subject, body) == "received"


def test_a_rejection_after_an_interview_moves_the_job_to_rejected_and_notifies_nothing(tmp_path, monkeypatch):
    from jobai import gmail_sync, notify
    st = SqliteStore(str(tmp_path / "c.sqlite"))
    st.put_job({**_job("a", "Example Co", status="Phone Screen")})
    msgs = {"r": _msg("r", "talent@example.com", "Your application to Example Co", REJECTIONS[0][1], ts_ms=1795000000000)}
    monkeypatch.setattr(gmail_sync, "_service", lambda cfg: _fake_gmail(msgs))
    gmail_sync.sync(st, _cfg())
    assert st.get_job("a")["status"] == "Rejected"
    assert [n for n in notify.inbox(st, include_done=True) if n["category"] == "employer_reply"] == []


def test_an_interview_mail_alone_never_makes_a_never_submitted_job_submitted(tmp_path):
    st = SqliteStore(str(tmp_path / "i.sqlite"))
    held = {**_job("h", "Example Co", status="Held"), "last_reason": "required fields with no safe answer"}
    st.put_job(held)
    assert apply_signal(st, held, "interview", "Example Co interview", strength="company") is None
    got = st.get_job("h")
    assert got["status"] == "Held" and not got.get("confirmed_at") and not got.get("confirmation")
    assert apply_signal(st, held, "offer", "Your offer from Example Co", strength="company") is None and st.get_job("h")["status"] == "Held"


@pytest.mark.parametrize("subject,body", [
    ("Example Co interview", "Our recruitment moving forward will be handled by Sam. We'd like to schedule a call with you."),
    ("Example Co interview", "The talent team is excited about your client moving forward. Please share your availability."),
])
def test_words_ending_in_nt_are_not_a_negation(subject, body):
    assert classify(subject, body) == "interview"


def test_curly_apostrophes_still_count():
    assert classify("Example Co update", "We won’t be moving forward with your application.") == "rejected"


SCAMS = [
    ("Congratulations from Example Co!", "We are pleased to offer you the position. Reply with your bank details and pay the $90 equipment fee to receive your offer letter."),
    ("Example Co interview", "We'd like to schedule an interview. Please add our hiring manager on Telegram to continue."),
    ("Example Co next steps", "Please complete the assessment. We will mail you a cashier's check to deposit for your home-office equipment."),
]


@pytest.mark.parametrize("subject,body", SCAMS)
def test_mail_that_asks_for_money_or_a_chat_app_is_never_an_offer_interview_or_assessment(subject, body):
    assert classify(subject, body) is None


def test_a_scam_offer_never_moves_the_job_and_is_logged_for_the_owner(tmp_path, monkeypatch):
    from jobai import gmail_sync
    st = SqliteStore(str(tmp_path / "s.sqlite")); st.put_job(_job("a", "Example Co"))
    msgs = {"1": _msg("1", "Example Co HR <example.co.hr@freemail.test>", *SCAMS[0], ts_ms=1)}
    monkeypatch.setattr(gmail_sync, "_service", lambda cfg: _fake_gmail(msgs))
    gmail_sync.sync(st, _cfg())
    assert st.get_job("a")["status"] == "Applied"
    ev = [e for e in st.list_events(20) if e["kind"] == "email_suspicious"]
    assert len(ev) == 1 and ev[0]["job_id"] == "a"


def test_a_real_offer_is_still_an_offer():
    assert classify("Offer from Example Co", "We are delighted to extend you an offer for the Software Engineer role. Your offer letter is attached.") == "offer"


@pytest.mark.parametrize("subject,body", CLOSURES)
def test_a_closed_or_filled_position_is_its_own_outcome_not_a_rejection(subject, body):
    assert classify(subject, body) == "closed"


def test_a_conditional_closure_is_not_a_closure():
    assert classify("Thank you for applying to Example Co", "If the position is filled before we reach you, we will let you know.") == "received"


def test_a_closure_mail_sets_position_closed_and_keeps_the_email_evidence(tmp_path, monkeypatch):
    from jobai import gmail_sync
    st = SqliteStore(str(tmp_path / "c.sqlite"))
    st.put_job({**_job("a", "Example Co", status="Phone Screen")})
    msgs = {"c": _msg("c", "Example Co Recruiting <talent@example.com>", "Update on your Example Co application", CLOSURES[0][1], ts_ms=1795000000000)}
    monkeypatch.setattr(gmail_sync, "_service", lambda cfg: _fake_gmail(msgs))
    gmail_sync.sync(st, _cfg())
    got = st.get_job("a")
    assert got["status"] == "Position Closed"
    c = got["closure"]
    assert c["kind"] == "position_closed" and c["prior_status"] == "Phone Screen" and c["subject"] == "Update on your Example Co application"
    assert c["message_hash"] and c["received_at"].startswith("2026-") and "example.com" in c["sender"]
    assert "body" not in c and CLOSURES[0][1] not in str(c)                          # evidence is the headers and a hash, never the mail body
    ev = [e for e in st.list_events(20) if e["kind"] == "email"]
    assert ev and ev[0]["email_kind"] == "closed" and ev[0]["new_status"] == "Position Closed"
    assert (st.get_setting("response_stats", {}) or {}) == {}                         # a closure teaches nothing about which resume gets answers


def test_an_explicit_rejection_outranks_a_closure_in_either_order(tmp_path):
    st = SqliteStore(str(tmp_path / "o.sqlite"))
    st.put_job(_job("a", "Example Co")); st.put_job(_job("b", "Example Co"))
    assert apply_signal(st, st.get_job("a"), "rejected", "no") == "Rejected"
    assert apply_signal(st, st.get_job("a"), "closed", "closed") is None and st.get_job("a")["status"] == "Rejected"
    assert apply_signal(st, st.get_job("b"), "closed", "closed") == "Position Closed"
    assert apply_signal(st, st.get_job("b"), "rejected", "no") == "Rejected"           # a later explicit rejection is recorded
    assert st.get_job("b")["closure"]["kind"] == "position_closed"                       # and the earlier closure evidence is kept


def test_a_closure_never_touches_an_offer_or_a_never_submitted_job_by_company_name_alone(tmp_path):
    st = SqliteStore(str(tmp_path / "n.sqlite"))
    st.put_job(_job("o", "Example Co", status="Offer")); st.put_job({**_job("h", "Example Co", status="Held"), "last_reason": "needs owner"})
    assert apply_signal(st, st.get_job("o"), "closed", "closed") is None and st.get_job("o")["status"] == "Offer"
    assert apply_signal(st, st.get_job("h"), "closed", "closed", strength="company") is None and st.get_job("h")["status"] == "Held"
