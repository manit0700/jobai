"""Evidence-based decisions: YES needs a positive fact, NO needs a ruling-out fact or an owner confirmation, absence is never a NO."""
import copy

from jobai import evidence as ev
from tests import applicant as F
from tests.devdata import require_evidence_module

require_evidence_module()                              # the ledger is the developer's evidence (JOBAI_REF_DIR): skipped without it
L = ev.load_ledger()
YN = ["Yes", "No"]


U = copy.deepcopy(L)                                   # the ledger as it was before the owner's confirmations (every confirmation unknown)
for _k in U["owner_confirmed"]:
    if not _k.startswith("_"):
        U["owner_confirmed"][_k] = None


def with_owner(**kw):
    led = copy.deepcopy(U)
    led["owner_confirmed"].update(kw)
    return led


def test_the_ledger_carries_sources_and_the_current_education_status():
    assert L["education"]["in_progress"]["expected"] == "2027-05" and L["education"]["degrees_conferred"] == []
    assert all(e["quote"] and e["source"] for e in L["employment"])
    oc = {k: v for k, v in L["owner_confirmed"].items() if not k.startswith("_")}
    assert all(v is True for v in oc.values()) and L["owner_confirmed_log"][0]["on"] == "2026-11-18"   # confirmed by the owner in chat, logged with the statement
    assert set().union(*(e["covers"] for e in L["owner_confirmed_log"])) == set(oc)          # every confirmation is logged (2026-11-18, later ones appended)


def test_degree_not_completed_is_answered_from_the_in_progress_fact():
    d = ev.decide("Have you completed at least a bachelor's degree in a relevant field?", YN, L)
    assert d.status == ev.ANSWER and d.answer == "No" and d.evidence and "May 2027" in d.evidence[0]["quote"]
    assert ev.decide("Have you completed a bachelor's degree?", [], L).answer == "No"


def test_degree_questions_about_other_degrees_or_future_dates_are_escalated():
    for q in ("Have you completed a master's degree?", "Will you have completed your degree by May 2027?"):
        assert ev.decide(q, YN, L).status == ev.ESCALATE


def test_highest_education_uses_an_in_progress_option_or_escalates():
    d = ev.decide("What is your highest level of education completed?", ["High school", "Some college, no degree", "Bachelor's degree"], L)
    assert d.status == ev.ANSWER and d.answer == "Some college, no degree"
    assert ev.decide("What is your highest level of education completed?", ["High school", "Bachelor's degree", "Master's degree"], L).status == ev.ESCALATE


def test_recent_graduate_is_read_literally_and_mixed_wording_is_escalated():
    d = ev.decide("Are you a recent graduate?", YN, L)
    assert d.status == ev.ANSWER and d.answer == "No" and "literally" in d.reason
    assert ev.decide("Are you a recent or upcoming graduate?", YN, L).status == ev.ESCALATE


def test_enrolled_is_yes_with_evidence():
    d = ev.decide("Are you currently enrolled in a degree program?", YN, L)
    assert d.answer == "Yes" and d.evidence


def test_an_internship_question_with_no_record_is_escalated_not_answered_no():
    d = ev.decide("Do you have internship experience at a technology or SaaS company?", YN, U)
    assert d.status == ev.ESCALATE and "absence is not proof" in d.reason


def test_an_owner_confirmed_none_allows_no_with_that_evidence():
    d = ev.decide("Have you completed an internship?", YN, with_owner(internships_none=True))
    assert d.status == ev.ANSWER and d.answer == "No" and d.evidence[0]["id"].endswith("internships_none")


def test_a_recorded_internship_is_yes_only_for_bare_existence_and_escalates_when_conditions_are_added():
    led = copy.deepcopy(L)
    led["internships"]["entries"] = [{"id": "ledger.int.1", "quote": "Software Intern, Acme, Jun-Aug 2026"}]
    assert ev.decide("Have you completed an internship?", YN, led).answer == "Yes"
    assert ev.decide("Have you completed at least 6 months of internship experience at a SaaS company?", YN, led).status == ev.ESCALATE


def test_certification_open_source_and_honors_follow_the_same_rule():
    for q in ("Do you hold any professional certifications?", "Have you contributed to open source?", "Have you received a scholarship or fellowship?"):
        assert ev.decide(q, YN, U).status == ev.ESCALATE
    assert ev.decide("Do you hold any professional certifications?", YN, with_owner(certifications_none=True)).answer == "No"
    assert ev.decide("I certify that the information above is accurate", YN, U).status == ev.PASS           # a certification of accuracy is a consent, not a credential


def test_employment_history_questions_wait_for_an_owner_confirmed_complete_list():
    assert ev.decide("Are you a current employee of Glimmerfall?", YN, U).status == ev.ESCALATE


def test_other_questions_are_not_this_modules_business():
    assert ev.decide("Why do you want to work at Acme?", [], L).status == ev.PASS


def test_strict_option_never_guesses():
    assert ev.strict_option(["Yes", "No"], "no") == "No"
    assert ev.strict_option(["Yes, I do", "No, I do not"], "Yes") == "Yes, I do"
    assert ev.strict_option(["Python", "Java"], "Rust") is None
    assert ev.strict_option(["Yes, with sponsorship", "Yes, without sponsorship"], "Yes") is None        # two candidates: ambiguous


def test_phone_country_code_dropdown_uses_the_phone_fact():
    d = ev.decide("Search", ["+255 TZ - Tanzania", "+1 US - United States", "+44 GB - United Kingdom"], L)
    assert d.status == ev.ANSWER and d.answer == "+1 US - United States" and d.evidence[0]["id"] == "ledger.contact.phone"


def test_relocation_yes_no_uses_the_owner_preference_but_a_city_list_is_the_owners_choice():
    assert ev.decide("Are you open to relocation?", YN, L).answer == "Yes"
    d = ev.decide("Are you open to relocation?", ["No", "No, but I'm open to a remote position", "Seattle, WA", "Chicago, IL"], L)
    assert d.status == ev.ESCALATE and d.category == "relocation"


def test_gpa_ranges_need_exactly_one_matching_option_and_boundaries_are_not_stretched():
    assert ev.decide("What is your GPA?", ["Below 3.2", "3.21 - 3.3", "3.31 - 3.4"], L).status == ev.ESCALATE          # 3.2 is neither "below 3.2" nor "3.21 - 3.3"
    assert ev.decide("What is your GPA?", ["Below 3.0", "3.0 - 3.5", "Above 3.5"], L).answer == "3.0 - 3.5"


def test_never_worked_there_is_not_inferred_from_a_short_resume():
    opts = ["I am a previous employee", "I am a current Carrowfeast employee", "I have not worked at Carrowfeast"]
    d = ev.decide("Have you worked at Carrowfeast?", opts, U)
    assert d.status == ev.ESCALATE and d.category == "employment_history"
    d2 = ev.decide("Have you worked at Carrowfeast?", opts, with_owner(employment_history_complete=True))
    assert d2.status == ev.ANSWER and d2.answer == "I have not worked at Carrowfeast" and "complete employment history" in d2.evidence[0]["quote"]


def test_with_the_owners_confirmations_recorded_the_five_none_questions_are_answered_with_evidence():
    for q, cat in (("Have you completed an internship?", "internships"), ("Do you hold any professional certifications?", "certifications"),
                   ("Have you contributed to open source?", "open_source"), ("Have you received a scholarship or fellowship?", "honors")):
        d = ev.decide(q, YN, L)
        assert d.status == ev.ANSWER and d.answer == "No" and d.category == cat and "owner confirmed" in d.evidence[0]["quote"], q
    assert ev.decide("Are you currently a Glimmerfall employee?", YN, L).answer == "No"
    assert ev.decide(f"Are you a current employee of the {F.SCHOOL}?", YN, L).status == ev.ESCALATE      # they do work there


def test_compound_questions_that_accept_projects_are_not_answered_as_internship_only():
    for q in ("Have you had Internship at a tech or SaaS company; open source contributions or personal projects?",
              "Have you built interactive web interfaces through coursework, internships, personal projects, or other experience?"):
        assert ev.decide(q, YN, L).status == ev.PASS, q


def test_worked_with_a_technology_is_a_skills_question_not_an_employer_history_question():
    owner = with_owner(employment_history_complete=True)
    for q in ("Have you worked with APIs before?", "Have you ever worked with Kubernetes?", "Have you worked with REST APIs?"):
        assert ev.decide(q, YN, owner).status == ev.PASS, q                       # never answered "No" from the employer list
    assert ev.decide("Have you ever worked with us?", YN, owner).category == "employment_history"
    assert ev.decide("Have you worked for Carrowfeast?", YN, owner).category == "employment_history"


def test_currently_alone_is_not_an_employer_question():
    owner = with_owner(employment_history_complete=True)
    for q in ("Are you currently residing in the United States?", "Are you currently located in Texas?",
              "Are you currently authorized to work in the United States?",
              "Are you currently authorized to work for all employers in the country where this job is based? *"):
        d = ev.decide(q, YN, owner)
        assert d.category != "employment_history" and not (d.status == ev.ANSWER and d.answer == "No"), q
    for q in ("Are you currently employed?", "Are you currently working?", "What is your current employment status?"):
        assert ev.decide(q, YN, owner).status == ev.ESCALATE, q                   # they hold two current roles at their school: never a false "No"
    for q in ("Do you currently work for Ostrander?", "Are you a current employee of Halbrook?", "Are you currently a Glimmerfall employee?",
              "Are you a former employee of Wexmoor?", "Are you currently employed by Acme?"):
        d = ev.decide(q, YN, owner)
        assert d.category == "employment_history" and d.answer == "No", q
