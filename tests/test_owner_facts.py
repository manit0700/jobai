from datetime import date

import pytest

from jobai.answers import build_profile, pick_band, resolve, skill_years
from jobai.config import load_config
from tests import applicant as F

P = build_profile(load_config())
YN = ["Yes", "No"]


def f(label, type="text", options=None, sec=""):
    return {"label": label, "type": type, "options": options or [], "name": "", "sec": sec, "required": True}


def val(field, p=P):
    a = resolve(field, p)
    return (a.value, a.rule) if a else None


def test_years_come_from_github_evidence_and_unknown_skills_are_zero():
    t = date(2026, 11, 15)
    got = {k: skill_years(k, t) for k in ("python", "c++", "java", "javascript", "typescript", "sql", "react", "docker", "git", "go", "aws")}
    assert got == {"python": 3, "c++": 3, "java": 3, "javascript": 3, "typescript": 1, "sql": 2, "react": 1, "docker": 1, "git": 3, "go": 0, "aws": 0}


def test_years_questions():
    assert val(f("How many years of experience do you have with Python?"))[0] == "3"
    assert val(f("Years of experience with AWS"))[0] == "0"
    assert val(f("How many years of professional experience do you have with Java?"))[0] == "0"
    band = ["0-1 years", "1-3 years", "3-5 years", "5+ years"]
    assert val(f("Python", "select", band))[0] == "3-5 years" or val(f("Python", "select", band))[0] == "1-3 years"
    assert val(f("Years of experience with AWS", "select", band))[0] == "0-1 years"


def test_gpa_text_and_bands_and_graduate_gpa():
    assert val(f("What is your cumulative GPA?"))[0] == F.GPA == "3.6"
    bands = ["2.99 or below", "3.0-3.29", "3.3-3.59", "3.6-4.0"]
    assert val(f("GPA (Undergraduate)", "select", bands))[0] == "3.6-4.0"
    assert val(f("GPA (Undergraduate)", "select", ["2.99 or below", "3.0-3.49", "3.5-3.79", "3.8-4.0"]))[0] == "3.5-3.79"
    assert val(f("GPA (Doctorate)", "select", ["N/A", "3.0-4.0"]))[0] == "N/A"


def test_zip_county_and_names():
    assert val(f("Zip/Postal Code*"))[0] == F.ZIP
    assert val(f("County"))[0] == F.COUNTY
    assert val(f("Middle name"))[0] == F.PROFILE["identity"]["middle_name"]
    assert val(f("Full legal name"))[0] == F.LEGAL_NAME
    assert val(f("Have you added your full legal name and surname (including all middle names)?", "radio", YN))[0] == "Yes"
    assert val(f("First Name"))[0] == F.FIRST                                   # short names unchanged


def test_education_and_job_date_parts():
    a = resolve(f("End date month", "text", sec="Education"), P)
    assert a.value == "May" and "05" in a.alts
    assert val(f("End date year", "text", sec="Education"))[0] == "2027"
    assert val(f("Start date year", "text", sec="Education"))[0] == "2023"
    assert val(f("Start date month", "select", ["July", "August"], sec="Education"))[0] == "August"
    assert val(f("Start date year", "text", sec="Work experience"))[0] == "2026"
    assert val(f("End date year", "text", sec="Work experience")) is None        # current job: no end date


APPROVED_SELF_ID = {"gender": "Male", "hispanic": "No", "race": "Decline To Self Identify", "veteran": "I am not a protected veteran",
                    "disability": "No, I do not have a disability and have not had one in the past"}
PJ = build_profile(load_config(), {"_job_id": "j1", "_approved_answers": {"j1": {"self_id": {"answers": APPROVED_SELF_ID}}}})


def test_approved_self_identification_picks_the_right_option_for_that_job():
    assert val(f("Gender", "select", ["Male", "Female", "Decline to self-identify"]), PJ)[0] == "Male"      # not "Female"
    assert val(f("Are you Hispanic/Latino?", "radio", ["Yes", "No"]), PJ)[0] == "No"
    assert val(f("Ethnicity", "radio", ["Hispanic or Latino", "Not Hispanic or Latino", "I do not wish to disclose"]), PJ)[0] == "Not Hispanic or Latino"
    assert val(f("Veteran Status", "select", ["I am a protected veteran", "I am not a protected veteran", "I prefer not to say"]), PJ)[0] == "I am not a protected veteran"
    assert val(f("Disability Status", "select", ["Yes, I have a disability", "No, I do not have a disability", "I do not wish to answer"]), PJ)[0].startswith("No, I do not")
    assert val(f("Race", "select", ["Asian", "White", "Decline to self-identify"]), PJ) == ("Decline to self-identify", "owner-approved-self-id")
    # never approved categories are not answered at all; pronouns are only ever declined
    assert val(f("Do you identify as transgender?", "combobox"), PJ) is None
    assert val(f("What is your sexual orientation?", "select", ["Heterosexual", "Gay", "Decline to self-identify"]), PJ) is None
    assert val(f("Pronouns", "text"))[0] == "Prefer not to say"


def test_self_identification_without_an_approval_for_the_job_is_not_answered():
    for q, o in (("Gender", ["Male", "Female"]), ("Are you Hispanic/Latino?", YN), ("Race", ["Asian", "Decline to self-identify"]),
                 ("Veteran Status", ["I am not a protected veteran"]), ("Disability Status", ["No, I do not have a disability"])):
        assert val(f(q, "select", o)) is None, q                                          # no approval at all
        assert val(f(q, "select", o), {**PJ, "_job_id": "other-job"}) is None, q           # another job's approval is never reused


def test_an_approved_choice_the_form_does_not_offer_is_left_unanswered():
    assert val(f("Veteran Status", "select", ["Yes", "Prefer to self-describe"]), PJ) is None      # never mapped onto a different meaning
    pj = build_profile(load_config(), {"_job_id": "j2", "_approved_answers": {"j2": {"self_id": {"answers": {"race": "Decline To Self Identify"}}}}})
    a = resolve(f("Please identify your race", "combobox"), pj)                           # options not readable yet (disabled until an earlier answer)
    assert a.value == "Decline To Self Identify" and a.rule == "owner-approved-self-id" and "Decline" in a.alts


def test_f1_honest_answers_on_citizenship_clearance_export_and_sponsorship():
    assert val(f("Are you a U.S. citizen, a U.S. lawful permanent resident (i.e. green card holder), or a protected individual?", "radio", YN))[0] == "No"
    assert val(f("Do you hold an active security clearance?", "radio", YN))[0] == "No"
    assert val(f("EXPORT COMPLIANCE: are you a U.S. person?", "radio", YN))[0] == "No"
    assert "F-1" in val(f("Citizenship Status", "text"))[0] and F.CITIZENSHIP in val(f("Citizenship Status", "text"))[0]
    assert val(f("Citizenship Status", "select", ["U.S. Citizen", "Permanent Resident", "Visa holder (F-1, H-1B)", "Other"]))[0] == "Visa holder (F-1, H-1B)"
    assert val(f("Will you now or in the future require sponsorship?", "radio", YN))[0] == "Yes"
    assert resolve(f("Are you legally authorized to work in the United States?", "radio", YN), P) is None      # never claimed: F-1 only, no CPT/OPT approved
    assert resolve(f("Are you a citizen of any country that is NOT included in the following list: Argentina...", "radio", YN), P) is None   # unknown: hold


def test_salary_is_negotiable_and_never_an_invented_market_figure():
    """Owner decision 2026-11-22 replaced the market-rate figures (and the intern hourly rule): no fixed amount is ever invented."""
    for loc, title in (("San Francisco, CA", "Software Engineer, New Grad"), ("Dallas, TX", "Software Engineer I"), ("Austin, TX", "Software Engineer Intern")):
        p = {**P, "_job_title": title, "_location": loc}
        assert val(f("Expected annual salary"), p) == ("Negotiable", "salary-negotiable")
        assert val(f("What is your expected hourly rate?"), p) == ("Negotiable", "salary-negotiable")
        assert val(f("Expected salary", "select", ["Under $80k", "$80k-$100k", "$100k-$120k"]), p) is None        # a band needs a posted range: held


def test_graduation_school_offers_finra_and_office_questions():
    assert val(f("Are you graduating Summer of 2027", "combobox", YN))[0] == "No"
    assert val(f("Are you graduating May 2027?", "radio", YN))[0] == "Yes"
    assert val(f("Are you graduating in 2026?", "radio", YN))[0] == "No"
    assert val(f("Are you currently attending or a recent graduate of The University of Miami?", "radio", YN))[0] == "No"
    assert val(f("Are you a current student at the university you attend, " + F.SCHOOL + "?", "radio", YN))[0] == "Yes"
    assert val(f("Do you currently have any offers?", "text"))[0] == "No"
    assert val(f("Do you have any upcoming offer deadlines or decision timelines we should be aware of?", "radio", YN))[0] == "No"
    assert val(f("Are you currently registered with FINRA?", "text"))[0] == "No"
    assert val(f("Are you interested in working out of our Miami HQ?", "radio", YN))[0] == "Yes"
    assert val(f("Are you comfortable to be in the office specified on the job description, 3 days a week?", "radio", YN))[0] == "Yes"


def test_pick_band_edges():
    yrs = ["0-1 years", "1-3 years", "3-5 years", "5+ years"]
    assert pick_band(yrs, 0) == "0-1 years" and pick_band(yrs, 3) == "3-5 years" and pick_band(yrs, 7) == "5+ years"
    assert pick_band(["Less than 1 year", "1 to 2 years", "More than 2 years"], 2) == "1 to 2 years"


def test_which_school_rule_reads_a_school_named_x_state_university():
    assert val(f("Are you currently attending or a recent graduate of " + F.SCHOOL + "?", "radio", YN))[0] == "Yes"
