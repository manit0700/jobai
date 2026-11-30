"""D3 ATS audit: Lever custom-question cards, Workday and iCIMS account walls, the SmartRecruiters DataDome wall, upload integrity.

Every page here is SYNTHETIC and served from memory to Playwright (tests/test_form_recovery.Mount: anything not listed is aborted, so
nothing reaches the network). The markup follows each ATS's documented structure (Lever `cards[...]` questions with a ✱ and a
`required-field` box; Workday `data-automation-id` start dialog and Create Account page; iCIMS `icims_content_iframe` posting and its
email-first login; SmartRecruiters' oneclick-ui shell). They are not captured copies of live pages: a pass proves the engine handles that
structure, never that a live site behaves this way. Nothing here submits, logs in, creates an account or types into a login box."""
import pytest

from jobai import ats, formdiag as fd
from jobai.applier_fields import upload_ok
from jobai.preflight import check_page
from test_ats_matrix import P
from test_form_recovery import PASS_QA, browser, fx, mount, resume, run  # noqa: F401 - shared fixtures and helpers

TAIL = "<button type=submit id=go>Submit application</button></form></body></html>"

# ===== Lever: custom question cards ================================================================================================
LEVER_URL = "https://jobs.lever.co/acme/0f1e2d3c-0000-4000-8000-000000000001/apply"
_LQ = ('<li class="application-question custom-question"><div class="application-label full-width"><div class="text">{q}{star}</div></div>'
       '<div class="application-field full-width{req}">{ctl}</div></li>')


def lever_card(q, ctl, required=True):
    return _LQ.format(q=q, star='<span class="required">✱</span>' if required else "", req=" required-field" if required else "", ctl=ctl)


def lever_radio(name, *opts):
    return '<ul data-qa="multiple-choice">' + "".join(
        f'<li><label><input type="radio" name="{name}" value="{o}"><span class="application-answer-alternative">{o}</span></label></li>' for o in opts) + "</ul>"


CARD = "cards[7a1b2c3d-0000-4000-8000-00000000000a]"
LEVER_CARDS = ("""<html><body><form id="application-form" class="application-form" method="POST" action="/acme/x/apply" enctype="multipart/form-data">
<div class="section application-form"><h4>Submit your application</h4><ul>
<li class="application-question resume"><label><div class="application-label">Resume/CV<span class="required">✱</span></div>
 <div class="application-field"><a class="visible-resume-upload"><span class="default-label">ATTACH RESUME/CV</span>
 <input class="application-file-input invisible-resume-upload" id="resume-upload-input" name="resume" type="file" required></a></div></label></li>
<li class="application-question"><label><div class="application-label">Full name<span class="required">✱</span></div><div class="application-field"><input type="text" name="name" required></div></label></li>
<li class="application-question"><label><div class="application-label">Email<span class="required">✱</span></div><div class="application-field"><input type="email" name="email" required></div></label></li>
<li class="application-question"><label><div class="application-label">Phone</div><div class="application-field"><input type="text" name="phone"></div></label></li>
<li class="application-question"><label><div class="application-label">LinkedIn URL</div><div class="application-field"><input type="text" name="urls[LinkedIn]"></div></label></li>
</ul></div>
<div class="section application-form" data-qa="additional-cards"><input type="hidden" name='""" + CARD + """[baseTemplate]' value="{}"><h4>Additional information</h4><ul>
""" + lever_card("Will you be authorized to work in the US on your start date?", lever_radio(CARD + "[field0]", "Yes", "No"))
    + lever_card("Will you now or in the future require sponsorship for employment visa status?",
                 f'<select name="{CARD}[field1]"><option value="">Select...</option><option>Yes</option><option>No</option></select>')
    + lever_card("Anything else you would like us to know?", f'<textarea name="{CARD}[field2]"></textarea>', required=False)
    + "__EXTRA__</ul></div>" + TAIL)
LEVER_UNKNOWN = lever_card("What is your favourite programming paradigm and why do you prefer it over the others?",
                           f'<textarea name="{CARD}[field3]"></textarea>')


def lever(extra=""):
    return LEVER_CARDS.replace("__EXTRA__", extra)


def _extract(m, url):
    from jobai.formjs import EXTRACT_JS
    m.page.goto(url)
    return {f["label"][:40]: f for f in m.page.evaluate(EXTRACT_JS)}


def test_lever_cards_without_required_attributes_are_read_as_required_and_optional_ones_stay_optional(mount):
    by = _extract(mount([(LEVER_URL, lever())]), LEVER_URL)
    auth = next(f for k, f in by.items() if k.startswith("Will you be authorized"))
    spons = next(f for k, f in by.items() if k.startswith("Will you now or in the future"))
    note = next(f for k, f in by.items() if k.startswith("Anything else"))
    assert auth["type"] == "radio" and auth["required"] and auth["options"] == ["Yes", "No"], auth
    assert spons["type"] == "select" and spons["required"], spons
    assert note["type"] == "textarea" and not note["required"], note


def test_lever_cards_are_answered_from_the_verified_profile_and_nothing_is_sent(mount, resume, tmp_path):
    m = mount([(LEVER_URL, lever())])
    r = run(m, LEVER_URL, resume, tmp_path, profile=P, submit=False, qa_fn=PASS_QA)
    assert r.outcome == "dry_run_ok" and not r.missing and m.posts == [], r
    assert m.page.evaluate(f"document.querySelector('input[name=\"{CARD}[field0]\"]:checked').value") == "Yes"
    assert m.page.evaluate(f"document.querySelector('select[name=\"{CARD}[field1]\"]').value") == "Yes"
    assert m.page.evaluate(f"document.querySelector('textarea[name=\"{CARD}[field2]\"]').value") == ""      # optional, nothing invented


def test_lever_unknown_required_card_holds_the_form_and_is_named_by_the_live_check(mount, resume, tmp_path):
    m = mount([(LEVER_URL, lever(LEVER_UNKNOWN))])
    m.page.goto(LEVER_URL)
    assert any("programming paradigm" in x for x in ats.adapter_for(LEVER_URL).validate(m.page.main_frame))     # no required attribute, still found
    r = run(m, LEVER_URL, resume, tmp_path, profile=P, submit=True, qa_fn=PASS_QA, claim_fn=lambda: True)
    assert r.outcome == "held" and r.code == fd.MISSING_REQUIRED_ANSWER and m.posts == [], r
    assert any("programming paradigm" in q for q in r.missing)


def test_live_check_clears_a_lever_card_once_it_is_answered(mount):
    m = mount([(LEVER_URL, lever())])
    m.page.goto(LEVER_URL)
    a = ats.adapter_for(LEVER_URL)
    before = a.validate(m.page.main_frame)
    assert any("authorized" in x for x in before) and any("sponsorship" in x for x in before), before
    m.page.check(f'input[name="{CARD}[field0]"][value="Yes"]')
    m.page.select_option(f'select[name="{CARD}[field1]"]', "No")
    after = a.validate(m.page.main_frame)
    assert not any("authorized" in x or "sponsorship" in x for x in after) and not any("Anything else" in x for x in after), after


# ===== Workday: the account wall ===================================================================================================
WD = "https://acme.wd5.myworkdayjobs.com/en-US/External/job/Austin-TX/Software-Engineer_R0001"
WD_POSTING = (f"""<html><body><header><button data-automation-id="utilityButtonSignIn">Sign In</button></header>
<div data-automation-id="jobPostingPage"><h2 data-automation-id="jobPostingHeader">Software Engineer</h2>
<div data-automation-id="jobPostingDescription"><p>{"Build reliable services with a small team. " * 8}</p></div>
<a data-automation-id="adventureButton" role="button" href="/en-US/External/job/Austin-TX/Software-Engineer_R0001/apply">Apply</a></div></body></html>""")
WD_START = """<html><body><div data-automation-id="applyFlowPage" role="dialog"><h2>Start Your Application</h2>
<a data-automation-id="autofillWithResume" href="/en-US/External/job/Austin-TX/Software-Engineer_R0001/apply/autofillWithResume">Autofill with Resume</a>
<a data-automation-id="applyManually" href="/en-US/External/job/Austin-TX/Software-Engineer_R0001/apply/applyManually">Apply Manually</a>
<a data-automation-id="useMyLastApplication" href="/en-US/External/job/Austin-TX/Software-Engineer_R0001/apply/useMyLastApplication">Use My Last Application</a>
</div></body></html>"""
WD_CREATE = """<html><body><div data-automation-id="createAccountPage"><h2>Create Account</h2>
<label for=e>Email Address*</label><input id=e data-automation-id="email" type=text>
<label for=p>Password*</label><input id=p data-automation-id="password" type=password>
<label for=v>Verify New Password*</label><input id=v data-automation-id="verifyPassword" type=password>
<label><input type=checkbox data-automation-id="createAccountCheckbox"> Yes, I have read and consent to the terms</label>
<button data-automation-id="createAccountSubmitButton">Create Account</button>
<p>Already have an account? <button data-automation-id="signInLink">Sign In</button></p></div></body></html>"""


def test_workday_apply_reaches_the_start_dialog_and_holds_as_an_account_wall_without_choosing_a_path(mount, resume, tmp_path):
    m = mount([(WD + "/apply", WD_START), (WD, WD_POSTING)])
    r = run(m, WD, resume, tmp_path, profile=P, submit=True, qa_fn=PASS_QA, claim_fn=lambda: True)
    assert r.outcome == "held" and r.code == fd.AUTH_REQUIRED, r
    assert r.reason.startswith("login or account creation required") and "Workday" in r.reason      # downstream routing keys on the prefix
    assert r.diag["followed"] == ["Apply"] and m.posts == []
    assert not any(h.endswith(("/applyManually", "/autofillWithResume", "/useMyLastApplication")) for h in m.hits)    # no account path is ever chosen
    assert fd.hold_card(r.code)["who"] == "you"


def test_workday_create_account_page_is_an_auth_hold_and_no_box_is_typed_into(mount, resume, tmp_path):
    url = WD + "/apply/applyManually"
    m = mount([(url, WD_CREATE)])
    r = run(m, url, resume, tmp_path, profile=P, submit=True, qa_fn=PASS_QA, claim_fn=lambda: True)
    assert r.outcome == "held" and r.code == fd.AUTH_REQUIRED and m.posts == [], r
    assert m.page.evaluate("[...document.querySelectorAll('input')].map(e => e.type === 'checkbox' ? e.checked : e.value)") == ["", "", "", False]


def test_workday_preflight_says_auth_required_not_an_engine_fault(mount):
    m = mount([(WD + "/apply", WD_START), (WD, WD_POSTING)])
    res = check_page(m.page, WD)
    assert res["class"] == fd.AUTH_REQUIRED_PF, res                   # a person must act: never an engine-side "form never rendered"
    assert m.posts == []


WD_STEP1 = ("<html><body><form onsubmit='return false'><h2>My Information</h2><label for=n>Full name *</label><input id=n name=n required>"
            "<label for=e>Email *</label><input id=e name=e type=email required><label for=ph>Phone</label><input id=ph name=ph>"
            f"<button type=button onclick=\"location.href='{WD}/apply/step2'\">Save and Continue</button></form></body></html>")
WD_SIGNIN_EMAIL_FIRST = ("<html><body><div data-automation-id='signInContent'><h2>Sign In</h2><label for=se>Email Address</label><input id=se type=text>"
                         "<button>Next</button><p>Don't have an account yet? Create Account</p></div></body></html>")


def test_a_workday_sign_in_that_appears_between_steps_holds_as_auth_even_without_a_password_box(mount, resume, tmp_path):
    m = mount([(WD + "/apply/step2", WD_SIGNIN_EMAIL_FIRST), (WD + "/apply", WD_STEP1)])
    r = run(m, WD + "/apply", resume, tmp_path, profile=P, submit=True, qa_fn=PASS_QA, claim_fn=lambda: True)
    assert r.outcome == "held" and r.code == fd.AUTH_REQUIRED and "appeared after step" in r.reason, r
    assert m.posts == [] and m.page.evaluate("document.getElementById('se').value") == ""


def test_an_open_form_on_a_workday_host_is_not_called_a_wall(mount, resume, tmp_path):
    """The owner's own saved session can open the form: the adapter then gets out of the way (fill only, QA-gated; never live-tested)."""
    page = "<html><body><form>" + WD_STEP1.split("<form onsubmit='return false'>")[1].split("<button")[0] + \
           "<label for=cv>Resume *</label><input id=cv type=file name=cv required>" + TAIL
    m = mount([(WD + "/apply/form", page)])
    r = run(m, WD + "/apply/form", resume, tmp_path, profile=P, submit=False, qa_fn=PASS_QA)
    assert r.outcome == "dry_run_ok" and m.posts == [], r


# ===== iCIMS: posting in an iframe, email-first login =============================================================================
IC = "https://careers-acme.icims.com/jobs/1234/software-engineer/job"
IC_LOGIN = "https://careers-acme.icims.com/jobs/1234/software-engineer/login"
IC_OUTER = ("<html><body><div class='iCIMS_Header'>Acme Careers</div>"
            "<iframe id='icims_content_iframe' src='/jobs/1234/software-engineer/job?in_iframe=1' style='width:100%;height:900px'></iframe></body></html>")
IC_INNER = (f"<html><body><div class='iCIMS_JobContent'><h1>Software Engineer</h1><p>{'Help us build the platform. ' * 8}</p>"
            f"<a class='iCIMS_ApplyOnlineButton iCIMS_PrimaryButton' href='{IC_LOGIN}' title='Apply for this job online'>Apply for this job online</a>"
            "</div></body></html>")
IC_LOGIN_PAGES = {
    "generic-wording": ("<html><body><div class='iCIMS_LoginPage'><h2>Welcome</h2><p>Please enter your email address to begin your application.</p>"
                        "<label for=email>Email Address *</label><input id=email type=email name=loginName required>"
                        "<label><input type=checkbox name=accept required> I have read and accept the privacy policy</label>"
                        "<button type=submit>Next</button></div></body></html>"),
    "terse": ("<html><body><div class='iCIMS_LoginPage'><h2>Acme</h2><label for=email>Email Address</label><input id=email type=email name=loginName>"
              "<button type=submit>Next</button></div></body></html>"),
}


def ic_posting(req):
    return IC_INNER if "in_iframe" in req.url else IC_OUTER


@pytest.mark.parametrize("variant", sorted(IC_LOGIN_PAGES))
def test_icims_apply_link_inside_the_content_iframe_is_followed_to_the_login_and_held_as_auth(mount, resume, tmp_path, variant):
    m = mount([(IC_LOGIN, IC_LOGIN_PAGES[variant]), (IC, ic_posting)])
    r = run(m, IC, resume, tmp_path, profile=P, submit=True, qa_fn=PASS_QA, claim_fn=lambda: True)
    assert r.outcome == "held" and r.code == fd.AUTH_REQUIRED and r.reason.startswith("login or account creation required"), r
    assert r.diag["followed"] == ["Apply for this job online"] and IC_LOGIN in m.hits
    assert m.posts == [] and m.page.evaluate("document.getElementById('email').value") == ""          # the login box is never typed into


def test_apply_for_this_job_online_is_an_apply_entry_and_look_alikes_are_not():
    for t in ("Apply for this job online", "Apply online", "Apply", "Apply now", "I'm interested"):
        assert fd.APPLY_ENTRY.match(t), t
    for t in ("Apply with LinkedIn", "Apply manually", "Applying tips", "Sign in to apply"):
        assert not (fd.APPLY_ENTRY.match(t) and not fd.NOT_ENTRY.search(t)), t


# ===== SmartRecruiters: DataDome ==================================================================================================
SR = "https://jobs.smartrecruiters.com/NorthwindLabs/7000000000001"
SR_UI = "https://jobs.smartrecruiters.com/oneclick-ui/"
SR_SHELL_CHALLENGE = "<html><head><script src='https://ct.captcha-delivery.com/c.js'></script></head><body></body></html>"
SR_SHELL_PLAIN = "<html><head><title>Apply</title></head><body></body></html>"


def test_a_blank_oneclick_ui_that_loaded_a_datadome_script_is_bot_protection_not_an_engine_fault(mount, resume, tmp_path):
    m = mount([(SR_UI, SR_SHELL_CHALLENGE), (SR, fx("sr_posting.html"))])
    r = run(m, SR, resume, tmp_path, profile=P, submit=True, qa_fn=PASS_QA, claim_fn=lambda: True)
    assert r.outcome == "held" and r.code == fd.BOT_PROTECTION and r.code not in fd.ENGINE_SIDE, r
    assert r.reason.startswith("captcha present") and m.posts == []


def test_a_blank_oneclick_ui_without_any_challenge_sign_stays_an_engine_side_retry(mount, resume, tmp_path):
    m = mount([(SR_UI, SR_SHELL_PLAIN), (SR, fx("sr_posting.html"))])
    r = run(m, SR, resume, tmp_path, profile=P, submit=False, qa_fn=PASS_QA)
    assert r.outcome == "held" and r.code == fd.FORM_NEVER_RENDERED and m.posts == [], r      # never blamed on the site without evidence


def test_new_adapters_route_by_host_and_carry_their_known_risks():
    for url, name in (("https://jobs.smartrecruiters.com/acme/1", "smartrecruiters"), (WD, "workday"),
                      ("https://acme.wd1.myworkdaysite.com/recruiting/acme/External/job/x", "workday"), (IC, "icims")):
        a = ats.adapter_for(url)
        assert a.name == name and a.known_risks, url
    assert ats.adapter_for("https://myworkdayjobs.com.evil.test/x") is ats.GENERIC
    assert ats.adapter_for("https://apply.workable.com/acme/j/ABC123/").name == "workable"            # unchanged, and its sourcing stays disabled


def snap(**kw):
    return {"fields": 0, "files": 0, "password": False, "text": "", "frame_urls": [], "captcha": False, **kw}


def test_account_wall_adapters_never_hide_a_bot_check_or_block_an_open_form():
    wd = ats.adapter_for(WD)
    assert wd.detect_restriction(snap(fields=6, files=1, text="My Information " * 10)) is None
    assert wd.detect_restriction(snap(text="Access is temporarily restricted. We detected unusual activity.")).code == fd.BOT_PROTECTION
    assert wd.detect_restriction(snap(text="Start Your Application Autofill with Resume Apply Manually")).code == fd.AUTH_REQUIRED
    sr = ats.adapter_for(SR)
    assert sr.detect_restriction(snap(url=SR_UI + "x", challenge_script=True)).code == fd.BOT_PROTECTION
    assert sr.detect_restriction(snap(url=SR, challenge_script=True, text="x" * 200)).code != fd.BOT_PROTECTION   # a real page with text is not a wall


# ===== upload integrity ===========================================================================================================
UP_URL = "https://jobs.example-ats.test/upload"
UP_FORM = ("<html><body><form action='/submit'><label for=n>Full name *</label><input id=n name=n required>"
           "<label for=e>Email *</label><input id=e name=e type=email required><label for=ph>Phone</label><input id=ph name=ph>"
           "<label for=cv>Resume *</label><input id=cv name=cv type=file __REQ__><span id=shown></span>__JS__" + TAIL)
SWAP_JS = ("<script>document.getElementById('cv').addEventListener('change', e => { const dt = new DataTransfer();"
           "dt.items.add(new File(['x'], 'someone_else.pdf', {type: 'application/pdf'})); e.target.files = dt.files; });</script>")
CONSUME_JS = ("<script>document.getElementById('cv').addEventListener('change', e => { document.getElementById('shown').textContent = e.target.files[0].name;"
              "e.target.value = ''; });</script>")


def up_form(js="", required=True):
    return UP_FORM.replace("__JS__", js).replace("__REQ__", "required" if required else "")


def test_upload_ok_rules(tmp_path):
    pdf = tmp_path / "r.pdf"; pdf.write_bytes(b"%PDF-1.4 test")
    n = pdf.stat().st_size
    assert upload_ok(pdf, [{"name": "r.pdf", "size": n}]) == (True, "exact")
    assert upload_ok(pdf, []) == (True, "consumed") and upload_ok(pdf, None) == (True, "consumed")
    assert upload_ok(pdf, [{"name": "other.pdf", "size": n}]) == (False, "different")
    assert upload_ok(pdf, [{"name": "r.pdf", "size": n + 1}]) == (False, "different")
    assert upload_ok(pdf, [{"name": "r.pdf", "size": n}, {"name": "x.pdf", "size": 1}]) == (False, "different")
    assert upload_ok(tmp_path / "missing.pdf", []) == (False, "missing")
    empty = tmp_path / "e.pdf"; empty.write_bytes(b"")
    assert upload_ok(empty, []) == (False, "empty")
    bad = tmp_path / "b.pdf"; bad.write_bytes(b"<html>not a pdf")
    assert upload_ok(bad, []) == (False, "not-a-pdf")


def _file_row(r):
    return next(q for q in r.qa if q["type"] == "file")


def test_the_resume_upload_is_read_back_and_recorded(mount, resume, tmp_path):
    m = mount([(UP_URL, up_form())])
    r = run(m, UP_URL, resume, tmp_path, profile=P, submit=False, qa_fn=PASS_QA)
    row = _file_row(r)
    assert r.outcome == "dry_run_ok" and row["status"] == "filled" and row["upload"] == "exact" and len(row["file_sha256"]) == 64, row
    assert m.page.evaluate("document.getElementById('cv').files[0].name") == "resume.pdf"


def test_a_widget_that_takes_the_file_and_clears_its_box_still_counts(mount, resume, tmp_path):
    m = mount([(UP_URL, up_form(CONSUME_JS, required=False))])
    r = run(m, UP_URL, resume, tmp_path, profile=P, submit=False, qa_fn=PASS_QA)
    assert r.outcome == "dry_run_ok" and _file_row(r)["upload"] == "consumed", r


def test_a_box_that_ends_up_holding_a_different_file_holds_the_form(mount, resume, tmp_path):
    m = mount([(UP_URL, up_form(SWAP_JS))])
    r = run(m, UP_URL, resume, tmp_path, profile=P, submit=True, qa_fn=PASS_QA, claim_fn=lambda: True)
    assert r.outcome == "held" and r.code == fd.MISSING_REQUIRED_ANSWER and m.posts == [], r
    assert _file_row(r)["status"] == "could not set" and _file_row(r)["upload"] == "different"
    assert any("Resume" in q and "could not set" in q for q in r.missing)


def test_a_broken_resume_file_is_never_attached(mount, tmp_path):
    bad = tmp_path / "resume.pdf"; bad.write_bytes(b"<html>an error page saved as a pdf</html>")
    m = mount([(UP_URL, up_form())])
    r = run(m, UP_URL, bad, tmp_path, profile=P, submit=True, qa_fn=PASS_QA, claim_fn=lambda: True)
    assert r.outcome == "held" and r.code == fd.MISSING_REQUIRED_ANSWER and m.posts == [], r
    assert _file_row(r)["upload"] == "not-a-pdf" and m.page.evaluate("document.getElementById('cv').files.length") == 0
