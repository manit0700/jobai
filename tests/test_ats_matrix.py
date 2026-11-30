"""Phase 4 / P4-3: prepare-and-QA cases across several ATS layouts. Nothing here submits: every case runs the engine with submit=False.

The forms are SYNTHETIC. They reproduce each ATS's documented field names and markup patterns (Lever's `urls[LinkedIn]` and `cards[...]` custom
questions, JazzHR's applytojob field ids, Breezy's and Rippling's plain forms). They are not captured copies of live pages, so a pass here shows the engine
handles that structure, not that the live site is unchanged. Live-page compatibility is recorded separately from production outcomes."""
import pytest

from jobai import formdiag as fd
from jobai.answers import build_profile
from jobai.config import load_config
from tests import applicant as F
from test_form_recovery import PASS_QA, browser, mount, resume, run  # noqa: F401 - fixtures and helpers shared with the form-recovery tests

P = build_profile(load_config())
TAIL = "<button type=submit id=go>Submit application</button></form></body></html>"

LEVER = """<html><body><form id="application-form" action="/submit">
<label for=name>Full name <span>✱</span></label><input id=name name=name required>
<label for=email>Email <span>✱</span></label><input id=email name=email type=email required>
<label for=phone>Phone</label><input id=phone name=phone>
<label for=org>Current company</label><input id=org name=org>
<label for=li>LinkedIn URL</label><input id=li name="urls[LinkedIn]">
<label for=gh>GitHub URL</label><input id=gh name="urls[GitHub]">
<label for=cv>Resume/CV <span>✱</span></label><input id=cv type=file name=resume required>
__EXTRA__""" + TAIL

JAZZ = """<html><body><form id="resumator-form" action="/submit">
<label for=resumator-firstname-value>First Name *</label><input id=resumator-firstname-value name=first_name required>
<label for=resumator-lastname-value>Last Name *</label><input id=resumator-lastname-value name=last_name required>
<label for=resumator-email-value>Email *</label><input id=resumator-email-value name=email_address type=email required>
<label for=resumator-phone-value>Phone</label><input id=resumator-phone-value name=phone>
<label for=resumator-resume-value>Resume *</label><input id=resumator-resume-value type=file name=resume required>
__EXTRA__""" + TAIL

BREEZY = """<html><body><form class="application-form" action="/submit">
<label for=name>Full Name *</label><input id=name name=name required>
<label for=email>Email Address *</label><input id=email name=email type=email required>
<label for=phone>Phone Number</label><input id=phone name=phone>
<label for=resume>Resume *</label><input id=resume type=file name=resume required>
<label for=desired>Desired Salary</label><input id=desired name=desired>
__EXTRA__""" + TAIL

RIPPLING = """<html><body><form action="/submit">
<label for=fn>First name *</label><input id=fn name=firstName required>
<label for=ln>Last name *</label><input id=ln name=lastName required>
<label for=em>Email *</label><input id=em name=email type=email required>
<label for=loc>Current location</label><input id=loc name=location>
<label for=cv>Resume *</label><input id=cv type=file name=resume required>
__EXTRA__""" + TAIL

# Greenhouse (job-boards.greenhouse.io): react-select comboboxes (an input[role=combobox] whose choice shows in a "single-value" element), a
# required Resume/CV upload and an optional EEO block. The submit POST answers with the emailed "security code" step.
GH_URL = "https://job-boards.greenhouse.io/acme/jobs/4000000001"
GH_COMBO = """<div class="field"><div id="l_{i}">{q}</div>
  <div class="select__control"><div class="select__single-value" id="v_{i}">Select...</div>
  <input role="combobox" aria-labelledby="l_{i}" {req} aria-haspopup="listbox" id="{i}" readonly></div>
  <div role="listbox" id="o_{i}" style="display:none">{opts}</div></div>"""
_opts = lambda *xs: "".join(f'<div role="option">{x}</div>' for x in xs)          # noqa: E731
GREENHOUSE = ("""<html><body><div id="app"><form id="application-form" method="post" action="/acme/jobs/4000000001/submit">
<label for=first_name>First Name *</label><input id=first_name name="job_application[first_name]" required>
<label for=last_name>Last Name *</label><input id=last_name name="job_application[last_name]" required>
<label for=email>Email *</label><input id=email name="job_application[email]" type=email required>
<label for=phone>Phone</label><input id=phone name="job_application[phone]" type=tel>
""" + GH_COMBO.format(i="country", q="Country*", req='aria-required="true"', opts=_opts("United States +1", "India +91")) + """
<label for=resume>Resume/CV *</label><input id=resume type=file name="job_application[resume]" required>
<div id="eeo" class="eeoc"><h3>Voluntary Self-Identification</h3>
""" + GH_COMBO.format(i="gender", q="Gender", req="", opts=_opts("Male", "Female", "Decline To Self Identify"))
    + GH_COMBO.format(i="hispanic", q="Are you Hispanic/Latino?", req="", opts=_opts("Yes", "No", "Decline To Self Identify"))
    + GH_COMBO.format(i="veteran", q="Veteran Status", req="", opts=_opts("I am not a protected veteran", "I don't wish to answer"))
    + GH_COMBO.format(i="disability", q="Disability Status", req="", opts=_opts("Yes, I have a disability", "No, I do not have a disability", "I do not want to answer"))
    + """</div>
<script>
for (const i of ['country', 'gender', 'hispanic', 'veteran', 'disability']) {
  const el = document.getElementById(i), box = document.getElementById('o_' + i), shown = document.getElementById('v_' + i);
  el.addEventListener('click', () => { box.style.display = 'block'; });
  box.addEventListener('click', e => { if (e.target.getAttribute('role') !== 'option') return; box.style.display = 'none';
    const t = e.target.textContent; el.value = t; shown.textContent = i === 'country' ? (t.match(/\\+\\d+/) || [t])[0] : t; }); }
</script>
__EXTRA__""" + TAIL)
GH_SECURITY_CODE = """<html><body><div id="email-verification"><h2>Security code</h2>
<p>A verification code was sent to your email. Enter the 8-character code to confirm you're a human and submit your application.</p>
<form method="post" action="/acme/jobs/4000000001/verify">""" + "".join(f'<input class="security-input" id="code{n}" name="code{n}" maxlength="1" aria-label="Security code character {n + 1}">' for n in range(8)) + """
<button type="submit">Submit</button></form></div></body></html>"""

# Ashby (jobs.ashbyhq.com): a single-page form whose yes/no questions are <button aria-pressed> pairs; the page swaps itself for a confirmation
# without navigating. __AFTER__ picks what the page does on submit: 'gone' replaces the form with the thank-you, 'stays' shows the thank-you
# text above a form that is still there.
ASHBY_URL = "https://jobs.ashbyhq.com/acme/1b2c3d4e-0000-4000-8000-000000000001/application"
ASHBY_YN = ('<div class="ashby-application-form-field-entry"><label class="ashby-application-form-question-title _required_1">{q}</label>'
            '<div class="_yesno_1"><button type=button aria-pressed="false">Yes</button><button type=button aria-pressed="false">No</button></div></div>')
ASHBY = """<html><body><div class="ashby-application-form-container"><form class="ashby-application-form">
<div class="ashby-application-form-field-entry"><label for=_systemfield_name>Name *</label><input id=_systemfield_name name=_systemfield_name required></div>
<div class="ashby-application-form-field-entry"><label for=_systemfield_email>Email *</label><input id=_systemfield_email name=_systemfield_email type=email required></div>
<div class="ashby-application-form-field-entry"><label for=phone>Phone</label><input id=phone name=phone type=tel></div>
<div class="ashby-application-form-field-entry"><label for=_systemfield_resume>Resume *</label><input id=_systemfield_resume name=_systemfield_resume type=file required></div>
""" + ASHBY_YN.format(q="Will you be authorized to work in the US on your start date?") + ASHBY_YN.format(q="Will you now or in the future require sponsorship for employment visa status?") + """
<script>
document.addEventListener('click', e => { const b = e.target.closest('button[aria-pressed]'); if (!b) return;
  b.parentElement.querySelectorAll('button').forEach(x => x.setAttribute('aria-pressed', 'false')); b.setAttribute('aria-pressed', 'true'); });
document.addEventListener('submit', e => { e.preventDefault(); const after = '__AFTER__';
  const thanks = '<h2>Thank you for applying</h2><p>Your application was successfully submitted. We will be in touch.</p>';
  if (after === 'gone') document.querySelector('.ashby-application-form-container').innerHTML = '<div class="ashby-application-form-success-container">' + thanks + '</div>';
  if (after === 'stays') document.querySelector('form').insertAdjacentHTML('beforebegin', '<div role="status">' + thanks + '</div>'); });
</script>
__EXTRA__""" + TAIL

CASES = {"lever": LEVER, "jazzhr": JAZZ, "breezy": BREEZY, "rippling": RIPPLING, "greenhouse": GREENHOUSE, "ashby": ASHBY}
URLS = {"greenhouse": GH_URL, "ashby": ASHBY_URL}                 # served under the real ATS hosts, so adapter_for() picks that ATS's adapter
UNKNOWN = '<label for=q1>What is your favourite programming paradigm and why do you prefer it over the others? *</label><input id=q1 name=q1 required>'
CONSENT = '<label><input type=checkbox id=priv name=priv required> I acknowledge the privacy notice *</label>'
CAPTCHA = '<div class="g-recaptcha" data-sitekey="k" style="width:304px;height:78px"><iframe src="https://www.google.com/recaptcha/api2/anchor" style="width:304px;height:78px"></iframe></div>'


def page(ats, extra=""):
    return CASES[ats].replace("__EXTRA__", extra)


def prepare(mount, resume, tmp_path, ats, extra=""):
    url = URLS.get(ats, f"https://jobs.example-{ats}.test/apply")
    m = mount([(url, page(ats, extra))])
    r = run(m, url, resume, tmp_path, profile=P, submit=False, qa_fn=PASS_QA)
    return m, r


@pytest.mark.parametrize("ats", ["lever", "jazzhr", "breezy", "rippling", "greenhouse", "ashby"])
def test_a_supported_layout_is_prepared_and_qa_checked_but_never_submitted(mount, resume, tmp_path, ats):
    m, r = prepare(mount, resume, tmp_path, ats)
    assert r.outcome == "dry_run_ok", r
    assert r.diag.get("qa_verdict") == "PASS" and len(m.posts) == 0
    assert r.filled >= 4                                              # name or first/last, email, phone, resume


def test_lever_urls_and_company_fields_get_the_owners_verified_values(mount, resume, tmp_path):
    m, r = prepare(mount, resume, tmp_path, "lever")
    by = {q["question"]: q for q in r.qa}
    assert any("linkedin" in k.lower() and q["answer"] == F.LINKEDIN for k, q in by.items())
    assert any("github" in k.lower() and q["answer"] == F.GITHUB for k, q in by.items())
    assert any(q["type"] == "file" and q["status"] == "filled" for q in r.qa)                    # the tailored resume went to the file slot


@pytest.mark.parametrize("ats", ["lever", "jazzhr", "breezy", "rippling", "greenhouse", "ashby"])
def test_an_unknown_required_question_stops_the_preparation_and_is_named(mount, resume, tmp_path, ats):
    _, r = prepare(mount, resume, tmp_path, ats, UNKNOWN)
    assert r.outcome == "held" and r.code == fd.MISSING_REQUIRED_ANSWER, r
    assert any("programming paradigm" in x.lower() for x in r.missing)


@pytest.mark.parametrize("ats", ["lever", "jazzhr"])
def test_a_required_consent_box_is_never_ticked_without_that_wording_being_authorized(mount, resume, tmp_path, ats):
    _, r = prepare(mount, resume, tmp_path, ats, CONSENT)
    assert r.outcome == "held" and r.code == fd.MISSING_REQUIRED_ANSWER and any("privacy" in x.lower() for x in r.missing)


def test_a_visible_captcha_is_reported_and_not_bypassed(mount, resume, tmp_path):
    _, r = prepare(mount, resume, tmp_path, "lever", CAPTCHA)
    assert r.outcome == "held" and r.code == fd.CAPTCHA_PRESENT


SEL = '<label for={i}>{q}</label><select id={i} name={i} {req}><option value="">Select</option>{opts}</select>'
ANSWERABLE = {
    "lever": (SEL.format(i="hear", q="How did you hear about this job? *", req="required", opts="<option>Referral</option><option>LinkedIn</option><option>Other</option>"),
              "how did you hear", "LinkedIn"),
    "jazzhr": (SEL.format(i="rel", q="Are you willing to relocate? *", req="required", opts="<option>Yes</option><option>No</option>"), "relocate", "Yes"),
    "breezy": ('<fieldset><legend>Will you now or in the future require sponsorship for employment visa status? *</legend>'
               '<label><input type=radio name=sp value=Yes required> Yes</label><label><input type=radio name=sp value=No> No</label></fieldset>', "sponsorship", "Yes"),
    "rippling": ('<label for=sd>When can you start? *</label><input id=sd name=sd required>', "start", "May 2027"),
}


@pytest.mark.parametrize("ats", ["lever", "jazzhr", "breezy", "rippling"])
def test_questions_the_verified_profile_can_answer_are_filled_and_qa_passes(mount, resume, tmp_path, ats):
    extra, needle, want = ANSWERABLE[ats]
    m, r = prepare(mount, resume, tmp_path, ats, extra)
    assert r.outcome == "dry_run_ok" and r.diag.get("qa_verdict") == "PASS" and len(m.posts) == 0, r
    hit = [q for q in r.qa if needle in q["question"].lower()]
    assert hit and hit[0]["answer"].startswith(want) and hit[0]["status"] == "filled", (hit, [q["question"] for q in r.qa])


def test_an_optional_demographic_question_is_answered_only_with_the_approval_for_that_job(mount, resume, tmp_path):
    eeo = SEL.format(i="g", q="Gender", req="", opts="<option>Male</option><option>Female</option><option>Decline to self-identify</option>")
    m, r = prepare(mount, resume, tmp_path, "lever", eeo)
    g = [q for q in r.qa if q["question"].lower().startswith("gender")]
    assert r.outcome == "dry_run_ok" and g and g[0]["status"] == "skipped" and g[0]["answer"] == ""          # no approval for this job: left blank
    url = "https://jobs.example-lever.test/apply"
    m2 = mount([(url, page("lever", eeo))])
    pj = {**P, "_job_id": "j9", "_approved_answers": {"j9": {"self_id": {"answers": {"gender": "Male"}}}}}
    r2 = run(m2, url, resume, tmp_path, profile=pj, submit=False, qa_fn=PASS_QA)
    g2 = [q for q in r2.qa if q["question"].lower().startswith("gender")]
    assert r2.outcome == "dry_run_ok" and g2[0]["answer"] == "Male" and g2[0]["source"] == "owner-approved-self-id"



# ===== owner-approved essays and approved self-identification (owner decision 2026-11-24) ==================================

ESSAY_Q = "How does this position fit with your goals and what experience should we be aware of?"
ESSAY = ("This position aligns with my goal of building practical AI systems.\n"
         "One project I’d highlight is TripWeaver.\n"
         "I’m excited to keep growing as an AI engineer.")
GOALS = f'<label for=goals>{ESSAY_Q} *</label><textarea id=goals name=goals required></textarea>'


def _approved(job_id="vx", essays=None, self_id=None):
    from jobai.answers import norm_q
    entry = {}
    if essays:
        entry["essays"] = {norm_q(q): {"question": q, "text": t} for q, t in essays.items()}
    if self_id:
        entry["self_id"] = {"answers": self_id}
    return {**P, "_job_id": job_id, "_approved_answers": {job_id: entry}}


def test_an_approved_essay_is_filled_word_for_word(mount, resume, tmp_path):
    url = "https://jobs.example-lever.test/apply"
    m = mount([(url, page("lever", GOALS))])
    r = run(m, url, resume, tmp_path, profile=_approved(essays={ESSAY_Q: ESSAY}), submit=False, qa_fn=PASS_QA)
    row = [q for q in r.qa if q["question"].lower().startswith("how does this position")]
    assert r.outcome == "dry_run_ok" and row[0]["status"] == "filled" and row[0]["source"] == "owner-approved-essay", (r, row)
    assert m.page.evaluate("document.getElementById('goals').value") == ESSAY          # exact text, curly apostrophes and line breaks kept


def test_an_unapproved_or_other_jobs_essay_stays_held(mount, resume, tmp_path):
    url = "https://jobs.example-lever.test/apply"
    for prof in (P, {**_approved(essays={ESSAY_Q: ESSAY}), "_job_id": "some-other-job"}):
        m = mount([(url, page("lever", GOALS))])
        r = run(m, url, resume, tmp_path, profile=prof, submit=False, qa_fn=PASS_QA)
        assert r.outcome == "held" and any("how does this position" in u.lower() for u in r.unanswered), r
        assert m.page.evaluate("document.getElementById('goals').value") == ""


# Greenhouse-style self-identification: the race dropdown stays disabled until Hispanic/Latino is answered, and each dropdown shows its
# choice in a "single-value" element. Clicking an option in a BROKEN widget does not change what it shows.
GH_SELF_ID = """<html><body><form action="/submit">
<label for=fn>First Name *</label><input id=fn name=fn required><label for=em>Email *</label><input id=em name=em type=email required>
<label for=cv>Resume *</label><input id=cv type=file name=cv required>
<div class="field"><div id="lh">Are you Hispanic/Latino?</div>
  <div class="select__control"><div class="select__single-value" id="vh">Select...</div>
  <input role="combobox" aria-labelledby="lh" aria-haspopup="listbox" id="hisp" readonly></div>
  <div role="listbox" id="oh" style="display:none"><div role="option">Yes</div><div role="option">No</div><div role="option">Decline To Self Identify</div></div></div>
<div class="field"><div id="lr">Please identify your race</div>
  <div class="select__control"><div class="select__single-value" id="vr">Select...</div>
  <input role="combobox" aria-labelledby="lr" aria-haspopup="listbox" id="race" readonly disabled></div>
  <div role="listbox" id="or" style="display:none"><div role="option">Decline To Self Identify</div><div role="option">Two or More Races</div>
  <div role="option">White</div><div role="option">Asian</div></div></div>
<div class="field"><div id="lv">Veteran Status</div>
  <div class="select__control"><div class="select__single-value" id="vv">Select...</div>
  <input role="combobox" aria-labelledby="lv" aria-haspopup="listbox" id="vet" readonly></div>
  <div role="listbox" id="ov" style="display:none"><div role="option">I am not a protected veteran</div><div role="option">I don't wish to answer</div></div></div>
<script>
const BROKEN = __BROKEN__;
for (const [i, o, v] of [['hisp','oh','vh'],['race','or','vr'],['vet','ov','vv']]) {
  const el = document.getElementById(i), box = document.getElementById(o), shown = document.getElementById(v);
  el.addEventListener('click', () => { if (!el.disabled) box.style.display = 'block'; });
  box.addEventListener('click', e => { if (e.target.getAttribute('role') !== 'option') return;
    box.style.display = 'none';
    if (BROKEN.includes(i)) return;                            // the widget ignores the click: what it shows does not change
    shown.textContent = e.target.textContent; el.value = e.target.textContent;
    if (i === 'hisp') document.getElementById('race').disabled = false; }); }
</script><button type=submit>Submit application</button></form></body></html>"""
APPROVED_SELF_ID = {"gender": "Male", "hispanic": "No", "race": "Decline To Self Identify", "veteran": "I am not a protected veteran",
                  "disability": "No, I do not have a disability and have not had one in the past"}


def test_a_declined_race_choice_is_applied_once_the_dropdown_unlocks(mount, resume, tmp_path):
    url = "https://jobs.example-gh.test/selfid"
    m = mount([(url, GH_SELF_ID.replace("__BROKEN__", "[]"))])
    r = run(m, url, resume, tmp_path, profile=_approved(self_id=APPROVED_SELF_ID), submit=False, qa_fn=PASS_QA)
    shown = m.page.evaluate("[...document.querySelectorAll('.select__single-value')].map(e => e.textContent)")
    assert shown == ["No", "Decline To Self Identify", "I am not a protected veteran"], (shown, r.qa)
    race = [q for q in r.qa if q["question"].lower().startswith("please identify your race")]
    assert race and race[-1]["status"] == "filled" and race[-1]["source"] == "owner-approved-self-id"


def test_a_dropdown_that_does_not_show_the_choice_is_not_counted_as_filled(mount, resume, tmp_path):
    url = "https://jobs.example-gh.test/selfid"
    m = mount([(url, GH_SELF_ID.replace("__BROKEN__", "['vet']"))])
    r = run(m, url, resume, tmp_path, profile=_approved(self_id=APPROVED_SELF_ID), submit=False, qa_fn=PASS_QA)
    vet = [q for q in r.qa if q["question"].lower().startswith("veteran")]
    assert vet and vet[-1]["status"] == "could not set", vet                       # read back: the page did not take it


def test_without_an_approval_no_self_identification_is_selected(mount, resume, tmp_path):
    url = "https://jobs.example-gh.test/selfid"
    m = mount([(url, GH_SELF_ID.replace("__BROKEN__", "[]"))])
    run(m, url, resume, tmp_path, profile=P, submit=False, qa_fn=PASS_QA)
    shown = m.page.evaluate("[...document.querySelectorAll('.select__single-value')].map(e => e.textContent)")
    assert shown == ["Select...", "Select...", "Select..."], shown                  # nothing inferred, nothing reused


# ===== the two live Greenhouse findings (2026-11-24)========================================================================
# 1. Greenhouse renders the race question only AFTER Hispanic/Latino is answered. The extractor renumbers handles on every pass, so the new
#    field inherited the handle of one already filled and was skipped as "done". Fields are now tracked by a stable per-visit key.
# 2. The phone "Country" dropdown displays only the dial code ("+1") after "United States +1" is chosen; the read-back must accept that
#    exact dial code and nothing looser.
GH_DYNAMIC = """<html><body><form action="/submit">
<label for=fn>First Name *</label><input id=fn name=fn required><label for=em>Email *</label><input id=em name=em type=email required>
<label for=cv>Resume *</label><input id=cv type=file name=cv required>
<div class="field"><div id="lc">Country*</div>
  <div class="select__control"><div class="select__single-value" id="vc">Select...</div>
  <input role="combobox" aria-labelledby="lc" aria-required="true" aria-haspopup="listbox" id="ctry" readonly></div>
  <div role="listbox" id="oc" style="display:none"><div role="option">United States +1</div><div role="option">India +91</div></div></div>
<div id="eeo">
<div class="field"><div id="lh">Are you Hispanic/Latino?</div>
  <div class="select__control"><div class="select__single-value" id="vh">Select...</div>
  <input role="combobox" aria-labelledby="lh" aria-haspopup="listbox" id="hisp" readonly></div>
  <div role="listbox" id="oh" style="display:none"><div role="option">Yes</div><div role="option">No</div><div role="option">Decline To Self Identify</div></div></div>
<div class="field" id="vetf"><div id="lv">Veteran Status</div>
  <div class="select__control"><div class="select__single-value" id="vv">Select...</div>
  <input role="combobox" aria-labelledby="lv" aria-haspopup="listbox" id="vet" readonly></div>
  <div role="listbox" id="ov" style="display:none"><div role="option">I am not a protected veteran</div><div role="option">I don't wish to answer</div></div></div>
</div>
<script>
function wire(i, o, v, shownText) {
  const el = document.getElementById(i), box = document.getElementById(o), shown = document.getElementById(v);
  el.addEventListener('click', () => { box.style.display = 'block'; });
  box.addEventListener('click', e => { if (e.target.getAttribute('role') !== 'option') return;
    box.style.display = 'none'; const t = e.target.textContent; shown.textContent = shownText ? shownText(t) : t; el.value = t;
    if (i === 'hisp' && t === 'No' && !document.getElementById('race')) addRace(); }); }
function addRace() {                                         // inserted BEFORE the veteran field: every later handle shifts by one
  const d = document.createElement('div'); d.className = 'field';
  d.innerHTML = '<div id="lr">Please identify your race</div><div class="select__control"><div class="select__single-value" id="vr">Select...</div>' +
    '<input role="combobox" aria-labelledby="lr" aria-haspopup="listbox" id="race" readonly></div>' +
    '<div role="listbox" id="or" style="display:none"><div role="option">Decline To Self Identify</div><div role="option">Two or More Races</div><div role="option">Asian</div></div>';
  document.getElementById('eeo').insertBefore(d, document.getElementById('vetf')); wire('race', 'or', 'vr'); }
wire('ctry', 'oc', 'vc', t => (t.match(/\\+\\d+/) || [t])[0]);    // like Greenhouse: shows only the dial code
wire('hisp', 'oh', 'vh'); wire('vet', 'ov', 'vv');
</script><button type=submit>Submit application</button></form></body></html>"""


def test_a_race_question_that_appears_after_hispanic_is_answered_is_selected_and_read_back(mount, resume, tmp_path):
    url = "https://jobs.example-gh.test/dynamic"
    m = mount([(url, GH_DYNAMIC)])
    r = run(m, url, resume, tmp_path, profile=_approved(self_id=APPROVED_SELF_ID), submit=False, qa_fn=PASS_QA)
    shown = {i: m.page.evaluate(f"document.getElementById('{i}').textContent") for i in ("vh", "vr", "vv")}
    assert shown == {"vh": "No", "vr": "Decline To Self Identify", "vv": "I am not a protected veteran"}, (shown, r.qa)
    race = [q for q in r.qa if q["question"].lower().startswith("please identify your race")]
    assert len(race) == 1 and race[0]["status"] == "filled" and race[0]["readback"] == "exact" and race[0]["pass"] >= 1, race
    assert len({q["key"] for q in r.qa}) == len(r.qa)                                # every field handled once, by its stable key


def test_the_country_dropdown_showing_only_the_dial_code_counts_as_set(mount, resume, tmp_path):
    url = "https://jobs.example-gh.test/dynamic"
    m = mount([(url, GH_DYNAMIC)])
    r = run(m, url, resume, tmp_path, profile=P, submit=False, qa_fn=PASS_QA)
    c = [q for q in r.qa if q["question"].lower().startswith("country")]
    assert c and c[0]["status"] == "filled" and c[0]["readback"] == "dial-code", c
    assert not any("country" in u.lower() for u in r.unanswered), r.unanswered
    assert m.page.evaluate("document.getElementById('vc').textContent") == "+1"


# ===== the live Greenhouse finding of 2026-11-25==================================================================================
# The Race fill changed the already-set Hispanic/Latino answer to "Decline To Self Identify" and Race vanished; its read-back failed ("unreadable")
# yet counted as set. Two mechanisms are reproduced, because the saved evidence cannot tell them apart:
#   focus:   the race menu opens late, so the engine fell back to typing with the page keyboard; the text went to the Hispanic box, which kept focus,
#            and "Decline To Self Identify" was picked from Hispanic's own menu;
#   linked:  the form itself turns Hispanic into "Decline" when Race is declined, and hides Race.
# Either way: type only into the dropdown being filled, never pick another question's option, never count an unreadable approved self-ID as set,
# and re-read every dropdown at the end: one that changed after it was set holds the application.
GH_LIVE = """<html><body><form action="/submit">
<label for=fn>First Name *</label><input id=fn name=fn required><label for=em>Email *</label><input id=em name=em type=email required>
<label for=cv>Resume *</label><input id=cv type=file name=cv required>
<div id="eeo">
<div class="field"><div id="lv">Veteran Status</div>
  <div class="select__control"><div class="select__single-value" id="vv">Select...</div>
  <input role="combobox" aria-labelledby="lv" aria-haspopup="listbox" id="vet" readonly></div>
  <div role="listbox" id="ov" style="display:none"><div role="option">I am not a protected veteran</div><div role="option">I don't wish to answer</div></div></div>
<div class="field" id="hispf"><div id="lh">Are you Hispanic/Latino?</div>
  <div class="select__control"><div class="select__single-value" id="vh">Select...</div>
  <input role="combobox" aria-labelledby="lh" aria-haspopup="listbox" id="hisp"></div>
  <div role="listbox" id="oh" style="display:none"><div role="option">Yes</div><div role="option">No</div><div role="option">Decline To Self Identify</div></div></div>
</div>
<script>
const MODE = '__MODE__'; let timers = [];
document.addEventListener('keydown', e => { if (e.key === 'Escape') { document.querySelectorAll('[role=listbox]').forEach(b => b.style.display = 'none'); timers.forEach(clearTimeout); timers = []; } });
function pick(i, t) {
  const sh = document.getElementById({hisp: 'vh', vet: 'vv', race: 'vr'}[i]); sh.textContent = t;
  if (i === 'hisp' && t === 'No' && !document.getElementById('race')) addRace();
  if (i === 'hisp' && t !== 'No' && document.getElementById('racef')) document.getElementById('racef').remove();
  if (i === 'race' && MODE === 'linked' && /decline/i.test(t)) pick('hisp', 'Decline To Self Identify'); }
function wire(i, o, slow) {
  const el = document.getElementById(i), box = document.getElementById(o);
  box.addEventListener('mousedown', e => e.preventDefault());               // like react-select: choosing keeps focus in the input
  if (slow) el.addEventListener('mousedown', e => e.preventDefault());      // ... and its control does not take focus on a click
  el.addEventListener('click', () => { if (slow) timers.push(setTimeout(() => box.style.display = 'block', 700)); else box.style.display = 'block'; });
  el.addEventListener('input', () => { const q = el.value.toLowerCase(); box.style.display = 'block';
    box.querySelectorAll('[role=option]').forEach(x => x.style.display = x.textContent.toLowerCase().includes(q) ? '' : 'none'); });
  box.addEventListener('click', e => { if (e.target.getAttribute('role') !== 'option') return; box.style.display = 'none'; el.value = '';
    box.querySelectorAll('[role=option]').forEach(x => x.style.display = ''); pick(i, e.target.textContent); }); }
function addRace() {                                         // Greenhouse shows Race only after "No"; its menu loads late
  const d = document.createElement('div'); d.className = 'field'; d.id = 'racef';
  d.innerHTML = '<div id="lr">Please identify your race</div><div class="select__control"><div class="select__single-value" id="vr">Select...</div>' +
    '<input role="combobox" aria-labelledby="lr" aria-haspopup="listbox" id="race" readonly></div>' +
    '<div role="listbox" id="or" style="display:none"><div role="option">Decline To Self Identify</div><div role="option">Two or More Races</div><div role="option">Asian</div></div>';
  document.getElementById('eeo').appendChild(d); wire('race', 'or', true); }
wire('vet', 'ov'); wire('hisp', 'oh');
</script><button type=submit>Submit application</button></form></body></html>"""


def _shown(m, *ids):
    return {i: m.page.evaluate(f"(document.getElementById('{i}') || {{}}).textContent || null") for i in ids}


def test_a_late_race_menu_is_filled_in_its_own_box_and_never_changes_hispanic(mount, resume, tmp_path):
    url = "https://jobs.example-gh.test/live"
    m = mount([(url, GH_LIVE.replace("__MODE__", "focus"))])
    r = run(m, url, resume, tmp_path, profile=_approved(self_id=APPROVED_SELF_ID), submit=False, qa_fn=PASS_QA)
    assert _shown(m, "vh", "vr", "vv") == {"vh": "No", "vr": "Decline To Self Identify", "vv": "I am not a protected veteran"}, r.qa
    race = [q for q in r.qa if q["question"].lower().startswith("please identify your race")]
    assert len(race) == 1 and race[0]["status"] == "filled" and race[0]["readback"] == "exact", race
    assert r.outcome == "dry_run_ok" and not any("changed after it was set" in u for u in r.unanswered), r


def test_a_form_that_changes_an_approved_answer_after_it_was_set_holds_the_application(mount, resume, tmp_path):
    url = "https://jobs.example-gh.test/live"
    m = mount([(url, GH_LIVE.replace("__MODE__", "linked"))])
    r = run(m, url, resume, tmp_path, profile=_approved(self_id=APPROVED_SELF_ID), submit=False, qa_fn=PASS_QA)
    assert _shown(m, "vh")["vh"] == "Decline To Self Identify"                     # the form did it; the engine must notice
    assert r.outcome == "held", r
    assert any(u.startswith("Are you Hispanic/Latino?") and "changed after it was set" in u for u in r.unanswered), r.unanswered
    hisp = [q for q in r.qa if q["question"].startswith("Are you Hispanic")]
    assert hisp[-1]["status"] == "changed after it was set" and hisp[-1]["readback"] == "changed", hisp
    race = [q for q in r.qa if q["question"].lower().startswith("please identify your race")]
    assert race and race[-1]["status"] != "filled", race                          # a vanished approved self-ID never counts as set


def test_an_unreadable_read_back_never_counts_an_approved_self_id_as_set():
    from jobai import applier

    class Gone:
        def evaluate(self, *a, **k):
            raise RuntimeError("element detached")
    page = type("P", (), {"wait_for_timeout": lambda self, ms: None})()
    assert applier._combo_shows(page, Gone(), "Decline To Self Identify", strict=True) is False
    assert page._jobai_readback == "unreadable"
    assert applier._combo_shows(page, Gone(), "Texas", strict=False) is True       # other dropdowns keep the old behaviour


# ===== Greenhouse and Ashby under their real hosts (audit 2026-11-26) =============================================================

def test_the_greenhouse_and_ashby_cases_are_routed_to_their_adapters():
    from jobai.ats import adapter_for
    assert adapter_for(GH_URL).name == "greenhouse" and adapter_for(ASHBY_URL).name == "ashby"


def test_greenhouse_fills_the_combobox_and_upload_and_leaves_the_eeo_block_blank_without_an_approval(mount, resume, tmp_path):
    m, r = prepare(mount, resume, tmp_path, "greenhouse")
    assert r.outcome == "dry_run_ok" and len(m.posts) == 0, r
    c = [q for q in r.qa if q["question"].lower().startswith("country")]
    assert c and c[0]["status"] == "filled" and m.page.evaluate("document.getElementById('v_country').textContent") == "+1", c
    assert any(q["type"] == "file" and q["source"] == "resume" and q["status"] == "filled" for q in r.qa)
    eeo = m.page.evaluate("['gender','hispanic','veteran','disability'].map(i => document.getElementById('v_' + i).textContent)")
    assert eeo == ["Select..."] * 4, eeo                                          # no approval for this job: nothing selected, nothing inferred


def test_greenhouse_security_code_after_submit_holds_and_no_code_is_ever_typed(mount, resume, tmp_path):
    submit_url, verify_url = GH_URL + "/submit", GH_URL + "/verify"
    m = mount([(submit_url, GH_SECURITY_CODE), (verify_url, "<html><body><h2>Thank you for applying</h2></body></html>"), (GH_URL, page("greenhouse"))])
    r = run(m, GH_URL, resume, tmp_path, profile=P, submit=True, qa_fn=PASS_QA, claim_fn=lambda: True)
    assert r.outcome == "held" and r.code == fd.EMAIL_CODE_REQUIRED and r.confirmation is None, r
    assert m.posts == [submit_url]                                                # the application POST once; the code form is never sent
    typed = m.page.evaluate("[...document.querySelectorAll('.security-input')].map(e => e.value)")
    assert typed == [""] * 8, typed                                               # the engine never reads, guesses or types a code


def test_ashby_yes_no_pairs_are_pressed_with_the_owners_answers(mount, resume, tmp_path):
    m, r = prepare(mount, resume, tmp_path, "ashby")
    assert r.outcome == "dry_run_ok" and not r.missing, r
    pressed = m.page.evaluate("[...document.querySelectorAll('button[aria-pressed=true]')].map(b => b.innerText)")
    assert pressed == ["Yes", "Yes"], pressed                                     # authorized on the start date: Yes; sponsorship needed: Yes


def _ashby_submit(mount, resume, tmp_path, after):
    m = mount([(ASHBY_URL, page("ashby").replace("__AFTER__", after))])
    return m, run(m, ASHBY_URL, resume, tmp_path, profile=P, submit=True, qa_fn=PASS_QA, claim_fn=lambda: True)


def test_ashby_confirmation_with_the_form_gone_is_submitted_with_evidence(mount, resume, tmp_path):
    m, r = _ashby_submit(mount, resume, tmp_path, "gone")
    assert r.outcome == "submitted" and r.confirmation and r.confirmation["form_gone"] is True, r
    assert "thank you" in r.confirmation["phrase"].lower() or "submitted" in r.confirmation["phrase"].lower()


def test_ashby_thank_you_text_over_a_form_that_is_still_there_is_not_a_confirmation(mount, resume, tmp_path):
    m, r = _ashby_submit(mount, resume, tmp_path, "stays")
    assert m.page.locator("form.ashby-application-form").count() == 1 and "Thank you for applying" in m.page.inner_text("body")
    assert r.outcome == "held" and r.code == fd.SUBMIT_UNCONFIRMED and r.confirmation is None, r
