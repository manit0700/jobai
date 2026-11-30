"""The owner's 2026-11-22 application-answer decisions, pinned with their exact wordings, variations and the cases that must stay held.

General: relocation anywhere in the United States = Yes; work travel = any amount; salary = Negotiable (a figure only from an explicitly posted range, never
invented); five-day onsite = Yes; career-goal answers are drafted from verified evidence and held for approval.
Sponsorship: A "now or in the future ... for employment visa status" = Yes. B "currently require visa sponsorship" = preference No, ALWAYS held.
C "authorized ... for any employer without sponsorship" = No. D "require employer sponsorship to obtain or maintain work authorization" = Yes.
Facts: F-1 student; no current EAD; no approved CPT or OPT; future H-1B sponsorship required."""
import copy
import re
from datetime import date, timedelta

import pytest

from jobai import answer_drafts, answers, bank, immigration as I, immigration_owner as O, llm_assist
from jobai.config import load_config
from jobai.store import SqliteStore
from tests import applicant as F

TODAY = date(2026, 11, 22)
KB = I.load_kb()
US = {"us_job": True, "job_location": "Charlotte, NC"}
YN = ["Yes", "No"]


def decide(text, profile=None, options=YN, context=US, today=TODAY, policies=None):
    return I.decide(profile or I.default_profile(), text, options, today=today, kb=KB, context=context, policies=policies)


def auto(d):
    return d["state"] == I.AUTO


@pytest.fixture(scope="module")
def prof():
    return answers.build_profile(load_config(), {"_immigration": {"mode": "enforce", "profile": I.default_profile(), "policies": {}, "kb": KB}})


def ask(prof, label, options=None, ftype=None, **ctx):
    p = {**copy.deepcopy(prof), "_job_title": "Junior AI Engineer", "_company": "Halbrook", "_location": "Charlotte, NC", **ctx}
    a = answers.resolve({"label": label, "type": ftype or ("combobox" if options else "text"), "required": True, "options": options or []}, p)
    return a, p.get("_auth_held", [])


# --- immigration facts --------------------------------------------------------------------------------------------------------------------------------------
def test_the_immigration_facts_are_unchanged_and_verified():
    f = I.default_profile()["facts"]
    assert f["immigration_status"]["value"] == "F-1" and f["ead_held"]["value"] is False
    assert f["cpt_status"]["value"] == "none" and f["opt_status"]["value"] == "none" and f["stem_opt_status"]["value"] == "none"
    assert f["sponsorship_needed_future"]["value"] is True and f["sponsorship_type_future"]["value"] == "employer H-1B sponsorship"
    assert all(f[k]["status"] in I.STATUS_OK for k in ("immigration_status", "ead_held", "cpt_status", "opt_status", "sponsorship_needed_future"))
    assert f["employment_authorization_plan"]["status"] == "owner_intent"                       # planned OPT is still only a plan


# --- A: now or in the future = Yes --------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", [
    "Will you now or in the future require sponsorship for employment visa status?",
    "Will you now, or in the future, require sponsorship for employment visa status (e.g., H-1B)?",
    "Will you now or in the future require sponsorship for employment visa status?*",
    "Do you now or will you in the future require sponsorship for an employment visa?",
    "Will you now or in the future require visa sponsorship to be eligible to work in the United States?*",      # one employer's exact wording
])
def test_a_now_or_future_sponsorship_is_yes(text):
    d = decide(text)
    assert auto(d) and d["answer"] == "Yes", (text, d["reasons"])


# --- B: currently require = preference No, always held ------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", [
    "Do you currently require visa sponsorship?",
    "Do you currently require sponsorship?",
    "Do you require visa sponsorship at this time?",
    "Do you presently require employer sponsorship?",
    "Do you currently require any type of visa sponsorship for employment?",
])
def test_b_current_sponsorship_is_always_held_with_the_owners_preference_shown(text, prof):
    d = decide(text)
    assert not auto(d) and d["kind"] == "sponsorship_now" and d.get("owner_preference") == "No", (text, d["state"], d["kind"])
    a, held = ask(prof, text, YN)
    assert a is None and held and held[-1].get("owner_preference") == "No"


def test_b_stays_held_even_with_an_approved_answer_for_that_exact_wording():
    text = "Do you currently require visa sponsorship?"
    p = I.default_profile()
    r = I.rule("sponsorship_now", p["facts"], TODAY, None, text)
    pol = {"x": {"status": "active", "wording_norm": I.norm(text), "options_hash": "", "answer": "No", "id": "x",
                 "conditions": I.policy_conditions(r["keys"], p["facts"], I.guidance_for(KB, I.GUIDE["sponsorship_now"], TODAY)[0])}}
    d = decide(text, policies=pol)
    assert not auto(d) and any("OWNER_CURRENT_SPONSORSHIP_PREFERENCE_NO_HOLD" in x for x in d["reasons"])


# --- C: authorized for any employer without sponsorship = No ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", [
    "Are you legally authorized to work in the United States for any employer without sponsorship?",
    "Are you legally authorized to work in the U.S. without sponsorship?",
    "Are you authorized to work in the United States for any employer without the need for visa sponsorship?",
    "Are you legally authorized to work in the United States for any employer without sponsorship?*",
])
def test_c_authorized_without_sponsorship_is_no(text):
    d = decide(text)
    assert auto(d) and d["answer"] == "No" and d["policy_id"] == "owner_rule:OWNER_AUTHORIZED_WITHOUT_SPONSORSHIP_NO", (text, d["reasons"])


@pytest.mark.parametrize("text", [
    "Are you authorized to work in the US without sponsorship now or in the future?",                   # future: a different question
    "Will you be authorized to work in the United States without sponsorship after graduation?",
    "Are you authorized to work in the United States without sponsorship on OPT?",
    "Are you authorized to work on campus without sponsorship?",
    "Are you authorized to work without sponsorship?",                                                    # no country and the job is not known to be in the US
])
def test_c_variants_that_change_the_meaning_are_held(text):
    d = decide(text, context={"us_job": False, "job_location": ""} if "campus" not in text and "country" in text else US)
    if text == "Are you authorized to work without sponsorship?":
        d = decide(text, context={"us_job": False, "job_location": "Remote"})
    assert not auto(d), (text, d["state"], d["reasons"])


def test_c_switches_off_when_a_fact_changes():
    p = copy.deepcopy(I.default_profile()); p["facts"]["ead_held"]["value"] = True
    assert not auto(decide("Are you legally authorized to work in the U.S. without sponsorship?", p))
    assert not auto(decide("Are you legally authorized to work in the U.S. without sponsorship?", today=TODAY + timedelta(days=120)))


# --- D: obtain or maintain work authorization = Yes ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", [
    "Will you require employer sponsorship to obtain or maintain work authorization?",
    "Will you require sponsorship to maintain your work authorization?",
    "Will you need employer sponsorship to obtain or maintain work authorization in the United States?",
    "Will you require employer sponsorship to obtain work authorization?",
])
def test_d_sponsorship_to_obtain_or_maintain_authorization_is_yes(text):
    d = decide(text)
    assert auto(d) and d["answer"] == "Yes" and d["kind"] == "sponsorship_future", (text, d["kind"], d["reasons"])


@pytest.mark.parametrize("text", [
    "Will you require sponsorship?",                                                       # now or later is not said: held as before
    "Will you not require sponsorship to maintain work authorization?",                    # negated
    "Will you require sponsorship to maintain work authorization, and are you willing to relocate?",   # combined
    "Will you require sponsorship for a green card to maintain work authorization?",       # a different kind of sponsorship
])
def test_d_unclear_or_different_wordings_stay_held(text):
    assert not auto(decide(text)), text


@pytest.mark.parametrize("text", [
    "Do you now or will you in the future require immigration sponsorship by the company for continued work-authorization?",          # Fernhollow: held as instructed
    "Will you now or in the future require the Company to sponsor or support your authorization to work in the United States?",       # 'or support': broader
    "Our positions do not offer visa sponsorship. Are you legally authorized to work in the United States without it?",              # negated
    "Will you be authorized to work lawfully in the United States after graduation?",                                                 # future authorization
])
def test_live_ambiguous_wordings_from_held_applications_stay_held(text):
    assert not auto(decide(text)), text


def test_no_new_rule_ever_produces_a_yes_to_being_authorized():
    for t in ("Are you legally authorized to work in the United States for any employer without sponsorship?", "Are you legally authorized to work in the US?",
              "Are you authorized to work for any employer?"):
        assert decide(t)["answer"] != "Yes", t


# --- relocation: anywhere in the United States ------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", [
    "Are you willing to relocate if required?",
    "Are you willing to relocate, if required?",
    "Would you be willing to relocate if necessary?",
    "Are you willing to relocate if the role requires it?",
    "Are you willing to relocate anywhere in the United States?",
    "Are you willing to relocate within the United States?",
    "Are you willing to relocate to Seattle, WA?",
    "Are you open to relocation?",
])
def test_relocation_anywhere_in_the_us_is_yes(text):
    d = decide(text)
    assert auto(d) and d["answer"] == "Yes", (text, d["kind"], d["reasons"])


@pytest.mark.parametrize("text", [
    "Are you willing to relocate internationally?", "Are you willing to relocate to London?", "Are you willing to relocate to Toronto, ON?",
    "Do you require relocation assistance?", "Will you need relocation support?", "Are you willing to relocate at your own expense?",
    "Are you willing to relocate within 30 days?", "Are you willing to relocate or commute?", "Do you require relocation for this role?",
])
def test_relocation_costs_needs_dates_and_foreign_places_stay_held(text):
    assert not auto(decide(text)), text


def test_relocation_is_not_answered_for_a_job_not_known_to_be_in_the_us():
    assert not auto(decide("Are you willing to relocate if required?", context={"us_job": False, "job_location": "Remote"}))


# --- travel: any amount -------------------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("label,options,want", [
    ("What level of travel are you willing and able to do for this role?", ["0%", "Up to 25%", "Up to 50%", "Up to 75%", "100%"], "100%"),
    ("How much travel are you comfortable with?", ["None", "Occasional", "Up to 50%", "Any amount"], "Any amount"),
    ("Are you willing to travel for work?", YN, "Yes"),
    ("This role requires up to 25% travel. Are you able to travel?", YN, "Yes"),
    ("What percentage of travel are you willing to do?", None, "Yes, any amount of work-related travel"),
])
def test_work_travel_is_any_amount(prof, label, options, want):
    a, _ = ask(prof, label, options)
    assert a is not None and a.value == want and a.rule == "travel-any", (label, a)


@pytest.mark.parametrize("label", [
    "Are you willing to travel internationally?", "Do you have a valid passport for travel?", "Do you have any travel restrictions?",
    "Are you willing to travel outside the United States?", "Will you require travel reimbursement?", "How far are you willing to commute?",
])
def test_travel_questions_with_other_meanings_are_not_answered_by_the_travel_rule(prof, label):
    a, _ = ask(prof, label, YN)
    assert a is None or a.rule != "travel-any", (label, a and a.value)


# --- salary: negotiable, a figure only from a posted range --------------------------------------------------------------------------------------------------
POSTED = "Compensation: the base salary range for this role is $120,000 - $150,000 per year, plus benefits."


@pytest.mark.parametrize("label", ["What are your salary expectations?", "What is your desired pay for this role?", "Desired Compensation", "Expected salary",
                                   "What is your expected hourly rate?"])
def test_salary_text_is_negotiable_with_or_without_a_posted_range(prof, label):
    for jd in ("", POSTED):
        a, _ = ask(prof, label, _job_description=jd)
        assert a is not None and a.value == "Negotiable", (label, jd, a)


def test_a_figure_comes_only_from_the_posted_range(prof):
    num = "Expected annual salary (numbers only)"
    assert ask(prof, num)[0] is None                                                        # no posted range: held, never an invented number
    assert ask(prof, num, _job_description=POSTED)[0].value == "135000"
    assert ask(prof, "What is your expected salary range?", _job_description=POSTED)[0].value == "120000-150000"
    bands = ["Under $100k", "$100k-$140k", "$140k+"]
    assert ask(prof, "Salary expectation", bands, _job_description=POSTED)[0].value == "$100k-$140k"
    assert ask(prof, "Salary expectation", bands)[0] is None
    assert ask(prof, "Salary expectation", ["$80k-$100k", "Negotiable"])[0].value == "Negotiable"


@pytest.mark.parametrize("jd", [
    "Pay: $120,000 - $150,000 in New York; $100,000 - $130,000 elsewhere.",       # several ranges: not one explicitly posted range for this application
    "Pay: $1 - $5,000,000",                                                       # implausible
    "We offer a $5,000 - $10,000 signing bonus.",                                 # not a salary
])
def test_ambiguous_or_implausible_posted_ranges_never_become_a_figure(prof, jd):
    assert ask(prof, "Expected annual salary (numbers only)", _job_description=jd)[0] is None
    assert answers.posted_salary_range(jd) is None


def test_an_hourly_question_is_not_answered_from_an_annual_range(prof):
    assert ask(prof, "Expected hourly rate (numbers only)", _job_description=POSTED)[0] is None
    assert ask(prof, "Expected hourly rate (numbers only)", _job_description="Pay: $40 - $55 per hour")[0].value == "48"


@pytest.mark.parametrize("label", ["What forms of deferred compensation do you currently have?", "What is your current salary?", "What was your previous compensation?",
                                   "Do you currently receive a bonus? Please list compensation"])
def test_current_past_or_deferred_pay_is_held_not_answered_as_an_expectation(prof, label):
    assert ask(prof, label, _job_description=POSTED)[0] is None, label


# --- five-day onsite: Yes -----------------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("label", [
    "Are you willing to work in the office 5-days a week?",
    "This role is onsite five days per week. Are you able to meet this requirement?",
    "Can you work in person Monday through Friday at our office?",
    "Are you comfortable working fully onsite?",
    "Are you able to work on-site 5 days a week?",
])
def test_five_day_onsite_is_yes(prof, label):
    a, _ = ask(prof, label, YN)
    assert a is not None and a.value == "Yes", (label, a)


# --- career goals: drafted from evidence, held for approval -------------------------------------------------------------------------------------------------
GOALS = [
    "How does this position fit with your goals and what experience should we be aware of?",
    "What are your career goals?", "Why do you want to work here?", "Why are you interested in this role?", "Where do you see yourself in five years?",
    "What interests you about this position?",
]


@pytest.mark.parametrize("label", GOALS)
def test_career_goal_questions_are_never_filled_even_from_a_saved_answer(prof, label):
    p = {**copy.deepcopy(prof), "_memory": {answers.norm_q(label): "An answer written for another company."}}
    assert answers.resolve({"label": label, "type": "textarea", "required": True, "options": []}, p) is None


@pytest.mark.parametrize("label", ["Describe your experience with Python", "Why did you leave your last job?", "What is your goal for this quarter?"])
def test_other_questions_are_not_treated_as_career_goals(label):
    assert not answer_drafts.is_career_goal(label)


def test_the_assistant_drafts_from_verified_evidence_holds_it_and_never_calls_a_model(tmp_path, monkeypatch):
    def no_model(*a, **k):
        raise AssertionError("a model was called for a career-goal question")
    monkeypatch.setattr(llm_assist, "assist", no_model)
    st = SqliteStore(str(tmp_path / "d.sqlite"))
    job = {"id": "j1", "company": "Halbrook Service Partners", "title": "Junior AI Engineer", "description": "Build LLM agents in Python with FastAPI, React and PostgreSQL."}
    out = llm_assist.make_assist(st, load_config(), job)({"label": GOALS[0], "type": "textarea", "required": True, "options": []})
    assert out is None                                                                       # held: the owner approves first
    drafts = st.get_setting("answer_drafts")
    (entry,) = drafts.values()
    assert entry["status"] == "pending_approval" and entry["job_id"] == "j1" and "Junior AI Engineer" in entry["draft"]
    bank_text = " ".join(b for p in bank.PROJECTS.values() for b, _ in p["bullets"]).lower()
    for src in entry["sources"]:
        if src.startswith("bank:"):
            key, i = src[5:].split("#")
            assert bank.PROJECTS[key]["bullets"][int(i)][0][1:].lower() in entry["draft"].lower()
    assert F.SCHOOL in entry["draft"] and F.GRAD_DATE in entry["draft"]
    nums = set(re.findall(r"\d[\d,+.%]*", entry["draft"])) - {"2027"}
    assert all(n.rstrip(".") in bank_text for n in nums), nums                                 # every number is from the verified bank
    assert not re.search(r"\bintern(ship)?\b|years of experience|certif", entry["draft"], re.I)


# --- 'Do you know anyone working at X?' (owner 2026-11-28: answered per company, never generalized) ----------------------------------------------------------

@pytest.mark.parametrize("label", ["Do you know anyone currently working at Halbrook?", "Do you know any current employees who work here?",
                                   "Do you know someone employed at our company?"])
def test_knowing_an_employee_is_no_only_at_a_company_the_owner_listed(prof, label):
    assert ask(prof, label, YN)[0].value == "No"
    assert ask(prof, label, YN)[0].rule == "knows-nobody-at-company"
    assert ask(prof, label, YN, _company="Lakeview")[0] is None                  # not listed: held, even though relative_employee is No
    assert ask(prof, label, YN, _company="")[0] is None                         # company unknown: held


def test_knowing_an_employee_as_a_text_box_is_left_to_the_owner(prof):
    assert ask(prof, "Do you know anyone currently working at Halbrook? If so, who?", ftype="text")[0] is None


def test_the_relative_question_still_uses_the_relative_answer(prof):
    a = ask(prof, "Do you have a relative or family member employed by Halbrook?", YN, _company="Lakeview")[0]
    assert a.value == "No" and a.rule == "no-relative-employee"
