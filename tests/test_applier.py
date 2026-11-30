import pytest
from jobai.answers import build_profile
from jobai import applier



@pytest.fixture(autouse=True)
def _owner_authorized_the_fixture_consents(monkeypatch, request):
    """These fixtures carry consent boxes. Production has no global switch, so the tests state the owner's per-wording authorization explicitly."""
    if "consent" in request.node.name and "authorized" not in request.node.name and "explicit" not in request.node.name:
        return                                   # the consent-safety tests exercise the real, strict function
    from jobai import answers
    monkeypatch.setattr(answers, "consent_authorized", lambda field, p: True)

def PASS_QA(page, rows):
    return {"verdict": "PASS", "score": 100, "reasons": []}


def apply_batch(items, profile, submit, **kw):
    """QA is mandatory before any submit click, so every submitting test supplies a passing checkpoint."""
    return applier.apply_batch([{"qa_fn": PASS_QA, **it} for it in items], profile, submit, **kw)
from jobai.config import load_config
import fake_ats

from jobai.answers import norm_q
# The owner is on F-1 with no CPT/OPT approved, so "legally authorized to work" is never auto-answered: tests supply their confirmed answer (No) from the approved-answer bank.
P = build_profile(load_config(), {"_memory": {norm_q("Are you legally authorized to work in the United States? *"): "No"}})


@pytest.fixture(scope="module")
def site():
    srv, base = fake_ats.serve()
    yield base
    srv.shutdown()


def run(site, path, resume, submit, tmp_path, profile=None, extra=None):
    items = [{"url": site + path, "resume": str(resume), "shot": str(tmp_path / "s.png"), **({"extra": extra} if extra else {})}]
    return [r for _, r in apply_batch(items, profile or P, submit=submit)][0]


# the owner's self-identification choices exist only for the job they approved them for (2026-11-24)
P_APPROVED = {**P, "_approved_answers": {"fake-job": {"self_id": {"answers": {"gender": "Male"}}}}}


@pytest.fixture
def resume(tmp_path):
    f = tmp_path / "resume.pdf"; f.write_bytes(b"%PDF-1.4 test"); return f


def test_dry_run_fills_but_does_not_submit(site, resume, tmp_path):
    fake_ats.SUBMISSIONS.clear()
    r = run(site, "/", resume, False, tmp_path)
    assert r.outcome == "dry_run_ok" and r.filled >= 9, r
    assert fake_ats.SUBMISSIONS == []


def test_submit_sends_correct_answers(site, resume, tmp_path):
    fake_ats.SUBMISSIONS.clear()
    r = run(site, "/", resume, True, tmp_path, profile=P_APPROVED, extra={"_job_id": "fake-job"})
    assert r.outcome == "submitted", r
    body = fake_ats.SUBMISSIONS[0].decode("latin1")
    assert "Alex" in body and "alex@example.com" in body
    assert 'name="auth"\r\n\r\nNo' in body                  # work authorization: the owner's confirmed answer (F-1, no CPT/OPT approved)
    assert 'name="spons"\r\n\r\ny' in body                  # sponsorship: Yes
    assert 'name="gender"\r\n\r\nMale' in body                 # the owner's approved answer for THIS job
    assert 'name="sms"' not in body                          # marketing box left unchecked
    assert 'name="consent"' in body


def test_unknown_required_essay_holds_job(site, resume, tmp_path):
    fake_ats.SUBMISSIONS.clear()
    r = run(site, "/essay", resume, True, tmp_path)
    assert r.outcome == "held" and any("Why do you want" in u for u in r.unanswered)
    assert fake_ats.SUBMISSIONS == []                        # nothing sent


def test_captcha_holds_job_and_is_not_bypassed(site, resume, tmp_path):
    fake_ats.SUBMISSIONS.clear()
    r = run(site, "/captcha", resume, True, tmp_path)
    assert r.outcome == "held" and "captcha" in r.reason
    assert fake_ats.SUBMISSIONS == []


def test_assist_answers_required_essay_and_submits(site, resume, tmp_path):
    from jobai.answers import Answer
    fake_ats.SUBMISSIONS.clear()
    calls = []
    def assist(field):
        calls.append(field["label"]); return Answer("I built TripWeaver, a group travel planner, and want to apply that here.", "llm-text")
    items = [{"url": site + "/essay", "resume": str(resume), "shot": str(tmp_path / "s.png"), "assist": assist}]
    r = [x for _, x in apply_batch(items, P, submit=True)][0]
    assert r.outcome == "submitted", r
    assert any("Why do you want" in c for c in calls)
    assert b"TripWeaver" in fake_ats.SUBMISSIONS[0]


def test_assist_declining_keeps_job_held(site, resume, tmp_path):
    fake_ats.SUBMISSIONS.clear()
    items = [{"url": site + "/essay", "resume": str(resume), "shot": str(tmp_path / "s.png"), "assist": lambda f: None}]
    r = [x for _, x in apply_batch(items, P, submit=True)][0]
    assert r.outcome == "held" and fake_ats.SUBMISSIONS == []


def test_resume_goes_in_the_first_upload_when_boxes_are_unlabeled(site, resume, tmp_path):
    fake_ats.SUBMISSIONS.clear()
    r = run(site, "/uploads", resume, True, tmp_path)
    assert r.outcome == "submitted", r
    body = fake_ats.SUBMISSIONS[0]
    assert b'name="resume"; filename="resume.pdf"' in body             # went to the Resume box
    assert b'name="cover"; filename=""' in body or b'name="cover"' not in body.replace(b'filename=""', b"")   # cover letter left empty


def test_an_emailed_application_code_is_never_read_or_typed_by_the_engine(site, resume, tmp_path):
    """Owner decision 2026-11-25 (verification plan, Phase 1): an emailed application code is a human step. Even with a code reader attached,
    the engine never asks it for a code and never types one; the attempt is held for a person."""
    fake_ats.SUBMISSIONS.clear()
    seen = []
    def code_fn(since):
        seen.append(since); return "aB3dE5gH"
    items = [{"url": site + "/verify", "resume": str(resume), "shot": str(tmp_path / "s.png"), "code_fn": code_fn}]
    r = [x for _, x in apply_batch(items, P, submit=True)][0]
    assert r.outcome == "held" and r.code == "EMAIL_CODE_REQUIRED" and "person" in r.reason, r
    assert seen == [] and fake_ats.SUBMISSIONS == []


def test_missing_code_holds_instead_of_guessing(site, resume, tmp_path):
    fake_ats.SUBMISSIONS.clear()
    items = [{"url": site + "/verify", "resume": str(resume), "shot": str(tmp_path / "s.png"), "code_fn": lambda s: None}]
    r = [x for _, x in apply_batch(items, P, submit=True)][0]
    assert r.outcome == "held" and "verification code" in r.reason and fake_ats.SUBMISSIONS == []


class _OwnerTypes:
    owner_types = True

    def __init__(self, timeout_s):
        self.timeout_s, self.calls, self.prompts = timeout_s, 0, 0

    def on_prompt(self):
        self.prompts += 1

    def __call__(self, since=None):
        self.calls += 1
        return "WRONG"


def test_in_a_visible_window_the_owner_types_the_code_and_the_engine_only_waits_then_confirms(site, resume, tmp_path):
    fake_ats.SUBMISSIONS.clear()
    owner = _OwnerTypes(timeout_s=20)
    items = [{"url": site + "/verify-owner", "resume": str(resume), "shot": str(tmp_path / "s.png"), "code_fn": owner}]
    r = [x for _, x in apply_batch(items, P, submit=True)][0]
    assert r.outcome == "submitted" and r.confirmation, r
    assert owner.calls == 0 and b"SHOWN123" in fake_ats.SUBMISSIONS[0]          # the engine never asked for or typed a code; the box was in view and focused
    assert owner.prompts == 1                                                   # the owner was alerted once


def test_an_owner_who_does_not_enter_the_code_in_time_leaves_it_held_never_submitted(site, resume, tmp_path):
    fake_ats.SUBMISSIONS.clear()
    owner = _OwnerTypes(timeout_s=2)
    items = [{"url": site + "/verify", "resume": str(resume), "shot": str(tmp_path / "s.png"), "code_fn": owner}]
    r = [x for _, x in apply_batch(items, P, submit=True)][0]
    assert r.outcome == "held" and r.code == "EMAIL_CODE_REQUIRED" and "in time" in r.reason and fake_ats.SUBMISSIONS == []
    assert owner.calls == 0 and owner.prompts == 1


def test_unrecognised_page_is_never_submitted(tmp_path):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers()
            self.wfile.write(b"<html><body><h1>Join us</h1><form><button type=submit>Apply</button></form></body></html>")
    srv = HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
    f = tmp_path / "r.pdf"; f.write_bytes(b"%PDF-1.4 t")
    try:
        items = [{"url": f"http://127.0.0.1:{srv.server_port}/", "resume": str(f), "shot": str(tmp_path / "s.png")}]
        r = [x for _, x in apply_batch(items, P, submit=True)][0]
    finally:
        srv.shutdown()
    assert r.outcome == "held" and "not recognised" in r.reason


def test_self_identification_is_left_blank_for_a_job_without_the_owners_approval(site, resume, tmp_path):
    fake_ats.SUBMISSIONS.clear()
    r = run(site, "/", resume, True, tmp_path, profile=P_APPROVED, extra={"_job_id": "another-job"})
    assert r.outcome == "submitted", r
    body = fake_ats.SUBMISSIONS[0].decode("latin1")
    assert 'name="gender"\r\n\r\nMale' not in body and 'name="gender"\r\n\r\nFemale' not in body      # never carried over from another job


def test_dropdown_read_back_is_a_strict_normalized_comparison():
    from jobai.applier import shown_matches
    assert shown_matches("+1", "United States +1") == (True, "dial-code")
    assert shown_matches("+1", "+1 US - United States") == (True, "dial-code")
    assert shown_matches("Decline To Self Identify", "Decline To Self Identify") == (True, "exact")
    assert shown_matches("75% to 100% - Heavy travel", "75% to 100% – Heavy travel")[0]            # dash style only
    for shown, choice in (("+44", "United States +1"), ("+1", "India +12"), ("Select...", "United States +1"), ("", "Male"),
                          ("Female", "Male"), ("No", "Not Hispanic or Latino"), ("United", "United States +1"), ("Yes", "Yes, I have a disability")):
        assert shown_matches(shown, choice)[0] is False, (shown, choice)
