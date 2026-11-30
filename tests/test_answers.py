import pytest

from jobai.answers import build_profile, resolve, pick_option
from jobai.config import load_config
from tests import applicant as F

P = build_profile(load_config())
_AUTH_WORDINGS = ["I acknowledge the privacy notice", "Applicant Privacy Notice*", "I agree",
                  "I acknowledge that I have read the applicant privacy statement and agree that my application details may be processed for hiring."]
PA = build_profile(load_config(), {"authorized_consents": _AUTH_WORDINGS})      # the owner authorized these EXACT wordings; there is no global switch


def f(label, type="text", options=None, name=""):
    return {"label": label, "type": type, "options": options or [], "name": name}


def test_basic_contact():
    assert resolve(f("First Name *"), P).value == F.FIRST
    assert resolve(f("Last name"), P).value == F.LAST
    assert resolve(f("Email"), P).value == F.EMAIL
    assert resolve(f("LinkedIn Profile"), P).value == F.LINKEDIN


def test_sponsorship_and_authorization_are_distinct():
    opts = ["Yes", "No"]
    assert resolve(f("Will you now or in the future require sponsorship?", "radio", opts), P).value == "Yes"
    assert resolve(f("Are you legally authorized to work in the United States?", "select", opts), P) is None     # never auto-answered: goes to the owner
    # "authorized WITHOUT sponsorship" must be the opposite answer
    assert resolve(f("Are you authorized to work in the US without sponsorship?", "radio", opts), P).value == "No"


def test_f1_owner_answers_citizenship_and_clearance_truthfully():
    # owner confirmed (F-1 student): not a citizen, no clearance. Unknown country lists still hold.
    assert resolve(f("Are you a U.S. citizen?", "radio", ["Yes", "No"]), P).value == "No"
    assert resolve(f("Do you hold an active security clearance?", "radio", ["Yes", "No"]), P).value == "No"
    assert resolve(f("Are you a citizen of any country NOT in this list: Argentina, Australia", "radio", ["Yes", "No"]), P) is None


def test_self_identification_is_never_answered_without_an_approval_for_that_job():
    o = ["Male", "Female", "Decline to self-identify"]
    assert resolve(f("Gender", "select", o), P) is None                                  # owner 2026-11-24: no reuse across employers
    assert resolve(f("Veteran Status", "select", ["I am a veteran", "I am not a protected veteran", "I prefer not to say"]), P) is None
    assert resolve(f("Race", "select", ["Asian", "White", "Decline to self-identify"]), P) is None
    approved = build_profile(load_config(), {"_job_id": "job-a", "_approved_answers": {"job-a": {"self_id": {"answers": {"gender": "Male", "race": "Decline To Self Identify"}}}}})
    assert resolve(f("Gender", "select", o), approved).value == "Male"
    assert resolve(f("Race", "select", ["Asian", "White", "Decline to self-identify"]), approved).value == "Decline to self-identify"
    assert resolve(f("Veteran Status", "select", ["I am a veteran", "I am not a protected veteran"]), approved) is None      # not approved for job-a
    other = {**approved, "_job_id": "job-b"}
    assert resolve(f("Gender", "select", o), other) is None                              # job-a's approval never answers job-b


def test_consent_vs_marketing_checkboxes():
    assert resolve(f("I acknowledge the privacy notice", "checkbox"), PA).value is True          # only with the owner's explicit authorization
    assert resolve(f("I acknowledge the privacy notice", "checkbox"), P) is None                  # by default nothing is accepted
    assert resolve(f("I agree to receive SMS marketing updates", "checkbox"), P).value is False  # declining marketing needs no authorization
    assert resolve(f("I agree to receive SMS marketing updates", "checkbox"), PA).value is False


def test_unknown_returns_none():
    assert resolve(f("Why do you want to work at Acme?", "textarea"), P) is None
    assert resolve(f("Describe a hard bug you fixed", "textarea"), P) is None


def test_pick_option():
    assert pick_option(["Yes, I am", "No"], "Yes") == "Yes, I am"
    assert pick_option(["Texas", "California"], "Texas") == "Texas"


def test_legal_rights_location_and_pronouns():
    yn = ["Yes", "No"]
    assert resolve(f("Do you have legal rights to work in the USA?", "radio", yn), P) is None                  # present-tense authorization: owner decides
    assert resolve(f("Do you live in the San Francisco Bay Area?", "radio", yn), P).value == "No"
    assert resolve(f("Do you currently live in the Chicago metro area?", "radio", yn), P).value == "Yes"
    assert resolve(f("Are you currently located in the United States?", "radio", yn), P).value == "Yes"
    assert resolve(f("Pronouns *", "text"), P).value == "Prefer not to say"
    assert resolve(f("Pronouns", "select", ["he/him", "she/her", "Prefer not to say"]), P).value == "Prefer not to say"
    # relocation wording must still hit the relocation rule, not the 'where do you live' rule
    assert resolve(f("Are you willing to relocate to Austin?", "radio", yn), P).rule == "commute-relocate"


def test_state_dropdown_is_not_hijacked_by_lives_rule_and_fuzzy_options():
    from jobai.answers import fuzzy_option
    a = resolve(f("Which U.S. State or Canadian Province do you reside in?*", "combobox"), P)
    assert a.value == F.STATE_NAME and a.rule == "state"
    assert fuzzy_option(["High school", "Bachelor's", "Master's"], ["Bachelor's degree"]) == "Bachelor's"
    assert fuzzy_option(["Pellucid blog", "LinkedIn", "Other"], ["LinkedIn"]) == "LinkedIn"
    assert fuzzy_option(["Alpha", "Beta"], ["Gamma"]) is None


def test_how_heard_is_not_confused_with_current_employer_and_pronoun_combobox():
    a = resolve(f("How did you first learn about Pellucid as an employer? *", "combobox"), P)
    assert a.rule == "how-heard" and a.value == "LinkedIn" and "Job Board" in a.alts
    t = resolve(f("How did you first hear about Thornquill?*", "text"), P)
    assert t.rule == "how-heard"
    assert resolve(f("What is your current employer?", "text"), P).rule == "company"
    pr = resolve(f("Pronouns *", "combobox"), P)
    assert pr.rule == "eeo-decline" and "prefer not" in pr.alts


# ---- the four rule misses found when the 35 old holds were reprocessed -------------------------------------------

def _r(label, typ, opts, req=True, authorized=False):
    from jobai.answers import resolve
    return resolve({"label": label, "type": typ, "options": opts, "required": req}, _P(authorized))


def _P(authorized=False):
    from jobai.answers import build_profile
    from jobai.config import load_config
    return build_profile(load_config(), {"authorized_consents": ["Applicant Privacy Notice*", "I agree"]} if authorized else None)


def test_single_option_privacy_acknowledgement_is_accepted():
    a = _r("Applicant Privacy Notice*", "combobox", ["I acknowledge receipt of the Applicant Privacy Notice."], authorized=True)
    assert a.value.startswith("I acknowledge") and a.rule == "consent"
    assert _r("Applicant Privacy Notice*", "combobox", ["I acknowledge receipt of the Applicant Privacy Notice."]) is None


def test_marketing_and_sms_opt_ins_asked_as_dropdowns_are_declined_once_options_are_known():
    for q in ("I would like to receive updates from a recruiter about this job via SMS.*", "You can choose to receive recruitment marketing communications from us"):
        assert _r(q, "combobox", ["Yes", "No"]).value == "No"


def test_new_grad_experience_band_picks_zero_years_from_the_verified_profile():
    a = _r("This role is designed for new graduates or engineers with less than 1 year of professional experience. How much do you have?",
           "combobox", ["0 years", "Less than 1 year", "1–2 years", "More than 2 years"])
    assert a.value == "0 years" and a.rule == "entry-level-experience"


def test_start_date_band_is_chosen_from_the_real_gap_never_guessed():
    from datetime import date
    from jobai.answers import _start_band
    opts = ["Within two weeks of accepting.", "More than two weeks, but within 30 days of accepting.",
            "More than 30 days, but within 60 days of accepting.", "More than 60 days after accepting."]
    assert _start_band(opts, {"start_date": "May 2027"}, today=date(2026, 11, 16)) == "More than 60 days after accepting."
    assert _start_band(opts, {"start_date": "May 2027"}, today=date(2027, 5, 10)) is None          # inside the window: no clear band, so the owner decides
    assert _start_band(["Soon", "Later"], {"start_date": "May 2027"}) is None
    assert _start_band(opts, {"start_date": "whenever"}) is None


def test_bare_required_agree_box_is_ticked_but_an_unrelated_checkbox_is_not():
    assert _r("I agree", "checkbox", [], authorized=True).value is True
    assert _r("I agree", "checkbox", []) is None
    assert _r("Sign me up for the newsletter", "checkbox", [], req=False) is None or _r("Sign me up for the newsletter", "checkbox", [], req=False).value is False


def test_knowing_an_employee_is_never_invented():
    assert _r("Do you know anyone who works at Thornquill?*", "textarea", []) is None


def test_fuzzy_option_never_picks_a_different_school_with_overlapping_words():
    """Live form: one campus of a state university system was matched to a sibling campus with overlapping words (names here are invented)."""
    from jobai.answers import fuzzy_option
    opts = ["The University of Example at Riverton", "The University of Example at Lakeside", "University of Example at Hill Valley"]
    assert fuzzy_option(opts, ["University of Example at Springfield", "UE Springfield"]) is None
    assert fuzzy_option(opts + ["The University of Example at Springfield"], ["University of Example at Springfield"]) == "The University of Example at Springfield"
    assert fuzzy_option(["Bachelor's degree", "Master's degree"], ["Bachelor's"]) == "Bachelor's degree"          # ordinary matches still work


# ---- Quorvane (Greenhouse embed): four rule gaps found when the seven unreadable forms were reprocessed --------------------

def test_prior_employment_choices_written_as_sentences_pick_the_never_employed_option():
    opts = ["I have never been employed by Quorvane or contracted to provide services to Quorvane", "I am currently a full/part-time employee for Quorvane",
            "I am a currently a contractor for Quorvane", "I was previously a full/part-time employee for Quorvane", "I was previously a contractor for Quorvane"]
    a = resolve(f("Are you currently or have you ever been employed by Quorvane or contracted to provide services to Quorvane?*", "combobox", opts), P)
    assert a.value.startswith("I have never been employed") and a.rule == "prior-employee"
    assert resolve(f("Have you previously been employed by Grovemarket or any Grovemarket subsidiary?", "radio", ["Yes", "No"]), P).value == "No"
    assert resolve(f("Have you ever been employed by Acme?", "radio", ["Yes", "Maybe"]), P) is None             # no 'never' option: never guess


def test_years_of_experience_bands_pick_zero_not_a_band_that_merely_contains_a_zero():
    a = resolve(f("How many years of work experience do you have?*", "combobox", ["0 - 1 Years", "1 - 2 Years", "7 - 15 Years", "Over 15 Years"]), P)
    assert a.value == "0 - 1 Years" and a.rule == "years-exp-band"
    assert resolve(f("How many years of work experience do you have?*", "combobox", ["10+ years", "5-10 years", "1-3 years", "Less than 1 year"]), P).value == "Less than 1 year"
    assert resolve(f("How many years of experience do you have?", "combobox", ["10+ years", "5-10 years"]), P) is None


def test_preferred_coding_language_is_the_owners_python():
    assert resolve(f("What is your preferred coding language?*", "combobox", ["C", "C++", "Python", "Java", "Other"]), P).value == "Python"
    assert resolve(f("What is your preferred programming language for your interviews?", "text"), P).value == "Python"
    assert resolve(f("What is your preferred coding language?*", "combobox", ["C", "Java", "Other"]), P) is None     # Python not offered: never substitute


def test_a_lone_yes_option_acknowledging_a_privacy_notice_is_accepted():
    q = f("I acknowledge that I have read the applicant privacy statement and agree that my application details may be processed for hiring.", "combobox", ["Yes"])
    a = resolve(q, PA)
    assert a.value == "Yes" and a.rule == "consent"
    assert resolve(q, P) is None


def test_country_of_citizenship_is_the_profile_country_from_an_exact_option_never_a_lookalike():
    assert F.CITIZENSHIP == "Niger"                     # the fictional profile's country, chosen because "Nigeria" is a look-alike
    countries = ["United States", "Nigeria", "Niger", "Nicaragua", "Canada"]
    for q, typ in (("In which country/region do you have citizenship?", "select"),
                   ("For the sole purpose of determining export licensing requirements, please provide your country of citizenship.", "combobox")):
        a = resolve(f(q, typ, countries), P)
        assert a.value == F.CITIZENSHIP and a.rule == "citizenship-country", q
    assert resolve(f("Country of citizenship", "text"), P).value == F.CITIZENSHIP
    assert resolve(f("Nationality", "text"), P).value == F.CITIZENSHIP
    assert resolve(f("In which country/region do you have citizenship?", "select", ["United States", "Canada", "Nigeria"]), P) is None   # no exact choice: hold


def test_citizenship_rule_does_not_hijack_other_questions():
    assert resolve(f("Country*", "combobox", ["United States", F.CITIZENSHIP]), P).value == "United States"                  # address country: where they live
    assert resolve(f("Are you a U.S. citizen?", "radio", ["Yes", "No"]), P).value == "No"
    assert resolve(f("Citizenship Status", "text"), P).rule == "visa-status"
    assert resolve(f("Are you a citizen of any country NOT included in the following list: Argentina, Australia", "radio", ["Yes", "No"]), P) is None


def test_country_of_birth_is_never_answered_with_where_he_lives():
    for q in ("Country of birth", "Place of birth", "Where were you born?"):
        assert resolve(f(q, "text"), P) is None, q


def test_qa_accepts_the_citizenship_country_answer_from_the_verified_fact():
    from jobai import qa
    row = [{"question": "In which country/region do you have citizenship?", "answer": F.CITIZENSHIP, "source": "citizenship-country", "status": "filled", "required": True, "type": "select"}]
    assert qa.check_visa_answers(P, row)["ok"]


def test_worked_with_a_technology_is_never_answered_from_the_employer_rules():
    for ty, opts in (("radio", ["Yes", "No"]), ("select", ["Yes", "No"]), ("text", None)):
        assert resolve(f("Have you worked with APIs before?*", ty, opts), P) is None        # a skills question: the evidence route must not say "No"


def test_a_short_school_alias_never_selects_a_sibling_school_that_contains_it():
    assert pick_option(["The Example State College", "The Example State Institute of Technology"], F.SCHOOL_SHORT) is None
