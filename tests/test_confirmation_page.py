"""Phase 9: an on-page confirmation counts only when the form is gone. Real pages, nothing leaves the test."""
import pytest

from jobai import formdiag as fd
from test_ats_matrix import P, page
from test_form_recovery import PASS_QA, browser, mount, resume, run  # noqa: F401 - shared fixtures

URL = "https://jobs.lever.co/acme/abc/apply"
THANKS = "<html><body><h1>Thank you for applying!</h1><p>We have received your application and will be in touch.</p></body></html>"


def submit(mount, resume, tmp_path, after):
    m = mount([("https://jobs.lever.co/submit", after), (URL, page("lever"))])
    return m, run(m, URL, resume, tmp_path, profile=P, submit=True, qa_fn=PASS_QA, claim_fn=lambda: True)


def test_a_confirmation_page_with_the_form_gone_is_a_confirmation_with_evidence(mount, resume, tmp_path):
    m, r = submit(mount, resume, tmp_path, THANKS)
    assert r.outcome == "submitted" and r.confirmation["kind"] == "page" and r.confirmation["form_gone"] is True
    assert "received your application" in r.confirmation["phrase"].lower() or "thank you" in r.confirmation["phrase"].lower()


def test_thank_you_text_over_a_form_that_is_still_there_is_not_a_confirmation(mount, resume, tmp_path):
    still = page("lever").replace("<form", "<p>Thank you for applying! (we could not save your answers)</p><form", 1)
    m, r = submit(mount, resume, tmp_path, still)
    assert r.outcome == "held" and r.code == fd.SUBMIT_UNCONFIRMED and r.confirmation is None


def test_a_submit_that_shows_nothing_is_still_unconfirmed(mount, resume, tmp_path):
    m, r = submit(mount, resume, tmp_path, "<html><body><p>Working...</p></body></html>")
    assert r.outcome == "held" and r.code == fd.SUBMIT_UNCONFIRMED and r.confirmation is None


# ===== "you have already applied" after Submit (audit 2026-11-26) ================================================================
# The employer saying the applicant ALREADY applied means this click created nothing new: it must never be recorded as a new submission.
ALREADY = ("<html><body><h1>You have already applied for this position</h1>"
           "<p>Our records show an application from this email address for this job. You can only apply once.</p></body></html>")
ALREADY_THANKS = ("<html><body><h1>Thank you for applying!</h1><p>It looks like you have already applied to this position, "
                  "so this submission was not recorded as a new application.</p></body></html>")


def test_an_already_applied_page_after_submit_is_not_a_new_submission(mount, resume, tmp_path):
    m, r = submit(mount, resume, tmp_path, ALREADY)
    assert r.outcome != "submitted" and r.confirmation is None, r
    assert r.outcome == "held", r


def test_an_already_applied_page_that_also_says_thank_you_is_not_a_new_submission(mount, resume, tmp_path):
    m, r = submit(mount, resume, tmp_path, ALREADY_THANKS)
    assert r.outcome != "submitted" and r.confirmation is None, r
