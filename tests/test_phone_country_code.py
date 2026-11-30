"""LinkedIn's contact step asks a required "Phone country code" dropdown. It is answered from profile.yml identity.phone_country_code,
matched to the option carrying that dial code; without the field it is held (never guessed from the country or the number)."""
from jobai.answers import build_profile, resolve
from jobai.config import load_config

P = build_profile(load_config())                      # the fictional applicant: phone_country_code '+1'
LINKEDIN_CODES = ["Select an option", "Canada (+1)", "India (+91)", "United Kingdom (+44)", "United States (+1)"]


def f(label, type="select", options=None):
    return {"label": label, "type": type, "options": options or [], "name": ""}


def test_profile_carries_the_dial_code():
    assert P["phone_country_code"] == "+1"


def test_shared_dial_code_picks_the_profile_country_not_the_first_option():
    # The live LinkedIn dry run picked 'Canada (+1)': +1 is shared, so the profile's country decides.
    a = resolve(f("Phone country code*", options=LINKEDIN_CODES), P)
    assert a is not None and a.rule == "phone-country-code" and a.value == "United States (+1)"


def test_a_country_that_merely_contains_the_name_is_not_picked():
    opts = ["Canada (+1)", "United States Minor Outlying Islands (+1)", "United States (+1)"]
    assert resolve(f("Phone country code*", options=opts), P).value == "United States (+1)"


def test_shared_code_without_the_profile_country_is_held():
    assert resolve(f("Phone country code*", options=["Canada (+1)", "Jamaica (+1)"]), P) is None
    assert resolve(f("Phone country code*", options=LINKEDIN_CODES), {**P, "country": None}) is None


def test_a_unique_dial_code_needs_no_country():
    assert resolve(f("Phone country code*", options=["India (+91)", "United States (+1)"]), {**P, "country": None}).value == "United States (+1)"


def test_country_calling_code_wording_is_the_same_question():
    a = resolve(f("Country calling code", options=LINKEDIN_CODES), P)
    assert a is not None and a.rule == "phone-country-code"


def test_phone_number_is_still_the_phone_rule():
    a = resolve(f("Mobile phone number*", type="text"), P)
    assert a is not None and a.rule == "phone" and a.value == P["phone"]


def test_no_dial_code_in_the_profile_holds_the_question():
    p = {**P, "phone_country_code": None}
    assert resolve(f("Phone country code*", options=LINKEDIN_CODES), p) is None


def test_a_dial_code_no_option_carries_is_held():
    assert resolve(f("Phone country code*", options=["Select an option", "India (+91)", "United Kingdom (+44)"]), P) is None


def test_learned_answers_cannot_rewrite_the_dial_code():
    p = build_profile(load_config(), {"phone_country_code": "+91"})
    assert p["phone_country_code"] == "+1"



def test_city_spellings_are_most_specific_first():
    from jobai import profile
    assert profile.rule_facts()["city_alts"] == ("Riverton, Illinois, United States", "Riverton, Illinois", "Riverton, IL", "Riverton")


def test_field_of_study_never_picked_by_a_short_alias():
    """Live LinkedIn dry run: major 'Computer Science' with alias 'Computer' picked 'Computer Graphics'."""
    p = {**P, "major": "Computer Science"}
    opts = ["Computer Graphics", "Computer Engineering", "Computer Science", "Computer Programming"]
    a = resolve(f("Education Field of Study", options=opts), p)
    assert a is not None and a.value == "Computer Science"
    no_cs = ["Computer Graphics", "Computer Engineering", "Computer Programming"]
    assert resolve(f("Education Field of Study", options=no_cs), p) is None
