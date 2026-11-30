"""The owner's 2026-11-21 decisions, pinned: what is answered automatically, what is held, and what changes when the facts change.

Decisions: F-1, no CPT/OPT application or approval, no ordinary off-campus authorization. Present-tense "authorized to work in the US" for ordinary off-campus work is No. Current CPT or OPT
authorization is No. Future authorization and sponsorship wordings are judged on their exact wording and start date; anything unclear goes to the owner. Planned OPT is never approved OPT."""
import copy
from datetime import date, timedelta

import pytest

from jobai import answers, immigration as I, immigration_owner as O, immigration_review as R
from jobai.config import load_config
from jobai.store import SqliteStore
from tests import applicant as F

TODAY = date(2026, 11, 22)
FACTS = F.PROFILE["work_authorization"]["immigration_facts"]                 # the session applicant's verified facts (dates read, never typed)
STATUS_DAY = FACTS["immigration_status"]["verified_at"]                     # the day the F-1 / CPT / OPT / EAD statement was verified
LAST_CHANGE_DAY = F.PROFILE["work_authorization"]["immigration_history"][-1]["at"][:10]
EAD_EXPIRES = date.fromisoformat(FACTS["ead_held"]["verified_at"]) + timedelta(days=90)
RELOCATION_EXPIRES = date.fromisoformat(FACTS["relocation_scope"]["verified_at"]) + timedelta(days=90)
KB = I.load_kb()


def decide(text, profile=None, today=TODAY, options=None, context=None, start=None):
    return I.decide(profile or I.default_profile(), text, options, today=today, kb=KB, context=context, start_date=start)


def auto(d):
    return d["state"] == I.AUTO


# --- the verified profile ------------------------------------------------------------------------------------------------------------------------
def test_the_profile_records_the_owners_statement_with_its_date_and_never_records_a_plan_as_approval():
    p = I.default_profile()
    f = p["facts"]
    assert p["version"] == 5 and p["history"][-1]["by"] == "owner" and LAST_CHANGE_DAY in p["history"][-1]["source"]
    for k, v in (("immigration_status", "F-1"), ("cpt_status", "none"), ("opt_status", "none"), ("cpt_application_status", "not submitted"), ("opt_application_status", "not submitted"),
                 ("current_offcampus_employment_authorization", "none established"), ("ead_held", False), ("cpt_opt_applications_filed", "none")):
        assert f[k]["value"] == v and f[k]["status"] == I.VERIFIED and f[k]["verified_at"] == STATUS_DAY, k
    plan = f["employment_authorization_plan"]
    assert plan["status"] == "owner_intent" and plan["status"] not in I.STATUS_OK and "final semester" in plan["value"]
    assert f["opt_status"]["value"] != "approved" and f["opt_ead_start"]["value"] is None and f["opt_ead_end"]["value"] is None        # no approval, no date assumed


# --- present-tense work authorization: No, exactly as approved ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", [
    "Are you legally authorized to work in the US?",
    "Are you authorized to work in the United States?",
    "Are you currently legally authorized to work in the U.S.?",
    "Are you legally authorized to work in the United States?*",
])
def test_the_exact_question_the_owner_decided_is_answered_no(text):
    d = decide(text, options=["Yes", "No"])
    assert auto(d) and d["answer"] == "No" and d["policy_id"] == "owner_rule:OWNER_CURRENT_AUTHORIZATION_OFFCAMPUS_NO" and "standing owner rule" in " ".join(d["reasons"])
    assert d["facts_used"] and any(g["id"] for g in d["guidance"])             # the facts and the official guidance behind it ride on the record


@pytest.mark.parametrize("text,why", [
    ("Are you legally eligible to work in the United States?", "eligible is not authorized"),
    ("Are you eligible to work in the US immediately?", "immediately"),
    ("Do you have the legal right to work in the United States?", "right to work"),
    ("Will you be authorized to work in the United States on your start date?", "future start date"),
    ("Are you authorized to work in the United States after graduation?", "future"),
    ("Are you authorized to work in the US without restrictions?", "unrestricted"),
    ("Are you legally authorized to work in the United States on a full-time basis for any employer?", "any employer"),
    ("Are you authorized to work in the US for an internship?", "employment type"),
    ("Are you authorized to work in the US on a part-time basis?", "employment type"),
    ("Are you legally authorized to work in the United States and will you remain so at the time of hire?", "combined"),
    ("Are you not authorized to work in the US?", "negated"),
    ("Are you legally authorized to work in the United States and do you require sponsorship?", "combined"),
])
def test_ambiguous_future_negated_or_combined_wordings_are_held_not_guessed(text, why):
    d = decide(text)
    assert not auto(d) and d["answer"] in (None, "No") and d["state"] in (I.CONFIRM, I.CANNOT), (text, why, d["state"], d["reasons"])
    assert d["answer"] != "Yes"


def test_on_campus_and_off_campus_wording_goes_to_the_owner():
    for t in ("Are you authorized to work on-campus or off-campus in the United States?", "Are you only authorized for on-campus employment?"):
        d = decide(t)
        assert d["kind"] == "campus_scope" and d["state"] == I.CONFIRM and d["answer"] is None


def test_a_country_wording_is_answered_only_when_the_job_is_in_the_united_states():
    t = "Are you legally authorized to work in the country where this role is located?"
    assert not auto(decide(t))                                                    # no context: not known to be the United States
    assert not auto(decide(t, context={"us_job": False}))
    d = decide(t, context={"us_job": True})
    assert auto(d) and d["answer"] == "No"


@pytest.mark.parametrize("loc,expected", [("Austin, TX", True), ("Stamford, Connecticut, United States", True), ("United States", True), ("Remote", False), ("", False), (None, False),
                                          ("Toronto, ON", False), ("London, United Kingdom", False)])
def test_us_job_detection_never_guesses_from_remote_or_blank(loc, expected):
    assert O.is_us_location(loc) is expected


def test_no_authorization_wording_ever_yields_an_automatic_yes_under_any_profile():
    wordings = ["Are you legally authorized to work in the US?", "Are you authorized to work in the United States?", "Are you currently authorized to work in the U.S.?",
                "Are you legally eligible to work in the United States?", "Will you be authorized to work in the US on your start date?", "Do you have the legal right to work in the US?"]
    base = I.default_profile()
    variants = [base]
    for k, v in (("opt_status", "pending"), ("cpt_status", "pending"), ("ead_held", True), ("immigration_status", "H-1B"), ("current_offcampus_employment_authorization", "unknown")):
        q = copy.deepcopy(base); q["facts"][k]["value"] = v; variants.append(q)
    for prof in variants:
        for w in wordings:
            d = I.decide(prof, w, today=TODAY, kb=KB)
            assert not (auto(d) and str(d["answer"]).lower() == "yes"), (w, d["rule"])


# --- changing circumstances ----------------------------------------------------------------------------------------------------------------------
def test_a_pending_opt_application_switches_the_rule_off_and_planned_opt_never_counts():
    p = copy.deepcopy(I.default_profile())
    p["facts"]["opt_status"] = I._f("pending", I.PENDING, "owner: filed I-765", at="2027-01-10")
    p["facts"]["cpt_opt_applications_filed"] = I._f("OPT", I.VERIFIED, "owner: filed I-765", at="2027-01-10")
    d = decide("Are you legally authorized to work in the US?", p, today=date(2027, 1, 12))
    assert not auto(d) and any("does not apply here" in r and "opt_status" in r for r in d["reasons"])
    assert not auto(decide("Have you applied for OPT?", p, today=date(2027, 1, 12)))      # the owner's 'not submitted' rule no longer holds either


def test_approved_opt_with_dates_changes_the_answer_instead_of_repeating_no():
    p = copy.deepcopy(I.default_profile())
    for k, v in (("opt_status", "approved"), ("opt_ead_start", "2027-06-01"), ("opt_ead_end", "2028-05-31"), ("ead_held", True), ("cpt_opt_applications_filed", "OPT")):
        p["facts"][k] = I._f(v, I.VERIFIED, "owner: EAD card seen", at="2027-06-02")
    d = decide("Are you legally authorized to work in the US?", p, today=date(2027, 6, 10))
    assert not auto(d) or d["answer"] != "No"                                           # a stale 'No' is never sent
    assert d["proposed_answer"] in ("Yes", None) and d["rule"] != "NO_APPROVED_AUTHORIZATION_ON_DATE"


def test_facts_older_than_the_limit_must_be_reconfirmed():
    later = TODAY + timedelta(days=120)
    d = decide("Are you legally authorized to work in the US?", today=later)
    assert not auto(d) and any("reconfirm" in r for r in d["reasons"])
    assert auto(decide("Are you legally authorized to work in the US?", today=TODAY + timedelta(days=30)))


def test_a_changed_immigration_status_switches_the_rules_off():
    p = copy.deepcopy(I.default_profile()); p["facts"]["immigration_status"]["value"] = "H-1B"
    assert not auto(decide("Are you legally authorized to work in the US?", p))


# --- CPT and OPT ----------------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", ["Are you currently on CPT?", "Are you currently on OPT?", "Are you currently authorized for OPT?", "Do you currently have approved STEM OPT?", "Are you authorized to work in the US through CPT or OPT?", "Have you applied for OPT?",
                                  "Have you submitted a CPT application?"])
def test_current_cpt_opt_status_and_applications_are_answered_no(text):
    d = decide(text, options=["Yes", "No"])
    assert auto(d) and d["answer"] == "No", (text, d["state"], d["reasons"])


@pytest.mark.parametrize("text", ["Are you eligible for CPT or OPT?", "Are you eligible for STEM OPT?", "Will you be on OPT after graduation?", "Do you plan to apply for OPT?",
                                  "When will you be on OPT?", "Are you eligible to apply for CPT?"])
def test_eligibility_and_future_cpt_opt_wordings_are_not_automatic(text):
    assert not auto(decide(text)), text


# --- sponsorship, citizenship, other classes: not decided by the owner's rules, so held ----------------------------------------------------------------------
@pytest.mark.parametrize("text", ["Will you require visa sponsorship?", "Do you currently require visa sponsorship?",
                                  "Are you a U.S. citizen or permanent resident?", "What is your current immigration status?"])
def test_classes_the_owner_has_not_approved_stay_with_the_owner(text):
    assert not auto(decide(text)), text


def test_sponsorship_wordings_are_still_read_correctly_and_support_the_verified_answers():
    assert decide("Will you now or in the future require sponsorship?")["proposed_answer"] == "Yes"
    assert decide("Do you currently require visa sponsorship?")["proposed_answer"] == "No" and not auto(decide("Do you currently require visa sponsorship?"))


# --- reuse of approved answers ---------------------------------------------------------------------------------------------------------------------------
def test_a_per_wording_approval_is_not_reused_for_a_different_meaning_or_after_the_facts_change():
    p = I.default_profile()
    st = SqliteStore(":memory:")
    R.approve(st, "Are you a U.S. citizen?", "No", by="owner", today=TODAY, kb=KB)
    pol = R.policies(st)
    assert I.decide(p, "Are you a U.S. citizen?", today=TODAY, kb=KB, policies=pol)["state"] == I.AUTO
    assert I.decide(p, "Are you a U.S. citizen or permanent resident?", today=TODAY, kb=KB, policies=pol)["state"] != I.AUTO       # different meaning
    changed = copy.deepcopy(p); changed["facts"]["citizenship_countries"] = I._f(["India", "Canada"], I.VERIFIED, "owner", at="2027-01-01")
    assert I.decide(changed, "Are you a U.S. citizen?", today=TODAY, kb=KB, policies=pol)["state"] == I.CONFIRM          # circumstances changed
    # owner 2026-11-22: "Do you currently require visa sponsorship?" is held for review even after a per-wording approval
    R.approve(st, "Do you currently require visa sponsorship?", "No", by="owner", today=TODAY, kb=KB)
    assert I.decide(p, "Do you currently require visa sponsorship?", today=TODAY, kb=KB, policies=R.policies(st))["state"] == I.CONFIRM


# --- through the real answer path ---------------------------------------------------------------------------------------------------------------------------
@pytest.fixture
def prof(tmp_path):
    st = SqliteStore(str(tmp_path / "o.sqlite"))
    return answers.owner_profile(st, load_config())


def field(label, ftype="select", options=("Yes", "No")):
    return {"label": label, "name": "", "type": ftype, "options": list(options), "required": True, "h": 1}


def test_the_form_answer_for_the_decided_question_is_no_and_carries_its_audit(prof):
    assert prof["_immigration"]["mode"] == "enforce"
    a = answers.resolve(field("Are you legally authorized to work in the US?"), prof)
    assert a.value == "No" and a.rule == "immigration-engine" and a.auth["policy_id"].startswith("owner_rule:") and a.auth["facts_used"] and a.auth["guidance"]


def test_the_form_holds_the_ambiguous_ones_and_never_falls_back_to_a_yes(prof):
    for t in ("Will you be authorized to work in the United States on your start date?", "Are you legally eligible to work in the United States?",
              "Are you eligible to work in the US immediately?", "Are you authorized to work on-campus or off-campus in the United States?"):
        assert answers.resolve(field(t), copy.deepcopy(prof)) is None, t


def test_the_job_location_decides_a_country_wording(prof):
    t = field("Are you legally authorized to work in the country where this role is located?")
    assert answers.resolve(t, {**copy.deepcopy(prof), "_location": "Austin, TX"}).value == "No"
    assert answers.resolve(t, {**copy.deepcopy(prof), "_location": "Remote"}) is None


# --- earlier submissions are flagged, never changed ---------------------------------------------------------------------------------------------------
def test_submitted_yes_answers_are_flagged_for_review_and_left_untouched(tmp_path):
    import json
    st = SqliteStore(str(tmp_path / "f.sqlite"))
    st.put_job({"id": "s1", "company": "Brackenly", "title": "FDE", "status": "Applied", "applied_at": "2026-11-15T12:00:00+00:00", "confirmation": {"kind": "received"},
                "qa": [{"question": "Are you legally authorized to work in the United States?*", "answer": "Yes", "source": "work-authorization"}]})
    before = json.dumps(st.get_job("s1"), sort_keys=True)
    flags = R.audit_submitted(st, TODAY, KB)
    assert any(f["job_id"] == "s1" and f["severity"] == "HIGH" and f["owner_review"] for f in flags)
    from jobai import notify
    r = notify.scan(st, load_config())
    assert any(n["category"] == "immigration_approval" and n["job_id"] == "s1" and "Review a submitted answer" in n["title"] for n in r["new"])
    assert json.dumps(st.get_job("s1"), sort_keys=True) == before


# --- other questions that need factual or contextual reasoning ---------------------------------------------------------------------------------------------
def test_proof_of_eligibility_on_the_first_day_is_a_future_authorization_question_and_is_held(prof):
    assert answers.resolve(field("Will you be able to provide proof of eligibility to work in the US on your first day?"), copy.deepcopy(prof)) is None


def test_an_older_authorization_rule_cannot_answer_a_wording_the_engine_could_not_read(prof, monkeypatch):
    t = "Will you be authorized to work in the United States on your start date?"
    p0 = copy.deepcopy(prof)
    monkeypatch.setattr(I, "classify_question", lambda text, ai_hint=None: {"kind": None, "topics": [], "negated": False, "compound": False, "tense": "none", "from_ai": False})
    assert answers._resolve_rules(field(t), {k: v for k, v in p0.items() if k != "_immigration"}).value == "Yes"       # the old rule still says Yes ...
    assert answers.resolve(field(t), p0) is None                                                                       # ... and in enforce it can no longer reach the form
    assert any(r["rule"] == "LEGACY_RULE_WITHOUT_ENGINE_READING" for r in p0["_auth_held"])


def test_previously_applied_is_answered_from_jobais_own_records_or_held(tmp_path):
    st = SqliteStore(str(tmp_path / "pa.sqlite"))
    st.put_job({"id": "q", "company": "Pinecrest", "title": "MLE", "status": "Applied"})
    p = answers.owner_profile(st, load_config())
    q = field("Have you previously applied to this company?")
    assert answers.resolve(q, {**copy.deepcopy(p), "_company": "Pinecrest"}).value == "Yes"           # JobAI applied there: never answered No
    assert answers.resolve(q, {**copy.deepcopy(p), "_company": "Acme"}).value == "No"
    assert answers.resolve(q, {**copy.deepcopy(p), "_company": ""}) is None                       # the company is not known: not guessed
    opt = answers.resolve(field("Have you ever applied for OPT?"), {**copy.deepcopy(p), "_company": "Pinecrest"})
    assert opt.rule == "immigration-engine"                                                       # an immigration wording is never read as a job-history question


# =========================================================================================================================================================
# Standing answers 2026-11-21 (second statement): sponsorship now or in the future = Yes (H-1B); willing to relocate to the position's location = Yes
# =========================================================================================================================================================
AUSTIN = {"us_job": True, "job_location": "Austin, TX"}


def test_the_sponsorship_and_relocation_preferences_are_stored_as_verified_facts_with_their_limits():
    f = I.default_profile()["facts"]
    assert f["sponsorship_needed_future"]["value"] is True and f["sponsorship_needed_future"]["verified_at"] == STATUS_DAY
    assert f["sponsorship_type_future"]["value"] == "employer H-1B sponsorship" and "does NOT hold H-1B" in f["sponsorship_type_future"]["source"]
    assert f["immigration_status"]["value"] == "F-1" and f["opt_status"]["value"] == "none" and f["cpt_status"]["value"] == "none"          # nothing about status or authorization changed
    assert f["willing_to_relocate"]["value"] is True and f["willing_to_relocate"]["status"] == I.VERIFIED
    assert f["relocation_scope"]["value"] == "anywhere in the United States" and "NOT approved" in f["relocation_scope"]["source"]        # widened 2026-11-22


@pytest.mark.parametrize("text", [
    "Will you require sponsorship now or in the future?",
    "Will you now or in the future require sponsorship?",
    "Do you now or will you in the future require visa sponsorship to work in the United States?",
    "Will you now or in the future require sponsorship for employment visa status (e.g., H-1B visa status)?",
    "Will you, at any point, require employer sponsorship to work in the United States?",
    "Will you require sponsorship in the future?",
    "Do you require H-1B sponsorship?",
    "Will you require employer immigration sponsorship now or in the future?",
    "Do you currently, or will you in the future, require sponsorship for employment authorization?",
])
def test_equivalent_unambiguous_sponsorship_questions_are_answered_yes(text):
    d = decide(text, options=["Yes", "No"])
    assert auto(d) and d["answer"] == "Yes" and d["policy_id"] == "owner_rule:OWNER_SPONSORSHIP_NOW_OR_FUTURE_YES", (text, d["state"], d["reasons"])


@pytest.mark.parametrize("text", [
    "Do you currently require sponsorship?",                                  # now only: the start date and possible OPT matter, so the owner decides
    "Do you require sponsorship immediately?",
    "Will you require sponsorship at the time of hire?",
    "Will you need visa sponsorship to start on June 1, 2027?",
    "Will you require sponsorship for a green card?",                          # a different type of sponsorship
    "Will you require permanent residence sponsorship in the future?",
    "I do not require sponsorship now or in the future",                       # negated
    "Will you not require sponsorship now or in the future?",
    "Are you authorized to work in the US without sponsorship now or in the future?",
    "Do you currently or in the future require sponsorship, and are you willing to relocate?",   # combined
    "Are you authorized to work in the United States and will you require sponsorship?",
])
def test_unclear_wrong_type_negated_or_combined_sponsorship_questions_are_held(text):
    d = decide(text)
    assert not auto(d), (text, d["state"], d["answer"], d["reasons"])


@pytest.mark.parametrize("text", ["Do you currently hold H-1B status?", "Are you currently on an H-1B visa?", "Are you an H-1B visa holder?", "Do you have an approved H-1B petition?"])
def test_requiring_h1b_sponsorship_is_never_confused_with_holding_h1b_status(text):
    d = decide(text)
    assert not auto(d) and d["answer"] != "Yes" and d["kind"] != "sponsorship_now_or_future", (text, d["kind"], d["answer"])


def test_a_sponsorship_yes_never_changes_status_or_authorization():
    p = I.default_profile()
    before = I.facts_hash(p["facts"], list(p["facts"]))
    d = decide("Will you now or in the future require sponsorship?", p)
    assert d["answer"] == "Yes" and I.facts_hash(p["facts"], list(p["facts"])) == before
    assert decide("Are you legally authorized to work in the US?", p)["answer"] == "No"                  # still No: needing sponsorship later does not make you authorized now
    assert p["facts"]["immigration_status"]["value"] == "F-1" and p["facts"]["opt_status"]["value"] == "none"


def test_the_sponsorship_rule_switches_off_when_the_facts_change():
    p = copy.deepcopy(I.default_profile()); p["facts"]["sponsorship_needed_future"]["value"] = False
    assert not auto(decide("Will you now or in the future require sponsorship?", p))
    q = copy.deepcopy(I.default_profile()); q["facts"]["sponsorship_type_future"]["value"] = "none"
    assert not auto(decide("Will you now or in the future require sponsorship?", q))
    assert not auto(decide("Will you now or in the future require sponsorship?", today=TODAY + timedelta(days=120)))            # stale: reconfirm


@pytest.mark.parametrize("text", [
    "Are you willing to relocate?",
    "Are you willing to relocate to the location of this position?",
    "Are you open to relocation for this role?",
    "Would you be willing to relocate for this position?",
    "Are you able to relocate?",
    "Are you willing to relocate to Austin, TX?",                              # the place named is this job's location
    "Are you willing to relocate to Seattle, WA?",                             # anywhere in the United States (owner 2026-11-22)
])
def test_equivalent_relocation_willingness_questions_are_answered_yes(text):
    d = decide(text, options=["Yes", "No"], context=AUSTIN)
    assert auto(d) and d["answer"] == "Yes" and d["policy_id"] == "owner_rule:OWNER_RELOCATION_TO_POSITION_YES", (text, d["state"], d["reasons"])


@pytest.mark.parametrize("text", [
    "Are you willing to relocate internationally?",
    "Are you willing to relocate outside of the United States?",
    "Are you willing to relocate to Germany?",                                 # a place outside the United States
    "Are you willing to relocate to Seattle?",                                 # a bare city is not shown to be in the United States
    "Are you willing to relocate at your own expense?",                        # employer cost terms are not approved
    "Are you willing to relocate without a relocation package?",
    "Do you require relocation assistance?",
    "Are you willing to relocate and sign a repayment agreement?",
    "Are you willing to relocate within 30 days?",                             # a particular start date
    "Are you willing to relocate by June 1?",
    "Are you willing to relocate immediately?",
    "Are you willing to relocate or commute?",                                 # another condition
])
def test_relocation_with_costs_international_dates_or_other_conditions_is_held(text):
    d = decide(text, context=AUSTIN)
    assert not auto(d), (text, d["state"], d["reasons"])


def test_relocation_needs_a_united_states_job_and_current_facts():
    t = "Are you willing to relocate?"
    assert not auto(decide(t)) and not auto(decide(t, context={"us_job": False, "job_location": "Remote"})) and not auto(decide(t, context={"us_job": False, "job_location": "Toronto, ON"}))
    p = copy.deepcopy(I.default_profile()); p["facts"]["relocation_scope"]["value"] = "location of the position"
    assert not auto(decide(t, p, context=AUSTIN))
    assert not auto(decide(t, today=TODAY + timedelta(days=120), context=AUSTIN))


def test_a_relocation_yes_does_not_touch_status_or_authorization():
    p = I.default_profile()
    h = I.facts_hash(p["facts"], list(p["facts"]))
    assert decide("Are you willing to relocate?", p, context=AUSTIN)["answer"] == "Yes" and I.facts_hash(p["facts"], list(p["facts"])) == h


def test_the_form_answers_both_preferences_and_holds_the_conditioned_ones(prof):
    p = {**copy.deepcopy(prof), "_location": "Austin, TX"}
    s = answers.resolve(field("Will you require sponsorship now or in the future?"), copy.deepcopy(p))
    r = answers.resolve(field("Are you willing to relocate?"), copy.deepcopy(p))
    assert (s.value, s.rule, s.auth["policy_id"]) == ("Yes", "immigration-engine", "owner_rule:OWNER_SPONSORSHIP_NOW_OR_FUTURE_YES")
    assert (r.value, r.rule, r.auth["policy_id"]) == ("Yes", "immigration-engine", "owner_rule:OWNER_RELOCATION_TO_POSITION_YES")
    for t in ("Are you willing to relocate internationally?", "Are you willing to relocate at your own expense?", "Do you currently require sponsorship?"):
        assert answers.resolve(field(t), copy.deepcopy(p)) is None, t
    assert answers.resolve(field("Are you willing to relocate?"), {**copy.deepcopy(prof), "_location": "Remote"}) is None


def test_conflicting_or_mixed_questions_and_inconsistent_past_answers_are_flagged_for_review(tmp_path):
    from jobai import notify
    st = SqliteStore(str(tmp_path / "c.sqlite"))
    st.put_job({"id": "m", "company": "MixCo", "title": "SWE", "status": "Held", "unanswered": ["Do you now or in the future require sponsorship, and are you willing to relocate?"]})
    st.put_job({"id": "a", "company": "A", "title": "SWE", "status": "Applied", "confirmation": {"kind": "page"}, "qa": [{"question": "Will you now or in the future require sponsorship?", "answer": "Yes", "source": "sponsorship"}]})
    st.put_job({"id": "b", "company": "B", "title": "SWE", "status": "Applied", "confirmation": {"kind": "page"}, "qa": [{"question": "Will you now or in the future require visa sponsorship?", "answer": "No", "source": "memory"}]})
    q = R.review_queue(st, TODAY, KB)
    assert any(x["job_id"] == "m" and x["state"] == I.CONFIRM for x in q)                              # the mixed question waits for the owner
    flags = R.audit_submitted(st, TODAY, KB)
    assert any(f["job_id"] == "b" and f["severity"] in ("HIGH", "MEDIUM") for f in flags)              # a "No" to future sponsorship contradicts the verified fact
    assert {n["job_id"] for n in notify.scan(st, load_config())["new"] if n["category"] == "immigration_approval"} >= {"m", "b"}


# =========================================================================================================================================================
# Standing answer 2026-11-21 (third statement): no EAD currently held, under any immigration category
# =========================================================================================================================================================
def test_the_ead_fact_is_verified_on_the_stated_date_and_a_future_opt_plan_is_not_an_ead():
    f = I.default_profile()["facts"]
    e = f["ead_held"]
    assert e["value"] is False and e["status"] == I.VERIFIED and e["verified_at"] == STATUS_DAY and "any immigration category" in e["source"] and "not an EAD" in e["source"]
    assert f["immigration_status"]["value"] == "F-1" and f["cpt_status"]["value"] == "none" and f["opt_status"]["value"] == "none"
    assert f["employment_authorization_plan"]["status"] == "owner_intent" and f["opt_ead_start"]["value"] is None and f["opt_ead_end"]["value"] is None


@pytest.mark.parametrize("text", [
    "Do you currently have an EAD?",
    "Do you have a valid employment authorization document (EAD)?",
    "Do you currently hold an Employment Authorization Document?",
    "Do you currently possess an EAD?",
    "Are you in possession of an Employment Authorization Document (EAD card)?",
    "Do you have a valid EAD card?",
    "Do you hold a valid I-766?",
])
def test_equivalent_questions_about_current_ead_possession_are_answered_no(text):
    d = decide(text, options=["Yes", "No"])
    assert auto(d) and d["answer"] == "No" and d["policy_id"] == "owner_rule:OWNER_NO_CURRENT_EAD_NO", (text, d["state"], d["reasons"])


@pytest.mark.parametrize("text", [
    "Will you have an EAD by your start date?",                     # future: a plan is not possession
    "Will you obtain an EAD in the future?",
    "Have you ever held an EAD?",                                    # past, not current
    "Do you have an expired EAD?",
    "Have you applied for an EAD?",                                  # an application is a different fact
    "Do you have a pending EAD application?",
    "Are you eligible for an EAD?",                                  # eligibility is not possession
    "Do you hold an EAD or are you a U.S. citizen?",                 # combined
    "Do you not have an EAD?",                                       # negated
    "Do you currently hold a work permit?",                          # a different term that could mean a visa: not covered
])
def test_future_past_applied_negated_or_combined_ead_questions_are_held(text):
    d = decide(text)
    assert not auto(d), (text, d["state"], d["reasons"])


def test_the_ead_answer_switches_itself_off_when_the_verified_facts_change_or_go_stale():
    t = "Do you currently have an EAD?"
    assert auto(decide(t))
    for key, value in (("ead_held", True), ("opt_status", "pending"), ("opt_status", "approved"), ("cpt_status", "approved"), ("immigration_status", "H-1B"),
                       ("current_offcampus_employment_authorization", "unknown")):
        p = copy.deepcopy(I.default_profile()); p["facts"][key]["value"] = value
        d = decide(t, p)
        assert not auto(d) and any("does not apply here" in r for r in d["reasons"]), (key, value, d["reasons"])
    assert auto(decide(t, today=TODAY + timedelta(days=60)))                                                  # still fresh
    stale = decide(t, today=TODAY + timedelta(days=120))
    assert not auto(stale) and any("reconfirm" in r for r in stale["reasons"])                               # outdated: back to the owner
    p = copy.deepcopy(I.default_profile()); p["facts"]["ead_held"]["status"] = I.UNKNOWN
    assert not auto(decide(t, p))


def test_approved_opt_changes_the_ead_answer_instead_of_repeating_no():
    p = copy.deepcopy(I.default_profile())
    for k, v in (("opt_status", "approved"), ("opt_ead_start", "2027-06-01"), ("opt_ead_end", "2028-05-31"), ("ead_held", True), ("cpt_opt_applications_filed", "OPT")):
        p["facts"][k] = I._f(v, I.VERIFIED, "owner: EAD card seen", at="2027-06-02")
    d = decide("Do you currently have an EAD?", p, today=date(2027, 6, 10))
    assert not (auto(d) and d["answer"] == "No") and d["proposed_answer"] in ("Yes", None)


def test_answering_the_ead_question_changes_no_fact_and_does_not_claim_authorization():
    p = I.default_profile()
    h = I.facts_hash(p["facts"], list(p["facts"]))
    assert decide("Do you currently have an EAD?", p)["answer"] == "No" and I.facts_hash(p["facts"], list(p["facts"])) == h
    assert decide("Are you legally authorized to work in the US?", p)["answer"] == "No"


def test_the_form_answers_the_ead_question_and_holds_the_ambiguous_ones(prof):
    a = answers.resolve(field("Do you currently have an EAD?"), copy.deepcopy(prof))
    assert (a.value, a.rule, a.auth["policy_id"]) == ("No", "immigration-engine", "owner_rule:OWNER_NO_CURRENT_EAD_NO")
    for t in ("Will you have an EAD by your start date?", "Have you applied for an EAD?"):
        assert answers.resolve(field(t), copy.deepcopy(prof)) is None, t


# --- standing answers expire: the owner is told before they stop applying ------------------------------------------------------------------------------------
def test_standing_answers_warn_before_they_expire_and_report_when_they_have():
    f = I.default_profile()["facts"]
    assert O.expiry(f, date(2026, 12, 1)) == []                                                      # far from the limit
    soon = O.expiry(f, EAD_EXPIRES - timedelta(days=9))                                              # verified + 90 days; relocation was verified separately
    assert soon and all(x["expired"] is False for x in soon)
    assert {x["rule"]: x["expires_on"] for x in soon}["OWNER_NO_CURRENT_EAD_NO"] == EAD_EXPIRES.isoformat()
    assert {x["rule"]: x["expires_on"] for x in soon}["OWNER_RELOCATION_TO_POSITION_YES"] == RELOCATION_EXPIRES.isoformat()
    gone = O.expiry(f, max(EAD_EXPIRES, RELOCATION_EXPIRES) + timedelta(days=10))
    assert gone and all(x["expired"] for x in gone) and {"OWNER_NO_CURRENT_EAD_NO", "OWNER_RELOCATION_TO_POSITION_YES"} <= {x["rule"] for x in gone}


def test_the_owner_is_notified_to_reconfirm_facts_before_expiry(tmp_path):
    from datetime import datetime, timezone
    from jobai import notify
    st = SqliteStore(str(tmp_path / "x.sqlite"))
    assert not [n for n in notify.scan(st, load_config(), datetime(2026, 12, 1, tzinfo=timezone.utc))["new"] if "Reconfirm" in n["title"]]
    soon = EAD_EXPIRES - timedelta(days=9)
    r = notify.scan(st, load_config(), datetime(soon.year, soon.month, soon.day, tzinfo=timezone.utc))
    assert any("Reconfirm your immigration facts" in n["title"] and n["severity"] == "warning" for n in r["new"])


# --- relocation: willingness (approved) versus needing relocation, help with it, its cost, or the job's logistics (not approved) ----------------------------------------
LA = {"us_job": True, "job_location": "Los Angeles, CA"}


@pytest.mark.parametrize("text", [
    "Do you require relocation for this role?",
    "I will need relocation to work on-site.*",
    "Yes, but I would require relocation",
    "Will you need relocation assistance?",
    "Do you require relocation assistance or a relocation package?",
    "Is a relocation package available?",
    "Will you relocate if we cover the costs?",
    "Are you willing to relocate at your own expense?",
    "Does the role require you to relocate?",
    "How much relocation help do you need?",
    "Do you need housing during relocation?",
])
def test_needing_relocation_or_its_help_cost_or_logistics_is_held_and_proposes_nothing(text):
    d = decide(text, options=["Yes", "No"], context=LA)
    assert d["kind"] == "relocation_needs" and d["state"] == I.CANNOT and d["answer"] is None and d["proposed_answer"] is None and d["human_required"], (text, d["kind"], d["state"])


@pytest.mark.parametrize("text", [
    "Are you willing to relocate?", "Are you open to relocation for this role?", "Would you be willing to relocate for this position?", "Are you able to relocate?", "Can you relocate?",
    "Are you willing to relocate to Los Angeles, CA?",
    "This role is based out of our headquarters in Los Angeles. Are you willing to relocate?",
])
def test_the_approved_willingness_answer_is_unchanged(text):
    d = decide(text, options=["Yes", "No"], context=LA)
    assert d["kind"] == "relocation" and auto(d) and d["answer"] == "Yes" and d["policy_id"] == "owner_rule:OWNER_RELOCATION_TO_POSITION_YES", (text, d["state"], d["reasons"])


def test_the_owner_rule_itself_refuses_need_wordings_even_if_the_classifier_were_wrong():
    """Defense in depth: the rule's own scope rejects 'require', 'need', 'assistance' and similar words."""
    for t in ("Are you willing to relocate if you require assistance?", "Are you willing to relocate and do you need a package?"):
        ev = O.evaluate("relocation", t, I.default_profile()["facts"], TODAY, LA)
        assert ev and not ev["applies"], t


def test_the_form_holds_a_relocation_need_question_and_answers_willingness(prof):
    p = {**copy.deepcopy(prof), "_location": "Los Angeles, CA"}
    assert answers.resolve(field("Do you require relocation for this role?"), copy.deepcopy(p)) is None             # the older rule would have said Yes
    assert answers.resolve(field("I will need relocation to work on-site."), copy.deepcopy(p)) is None
    assert answers.resolve(field("Are you willing to relocate?"), copy.deepcopy(p)).value == "Yes"


def test_a_recorded_no_to_a_relocation_need_question_is_not_flagged_as_contradicting_the_willingness_fact(tmp_path):
    st = SqliteStore(str(tmp_path / "r.sqlite"))
    st.put_job({"id": "p", "company": "Pennacott", "title": "SWE", "status": "Applied", "confirmation": {"kind": "page"},
                "qa": [{"question": "Do you require relocation for this role?*", "answer": "No", "source": "memory"}]})
    assert not [f for f in R.audit_submitted(st, TODAY, KB) if f["job_id"] == "p" and f["severity"] == "HIGH"]
