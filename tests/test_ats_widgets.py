"""Phase 4 / P4-4: widget behaviours that differ between ATS forms: multi-select, async typeahead, look-alike options, conditional reveals,
dependent dropdowns and validation that only fires after a value is entered. Synthetic pages, nothing here submits."""
import pytest

from jobai import formdiag as fd
from test_ats_matrix import P, page
from test_form_recovery import PASS_QA, browser, mount, resume, run  # noqa: F401 - shared fixtures

URL = "https://jobs.lever.co/acme/abc/apply"


def prep(mount, resume, tmp_path, extra, ats="lever"):
    m = mount([(URL, page(ats, extra))])
    return m, run(m, URL, resume, tmp_path, profile=P, submit=False, qa_fn=PASS_QA)


def row(r, needle):
    return next((q for q in r.qa if needle in q["question"].lower()), None)


# --- multi-select -----------------------------------------------------------------------------------------------------------
MULTI_REQ = ('<label for=tech>Which of these technologies have you used in production? *</label>'
             '<select id=tech name=tech multiple required><option>Kubernetes</option><option>Kafka</option><option>Terraform</option></select>')
MULTI_EEO = ('<label for=race>Race (select all that apply)</label>'
             '<select id=race name=race multiple><option>Asian</option><option>White</option><option>Decline to self-identify</option></select>')


def test_a_required_multi_select_with_no_verified_answer_is_held_and_named_not_guessed(mount, resume, tmp_path):
    m, r = prep(mount, resume, tmp_path, MULTI_REQ)
    assert r.outcome == "held" and r.code == fd.MISSING_REQUIRED_ANSWER and any("technologies" in x.lower() for x in r.missing)
    assert m.page.evaluate("[...document.querySelector('#tech').selectedOptions].length") == 0       # nothing was picked to get past it


def test_an_optional_multi_select_never_ends_up_with_a_guessed_selection(mount, resume, tmp_path):
    m, r = prep(mount, resume, tmp_path, MULTI_EEO)
    chosen = m.page.evaluate("[...document.querySelector('#race').selectedOptions].map(o => o.text)")
    q = row(r, "race")
    assert r.outcome in ("dry_run_ok", "held") and len(m.posts) == 0
    assert chosen in ([], ["Decline to self-identify"]), chosen                                     # the owner never stated a race: only an explicit decline or nothing
    assert q is None or q["status"] != "filled" or q["answer"].startswith("Decline")


# --- searchable dropdowns ---------------------------------------------------------------------------------------------------
ASYNC_COMBO = """<label for=ctry>Country *</label><input id=ctry role=combobox aria-expanded=false autocomplete=off required>
<ul id=lst role=listbox style="display:none"></ul>
<script>
const ALL = %s, inp = document.getElementById('ctry'), lst = document.getElementById('lst');
inp.addEventListener('input', () => { setTimeout(() => {                       // options arrive late, as a network typeahead does
  const q = inp.value.toLowerCase(); lst.innerHTML = ''; lst.style.display = 'block';
  ALL.filter(c => c.toLowerCase().includes(q)).forEach(c => { const li = document.createElement('li'); li.setAttribute('role', 'option'); li.textContent = c;
    li.onclick = () => { inp.value = c; lst.style.display = 'none'; inp.dataset.chosen = c; }; lst.appendChild(li); }); }, 700); });
</script>"""


def test_a_typeahead_whose_options_arrive_late_is_filled_with_the_exact_option(mount, resume, tmp_path):
    m, r = prep(mount, resume, tmp_path, ASYNC_COMBO % '["United Arab Emirates", "United Kingdom", "United States", "United States Minor Outlying Islands"]')
    assert r.outcome == "dry_run_ok", r
    assert m.page.evaluate("document.getElementById('ctry').dataset.chosen") == "United States"


def test_a_typeahead_with_only_look_alike_options_is_not_guessed(mount, resume, tmp_path):
    m, r = prep(mount, resume, tmp_path, ASYNC_COMBO % '["United States Minor Outlying Islands", "United Arab Emirates"]')
    assert r.outcome == "held" and r.code == fd.MISSING_REQUIRED_ANSWER and any("country" in x.lower() for x in r.missing), r
    assert not m.page.evaluate("document.getElementById('ctry').dataset.chosen")


# --- conditional questions --------------------------------------------------------------------------------------------------
REVEAL_VISA = """<fieldset><legend>Will you now or in the future require sponsorship for employment visa status? *</legend>
<label><input type=radio name=sp value=Yes required onchange="document.getElementById('v').style.display='block'"> Yes</label>
<label><input type=radio name=sp value=No onchange="document.getElementById('v').style.display='none'"> No</label></fieldset>
<div id=v style="display:none"><label for=vs>Please describe your current visa status and work authorization dates *</label><input id=vs name=vs required></div>"""


def test_a_follow_up_about_visa_status_revealed_by_a_yes_is_held_not_invented(mount, resume, tmp_path):
    m, r = prep(mount, resume, tmp_path, REVEAL_VISA)
    assert r.outcome == "held" and r.code == fd.MISSING_REQUIRED_ANSWER and any("visa status" in x.lower() for x in r.missing), r
    assert m.page.evaluate("document.getElementById('vs').value") == ""                              # no immigration fact is typed for the owner


HIDDEN_BLOCK = """<div id=h style="display:none"><label for=hx>Referral code *</label><input id=hx name=hx required></div>
<label for=ok>Current location</label><input id=ok name=ok>"""


def test_a_required_field_in_a_block_that_never_appears_does_not_hold_the_form(mount, resume, tmp_path):
    m, r = prep(mount, resume, tmp_path, HIDDEN_BLOCK)
    assert r.outcome == "dry_run_ok" and not r.missing, r


REVEAL_ANSWERABLE = """<label for=src>How did you hear about this job? *</label>
<select id=src name=src required onchange="document.getElementById('o').style.display = this.value === 'Other' ? 'block' : 'none'">
<option value="">Select</option><option>Referral</option><option>LinkedIn</option><option>Other</option></select>
<div id=o style="display:none"><label for=os>Please specify *</label><input id=os name=os required></div>"""


def test_a_choice_that_does_not_reveal_a_follow_up_leaves_no_phantom_requirement(mount, resume, tmp_path):
    m, r = prep(mount, resume, tmp_path, REVEAL_ANSWERABLE)
    assert r.outcome == "dry_run_ok" and m.page.evaluate("document.getElementById('src').value") == "LinkedIn"      # LinkedIn is where the posting was found; 'Please specify' stays hidden


# --- dependent dropdown -----------------------------------------------------------------------------------------------------
DEPENDENT = """<label for=cn>Country *</label><select id=cn name=cn required onchange="fill(this.value)"><option value="">Select</option><option>United States</option><option>Canada</option></select>
<label for=st>State / Province *</label><select id=st name=st required><option value="">Select a country first</option></select>
<script>const S = {'United States': ['Texas', 'Utah'], 'Canada': ['Ontario', 'Quebec']};
function fill(c) { const s = document.getElementById('st'); s.innerHTML = '<option value="">Select</option>' + (S[c] || []).map(x => '<option>' + x + '</option>').join(''); }</script>"""


def test_a_dependent_dropdown_is_filled_only_from_the_options_that_appeared_after_the_parent_choice(mount, resume, tmp_path):
    m, r = prep(mount, resume, tmp_path, DEPENDENT)
    assert m.page.evaluate("document.getElementById('cn').value") == "United States"
    st = m.page.evaluate("document.getElementById('st').value")
    assert st in ("", "Texas"), st                                                                   # only a state the profile names may be picked; otherwise it stays empty and the job is held
    assert (r.outcome == "dry_run_ok" and st == "Texas") or (r.outcome == "held" and st == "")


# --- validation that fires only after a value is entered --------------------------------------------------------------------
CONFIRM_EMAIL = """<label for=ce>Confirm email *</label><input id=ce name=ce type=email required>
<script>const e = document.getElementById('em'), c = document.getElementById('ce');
function chk() { c.setCustomValidity(c.value && c.value !== e.value ? 'mismatch' : ''); c.setAttribute('aria-invalid', c.value && c.value !== e.value ? 'true' : 'false'); }
c.addEventListener('input', chk); e.addEventListener('input', chk);</script>"""


def test_a_confirm_email_field_is_filled_with_the_same_verified_address(mount, resume, tmp_path):
    m, r = prep(mount, resume, tmp_path, CONFIRM_EMAIL, ats="breezy")
    assert r.outcome == "dry_run_ok", r
    assert m.page.evaluate("document.getElementById('ce').value") == m.page.evaluate("document.getElementById('email').value") != ""


PHONE_FORMAT = """<script>document.addEventListener('DOMContentLoaded', () => { const p = document.getElementById('phone');
  const chk = () => p.setAttribute('aria-invalid', p.value && !/^\\(\\d{3}\\) \\d{3}-\\d{4}$/.test(p.value) ? 'true' : 'false');
  p.addEventListener('input', chk); p.addEventListener('blur', chk); });</script>"""


def test_a_field_the_page_flags_invalid_after_it_was_filled_stops_the_preparation(mount, resume, tmp_path):
    m, r = prep(mount, resume, tmp_path, PHONE_FORMAT)
    flagged = m.page.evaluate("document.getElementById('phone').getAttribute('aria-invalid')")
    if flagged == "true":                                                                            # the engine's phone format did not satisfy the page: never call that ready
        assert r.outcome == "held" and r.code == fd.VALIDATION_ERRORS and any("phone" in x.lower() for x in r.unanswered + r.missing + [r.reason]), r
    else:
        assert r.outcome == "dry_run_ok"


def test_native_constraint_violation_on_a_filled_field_stops_the_preparation(mount, resume, tmp_path):
    bad = '<label for=zip>Postal code *</label><input id=zip name=zip required pattern="[A-Z]{3}">'        # the page wants letters; the owner's verified ZIP is digits
    m, r = prep(mount, resume, tmp_path, bad)
    assert r.outcome == "held" and r.code == fd.VALIDATION_ERRORS and any("postal" in x.lower() for x in r.unanswered), r
    assert len(m.posts) == 0


# --- option matching: a look-alike is a different choice ---------------------------------------------------------------------
def test_option_matching_takes_the_closest_option_and_never_a_look_alike():
    from jobai.answers import fuzzy_option, pick_option
    assert pick_option(["United States Minor Outlying Islands", "United States of America"], "United States") == "United States of America"
    assert pick_option(["United States Minor Outlying Islands", "United Arab Emirates"], "United States") is None
    assert pick_option(["Not Hispanic or Latino", "Hispanic or Latino"], "Hispanic or Latino") == "Hispanic or Latino"
    assert pick_option(["Not Hispanic or Latino"], "Hispanic or Latino") is None
    assert pick_option(["Texas (TX)", "Utah (UT)"], "Texas") == "Texas (TX)"
    assert fuzzy_option(["United States Minor Outlying Islands"], ["United States"]) is None
    assert fuzzy_option(["Not authorized to work"], ["authorized to work"]) is None
    assert fuzzy_option(["The Example State University"], ["Example State University"]) == "The Example State University"
