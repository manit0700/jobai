"""LinkedIn Easy Apply capabilities against the offline fake (tests/fake_linkedin.py). Never touches linkedin.com, never signs in.

One headless browser is shared by the module and each test gets a fresh page, so linkedin._apply_one (one job) is exercised directly;
the run-level behaviour (caps, hours, run abort) stays in test_linkedin.py. Fictional applicant only (tests/fixtures/profile_fictional)."""
import hashlib
import os
import re

import pytest
from playwright.sync_api import sync_playwright

import fake_linkedin
from jobai import formdiag as fd
from jobai import linkedin, linkedin_guard as lg
from jobai.answers import build_profile, norm_q, resolve
from jobai.config import load_config
from jobai.store import SqliteStore

AUTH_Q = "Are you legally authorized to work in the United States? *"
SPONS_Q = "Will you now or in the future require sponsorship for employment visa status? *"
CFG = load_config()


def profile(**memory):
    """Shadow profile (no immigration engine), like test_linkedin.P: the owner's confirmed answer to 'legally authorized' is supplied."""
    return build_profile(CFG, {"_memory": {norm_q(AUTH_Q): "No", norm_q("Are you willing to relocate? *"): "Yes", **memory}})


def PASS_QA(page, rows):
    return {"verdict": "PASS", "score": 100, "reasons": []}


@pytest.fixture(scope="module")
def site():
    srv, base = fake_linkedin.serve()
    yield base
    srv.shutdown()


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True, **({"executable_path": os.environ["CHROMIUM_PATH"]} if os.getenv("CHROMIUM_PATH") else {}))
        yield b
        b.close()


@pytest.fixture
def page(browser):
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    p = ctx.new_page()
    yield p
    ctx.close()


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    fake_linkedin.SUBMISSIONS.clear(); fake_linkedin.HITS.clear()
    monkeypatch.setattr(linkedin, "_pause", lambda page, lo=0.5, hi=1.4: page.wait_for_timeout(50))


@pytest.fixture
def resume(tmp_path):
    f = tmp_path / "resume.pdf"; f.write_bytes(b"%PDF-1.4 Alex Example, tailored for Acme"); return f


def apply(page, site, kind, resume, submit=True, prof=None, assist=None, **item):
    it = {"url": f"{site}/job?kind={kind}", "resume": str(resume), "shot": "", "qa_fn": PASS_QA, **item}
    return linkedin._apply_one(page, it, prof if prof is not None else profile(), submit, assist)


def body() -> str:
    assert len(fake_linkedin.SUBMISSIONS) == 1
    return fake_linkedin.SUBMISSIONS[0].decode("latin1")


def field(b: str, name: str) -> str:
    m = re.search(rf'name="{name}"\r\n\r\n(.*?)\r\n', b)
    return m.group(1) if m else ""


# --- 1. Easy Apply vs external Apply --------------------------------------------------------------------------------------

def test_external_apply_button_is_handed_off_with_the_employer_url_and_nothing_is_filled(page, site, resume):
    r = apply(page, site, "external", resume)
    assert r.outcome == "skipped" and r.code == lg.EXTERNAL_APPLY, r
    assert r.external_url.endswith("/ext/acme/42?gh_jid=42") and "hand off" in r.reason
    assert r.qa == [] and fake_linkedin.SUBMISSIONS == []                  # nothing was filled or sent anywhere
    assert len(page.context.pages) == 1                                    # the employer's tab was closed again


def test_external_apply_link_is_decoded_from_the_redirect_without_following_it(page, site, resume):
    r = apply(page, site, "external_link", resume)
    assert r.outcome == "skipped" and r.code == lg.EXTERNAL_APPLY, r
    assert r.external_url == "https://boards.greenhouse.io/acme/jobs/42?gh_jid=42"
    assert not any("externalApply" in h or h.startswith("/ext") for h in fake_linkedin.HITS)   # read from the href, never clicked
    assert fake_linkedin.SUBMISSIONS == []


def test_easy_apply_is_not_mistaken_for_external(page, site, resume):
    r = apply(page, site, "ok", resume, submit=False)
    assert r.outcome == "dry_run_ok" and r.code == "" and r.external_url == "", r


def test_already_applied_posting_is_not_a_new_application(page, site, resume):
    r = apply(page, site, "applied", resume)
    assert r.outcome == "skipped" and r.code == lg.ALREADY_APPLIED and fake_linkedin.SUBMISSIONS == []


@pytest.mark.parametrize("href,want", [
    ("/jobs/view/externalApply/1?url=https%3A%2F%2Fjobs.lever.co%2Facme%2Fabc&urlHash=x", "https://jobs.lever.co/acme/abc"),
    ("https://acme.example.com/careers/42?src=li", "https://acme.example.com/careers/42?src=li"),
    ("https://www.linkedin.com/jobs/view/123", ""),                        # back into LinkedIn: not an employer URL
    ("/jobs/view/externalApply/1?url=javascript%3Aalert(1)", ""),
    ("javascript:void(0)", ""),
    ("", ""),
])
def test_external_target(href, want):
    assert lg.external_target(href, "https://www.linkedin.com/jobs/view/1") == want


# --- 2. multi-step flows ---------------------------------------------------------------------------------------------------

def test_six_step_flow_with_an_empty_step_and_a_review_page_is_walked_and_submitted(page, site, resume):
    r = apply(page, site, "long", resume)
    assert r.outcome == "submitted", r
    b = body()
    assert field(b, "steps") == "Contact info|Resume|Work experience|Additional questions|A few more questions|Review your application"
    assert field(b, "relocate") == "Yes" and 'name="follow"' not in b


def test_six_step_dry_run_reaches_submit_and_never_clicks_it(page, site, resume):
    r = apply(page, site, "long", resume, submit=False)
    assert r.outcome == "dry_run_ok" and fake_linkedin.SUBMISSIONS == []


def test_a_dry_run_runs_the_qa_checkpoint_so_it_predicts_the_real_attempt(page, site, resume):
    """Live LinkedIn run 2026-11-29: four dry runs said 'walked every step', then the real attempt was held by QA at the last step, because a
    dry run returned before the checkpoint. A dry run now runs the same QA and holds exactly as the real attempt would."""
    seen = []

    def fix(pg, rows):
        seen.append(len(rows))
        return {"verdict": "FIX", "score": 75, "reasons": ["answer differs from profile: school"]}
    r = apply(page, site, "long", resume, submit=False, qa_fn=fix)
    assert seen and r.outcome == "held" and r.code == fd.QA_BLOCKED and "QA FIX" in r.reason and fake_linkedin.SUBMISSIONS == []
    ok = apply(page, site, "long", resume, submit=False)
    assert ok.outcome == "dry_run_ok" and "QA passed" in ok.reason and fake_linkedin.SUBMISSIONS == []


# --- 3. the approved resume, proven by hash ----------------------------------------------------------------------------------

def test_the_uploaded_bytes_are_the_approved_resume_and_the_hash_is_recorded_for_qa(page, site, resume):
    r = apply(page, site, "ok", resume)
    assert r.outcome == "submitted", r
    row = next(q for q in r.qa if q.get("source") == "resume" and q.get("status") == "filled" and q.get("file_sha256"))   # what qa.check_resume_integrity reads
    assert row["file_sha256"] == hashlib.sha256(resume.read_bytes()).hexdigest() and row["file_name"] == "resume.pdf"
    assert resume.read_bytes() in fake_linkedin.SUBMISSIONS[0]


def test_a_page_that_swaps_the_file_is_held_and_nothing_is_sent(page, site, resume):
    r = apply(page, site, "swap", resume)
    assert r.outcome == "held" and r.code == fd.QA_BLOCKED and any("not the approved resume" in m for m in r.missing), r
    assert fake_linkedin.SUBMISSIONS == []


def test_a_genuinely_failed_upload_is_a_missing_answer_not_a_wrong_file(page, site, tmp_path):
    bad = tmp_path / "resume.pdf"; bad.write_bytes(b"not a pdf at all")       # the shared setter refuses a broken file before it is attached
    r = apply(page, site, "ok", bad)
    assert r.outcome == "held" and r.code == fd.MISSING_REQUIRED_ANSWER and any("could not upload the resume" in m for m in r.missing), r
    assert not any("approved resume" in m for m in r.missing) and fake_linkedin.SUBMISSIONS == []


def test_a_resume_file_that_is_not_the_approved_one_is_never_opened(page, site, resume):
    r = apply(page, site, "ok", resume, resume_sha256="0" * 64)            # the approved hash (resume version pdf_sha256) differs from the file
    assert r.outcome == "held" and r.code == fd.QA_BLOCKED and fake_linkedin.HITS == [], r


def test_a_missing_resume_file_is_never_opened(page, site, tmp_path):
    r = apply(page, site, "ok", tmp_path / "gone.pdf")
    assert r.outcome == "held" and r.code == fd.QA_BLOCKED and fake_linkedin.HITS == [], r


def test_the_saved_resume_chosen_is_the_one_this_attempt_uploaded_not_an_older_one_with_the_same_name(page, site, resume):
    r = apply(page, site, "saved", resume)
    assert r.outcome == "submitted", r
    assert field(body(), "saved_resume") == "r3"                            # r2 is another job's 'resume.pdf'
    assert any(q["question"] == "LinkedIn saved resume" and q["status"] == "filled" for q in r.qa)


def test_when_linkedin_keeps_an_old_saved_resume_selected_the_approved_one_is_selected(page, site, resume):
    r = apply(page, site, "saved_sticky", resume)
    assert r.outcome == "submitted", r
    assert field(body(), "saved_resume") == "r3"


def test_only_saved_resumes_and_no_upload_box_is_held(page, site, resume):
    r = apply(page, site, "saved_only", resume)
    assert r.outcome == "held" and r.code == fd.QA_BLOCKED and any("previously saved" in m for m in r.missing), r
    assert fake_linkedin.SUBMISSIONS == []


def test_pick_saved_never_accepts_an_entry_that_existed_before_the_upload():
    before = [{"key": "r2", "text": "resume.pdf", "checked": True}]
    assert lg.pick_saved(None, before, before, "resume.pdf", uploaded_now=True)[0] is False
    assert lg.pick_saved(None, before, before, "resume.pdf", uploaded_now=False)[0] is False
    assert lg.pick_saved(None, [], [], "resume.pdf", uploaded_now=False) == (True, "", "")       # no saved-resume list at all


# --- 4/5. screening answers: verified facts only, immigration holds, writing policy ---------------------------------------------

def test_a_prefilled_screening_answer_is_not_a_verified_fact_and_is_held(page, site, resume):
    fav = {"label": "What is your favourite Acme product? *", "name": "fav", "type": "text", "required": True, "options": [], "h": 1}
    assert resolve(fav, profile()) is None                                  # precondition: no verified answer exists
    r = apply(page, site, "prefill", resume)
    assert r.outcome == "held" and r.code == fd.MISSING_REQUIRED_ANSWER, r
    assert any("favourite Acme product" in m and "pre-filled" in m for m in r.missing)
    assert fake_linkedin.SUBMISSIONS == []


def test_contact_details_linkedin_copied_from_the_profile_may_stay():
    assert lg.keep_prefill("Phone country code") and lg.keep_prefill("Email address") and lg.keep_prefill("City")
    assert not lg.keep_prefill(SPONS_Q) and not lg.keep_prefill(AUTH_Q) and not lg.keep_prefill("Years of experience with Kubernetes")


def enforce_profile(tmp_path):
    from jobai.answers import owner_profile
    st = SqliteStore(str(tmp_path / "imm.sqlite"))
    p = owner_profile(st, CFG)
    assert p["_immigration"]["mode"] == "enforce"
    return p


def test_immigration_answers_come_from_the_engine_with_their_audit_record(page, site, resume, tmp_path):
    r = apply(page, site, "ok", resume, prof=enforce_profile(tmp_path), submit=False)
    assert r.outcome == "dry_run_ok", r
    rows = {q["question"]: q for q in r.qa}
    for q in (SPONS_Q, AUTH_Q):                                             # answered only because the engine approved it from verified facts
        assert rows[q]["source"] == "immigration-engine" and rows[q]["auth"]["state"] == "AUTO_ANSWER_APPROVED" and rows[q]["auth"]["policy_id"]


def test_an_immigration_wording_the_engine_does_not_approve_is_held_and_the_model_is_never_asked(page, site, resume, tmp_path):
    asked = []
    p = enforce_profile(tmp_path)
    r = apply(page, site, "imm_ambiguous", resume, prof=p, assist=lambda f: asked.append(f["label"]) or None)
    assert r.outcome == "held" and r.code == fd.MISSING_REQUIRED_ANSWER, r
    assert any("Will you require sponsorship" in m for m in r.missing)
    assert asked == [] and any("Will you require sponsorship" in h["question"] for h in p.get("_auth_held", []))
    assert fake_linkedin.SUBMISSIONS == []


def test_a_prefilled_sponsorship_answer_is_never_what_decides(page, site, resume, tmp_path):
    r = apply(page, site, "prefill", resume, prof=enforce_profile(tmp_path))
    rows = {q["question"]: q for q in r.qa}
    assert rows[SPONS_Q]["source"] == "immigration-engine" and rows[SPONS_Q]["answer"] == "Yes"    # LinkedIn's remembered 'No' was overwritten
    assert r.outcome == "held" and any("favourite Acme product" in m for m in r.missing), r      # and the other remembered answer holds the job
    assert fake_linkedin.SUBMISSIONS == []


def test_sensitive_wordings_are_never_given_to_the_model_or_kept_from_a_prefill():
    for q in (SPONS_Q, AUTH_Q, "Will you require sponsorship?", "Are you a U.S. citizen?", "What is your gender?"):
        assert lg.sensitive(q) and not lg.keep_prefill(q)
    assert not lg.sensitive("How many years of Python experience do you have?")          # (relocation is an immigration-engine kind, so it IS sensitive)


def test_an_essay_is_held_under_the_default_writing_policy_with_the_real_assist(page, site, resume, tmp_path):
    from jobai.llm_assist import make_assist
    st = SqliteStore(str(tmp_path / "w.sqlite"))
    job = {"id": "li-1", "company": "Acme", "title": "Software Engineer", "description": "Python services."}
    r = apply(page, site, "essay", resume, assist=make_assist(st, CFG, job))
    assert r.outcome == "held" and any("Why do you want" in m for m in r.missing), r
    assert fake_linkedin.SUBMISSIONS == []
    drafts = st.get_setting("answer_drafts", {})                             # a factual draft waits for the owner; nothing was submitted
    assert any(d["job_id"] == "li-1" and d["status"] == "pending_approval" for d in drafts.values())


@pytest.mark.parametrize("kind", ["cover", "cover_text"])
def test_a_required_cover_letter_is_held_under_the_writing_policy(page, site, resume, kind):
    called = []
    r = apply(page, site, kind, resume, assist=lambda f: called.append(f["label"]) or None)
    assert r.outcome == "held" and r.code == fd.WRITING_POLICY, r
    assert any("cover letter" in m.lower() for m in r.missing) and not any("cover" in c.lower() for c in called)
    assert fake_linkedin.SUBMISSIONS == []


# --- 6. problems detected before Next / Review / Submit ----------------------------------------------------------------------

def test_a_field_the_form_flags_invalid_is_held_with_its_name_before_next(page, site, resume):
    r = apply(page, site, "invalid", resume)
    assert r.outcome == "held" and r.code == fd.VALIDATION_ERRORS, r
    assert any("Mobile phone number" in m for m in r.missing)
    assert fake_linkedin.SUBMISSIONS == []


@pytest.mark.parametrize("submit", [True, False])
def test_an_error_on_the_review_page_is_held_before_submit_even_in_a_dry_run(page, site, resume, submit):
    r = apply(page, site, "reviewerr", resume, submit=submit)
    assert r.outcome == "held" and r.code == fd.VALIDATION_ERRORS and any("Notice period" in m for m in r.missing), r
    assert fake_linkedin.SUBMISSIONS == []


# --- 7. submission confirmation -------------------------------------------------------------------------------------------------

def test_confirmation_needs_the_dialog_to_say_sent_with_its_form_gone(page, site, resume):
    r = apply(page, site, "ok", resume)
    assert r.outcome == "submitted" and r.confirmation["scope"] == "dialog" and r.confirmation["form_gone"] is True, r


@pytest.mark.parametrize("kind", ["already", "toast", "stuck"])
def test_uncertain_after_submit_is_submit_unconfirmed_and_never_counted(page, site, resume, kind):
    r = apply(page, site, kind, resume)
    assert r.outcome == "held" and r.code == fd.SUBMIT_UNCONFIRMED and r.maybe_submitted and r.confirmation is None, r
    assert len(fake_linkedin.SUBMISSIONS) == 1                              # Submit was clicked exactly once: never retried


def test_the_job_pages_fresh_application_status_after_submit_is_a_confirmation(page, site, resume):
    """Live LinkedIn submission 2026-11-29: LinkedIn closed the dialog and showed 'Application status / Application submitted / now' on the job
    page, which JobAI recorded as uncertain. A fresh status card on the job page, with no dialog and no form left, now confirms the send."""
    r = apply(page, site, "page_status", resume)
    assert r.outcome == "submitted" and r.confirmation["scope"] == "job_page_status" and "now" in r.confirmation["phrase"].lower(), r
    assert len(fake_linkedin.SUBMISSIONS) == 1


def test_an_old_application_status_after_submit_stays_uncertain(page, site, resume):
    r = apply(page, site, "page_status_old", resume)
    assert r.outcome == "held" and r.code == fd.SUBMIT_UNCONFIRMED and r.maybe_submitted and r.confirmation is None, r


@pytest.mark.parametrize("body,want", [
    ("Application status\nApplication submitted\nnow\nGo to company site", "sent_page"),
    ("Application status Application submitted · 2 minutes ago", "sent_page"),
    ("Application status\nApplication submitted\n30 seconds ago", "sent_page"),
    ("Application status\nApplication submitted\n10 minutes ago", "pending"),
    ("Application status\nApplication submitted\n3 days ago", "pending"),
    ("Application submitted now", "pending"),                                   # not the status card
    ("Application status Application submitted now. We couldn't confirm your application was sent", "negated"),
])
def test_job_page_status_rules(body, want):
    assert lg.confirm_state({"dialogs": 0, "text": "", "fields": 0, "submit": False}, body)[0] == want
    if want == "sent_page":                                                     # a dialog still on screen: the page card alone is not enough
        assert lg.confirm_state({"dialogs": 1, "text": "Review your application", "fields": 0, "submit": True}, body)[0] == "pending"


def test_a_checkpoint_after_submit_is_an_uncertain_submission(page, site, resume):
    r = apply(page, site, "post_checkpoint", resume)
    assert r.outcome == "stopped" and r.code == fd.SUBMIT_UNCONFIRMED and r.maybe_submitted, r
    assert r.diag["stop_code"] == fd.BOT_PROTECTION and r.confirmation is None


def test_an_error_after_the_submit_click_is_held_not_failed():
    class Boom:
        url = "https://www.linkedin.com/jobs/view/1"
        def wait_for_timeout(self, ms): pass
        def evaluate(self, *a, **k): raise RuntimeError("target closed")
        def locator(self, *a, **k): raise RuntimeError("target closed")
        def inner_text(self, *a, **k): raise RuntimeError("target closed")

    class Btn:
        def click(self): pass
    out = lambda outcome, reason, req=None, code="", missing=None, **kw: linkedin.LResult(outcome, reason, code=code, **kw)   # noqa: E731
    r = linkedin._after_submit(Boom(), Btn(), out)
    assert r.outcome == "held" and r.code == fd.SUBMIT_UNCONFIRMED and r.maybe_submitted


@pytest.mark.parametrize("snap,body,want", [
    ({"text": "Application sent | Your application was sent to Acme", "fields": 0, "submit": False}, "", "sent"),
    ({"text": "Application sent", "fields": 3, "submit": False}, "", "pending"),             # the form is still in the dialog
    ({"text": "Application sent", "fields": 0, "submit": True}, "", "pending"),              # Submit still visible
    ({"text": "Application sent | You've already applied to this job", "fields": 0, "submit": False}, "", "already"),
    ({"text": "We couldn't confirm your application was sent", "fields": 0, "submit": False}, "", "negated"),
    ({"text": "", "fields": 0, "submit": False}, "Application sent", "pending"),              # a page banner is not a dialog
])
def test_confirm_state(snap, body, want):
    assert lg.confirm_state(snap, body)[0] == want


# --- 8. CAPTCHA / MFA / checkpoint / login: stop and hold for the owner ----------------------------------------------------------

@pytest.mark.parametrize("kind,code", [("checkpoint", fd.BOT_PROTECTION), ("unusual", fd.BOT_PROTECTION), ("login", fd.AUTH_REQUIRED),
                                       ("mfa", fd.EMAIL_CODE_REQUIRED), ("captcha_modal", fd.CAPTCHA_PRESENT)])
def test_challenges_stop_with_the_owners_hold_code_and_nothing_is_typed_or_sent(page, site, resume, kind, code):
    r = apply(page, site, kind, resume)
    assert r.outcome == "stopped" and r.code == code and not r.maybe_submitted, r
    assert fake_linkedin.SUBMISSIONS == []
    if kind == "mfa":
        assert page.locator("input[name=pin]").input_value() == ""          # the code box is never touched


@pytest.mark.parametrize("path,text,status,pw,cap,want", [
    ("/feed/", "Your feed", None, False, False, None),
    ("/feed/", "", 429, False, False, fd.BOT_PROTECTION),
    ("/checkpoint/challenge", "Enter the 6-digit code we sent to your phone", None, False, False, fd.EMAIL_CODE_REQUIRED),
    ("/checkpoint/challenge", "Let's do a quick security check", None, False, False, fd.BOT_PROTECTION),
    ("/jobs/view/1", "Please verify you're human", None, False, False, fd.CAPTCHA_PRESENT),
    ("/jobs/view/1", "", None, False, True, fd.CAPTCHA_PRESENT),
    ("/login", "Sign in", None, False, False, fd.AUTH_REQUIRED),
    ("/jobs/view/1", "", None, True, False, fd.AUTH_REQUIRED),
    ("/jobs/view/1", "Join LinkedIn to see this job", None, False, False, fd.AUTH_REQUIRED),
    ("/jobs/view/1", "Your account has been temporarily restricted", None, False, False, fd.BOT_PROTECTION),
])
def test_stop_code(path, text, status, pw, cap, want):
    assert lg.stop_code(path, text, status, pw, cap) == want


# --- 8. LinkedIn's late-2026 markup: a native <dialog open> with hashed classes and no role attribute -----------------------

def test_native_dialog_dry_run_walks_every_step_and_never_submits(page, site, resume):
    r = apply(page, site, "native", resume, submit=False)
    assert r.outcome == "dry_run_ok", r
    assert fake_linkedin.SUBMISSIONS == []


def test_native_dialog_submit_is_confirmed_from_the_native_sent_dialog(page, site, resume):
    r = apply(page, site, "native", resume)
    assert r.outcome == "submitted", r
    assert len(fake_linkedin.SUBMISSIONS) == 1 and resume.read_bytes() in fake_linkedin.SUBMISSIONS[0]


def test_location_typeahead_picks_the_full_city_spelling_not_a_look_alike(page, site, resume):
    """LinkedIn's Location (city) is an input with only aria-autocomplete="list": typed text is rejected until a suggestion is picked.
    The list puts a look-alike ('Riverton Metropolitan Area') first; the exact 'Riverton, Illinois, United States' is chosen."""
    r = apply(page, site, "native_city", resume)
    assert r.outcome == "submitted", r
    assert field(body(), "city") == "Riverton, Illinois, United States"
    row = next(q for q in r.qa if q["source"] == "city")
    assert row["status"] == "filled" and row["type"] == "combobox"


def test_location_typeahead_dry_run_never_submits(page, site, resume):
    r = apply(page, site, "native_city", resume, submit=False)
    assert r.outcome == "dry_run_ok" and fake_linkedin.SUBMISSIONS == []


def test_linkedin_phone_box_gets_digits_only(page, site, resume):
    """LinkedIn rejects '(555) 010-0100' next to its own country-code dropdown ('Enter digits only'): the same number goes in as digits."""
    r = apply(page, site, "ok", resume, submit=False)
    row = next(q for q in r.qa if q["source"] == "phone")
    assert row["answer"] == "5550100100", row


def test_a_prefilled_city_that_matches_the_profile_is_kept_not_retyped(page, site, resume):
    r = apply(page, site, "native_city_prefill", resume)
    assert r.outcome == "submitted", r
    row = next(q for q in r.qa if q["source"] in ("city", "linkedin-prefill-match"))
    assert row["source"] == "linkedin-prefill-match" and row["status"] == "filled"
    assert field(body(), "city") == "Riverton, Illinois, United States"


def test_upload_resume_button_uploads_the_approved_file_and_proves_it_by_hash(page, site, resume):
    """LinkedIn late 2026: the resume step shows saved resumes and an 'Upload resume' button; the file box exists only after the click
    and is replaced soon after. The approved PDF goes in through the button, its bytes are hashed from the box, and the new entry is used."""
    r = apply(page, site, "native_upload_button", resume)
    assert r.outcome == "submitted", r
    row = next(q for q in r.qa if q["question"] == "Upload resume (button)")
    assert row["status"] == "filled" and row["file_sha256"] == hashlib.sha256(resume.read_bytes()).hexdigest()
    assert resume.read_bytes() in fake_linkedin.SUBMISSIONS[0]
    assert field(body(), "saved_resume") == "sr_up"                     # the freshly uploaded entry, not another job's 'resume.pdf'
                                                                         # (LinkedIn's radios have no value: every one reads 'on')


def test_upload_resume_button_dry_run_never_submits(page, site, resume):
    r = apply(page, site, "native_upload_button", resume, submit=False)
    assert r.outcome == "dry_run_ok" and fake_linkedin.SUBMISSIONS == [], r


def test_a_dialog_that_is_still_loading_is_waited_for_not_read_empty(page, site, resume):
    """The live dry run read LinkedIn's dialog while it was only a spinner and held 'no Next button (buttons: Dismiss)'."""
    r = apply(page, site, "native_slow", resume, submit=False)
    assert r.outcome == "dry_run_ok", r
    assert any(q["source"] == "phone" and q["status"] == "filled" for q in r.qa)


# --- owner decision 2026-11-28: LinkedIn's pre-filled work history stays only when employer AND title match a job in profile.yml ------

def test_prefilled_work_entry_matching_the_profile_is_kept_with_its_own_city(page, site, resume):
    r = apply(page, site, "native_work", resume)
    assert r.outcome == "submitted", r
    b = body()
    assert field(b, "work_company_0") == "Example State University" and field(b, "work_title_0") == "Computer Lab Assistant"
    assert field(b, "work_city_0") == "Lakeview"                        # the job's city, not overwritten with the home city
    assert any(q["source"] == "linkedin-prefill-work-match" for q in r.qa)


def test_prefilled_work_entry_with_an_employer_not_in_the_profile_is_held(page, site, resume):
    r = apply(page, site, "native_work_other", resume)
    assert r.outcome == "held" and r.code == fd.MISSING_REQUIRED_ANSWER, r
    assert any("'Computer Lab Assistant' at 'Unrelated Corp' is not a job in your profile" in m for m in r.missing), r.missing
    assert fake_linkedin.SUBMISSIONS == []


@pytest.mark.parametrize("title,company,ok", [
    ("Computer Lab Assistant", "Example State University", True),         # current_role exactly
    ("Peer Tutor", "Example State University", True),                     # both match employment_history patterns
    ("Computer Lab Assistant", "Unrelated Corp", False),                   # employer not in the profile
    ("Software Engineer Intern", "Example State University", False),       # title not in the profile (no invented internships)
    ("Example State Ambassador", "Example State University", False),       # the employer pattern cannot vouch for the title
    ("", "Example State University", False),
    ("Peer Tutor", "", False),
])
def test_work_entry_matches(title, company, ok):
    pats = ["example state", r"\besu\b", "peer tutor", "lab assistant"]
    cur = {"company": "Example State University", "title": "Computer Lab Assistant"}
    assert lg.work_entry_matches(title, company, pats, cur) is ok



def test_two_work_entries_are_judged_one_by_one_and_the_unlisted_job_is_held(page, site, resume):
    """The live dry run met a step with two entries sharing every label; only the first was looked at. Each entry is judged on its own:
    the job that is not in the profile is held by name, the matching one is kept, and no rule fills the unlisted job's empty city."""
    r = apply(page, site, "native_work_two", resume)
    assert r.outcome == "held" and fake_linkedin.SUBMISSIONS == [], r
    assert any("'Software Engineer Intern' at 'Unrelated Corp' is not a job in your profile" in m for m in r.missing), r.missing
    kept = [q for q in r.qa if q["source"] == "linkedin-prefill-work-match"]
    assert kept and all(q["work_entry"] == 1 for q in kept)
    assert not any(q.get("work_entry") == 0 and q["status"] == "filled" for q in r.qa)


def test_a_matching_work_entry_with_an_empty_city_gets_the_jobs_own_city_from_the_profile(page, site, resume):
    """LinkedIn's Easy Apply asks a City per job and may leave it empty. profile.yml employment_history.jobs gives that job's own city:
    used only for the entry whose title AND company match it, never the home city."""
    r = apply(page, site, "native_work_nocity", resume)
    assert r.outcome == "submitted", r
    assert field(body(), "work_city_0") == "Lakeview"
    assert any(q["source"] == "profile-job" and q["answer"] == "Lakeview" for q in r.qa)


def test_a_matching_work_entry_with_no_city_anywhere_is_held_not_given_the_home_city(page, site, resume):
    r = apply(page, site, "native_work_tutor_nocity", resume)
    assert r.outcome == "held" and fake_linkedin.SUBMISSIONS == [], r
    assert any("'Peer Tutor' at 'Example State University': empty; fill it yourself" in m for m in r.missing), r.missing
    assert not any(q["source"] in ("city", "profile-job") and q.get("work_entry") is not None for q in r.qa)


@pytest.mark.parametrize("label,title,company,want", [
    ("City*", "Computer Lab Assistant", "Example State University", "Lakeview"),
    ("Location", "computer lab assistant", "example state  university", "Lakeview"),     # case and spacing do not matter
    ("City*", "Peer Tutor", "Example State University", ""),                           # no city recorded for that job
    ("City*", "Computer Lab Assistant", "Unrelated Corp", ""),                          # same title elsewhere: not this job
    ("Description*", "Computer Lab Assistant", "Example State University", ""),         # only the city comes from the profile
])
def test_work_job_value(label, title, company, want):
    jobs = [{"title": "Computer Lab Assistant", "company": "Example State University", "city": "Lakeview"}]
    assert lg.work_job_value(label, title, company, jobs) == want


# --- education step (live dry run: field of study 'Computer Graphics', dates left empty) ---------------------------------------------

def test_education_entry_is_filled_from_the_profile_with_dates_and_the_right_field(page, site, resume):
    r = apply(page, site, "native_edu", resume)
    assert r.outcome == "submitted", r
    b = body()
    assert field(b, "edu_school") == "Example State University"
    assert (field(b, "from_m"), field(b, "from_y"), field(b, "to_m"), field(b, "to_y")) == ("August", "2023", "May", "2027")
    assert field(b, "edu_degree") == "Bachelor" and field(b, "edu_field") == "Computer Science"


def test_education_entry_for_another_school_is_held(page, site, resume):
    r = apply(page, site, "native_edu_other", resume)
    assert r.outcome == "held" and fake_linkedin.SUBMISSIONS == [], r
    assert any("education entry 'Lakeview Academy' is not your school" in m for m in r.missing), r.missing



def test_a_second_school_in_the_profile_gets_its_own_degree_and_dates_never_the_primarys(page, site, resume):
    r = apply(page, site, "native_edu_cc", resume)
    assert r.outcome == "submitted", r
    b = body()
    assert field(b, "edu_school") == "Riverton Community College"
    assert (field(b, "from_m"), field(b, "from_y"), field(b, "to_m"), field(b, "to_y")) == ("August", "2021", "May", "2023")
    assert field(b, "edu_degree") == "Associate"                     # not the primary school's Bachelor
    assert field(b, "edu_field") in ("", "Select an option")          # the profile states no major for it: left empty (optional)
