"""Regression tests for the five applications held in the 1 PM run, plus the engine behaviours behind them.

Fixtures in tests/fixtures/forms/ are FICTIONAL pages (invented employers, jobs and ids) modeled on the platform markup of the
pages that failed: a SmartRecruiters posting, a Recruitee posting and form, an employer posting whose Apply leads to an Avature
login, a Workable form, an Ashby form. The SmartRecruiters application form itself sits behind DataDome bot protection;
sr_datadome_block.html is a minimal reconstruction of what such a page serves, and the 'synthetic' pages below model a web-component
multi-step form. No test touches the network: every request is answered from a fixture or aborted."""
import re
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from jobai import formdiag as fd
from jobai.answers import build_profile, norm_q
from jobai.applier import apply_to_page
from jobai.config import load_config
from jobai.preflight import check_page
from tests import applicant as F
from tests.tooling import needs_resume_tools    # skipped without tectonic and poppler


@pytest.fixture(autouse=True)
def _owner_authorized_the_fixture_consents(monkeypatch, request):
    """These fixtures carry consent boxes. Production has no global switch, so the tests state the owner's per-wording authorization explicitly."""
    if "consent" in request.node.name and "authorized" not in request.node.name and "explicit" not in request.node.name:
        return                                   # the consent-safety tests exercise the real, strict function
    from jobai import answers
    monkeypatch.setattr(answers, "consent_authorized", lambda field, p: True)

FX = Path(__file__).parent / "fixtures" / "forms"
P = build_profile(load_config())
PASS_QA = lambda page, rows: {"verdict": "PASS", "score": 100, "reasons": []}      # noqa: E731


def fx(name: str) -> str:
    return (FX / name).read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        yield b
        b.close()


@pytest.fixture
def resume(tmp_path):
    f = tmp_path / "resume.pdf"; f.write_bytes(b"%PDF-1.4 test"); return f


class Mount:
    """Answers every request from a list of (url prefix, html) pairs; anything else is aborted (no real network)."""
    def __init__(self, browser, pages):
        self.ctx = browser.new_context(viewport={"width": 1280, "height": 1600})
        self.page = self.ctx.new_page()
        self.pages, self.posts, self.hits = pages, [], []
        self.ctx.route("**/*", self._handle)

    def _handle(self, route):
        req = route.request
        url = req.url.split("#")[0]
        bare = url.split("?")[0]
        self.hits.append(bare)
        if req.method == "POST":
            self.posts.append(bare)
        for prefix, body in self.pages:
            if bare.startswith(prefix):
                return route.fulfill(status=200, content_type="text/html", body=body(req) if callable(body) else body)
        return route.abort()

    def close(self):
        self.ctx.close()


@pytest.fixture
def mount(browser):
    made = []
    def make(pages):
        m = Mount(browser, pages); made.append(m); return m
    yield make
    for m in made:
        m.close()


def run(m, url, resume, tmp_path, profile=None, submit=False, qa_fn=None, **kw):
    return apply_to_page(m.page, url, profile or P, str(resume), submit, str(tmp_path / "s.png"), qa_fn=qa_fn, **kw)


RECRUITEE_WIRE = "<script>document.addEventListener('click',e=>{const b=e.target.closest('button,a');if(b&&/^apply$/i.test(b.innerText.trim()))location.href='https://brightwater.recruitee.com/o/junior-ai-developer-on-site/c/new'})</script>"
DATADOME = [("https://geo.captcha-delivery.com/", "<html><body>captcha</body></html>"),
            ("https://jobs.smartrecruiters.com/oneclick-ui/", fx("sr_datadome_block.html"))]


# ===== (1)(2) a SmartRecruiters posting =============================================================================

def test_smartrecruiters_im_interested_link_is_followed_and_bot_protection_is_reported_not_bypassed(mount, resume, tmp_path):
    """Cause was TWO things: the engine only looked for 'Apply' (SmartRecruiters says 'I'm interested'), and behind it sits DataDome."""
    m = mount([("https://jobs.smartrecruiters.com/NorthwindLabs/7000000000001", fx("sr_posting.html"))] + DATADOME)
    r = run(m, "https://jobs.smartrecruiters.com/NorthwindLabs/7000000000001", resume, tmp_path, submit=True, qa_fn=PASS_QA)
    assert r.outcome == "held" and r.code == fd.BOT_PROTECTION, r
    assert r.reason.startswith("captcha present")                              # downstream recovery treats it as a human check
    assert "I'm interested" in r.diag["followed"][0]
    assert any("oneclick-ui" in h for h in m.hits)                                # the link WAS followed
    assert m.posts == []                                                          # nothing sent, nothing bypassed


def test_smartrecruiters_block_is_not_misreported_as_unreadable_form(mount, resume, tmp_path):
    m = mount([("https://jobs.smartrecruiters.com/NorthwindLabs/1", fx("sr_posting.html"))] + DATADOME)
    r = run(m, "https://jobs.smartrecruiters.com/NorthwindLabs/1", resume, tmp_path)
    assert not r.reason.startswith("form not recognised") and r.code not in fd.ENGINE_SIDE


SYNTH_SR = """<html><head><title>Apply</title></head><body><h1>Apply: Associate Software Engineer</h1><div id="app"></div>
<script>
// SYNTHETIC: a web-component, multi-step form (shadow DOM inputs, ARIA combobox, Next button), modelled on that style of ATS.
class Field extends HTMLElement { connectedCallback(){ const r=this.attachShadow({mode:'open'});
  r.innerHTML=`<label for="i">${this.getAttribute('label')}</label><input id="i" name="${this.getAttribute('name')}" ${this.hasAttribute('req')?'required':''} ${this.getAttribute('type')?'type='+this.getAttribute('type'):''}>`; } }
customElements.define('x-field', Field);
const step1 = `<x-field label="First name *" name="fn" req></x-field><x-field label="Last name *" name="ln" req></x-field>
  <x-field label="Email *" name="em" type="email" req></x-field>
  <label for="cv">Resume *</label><input id="cv" type="file" name="resume" required>
  <button type="button" id="next">Next</button>`;
const step2 = `<div id="lbl-auth">Are you legally authorized to work in the United States? *</div>
  <div role="combobox" aria-labelledby="lbl-auth" aria-required="true" aria-haspopup="listbox" tabindex="0" id="auth">Select</div>
  <div role="listbox" id="opts" style="display:none"><div role="option">Yes</div><div role="option">No</div></div>
  <label><input type="checkbox" name="priv" required> I acknowledge the privacy notice *</label>
  <button type="submit" id="send">Submit application</button>`;
document.getElementById('app').innerHTML = '<form onsubmit="return false">'+step1+'</form>';
document.addEventListener('click', e => {
  if (e.target.id === 'next') { document.querySelector('form').innerHTML = step2; }
  if (e.target.id === 'auth') { document.getElementById('opts').style.display='block'; }
  if (e.target.getAttribute && e.target.getAttribute('role') === 'option') { document.getElementById('auth').textContent = e.target.textContent; document.getElementById('opts').style.display='none'; }
});
</script></body></html>"""


def test_synthetic_multistep_shadow_dom_aria_dropdown_and_upload(mount, resume, tmp_path):
    m = mount([("https://jobs.example-ats.test/apply", SYNTH_SR)])
    prof = {**P, "_memory": {norm_q("Are you legally authorized to work in the United States? *"): "No"}}      # never auto-answered: the owner's confirmed answer
    r = run(m, "https://jobs.example-ats.test/apply", resume, tmp_path, profile=prof)
    assert r.outcome == "dry_run_ok", r
    assert r.diag["steps"] == 2                                                   # moved through Next, never through Submit
    answers = {q["question"]: q["answer"] for q in r.qa}
    assert answers.get("First name *") == F.FIRST and answers.get("Email *") == P["email"]
    assert any("authorized" in q and a == "No" for q, a in answers.items())       # custom ARIA dropdown chosen (the owner's confirmed No)
    assert any(q["type"] == "file" and q["status"] == "filled" for q in r.qa)     # resume upload on step 1
    assert m.page.evaluate("document.querySelector('#auth').textContent") == "No"


# ===== (3) Avature: login wall =====================================================================================

AVATURE = [("https://careers.lakeview-analytics.test/job/", fx("avature_posting.html")),
           ("https://lakeview.avature.net/", fx("avature_login.html"))]
AVATURE_URL = "https://careers.lakeview-analytics.test/job/springfield/software-engineer-i/1000/7000000001"


def test_apply_now_that_leads_to_an_avature_login_wall_is_a_safe_handoff(mount, resume, tmp_path):
    m = mount(AVATURE)
    r = run(m, AVATURE_URL, resume, tmp_path, submit=True, qa_fn=PASS_QA)
    assert r.outcome == "held" and r.code == fd.AUTH_REQUIRED and r.reason == "login or account creation required", r
    assert r.diag["password_field"] and "avature" in " ".join(r.diag["frames"] + [r.diag["url"]])
    assert m.posts == []


def test_posting_page_with_search_boxes_is_not_mistaken_for_the_form(mount, resume, tmp_path):
    """Regression: the employer's posting page has 3 <form>s (search, share, alerts); the old engine took the first one."""
    m = mount([("https://careers.lakeview-analytics.test/job/", fx("avature_posting.html"))])
    m.page.goto("https://careers.lakeview-analytics.test/job/x")
    from jobai.formnav import snapshot
    assert fd.classify_snapshot(snapshot(m.page)) != fd.AUTOMATION_READY


# ===== (4) Recruitee: the Apply click was skipped ==================================================================

RECRUITEE = [("https://brightwater.recruitee.com/o/junior-ai-developer-on-site/c/new", fx("recruitee_form.html")),
             ("https://brightwater.recruitee.com/o/junior-ai-developer-on-site", fx("recruitee_posting.html") + RECRUITEE_WIRE)]
REC_URL = "https://brightwater.recruitee.com/o/junior-ai-developer-on-site"


def test_recruitee_apply_button_is_clicked_even_though_hidden_form_inputs_exist(mount, resume, tmp_path):
    """Cause: the posting page already contains the (hidden) form, so 'a form exists' skipped the Apply click and only 2 fields filled."""
    m = mount(RECRUITEE)
    r = run(m, REC_URL, resume, tmp_path)
    assert r.code != fd.FORM_UNRECOGNISED and r.filled >= 3, r                    # recognised and filled
    assert r.diag["followed"] == ["Apply"] and r.diag["url"].endswith("/c/new")
    assert any(q["type"] == "file" and q["status"] == "filled" for q in r.qa)


def test_recruitee_unknown_required_answers_are_listed_for_the_owner_and_nothing_is_guessed(mount, resume, tmp_path):
    m = mount(RECRUITEE)
    r = run(m, REC_URL, resume, tmp_path, submit=True, qa_fn=PASS_QA)
    assert r.outcome == "held" and r.code == fd.MISSING_REQUIRED_ANSWER, r
    assert any("German" in q for q in r.missing) and any("English" in q for q in r.missing)
    assert not any(src in q for q in r.missing for src in ("Xing", "Stepstone", "erp.jobs", "Brightwater Career Site"))   # one 'how did you hear' tick satisfies the list
    assert sum(1 for q in r.qa if q["source"] == "how-heard" and q["status"] == "filled") == 1
    assert m.posts == []
    card = fd.hold_card(r.code, r.reason, r.missing)
    assert card["who"] == "you" and any("German" in a for a in card["awaiting"])


def test_required_answer_recovery_resumes_after_the_owner_answers_once(mount, resume, tmp_path):
    """Ladder: verified profile facts -> approved-answer bank (memory) -> assistant -> owner. Once the owner answers, the bank fills it."""
    bank = {norm_q("Are you fluent in English? *"): "Yes", norm_q("Are you fluent in German? *"): "No",
            norm_q(next(q for q in ("Do you agree that your application may also be considered for other vacant positions within the Brightwater Group.",))): "Yes"}
    m = mount(RECRUITEE)
    first = run(m, REC_URL, resume, tmp_path)
    still = [q for q in first.missing if norm_q(q.replace("*", "")) not in {k for k in bank}]
    m2 = mount(RECRUITEE)
    # teach every missing question the way the dashboard does (norm_q key in qa_memory), then retry
    taught = {norm_q(q): "Yes" if "English" in q or "agree" in q.lower() else "No" for q in first.missing}
    r = run(m2, REC_URL, resume, tmp_path, profile={**P, "_memory": taught})
    assert r.outcome == "dry_run_ok" and not r.missing, (r, still)
    assert any(q["source"] == "memory" for q in r.qa)                              # the approved bank answered, not a guess


# ===== (5) Workable: start-date question ==========================================================================

def test_workable_start_date_question_is_answered_from_the_verified_profile_fact(mount, resume, tmp_path):
    m = mount([("https://apply.workable.com/j/0EXAMPLE01/apply", fx("workable_apply.html"))])
    r = run(m, "https://apply.workable.com/j/0EXAMPLE01", resume, tmp_path)
    start = next(q for q in r.qa if "when could you start" in q["question"])
    assert start["source"] == "start-date" and start["answer"] == P["start_date"]    # a stated profile fact, not invented
    # The form ALSO has required yes/no questions drawn as role=radio divs (hybrid schedule, 'graduated by January 2027').
    # The engine could not see them before, so the earlier 'dry_run_ok' was incomplete: they are owner questions and now hold the job honestly.
    assert r.outcome == "held" and r.code == fd.MISSING_REQUIRED_ANSWER, r
    assert any("graduated" in q for q in r.missing), r.missing


# ===== dynamic rendering, iframes, bounded waits ==================================================================

DELAYED = """<html><body><h1>Join us</h1><div id="r"></div><script>setTimeout(()=>{document.getElementById('r').innerHTML=
'<form><label for=a>First Name *</label><input id=a name=a required><label for=b>Last Name *</label><input id=b name=b required>'+
'<label for=c>Email *</label><input id=c name=c type=email required><label for=d>Resume *</label><input id=d name=d type=file required></form>'},2500)</script></body></html>"""


def test_form_rendered_late_by_javascript_is_waited_for(mount, resume, tmp_path):
    m = mount([("https://jobs.example-ats.test/late", DELAYED)])
    r = run(m, "https://jobs.example-ats.test/late", resume, tmp_path)
    assert r.outcome == "dry_run_ok" and r.filled >= 4, r


def test_a_form_that_never_renders_is_diagnosed_within_a_bounded_time(mount, resume, tmp_path):
    import time
    m = mount([("https://jobs.example-ats.test/never", "<html><body><h1>Careers</h1><p>" + "We are hiring engineers. " * 10 + "</p></body></html>")])
    t = time.time()
    r = run(m, "https://jobs.example-ats.test/never", resume, tmp_path)
    assert time.time() - t < 20
    assert r.outcome == "held" and r.code == fd.NO_APPLY_ENTRY and r.reason.startswith("form not recognised")


EMBED_PAGE = '<html><body><h1>Careers at Acme</h1><iframe src="https://boards.example-ats.test/embed" width="900" height="900"></iframe></body></html>'
EMBED_FORM = ('<html><body><form><label for=a>First Name *</label><input id=a name=a required><label for=b>Last Name *</label><input id=b name=b required>'
              '<label for=c>Email *</label><input id=c name=c type=email required><label for=d>Resume *</label><input id=d name=d type=file required>'
              '<button type=submit>Submit application</button></form></body></html>')


def test_form_inside_an_accessible_iframe_is_found_and_filled(mount, resume, tmp_path):
    m = mount([("https://careers.example-ats.test/page", EMBED_PAGE), ("https://boards.example-ats.test/embed", EMBED_FORM)])
    r = run(m, "https://careers.example-ats.test/page", resume, tmp_path)
    assert r.outcome == "dry_run_ok" and r.filled >= 4, r
    assert m.page.frames[1].evaluate("document.querySelector('input[type=file]').files.length") == 1     # upload landed in the iframe


# ===== QA enforcement: no PASS, no submit click ===================================================================

FORM_POST = ('<html><body><form method=POST action="/submit"><label for=a>First Name *</label><input id=a name=a required><label for=b>Last Name *</label>'
             '<input id=b name=b required><label for=c>Email *</label><input id=c name=c type=email required><label for=d>Resume *</label>'
             '<input id=d name=d type=file required><button type=submit>Submit application</button></form></body></html>')
THANKS = "<html><body><h2>Thank you for applying</h2></body></html>"
NOCONFIRM = "<html><body><p>Processing...</p></body></html>"


def _pages(post_body):
    return [("https://jobs.example-ats.test/submit", lambda req: post_body), ("https://jobs.example-ats.test/form", FORM_POST)]


@pytest.mark.parametrize("qa_fn,why", [(None, "QA unavailable"),
                                       (lambda page, rows: {"verdict": "FIX", "score": 40, "reasons": ["bad answer"]}, "QA FIX"),
                                       (lambda page, rows: {"verdict": "BLOCK", "score": 0, "reasons": ["closed"]}, "QA BLOCK"),
                                       (lambda page, rows: 1 / 0, "QA REVIEW")])
def test_submit_is_never_clicked_without_a_qa_pass(mount, resume, tmp_path, qa_fn, why):
    m = mount(_pages(THANKS))
    r = run(m, "https://jobs.example-ats.test/form", resume, tmp_path, submit=True, qa_fn=qa_fn)
    assert r.outcome == "held" and r.code == fd.QA_BLOCKED and why in r.reason, r
    assert m.posts == []


@needs_resume_tools
def test_pipeline_gives_every_item_a_qa_checkpoint(tmp_path, monkeypatch):
    """Every submitting path is handed make_qa(): the pipeline never builds an item without one."""
    import fake_ats
    from datetime import date
    from jobai import pipeline
    from jobai.store import SqliteStore
    monkeypatch.setenv("DAILY_CAP", "2"); monkeypatch.setenv("JOBAI_DATA_DIR", str(tmp_path)); monkeypatch.setenv("JOBAI_PREFLIGHT", "0")
    srv, base = fake_ats.serve()
    try:
        st = SqliteStore(str(tmp_path / "t.sqlite"))
        st.put_job({"id": "a", "company": "Coa", "title": "Software Engineer, New Grad", "ats": "greenhouse", "has_jd": True, "match": 95, "sponsorship": "silent",
                    "description": "Build backend services with Python, FastAPI, PostgreSQL, Docker, REST APIs and Git. New grad welcome.",
                    "posted": date.today().isoformat(), "url": base + "/?co=Coa", "apply_url": base + "/?co=Coa", "status": "Not applied",
                    "attempts": 0, "matched": [], "missing": [], "type": "New Grad", "source": "t"})
        seen = []
        monkeypatch.setattr(pipeline, "apply_batch", lambda items, prof, submit, **kw: seen.extend(items) or iter(()))
        pipeline.run_apply(st, load_config(), submit=True, sleep=lambda s: None)
        assert seen and all(callable(it.get("qa_fn")) for it in seen)
    finally:
        srv.shutdown()


# ===== submission confirmation handling ===========================================================================

def test_confirmed_submission_is_reported_as_submitted(mount, resume, tmp_path):
    m = mount(_pages(THANKS))
    r = run(m, "https://jobs.example-ats.test/form", resume, tmp_path, submit=True, qa_fn=PASS_QA)
    assert r.outcome == "submitted" and r.reason == "confirmation page detected" and r.code == "" and len(m.posts) == 1


def test_submit_click_without_confirmation_is_held_as_unconfirmed_never_as_submitted(mount, resume, tmp_path):
    m = mount(_pages(NOCONFIRM))
    r = run(m, "https://jobs.example-ats.test/form", resume, tmp_path, submit=True, qa_fn=PASS_QA)
    assert r.outcome == "held" and r.code == fd.SUBMIT_UNCONFIRMED and r.reason.startswith("submit clicked"), r
    assert len(m.posts) == 1


def test_dry_run_is_never_reported_as_a_submission(mount, resume, tmp_path):
    m = mount(_pages(THANKS))
    r = run(m, "https://jobs.example-ats.test/form", resume, tmp_path, submit=False)
    assert r.outcome == "dry_run_ok" and m.posts == []


# ===== preflight ==================================================================================================

@pytest.mark.parametrize("pages,url,expected", [
    ([("https://apply.workable.com/j/0EXAMPLE01/apply", fx("workable_apply.html"))], "https://apply.workable.com/j/0EXAMPLE01", fd.AUTOMATION_READY),
    (RECRUITEE, REC_URL, fd.AUTOMATION_READY),
    (AVATURE, AVATURE_URL, fd.AUTH_REQUIRED_PF),
    ([("https://jobs.smartrecruiters.com/NorthwindLabs/1", fx("sr_posting.html"))] + DATADOME, "https://jobs.smartrecruiters.com/NorthwindLabs/1", fd.HUMAN_VERIFICATION_REQUIRED),
    ([("https://jobs.example-ats.test/n", "<html><body><h1>Careers</h1><p>" + "We are hiring engineers. " * 10 + "</p></body></html>")], "https://jobs.example-ats.test/n", fd.UNSUPPORTED_FORM),
    ([("https://jobs.example-ats.test/b", "<html><body></body></html>")], "https://jobs.example-ats.test/b", fd.NEEDS_INSPECTION),
])
def test_preflight_classifies_each_failed_page_without_filling_or_clicking_submit(mount, pages, url, expected):
    m = mount(pages)
    res = check_page(m.page, url)
    assert res["class"] == expected, res
    assert m.posts == []
    assert "@" not in str(res["diag"])                                              # diagnostics are redacted


def test_preflight_unreachable_page_is_inspect_later_not_a_verdict_on_the_site(mount):
    m = mount([])
    res = check_page(m.page, "https://unreachable.example-ats.test/x")
    assert res["class"] == fd.NEEDS_INSPECTION and res["code"] == fd.ENGINE_ERROR


# ===== diagnostics, redaction, classification ======================================================================

def test_redaction_strips_personal_data_and_secrets():
    s = fd.redact("mail alex@example.com phone (555) 010-0100 password=hunter2 token: abc123 ip 104.222.24.221 id AHrlqAAAAAMAg3antB2JnjMAaN4Y3Q==")
    assert "@" not in s and "509" not in s and "hunter2" not in s and "abc123" not in s and "104.222" not in s and "AHrlq" not in s
    assert fd.safe_url("https://x.com/a/b?email=me@example.com&token=zzz") == "x.com/a/b"


def test_hold_cards_say_who_acts_next():
    assert fd.hold_card(fd.AUTH_REQUIRED)["who"] == "you"
    assert fd.hold_card(fd.MISSING_REQUIRED_ANSWER, "", ["Q1"])["awaiting"] == ["Q1"]
    assert fd.hold_card(fd.FORM_UNRECOGNISED)["who"] == "engine"
    assert fd.hold_card("SOMETHING_NEW")["title"] == "Held"


@pytest.mark.parametrize("snap,expected", [
    ({"fields": 0, "files": 0, "text": "Access is temporarily restricted We detected unusual activity", "frame_urls": []}, fd.HUMAN_VERIFICATION_REQUIRED),
    ({"fields": 0, "files": 0, "text": "", "frame_urls": ["https://geo.captcha-delivery.com/captcha/"]}, fd.HUMAN_VERIFICATION_REQUIRED),
    ({"fields": 2, "files": 0, "password": True, "text": "Login Username Password"}, fd.AUTH_REQUIRED_PF),
    ({"fields": 5, "files": 1, "text": "Apply"}, fd.AUTOMATION_READY),
    ({"fields": 5, "files": 1, "captcha": True, "text": "Apply"}, fd.HUMAN_VERIFICATION_REQUIRED),
    ({"fields": 0, "files": 0, "text": "x" * 200}, fd.UNSUPPORTED_FORM),
    ({"fields": 0, "files": 0, "text": ""}, fd.NEEDS_INSPECTION),
])
def test_classify_snapshot(snap, expected):
    assert fd.classify_snapshot(snap) == expected


def test_language_fluency_is_never_answered_by_the_model():
    """Fluency in a language is not a verified fact: it goes to the owner once, then lives in the approved-answer bank."""
    from jobai.llm_assist import FORBIDDEN
    for q in ("Are you fluent in German?", "Are you fluent in English? *", "Do you speak Spanish?", "Language skills"):
        assert FORBIDDEN.search(q), q


# ===== the four rule misses: date-picker label, Greenhouse-style comboboxes ============================================

ASHBY_DATE = """<html><body><form><div class="_fieldEntry_x ashby-application-form-field-entry"><label>When is the earliest you would want to start working with us?</label>
<div class="react-datepicker-wrapper"><div class="react-datepicker__input-container"><input type="text" placeholder="Pick date..." required></div></div></div>
<div class="_fieldEntry_x"><label>Full Name</label><div><input name="n" required></div></div>
<div class="_fieldEntry_x"><label>Email</label><div><input name="e" type="email" required></div></div>
<div class="_fieldEntry_x"><label>Resume</label><input type="file" name="r" required></div></form></body></html>"""


def test_date_picker_gets_its_real_question_not_the_placeholder(mount, resume, tmp_path):
    """Cause: the label lookup stopped at the datepicker's own wrapper div and fell back to the placeholder 'Pick date...'."""
    m = mount([("https://jobs.example-ats.test/ashby", ASHBY_DATE)])
    m.page.goto("https://jobs.example-ats.test/ashby")
    from jobai.formjs import EXTRACT_JS
    labels = [f["label"] for f in m.page.evaluate(EXTRACT_JS)]
    assert "When is the earliest you would want to start working with us?" in labels and "Pick date..." not in labels
    assert "Full Name" in labels and "Email" in labels                    # neighbours keep their own labels


SELECT_LIKE = """<html><body><form>
<label for=a>First Name *</label><input id=a name=a required><label for=b>Last Name *</label><input id=b name=b required>
<label for=c>Email *</label><input id=c name=c type=email required><label for=r>Resume *</label><input id=r type=file required>
<div id="l1">I would like to receive updates from a recruiter about this job via SMS.*</div>
<input role="combobox" aria-labelledby="l1" aria-required="true" aria-haspopup="listbox" id="sms" readonly>
<div role="listbox" id="o1" style="display:none"><div role="option">Yes</div><div role="option">No</div></div>
<div id="l2">Applicant Privacy Notice*</div>
<input role="combobox" aria-labelledby="l2" aria-required="true" aria-haspopup="listbox" id="priv" readonly>
<div role="listbox" id="o2" style="display:none"><div role="option">I acknowledge receipt of the Applicant Privacy Notice.</div></div>
<script>
for (const [i, o] of [['sms','o1'],['priv','o2']]) { const el=document.getElementById(i), box=document.getElementById(o);
  el.addEventListener('click',()=>{box.style.display='block'});
  box.addEventListener('click',e=>{ if(e.target.getAttribute('role')==='option'){ el.value=e.target.textContent; box.style.display='none'; } }); }
</script></form></body></html>"""


def test_dropdown_choices_are_read_so_option_based_rules_can_answer(mount, resume, tmp_path):
    """Cause: Greenhouse comboboxes list no options until opened, so marketing opt-outs and acknowledgements never fired."""
    m = mount([("https://jobs.example-ats.test/gh", SELECT_LIKE)])
    r = run(m, "https://jobs.example-ats.test/gh", resume, tmp_path)
    assert r.outcome == "dry_run_ok" and not r.missing, r
    assert m.page.evaluate("document.getElementById('sms').value") == "No"                       # declined, not accepted
    assert m.page.evaluate("document.getElementById('priv').value").startswith("I acknowledge")
    assert {q["source"] for q in r.qa if q["type"] == "combobox"} == {"no-marketing", "consent"}


# ===== Ashby: the seven causes behind a form that passed QA but was rejected live ========================================

ASHBY = [("https://jobs.ashbyhq.com/pinecrest/", fx("ashby_application.html"))]


def _extract(m, url="https://jobs.ashbyhq.com/pinecrest/x/application"):
    m.page.goto(url)
    from jobai.formjs import EXTRACT_JS
    return m.page.evaluate(EXTRACT_JS)


def test_ashby_school_field_is_not_mistaken_for_a_site_search_box(mount):
    """(1) placeholder 'Search schools...' was dropped by the noise filter."""
    fields = _extract(mount(ASHBY))
    assert any(f["type"] == "combobox" and f["label"] == "School" for f in fields)


def test_site_search_boxes_are_still_ignored(mount):
    page = '<html><body><form><input placeholder="Search jobs..." name="x"><input placeholder="Keyword" name="y"><input type="search" name="z"></form></body></html>'
    assert _extract(mount([("https://jobs.example-ats.test/s", page)]), "https://jobs.example-ats.test/s") == []


def test_ashby_required_is_read_from_the_css_asterisk_class_and_radio_groups_get_their_question(mount):
    """(3)(4) radio group labelled with its first option and 'optional' because the asterisk is CSS-only."""
    by = {f["label"][:30]: f for f in _extract(mount(ASHBY))}
    degree = by["Degree"]
    assert degree["type"] == "radio" and degree["required"] and "Associate Degree" in degree["options"]
    lang = next(f for f in by.values() if f["label"].startswith("What is your preferred programming language"))
    assert lang["required"] and lang["options"] == ["C++", "Java", "Python"]
    assert not next(f for f in by.values() if f["label"].startswith("How would you describe your gender")).get("required")     # optional stays optional


def test_ashby_yes_no_buttons_become_answerable_fields(mount):
    """(5) work authorization and sponsorship are <button aria-pressed> pairs: they were never extracted or answered."""
    fields = _extract(mount(ASHBY))
    yn = {f["label"][:34]: f for f in fields if f.get("click")}
    assert len(yn) == 3 and all(f["required"] and f["options"] == ["Yes", "No"] for f in yn.values())
    assert "Are you legally authorized to work in that country?" in {f["label"] for f in yn.values()}
    from jobai.answers import resolve
    auth = next(f for f in yn.values() if "legally authorized" in f["label"])
    spons = next(f for f in yn.values() if "sponsorship" in f["label"])
    assert resolve(auth, P) is None and resolve(spons, P).value == "Yes"                  # authorization waits for the owner; sponsorship is their stated Yes


YESNO = """<html><body><form><label for=a>First Name *</label><input id=a name=a required><label for=b>Last Name *</label><input id=b name=b required>
<label for=c>Email *</label><input id=c name=c type=email required><label for=d>Resume *</label><input id=d name=d type=file required>
<div><label class="x _required_9">Will you be authorized to work in the US on your start date?</label><div><button type=button aria-pressed="false">Yes</button><button type=button aria-pressed="false">No</button></div></div>
<div><label class="x _required_9">Will you now or in the future require sponsorship for employment visa status?</label><div><button type=button aria-pressed="false">Yes</button><button type=button aria-pressed="false">No</button></div></div>
<script>document.addEventListener('click',e=>{const b=e.target.closest('button[aria-pressed]');if(b){b.parentElement.querySelectorAll('button').forEach(x=>x.setAttribute('aria-pressed','false'));b.setAttribute('aria-pressed','true')}})</script>
</form></body></html>"""


def test_yes_no_buttons_are_pressed_and_confirmed(mount, resume, tmp_path):
    m = mount([("https://jobs.example-ats.test/yn", YESNO)])
    r = run(m, "https://jobs.example-ats.test/yn", resume, tmp_path)
    assert r.outcome == "dry_run_ok" and not r.missing, r
    pressed = m.page.evaluate("[...document.querySelectorAll('button[aria-pressed=true]')].map(b => b.innerText)")
    assert pressed == ["Yes", "Yes"]                                                  # authorized on the (post-May-2027) start date: Yes; sponsorship needed: Yes


HIDDEN_RADIO = """<html><body><form><label for=a>First Name *</label><input id=a name=a required><label for=b>Last Name *</label><input id=b name=b required>
<label for=c>Email *</label><input id=c name=c type=email required><label for=d>Resume *</label><input id=d name=d type=file required>
<fieldset><label class="q _required_1">Degree</label>
 <div><span><input type=radio id=r0 name=deg style="position:absolute;opacity:0;width:0;height:0;pointer-events:none"></span><label id=l0 for=r0>Associate Degree</label></div>
 <div><span><input type=radio id=r1 name=deg style="position:absolute;opacity:0;width:0;height:0;pointer-events:none"></span><label id=l1 for=r1>Bachelor's Degree</label></div></fieldset>
<script>// the real input never receives the click; only the visible label registers a choice (as styled React radios do)
for (const r of document.querySelectorAll('input[type=radio]')) r.addEventListener('click', e => e.preventDefault());
for (const l of document.querySelectorAll('label[for^=r]')) l.addEventListener('click', e => { e.preventDefault(); document.getElementById(l.htmlFor).checked = true; });
</script></form></body></html>"""


def test_styled_radio_whose_input_ignores_clicks_is_chosen_through_its_label_and_confirmed(mount, resume, tmp_path):
    """(2) a forced check flipped nothing the page noticed, yet the field counted as filled."""
    m = mount([("https://jobs.example-ats.test/hr", HIDDEN_RADIO)])
    r = run(m, "https://jobs.example-ats.test/hr", resume, tmp_path)
    assert r.outcome == "dry_run_ok" and not r.missing, r
    assert m.page.evaluate("document.getElementById('r1').checked") is True            # Bachelor's, read back from the page


def test_a_field_that_cannot_be_confirmed_is_reported_not_counted_as_filled(mount, resume, tmp_path):
    never = HIDDEN_RADIO.replace("l.addEventListener('click', e => { e.preventDefault(); document.getElementById(l.htmlFor).checked = true; });", "l.addEventListener('click', e => e.preventDefault());")
    m = mount([("https://jobs.example-ats.test/hn", never)])
    r = run(m, "https://jobs.example-ats.test/hn", resume, tmp_path)
    assert r.outcome == "held" and r.code == fd.MISSING_REQUIRED_ANSWER and any("Degree" in q for q in r.missing), r


DATEPICKER = """<html><body><form><label for=a>First Name *</label><input id=a name=a required><label for=b>Last Name *</label><input id=b name=b required>
<label for=c>Email *</label><input id=c name=c type=email required><label for=d>Resume *</label><input id=d name=d type=file required>
<div><label class="q _required_1">Graduation Date or Anticipated Graduation Date</label><input id=dt type=text placeholder="Pick date..." class="date-input" required></div>
<script>// a controlled date input: a bulk .fill() is discarded on blur, typed keys are kept (and 'May 2027' becomes a real date)
const dt=document.getElementById('dt'); let typed=false; dt.addEventListener('keydown',()=>typed=true);
dt.addEventListener('blur',()=>{ if(!typed){dt.value='';} else if(/^may 2027$/i.test(dt.value)) dt.value='05/01/2027'; });
document.getElementById('a').addEventListener('focus',()=>{});</script></form></body></html>"""


def test_date_input_that_discards_a_bulk_fill_is_typed_and_read_back(mount, resume, tmp_path):
    """(6) the graduation date was blank on the live page after a fill()."""
    m = mount([("https://jobs.example-ats.test/dp", DATEPICKER)])
    r = run(m, "https://jobs.example-ats.test/dp", resume, tmp_path)
    assert r.outcome == "dry_run_ok", r
    assert m.page.evaluate("document.getElementById('dt').value") == "05/01/2027"


# ---- (7) QA asks the live page what is still empty ----------------------------------------------------------------

def test_live_page_required_check_finds_what_the_engine_never_saw(mount):
    from jobai import qa
    from jobai.formjs import EMPTY_REQUIRED_JS
    m = mount(ASHBY)
    m.page.goto("https://jobs.ashbyhq.com/pinecrest/x/application")
    empty = m.page.evaluate(EMPTY_REQUIRED_JS)
    assert "School Name" in empty and "Degree" in empty
    res = qa.check_live_required({"empty_required": empty})
    assert not res["ok"] and res["level"] == "FIX" and "School Name" in res["detail"]
    assert qa.check_live_required({"empty_required": []})["ok"]
    assert qa.check_live_required({})["ok"]                                       # no live evidence is neutral, not a pass or a fail


CUSTOM_REQUIRED = """<html><body><form><label for=a>First Name *</label><input id=a name=a required><label for=b>Last Name *</label><input id=b name=b required>
<label for=c>Email *</label><input id=c name=c type=email required><label for=d>Resume *</label><input id=d name=d type=file required>
<div class="fieldEntry"><label class="q _required_1">Tell us about a project</label><div contenteditable="true" id="rt" style="border:1px solid #999;min-height:40px"></div></div>
<button type=submit>Submit application</button></form></body></html>"""


def test_qa_blocks_the_submit_when_the_live_page_has_an_empty_required_control_the_engine_cannot_see(mount, resume, tmp_path):
    from jobai import pipeline, qa

    def qa_fn(page, rows):                                                         # the same live evidence make_qa gathers, judged by the live-page check
        empty = sorted({x for fr in page.frames if fr.url != "about:blank" for x in pipeline._frame_empty(fr)})
        c = qa.check_live_required({"empty_required": empty})
        return {"verdict": "PASS" if c["ok"] else c["level"], "score": 100 if c["ok"] else 60, "reasons": [] if c["ok"] else [c["detail"]]}
    m = mount([("https://jobs.example-ats.test/cr", CUSTOM_REQUIRED), ("https://jobs.example-ats.test/submit", THANKS)])
    r = run(m, "https://jobs.example-ats.test/cr", resume, tmp_path, submit=True, qa_fn=qa_fn)
    assert r.outcome == "held" and r.code == fd.QA_BLOCKED and "Tell us about a project" in r.reason, r
    assert m.posts == []


def test_pre_submission_includes_the_live_page_check():
    from jobai import qa
    res = qa.pre_submission({"company": "Acme"}, P, [], {}, {"body_text": "Acme careers", "title": "Acme", "url": "https://x/acme", "empty_required": ["School Name"]})
    assert any("School Name" in r for r in res["reasons"]) and res["verdict"] != "PASS"


SCHOOL = """<html><body><form><label for=a>First Name *</label><input id=a name=a required><label for=b>Last Name *</label><input id=b name=b required>
<label for=c>Email *</label><input id=c name=c type=email required><label for=d>Resume *</label><input id=d name=d type=file required>
<div class="fieldEntry"><label class="q _required_1" for=sch>School</label>
<input id=sch role="combobox" aria-autocomplete="list" aria-haspopup="listbox" placeholder="Search schools..." autocomplete=off>
<div role="listbox" id="lb" style="display:none"></div></div>
<script>
const SCHOOLS = %s;
const sch = document.getElementById('sch'), lb = document.getElementById('lb');
sch.addEventListener('input', () => { const q = sch.value.toLowerCase();
  const hits = SCHOOLS.filter(s => q && s.toLowerCase().includes(q.slice(0, 8))).slice(0, 6);
  lb.innerHTML = hits.map(s => '<div role="option"><b>' + s + '</b><br>United States<br>example.edu</div>').join(''); lb.style.display = hits.length ? 'block' : 'none'; });
lb.addEventListener('click', e => { const o = e.target.closest('[role=option]'); if (o) { sch.value = o.querySelector('b').textContent; lb.style.display = 'none'; } });
</script></form></body></html>"""


def test_school_typeahead_picks_the_right_school_from_multi_line_options(mount, resume, tmp_path):
    """Live Ashby form: the right school was never clicked (multi-line option text) and a look-alike ended up selected."""
    import json
    m = mount([("https://jobs.example-ats.test/sc", SCHOOL % json.dumps(["The Example Tech University", "The " + F.SCHOOL, "Example Valley College"]))])
    r = run(m, "https://jobs.example-ats.test/sc", resume, tmp_path)
    assert r.outcome == "dry_run_ok", r
    assert m.page.evaluate("document.getElementById('sch').value") == "The " + F.SCHOOL


def test_school_typeahead_never_takes_a_look_alike_when_the_right_school_is_absent(mount, resume, tmp_path):
    import json
    m = mount([("https://jobs.example-ats.test/sc2", SCHOOL % json.dumps(["The Example Tech University", "Example Valley College"]))])
    r = run(m, "https://jobs.example-ats.test/sc2", resume, tmp_path)
    assert r.outcome == "held" and any("School" in q for q in r.missing), r
    assert m.page.evaluate("document.getElementById('sch').value") == ""             # nothing wrong left in the field


REACT_SELECT = """<html><body><form><label for=a>First Name *</label><input id=a name=a required><label for=b>Last Name *</label><input id=b name=b required>
<label for=c>Email *</label><input id=c name=c type=email required><label for=d>Resume *</label><input id=d name=d type=file required>
<div class="select"><label id="cl" class="select__label">Country*</label>
 <div class="select__control"><div class="select__value-container"><div class="select__placeholder">Select...</div>
 <input class="select__input" role="combobox" aria-labelledby="cl" aria-required="true" aria-haspopup="listbox" value="" readonly></div></div>
 <div role="listbox" id="lb" style="display:none"><div role="option">Canada</div><div role="option">United States</div></div></div>
<script>
const inp=document.querySelector('.select__input'), lb=document.getElementById('lb'), vc=document.querySelector('.select__value-container');
inp.addEventListener('click',()=>{lb.style.display='block'});
lb.addEventListener('click',e=>{const o=e.target.closest('[role=option]'); if(o){ vc.querySelector('.select__placeholder').remove();
  const sv=document.createElement('div'); sv.className='select__single-value'; sv.textContent=o.textContent; vc.prepend(sv); lb.style.display='none'; } });
</script></form></body></html>"""


def test_react_select_dropdown_with_its_value_outside_the_input_counts_as_answered(mount, resume, tmp_path):
    """A live Greenhouse form: filled dropdowns were reported 'still empty' by the live-page QA check, which would have held every Greenhouse form."""
    from jobai import pipeline
    from jobai.formjs import EMPTY_REQUIRED_JS
    m = mount([("https://jobs.example-ats.test/rs", REACT_SELECT)])
    m.page.goto("https://jobs.example-ats.test/rs")
    assert "Country*" in m.page.evaluate(EMPTY_REQUIRED_JS)                              # untouched: genuinely empty
    r = run(m, "https://jobs.example-ats.test/rs", resume, tmp_path, profile={**P, "_memory": {norm_q("Country*"): "United States"}})
    assert r.outcome == "dry_run_ok", r
    assert not any("Country" in x for x in m.page.evaluate(EMPTY_REQUIRED_JS)), "a filled react-select was reported as empty"
    assert m.page.evaluate("document.querySelector('.select__single-value').textContent") == "United States"


CITIES = """<html><body><form><label for=a>First Name *</label><input id=a name=a required><label for=b>Last Name *</label><input id=b name=b required>
<label for=c>Email *</label><input id=c name=c type=email required><label for=d>Resume *</label><input id=d name=d type=file required>
<fieldset><legend>Which offices are you interested in?</legend>
%s</fieldset></form></body></html>"""
CITY_BOXES = "".join(f'<label><input type=checkbox name=loc value="{c}" required> {c}</label>' for c in ["Boca Raton, FL", "Boston, MA", "Miami, FL", "Stamford, CT", "Salt Lake City, UT"])


def test_office_city_checkbox_list_ticks_only_the_owners_chosen_city(mount, resume, tmp_path):
    """An employer's form: eleven office-city boxes, each flagged required; ticking one satisfies the form."""
    m = mount([("https://jobs.example-ats.test/cities", CITIES % CITY_BOXES)])
    r = run(m, "https://jobs.example-ats.test/cities", resume, tmp_path, profile={**P, "_memory": {norm_q("Stamford, CT"): "Yes"}})
    assert r.outcome == "dry_run_ok" and not r.missing, r
    ticked = m.page.evaluate("[...document.querySelectorAll('input[name=loc]:checked')].map(i => i.value)")
    assert ticked == ["Stamford, CT"]                                              # exactly the chosen city
    assert sum(1 for q in r.qa if q["source"] == "owner-location" and q["status"] == "filled") == 1
    from jobai.formjs import EMPTY_REQUIRED_JS
    assert not any("," in x for x in m.page.evaluate(EMPTY_REQUIRED_JS)), "a ticked city must satisfy the whole required list on the live page"


def test_office_city_list_with_no_saved_choice_waits_for_the_owner_and_ticks_nothing(mount, resume, tmp_path):
    m = mount([("https://jobs.example-ats.test/cities2", CITIES % CITY_BOXES)])
    r = run(m, "https://jobs.example-ats.test/cities2", resume, tmp_path)
    assert r.outcome == "held" and any("Stamford" in q for q in r.missing), r
    assert m.page.evaluate("document.querySelectorAll('input[name=loc]:checked').length") == 0
    from jobai.formjs import EMPTY_REQUIRED_JS
    assert any("Stamford" in x for x in m.page.evaluate(EMPTY_REQUIRED_JS))                  # still genuinely empty when nothing is ticked


CONDITIONAL = """<html><body><form><label for=a>First Name *</label><input id=a name=a required><label for=b>Last Name *</label><input id=b name=b required>
<label for=c>Email *</label><input id=c name=c type=email required><label for=d>Resume *</label><input id=d name=d type=file required>
<label for=r>If "Employee Referral" was selected for "How did you hear about this job?" please type the full name of the referring employee.*</label>
<input id=r name=r required></form></body></html>"""


def test_a_conditional_if_selected_question_we_did_not_trigger_is_left_blank_not_held(mount, resume, tmp_path):
    """An employer's form: 'If "Employee Referral" was selected ... type the referring employee' is flagged required but only applies to that choice."""
    m = mount([("https://jobs.example-ats.test/cond", CONDITIONAL)])
    r = run(m, "https://jobs.example-ats.test/cond", resume, tmp_path)
    assert r.outcome == "dry_run_ok" and not r.missing, r


def test_qa_does_not_count_a_skipped_conditional_question_as_a_missing_required_field():
    from jobai import qa
    row = [{"question": 'If "Employee Referral" was selected for "How did you hear about this job?" please type the full name of the referring employee.*',
            "answer": "", "source": "none", "status": "skipped", "required": True, "type": "text"}]
    assert qa.check_required_complete(row)["ok"]
    assert not qa.check_required_complete([{**row[0], "question": "What is your favourite colour?*"}])["ok"]        # an ordinary skipped required question still fails


def test_live_page_check_ignores_a_conditional_required_label_we_did_not_trigger(mount, resume, tmp_path):
    from jobai.formjs import EMPTY_REQUIRED_JS
    m = mount([("https://jobs.example-ats.test/cond2", CONDITIONAL.replace('<input id=r name=r required>', '<input id=r name=r>'))])
    r = run(m, "https://jobs.example-ats.test/cond2", resume, tmp_path)
    assert r.outcome == "dry_run_ok", r
    assert not any("Employee Referral" in x for x in m.page.evaluate(EMPTY_REQUIRED_JS))


def test_the_model_is_never_asked_a_conditional_question_we_did_not_trigger(mount, resume, tmp_path):
    """A cloud run: the assistant answered 'N/A' to 'If "Employee Referral" was selected...', which QA rightly flagged as placeholder text."""
    from jobai.answers import Answer
    asked = []
    m = mount([("https://jobs.example-ats.test/cond3", CONDITIONAL)])
    r = run(m, "https://jobs.example-ats.test/cond3", resume, tmp_path, assist=lambda f: asked.append(f["label"]) or Answer("N/A", "llm-text"))
    assert asked == [] and r.outcome == "dry_run_ok", (asked, r)
    assert m.page.evaluate("document.getElementById('r').value") == ""


ARIA_RADIO = """<html><body><form><label for=a>First Name *</label><input id=a name=a required><label for=b>Last Name *</label><input id=b name=b required>
<label for=c>Email *</label><input id=c name=c type=email required><label for=d>Resume *</label><input id=d name=d type=file required>
<div id="q1">Do you now or in the future need sponsorship? We do sponsor.*</div>
<fieldset role="radiogroup" aria-labelledby="q1">
 <div role="radio" aria-checked="false" aria-required="true" tabindex="0" id="w1" aria-labelledby="q1 l1"><label><input type=radio name=QA1 value=true required tabindex=-1 aria-hidden="true" style="position:absolute;opacity:0"><div><span id="l1">YES</span></div></label></div>
 <div role="radio" aria-checked="false" aria-required="true" tabindex="-1" id="w2" aria-labelledby="q1 l2"><label><input type=radio name=QA1 value=false required tabindex=-1 aria-hidden="true" style="position:absolute;opacity:0"><div><span id="l2">NO</span></div></label></div></fieldset>
<div id="q2">Proficiency in this backend language: Golang*</div>
<fieldset role="radiogroup" aria-labelledby="q2">
 <div role="radio" aria-checked="false" aria-required="true" tabindex="0" id="w3" aria-labelledby="q2 l3"><label><input type=radio name=QA2 value=true required tabindex=-1 aria-hidden="true" style="position:absolute;opacity:0"><div><span id="l3">YES</span></div></label></div>
 <div role="radio" aria-checked="false" aria-required="true" tabindex="-1" id="w4" aria-labelledby="q2 l4"><label><input type=radio name=QA2 value=false required tabindex=-1 aria-hidden="true" style="position:absolute;opacity:0"><div><span id="l4">NO</span></div></label></div></fieldset>
<script>document.addEventListener('click',e=>{const r=e.target.closest('[role=radio]'); if(r){const g=r.closest('[role=radiogroup]'); g.querySelectorAll('[role=radio]').forEach(x=>x.setAttribute('aria-checked','false')); r.setAttribute('aria-checked','true');}})</script>
</form></body></html>"""


def test_workable_style_aria_radio_groups_are_read_answered_and_unanswerable_ones_are_named(mount, resume, tmp_path):
    """Skylark/CWILL (Workable): required questions drawn as role=radio divs were invisible to the engine, so QA correctly blocked with an unnamed 'a required field'."""
    from jobai.formjs import EMPTY_REQUIRED_JS
    m = mount([("https://jobs.example-ats.test/aria", ARIA_RADIO)])
    r = run(m, "https://jobs.example-ats.test/aria", resume, tmp_path)
    assert r.outcome == "held" and r.code == fd.MISSING_REQUIRED_ANSWER, r
    assert any("Golang" in q for q in r.missing) and not any("sponsorship" in q for q in r.missing)       # the Golang question needs the owner; sponsorship was answered
    assert m.page.evaluate("document.getElementById('w1').getAttribute('aria-checked')") == "true"       # YES pressed and confirmed on the page
    empty = m.page.evaluate(EMPTY_REQUIRED_JS)
    assert any("Golang" in x for x in empty) and not any("sponsorship" in x for x in empty), empty      # the live check names the real question
    assert "a required field" not in empty


def test_aria_radio_group_answered_by_the_owner_passes_the_live_check(mount, resume, tmp_path):
    from jobai.formjs import EMPTY_REQUIRED_JS
    m = mount([("https://jobs.example-ats.test/aria2", ARIA_RADIO)])
    prof = {**P, "_memory": {norm_q("Proficiency in this backend language: Golang*"): "No"}}
    r = run(m, "https://jobs.example-ats.test/aria2", resume, tmp_path, profile=prof)
    assert r.outcome == "dry_run_ok" and not r.missing, r
    assert m.page.evaluate(EMPTY_REQUIRED_JS) == []


SLOW_UPLOAD = """<html><body><form id=f><label for=a>First Name *</label><input id=a name=a required><label for=b>Last Name *</label><input id=b name=b required>
<label for=c>Email *</label><input id=c name=c type=email required>
<div><label>Resume/CV *</label><input id=cv type=file><span id=chip></span></div><input type=hidden id=up value="">
<button type=submit id=go>Submit application</button><div id=err></div>
<script>
// like Greenhouse: the file is uploaded in the background; the form only counts it once the upload has finished (3 seconds here)
document.getElementById('cv').addEventListener('change', e => { const f = e.target.files[0]; setTimeout(() => { document.getElementById('up').value = '1'; document.getElementById('chip').textContent = f.name; }, 3000); });
document.getElementById('f').addEventListener('submit', e => { e.preventDefault();
  if (document.getElementById('up').value !== '1') { document.getElementById('err').textContent = 'Resume/CV is required'; return; }
  document.body.innerHTML = '<h2>Thank you for applying</h2>'; fetch('/submit', {method: 'POST', body: 'x'}); });
</script></form></body></html>"""


def test_the_engine_waits_for_a_background_file_upload_before_submitting(mount, resume, tmp_path):
    """A live form: the resume was attached but its background upload had not finished when Submit was clicked ('Resume/CV is required')."""
    m = mount([("https://jobs.example-ats.test/slow", SLOW_UPLOAD), ("https://jobs.example-ats.test/submit", THANKS)])
    r = run(m, "https://jobs.example-ats.test/slow", resume, tmp_path, submit=True, qa_fn=PASS_QA)
    assert r.outcome == "submitted", r
    assert len(m.posts) == 1


NO_CONFIRM = """<html><body><form id=f><label for=a>First Name *</label><input id=a name=a required><label for=b>Last Name *</label><input id=b name=b required>
<label for=c>Email *</label><input id=c name=c type=email required>
__WIDGET__
<button type=submit id=go>Submit application</button></form>
<script>document.getElementById('f').addEventListener('submit', e => { e.preventDefault(); });</script></body></html>"""
TURNSTILE_WIDGET = '<div class="cf-turnstile" data-sitekey="0xTEST" style="width:1px;height:1px"><input type=hidden name="cf-turnstile-response" value=""></div>'


def test_unconfirmed_submit_with_an_uncompleted_bot_check_records_evidence_and_says_so(mount, resume, tmp_path):
    """Workable: the submit click changes nothing visible and a Turnstile widget is on the page. Keep the uncertain state (Gmail still checks),
    but say why, and keep a screenshot and page state from AFTER the click."""
    m = mount([("https://jobs.example-ats.test/nc", NO_CONFIRM.replace("__WIDGET__", TURNSTILE_WIDGET))])
    r = run(m, "https://jobs.example-ats.test/nc", resume, tmp_path, submit=True, qa_fn=PASS_QA)
    assert r.outcome == "held" and r.code == "SUBMIT_UNCONFIRMED", r
    assert r.reason.startswith("submit clicked") and "bot-check" in r.reason          # still routed to the Gmail reconciliation by its prefix
    after = r.diag["after_submit"]
    assert after["captured"] and after["challenge_widget"] is True and after["challenge_token_present"] is False
    assert r.screenshot.endswith("_after.png") and Path(r.screenshot).exists()
    assert len(m.posts) == 0


def test_unconfirmed_submit_without_a_bot_check_keeps_the_plain_reason_but_still_records_evidence(mount, resume, tmp_path):
    m = mount([("https://jobs.example-ats.test/nc2", NO_CONFIRM.replace("__WIDGET__", ""))])
    r = run(m, "https://jobs.example-ats.test/nc2", resume, tmp_path, submit=True, qa_fn=PASS_QA)
    assert r.outcome == "held" and r.code == "SUBMIT_UNCONFIRMED"
    assert r.reason == "submit clicked but no confirmation seen; check manually"
    assert r.diag["after_submit"]["challenge_widget"] is False and r.diag["after_submit"]["captured"]


CONSENT_FORM = """<html><body><form id=f><label for=a>First Name *</label><input id=a name=a required><label for=b>Last Name *</label><input id=b name=b required>
<label for=c>Email *</label><input id=c name=c type=email required>
<div><label>Resume/CV *</label><input id=cv type=file required></div>
<label><input type=checkbox id=priv required> I acknowledge the privacy notice *</label>
<button type=submit id=go>Submit application</button></form>
<script>document.getElementById('f').addEventListener('submit', e => { e.preventDefault();
  document.body.innerHTML = '<h2>Thank you for applying</h2>'; fetch('/submit', {method: 'POST', body: 'x'}); });</script></body></html>"""


def test_a_required_consent_box_is_never_ticked_without_the_owners_authorization(mount, resume, tmp_path):
    """Consent is off by default: the engine holds the application for the owner instead of accepting a privacy notice on their behalf."""
    m = mount([("https://jobs.example-ats.test/consent", CONSENT_FORM), ("https://jobs.example-ats.test/submit", THANKS)])
    r = run(m, "https://jobs.example-ats.test/consent", resume, tmp_path, profile=build_profile(load_config()), submit=True, qa_fn=PASS_QA)
    assert r.outcome == "held" and r.code == "MISSING_REQUIRED_ANSWER", r
    assert any("privacy" in x.lower() for x in r.missing) and len(m.posts) == 0


def test_the_same_consent_box_is_ticked_once_the_owner_has_explicitly_authorized_that_wording(mount, resume, tmp_path):
    m = mount([("https://jobs.example-ats.test/consent2", CONSENT_FORM), ("https://jobs.example-ats.test/submit", THANKS)])
    r = run(m, "https://jobs.example-ats.test/consent2", resume, tmp_path,
            profile=build_profile(load_config(), {"authorized_consents": ["I acknowledge the privacy notice *"]}), submit=True, qa_fn=PASS_QA)
    assert r.outcome == "submitted" and len(m.posts) == 1
