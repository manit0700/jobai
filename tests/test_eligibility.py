"""Employment-eligibility policy: F-1 only, no CPT/OPT approved. Exact wording decides; anything ambiguous goes to the owner."""
import pytest

from jobai import eligibility as el, qa
from jobai.answers import build_profile, norm_q, resolve
from jobai.config import load_config
from tests import applicant as F

P = build_profile(load_config())
YN = ["Yes", "No"]


def f(label, typ="radio", options=None, req=True):
    return {"label": label, "type": typ, "options": options or [], "required": req}


def test_facts_are_the_owners_stated_facts():
    assert el.EMPLOYMENT_FACTS["citizenship"] == F.CITIZENSHIP and el.EMPLOYMENT_FACTS["us_immigration_status"] == "F-1 student"
    assert "Not applied" in el.EMPLOYMENT_FACTS["cpt"] and "Not applied" in el.EMPLOYMENT_FACTS["opt"]
    assert el.EMPLOYMENT_FACTS["current_unrestricted_us_work_authorization"] == "No"
    assert P["authorized_to_work_us"] == "No" and P["requires_sponsorship"] == "Yes" and P["citizenship_country"] == F.CITIZENSHIP


@pytest.mark.parametrize("q,kind", [
    ("Will you now or in the future require sponsorship for employment visa status?", "sponsorship-future"),
    ("Do you require visa sponsorship?", "sponsorship"),
    ("Do you currently require sponsorship to work in the US?", "sponsorship-now-only"),
    ("Are you authorized to work in the US without sponsorship?", "auth-without-sponsorship"),
    ("Do you have an approved EAD?", "ead"),
    ("Are you currently on OPT or CPT?", "cpt-opt"),
    ("Are you legally authorized to work in that country?", "current-authorization"),
    ("Do you have the right to work in the United States?", "current-authorization"),
    ("In which of the following employment eligible countries are you seeking to work, if hired?", "country-seeking"),
    ("What is your preferred programming language?", None),
    ("Are you eligible for OPT?", "opt-eligible"),
    ("Will you be on OPT at the time of hire?", "future-authorization"),
    ("Will you be authorized to work in the US on your start date?", "future-authorization"),
    ("Have you applied for OPT?", "applied-cpt-opt"),
    ("Have you applied for CPT or an EAD?", "applied-cpt-opt"),
    ("Are you authorized to work in the US at the time of application?", "current-authorization"),
    ("Are you able to work on-site in Redmond, WA?", None),                          # a work-location question, not authorization
    ("Are you willing to work remotely or hybrid?", None),
    ("Are you legally able to work in the United States?", "current-authorization"),
])
def test_classify(q, kind):
    assert el.classify(q) == kind


def test_sponsorship_wording_decides_the_answer():
    assert resolve(f("Will you now or in the future require sponsorship for employment visa status?", options=YN), P).value == "Yes"
    assert resolve(f("Do you require visa sponsorship?", options=YN), P).value == "Yes"
    assert resolve(f("Do you currently require sponsorship?", options=YN), P).value == "No"    # owner-confirmed: nothing is needed today, only in the future
    assert resolve(f("Are you authorized to work in the US without sponsorship?", options=YN), P).value == "No"


def test_cpt_opt_and_ead_are_never_claimed():
    for q in ("Do you have an approved EAD?", "Are you currently on OPT?", "Do you currently hold CPT authorization?"):
        a = resolve(f(q, options=YN), P)
        assert a.value == "No", q


@pytest.mark.parametrize("q,opts", [("Are you legally authorized to work in that country?", YN), ("Are you eligible to work in the United States?", YN),
                                    ("In which of the following employment eligible countries are you seeking to work, if hired?", ["Canada", "United States", "Other"])])
def test_present_tense_authorization_and_country_questions_are_never_auto_answered(q, opts):
    assert resolve(f(q, options=opts), P) is None


def test_hints_are_suggestions_only():
    h = el.hint("Are you legally authorized to work in that country?")
    assert "No if this means authorization today" in h and "OPT" in h
    assert f"{F.CITIZENSHIP} is confirmed" in el.hint("In which of the following employment eligible countries are you seeking to work, if hired?")
    assert el.hint("What is your preferred programming language?") is None


def test_hold_card_carries_the_suggestion_for_the_waiting_question():
    from jobai import formdiag as fd
    card = fd.hold_card(fd.MISSING_REQUIRED_ANSWER, "", ["Are you legally authorized to work in that country?"])
    assert card["awaiting"] and "Suggested: No" in next(iter(card["hints"].values()))


def test_owner_confirmed_memory_answers_a_yes_no_control_with_its_first_word():
    q = "I understand that all employees for this position will be expected to be available for meetings and impromptu communication during Pinecrest's coordination hours."
    mem = {norm_q(q): "Yes. I have flexible availability and can attend meetings during the required working hours."}
    a = resolve(f(q, options=YN), {**P, "_memory": mem})
    assert a.value == "Yes" and a.rule == "memory"


def test_qa_blocks_an_answer_that_claims_cpt_opt_or_ead_and_a_yes_to_present_authorization():
    def rows(question, answer, source):
        return [{"question": question, "answer": answer, "source": source, "status": "filled", "required": True, "type": "radio"}]
    bad = qa.check_visa_answers(P, rows("Are you currently on OPT?", "Yes", "memory"))
    assert not bad["ok"] and bad["level"] == "BLOCK" and "CPT/OPT/EAD" in bad["detail"]
    bad2 = qa.check_visa_answers(P, rows("Are you legally authorized to work in the United States?", "Yes", "memory"))
    assert not bad2["ok"] and bad2["level"] == "BLOCK"                       # a remembered Yes contradicts the verified facts
    assert qa.check_visa_answers(P, rows("Are you legally authorized to work in the United States?", "No", "memory"))["ok"]
    assert qa.check_visa_answers(P, rows("Will you now or in the future require sponsorship?", "Yes", "sponsorship"))["ok"]
    assert not qa.check_visa_answers(P, rows("Do you have an approved EAD?", "Yes", "llm-choice"))["ok"]


def test_owner_confirmed_country_to_work_in_fills_the_option_and_passes_the_visa_check():
    q = "In which of the following employment eligible countries (https://www.careers.pinecrest.com/eligible-countries) are you seeking to work, if hired?"
    opts = ["Canada", "United States", "Other"]
    assert resolve(f(q, options=opts), P) is None                                      # never auto-answered ...
    a = resolve(f(q, options=opts), {**P, "_memory": {norm_q(q): "United States"}})    # ... but the owner's confirmed answer fills it
    assert a.value == "United States" and a.rule == "memory"
    row = [{"question": q, "answer": "United States", "source": "memory", "status": "filled", "required": True, "type": "radio"}]
    assert qa.check_visa_answers(P, row)["ok"]


def test_owner_confirmed_cpt_opt_timing_answers_and_their_qa_sources():
    """Owner, 2026-11-15: eligible for OPT = Yes; applied for CPT/OPT = No (not yet); now-only sponsorship = No;
    authorized / on OPT at the time of hire or on a start date = Yes (every start is after May 2027)."""
    cases = {"Are you eligible for OPT?": ("Yes", "opt-eligible"), "Have you applied for OPT?": ("No", "not-applied-cpt-opt"),
             "Have you applied for CPT or an EAD?": ("No", "not-applied-cpt-opt"), "Do you currently require sponsorship?": ("No", "sponsorship-now"),
             "Will you be on OPT at the time of hire?": ("Yes", "future-authorization"),
             "Will you be authorized to work in the US on your start date?": ("Yes", "future-authorization")}
    for q, (want, rule) in cases.items():
        a = resolve(f(q, options=YN), P)
        assert (a.value, a.rule) == (want, rule), q
        row = [{"question": q, "answer": a.value, "source": a.rule, "status": "filled", "required": True, "type": "radio"}]
        assert qa.check_visa_answers(P, row)["ok"], q                                   # QA accepts the owner-confirmed sources
    # present-tense authorization is still never answered for them, and a Yes to 'currently on OPT' is still blocked
    assert resolve(f("Are you authorized to work in the US at the time of application?", options=YN), P) is None
    assert not qa.check_visa_answers(P, [{"question": "Are you currently on OPT?", "answer": "Yes", "source": "memory", "status": "filled", "required": True, "type": "radio"}])["ok"]


def test_an_explicitly_confirmed_wording_passes_qa_even_though_the_profile_says_no_for_present_authorization():
    """Owner, 2026-11-15: 'Are you legally eligible to work in the country where this role is located?' = Yes (eligibility, via OPT from May 2027)."""
    q = "Are you legally eligible to work in the country where this role is located?"
    row = [{"question": q, "answer": "Yes", "source": "memory", "status": "filled", "required": True, "type": "radio"}]
    mem = {norm_q(q): "Yes"}
    assert not qa.check_visa_answers({**P, "_memory": mem}, row)["ok"]                                   # unconfirmed: a remembered Yes is blocked
    confirmed = {**P, "_memory": {**mem, qa.OWNER_CONFIRMED_KEY: [norm_q(q)]}}
    assert qa.check_visa_answers(confirmed, row)["ok"]                                                   # confirmed: accepted
    other = [{"question": "Are you legally authorized to work in the United States?", "answer": "Yes", "source": "memory", "status": "filled", "required": True, "type": "radio"}]
    assert not qa.check_visa_answers(confirmed, other)["ok"]                                             # the confirmation covers only that exact wording
    assert resolve(f(q, options=YN), confirmed).value == "Yes"


def test_will_you_require_work_authorization_of_any_kind_is_the_future_sponsorship_yes():
    q = "Will you require work authorization of any kind?"
    assert el.classify(q) == "sponsorship-future" and resolve(f(q, options=["YES", "NO"]), P).value == "YES"
    assert resolve(f("Are you legally authorized to work in the United States?", options=YN), P) is None      # still waits
