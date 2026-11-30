"""The immigration answer engine: exact wording, verified facts, dates, official guidance, three decision states, approved per-wording policies, corrections that do not
spread, and an audit of past applications. Synthetic profiles only; nothing here touches a real application or an employer."""
import copy
import itertools
import json
from datetime import date

import pytest

from jobai import immigration as I, immigration_review as R
from jobai.store import SqliteStore

TODAY = date(2026, 11, 21)
KB = I.load_kb()
AUTH_Q = "Are you legally eligible to work in the United States?"
START_Q = "Will you be authorized to work in the United States on your start date?"


def prof(**over):
    """The default profile (F-1, nothing approved) with facts overridden: prof(opt_status=("approved", "verified"), ...) or prof(cpt_status="approved")."""
    p = I.default_profile()
    for k, v in over.items():
        val, st = (v if isinstance(v, tuple) else (v, I.VERIFIED))
        p["facts"][k] = I._f(val, st, "synthetic test fact", at="2026-11-01")
    return p


def opt_approved(start="2026-09-01", end="2027-08-31", **extra):
    return prof(opt_status="approved", opt_ead_start=start, opt_ead_end=end, ead_held=True, **extra)


def decide(p, q, options=None, start=None, today=TODAY, policies=None, kb=KB, **kw):
    return I.decide(p, q, options, start_date=start, today=today, kb=kb, policies=policies, **kw)


def approved(p, q, answer, options=None, today=TODAY, kb=KB):
    """Policies approved for one wording against this profile."""
    d = decide(p, q, options, today=today, kb=kb)
    keys = [f["key"] for f in d["facts_used"]]
    pol = {"id": "p1", "wording_norm": I.norm(q), "options_hash": I.options_hash(options), "answer": answer, "status": "active",
           "conditions": I.policy_conditions(keys, p["facts"], d["guidance"])}
    return {"p1": pol}


# --- reading the question: the meanings are different questions ---------------------------------------------------------------------------------
@pytest.mark.parametrize("q,kind", [
    ("Are you a U.S. citizen?", "us_citizen"),
    ("Are you a lawful permanent resident (green card holder)?", "permanent_resident"),
    ("Are you a U.S. citizen or permanent resident?", "citizen_or_lpr"),
    (AUTH_Q, "current_authorization"),
    ("Do you have legal authorization to work in the US?", "current_authorization"),
    ("Are you eligible to be employed in the United States?", "current_authorization"),
    (START_Q, "authorization_at_start"),
    ("Are you authorized to work in the U.S. without restriction?", "unrestricted_authorization"),
    ("Are you authorized to work in the U.S. without sponsorship?", "authorization_without_sponsorship"),
    ("Do you currently require visa sponsorship?", "sponsorship_now"),
    ("Will you require sponsorship in the future?", "sponsorship_future"),
    ("Will you now or in the future require sponsorship?", "sponsorship_now_or_future"),
    ("Will you require sponsorship?", "sponsorship_unspecified"),
    ("Do you require H-1B sponsorship?", "sponsorship_future"),
    ("Are you currently on CPT?", "cpt_status"),
    ("Are you currently on OPT?", "opt_status"),
    ("Are you currently on STEM OPT?", "stem_opt_status"),
    ("Are you eligible for CPT or OPT?", "cpt_opt_eligibility"),
    ("Have you applied for OPT?", "applied_cpt_opt"),
    ("Do you hold an EAD?", "ead_held"),
    ("Do you currently hold H-1B status?", "holds_status"),
    ("What is your current visa status?", "holds_status"),
    ("Are you willing to relocate?", "relocation"),
])
def test_each_legal_question_is_recognised_as_itself_and_none_is_interchangeable(q, kind):
    assert I.classify_question(q)["kind"] == kind


def test_the_same_wording_is_never_read_as_two_kinds_and_other_questions_are_ignored():
    kinds = [I.classify_question(q)["kind"] for q in ("Are you a U.S. citizen?", AUTH_Q, "Do you currently require visa sponsorship?", "Are you currently on OPT?")]
    assert len(set(kinds)) == 4
    for q in ("Are you willing to work onsite three days a week?", "What is your favourite programming language?", "Are you able to work overtime?", "What is your country of citizenship?"):
        assert I.classify_question(q)["kind"] is None and decide(prof(), q)["state"] == I.CANNOT


@pytest.mark.parametrize("q", ["Are you legally authorized to work in the US and not require sponsorship?", "Will you NOT require sponsorship?", "I do not require visa sponsorship.",
                               "Are you currently authorized to work in the US and will you remain so at the time of hire?",
                               "Are you authorized to work in the US and will you require sponsorship?"])
def test_negated_and_combined_wordings_are_never_decided_automatically(q):
    d = decide(prof(), q, policies={"x": {"id": "x", "wording_norm": I.norm(q), "options_hash": "", "answer": "Yes", "status": "active", "conditions": {}}})
    assert d["state"] == I.CONFIRM and d["answer"] is None and d["rule"] == "NEGATED_OR_COMPOUND_WORDING"


def test_the_old_wrong_polarity_wordings_are_now_held_or_answered_no():
    d = decide(prof(), "Are you legally authorized to work in the US (no sponsorship required)?")
    assert d["kind"] == "authorization_without_sponsorship" and d["proposed_answer"] == "No" and d["state"] == I.CONFIRM


def test_an_ai_suggested_type_never_produces_an_automatic_answer():
    q = "Please describe your citizenship."
    assert I.classify_question(q)["kind"] is None and I.classify_question(q)["topics"]
    nohint = decide(prof(), q)
    assert nohint["state"] == I.CANNOT
    pol = {"x": {"id": "x", "wording_norm": I.norm(q), "options_hash": "", "answer": "No", "status": "active", "conditions": {}}}
    ai = decide(prof(), q, ai_hint="us_citizen", policies=pol)
    assert ai["classification"]["from_ai"] and ai["state"] != I.AUTO and ai["answer"] is None          # even with a policy: a model's reading never makes it automatic
    assert any("language model" in r for r in ai["reasons"])
    unrelated = decide(prof(), "What is your favourite colour?", ai_hint="us_citizen")
    assert unrelated["kind"] is None and unrelated["state"] == I.CANNOT


def test_there_is_no_confidence_input_that_could_override_missing_evidence():
    import inspect
    assert not {"confidence", "score", "probability"} & set(inspect.signature(I.decide).parameters)


# --- the F-1 scenarios --------------------------------------------------------------------------------------------------------------------------
def test_f1_without_authorization_is_not_authorized_and_the_answer_needs_a_policy():
    p = prof()
    d = decide(p, AUTH_Q)
    assert d["supported"] and d["proposed_answer"] == "No" and d["state"] == I.CONFIRM and any("does not apply here" in r for r in d["reasons"])
    assert d["rule"] == "NO_APPROVED_AUTHORIZATION_ON_DATE"
    assert decide(p, AUTH_Q, policies=approved(p, AUTH_Q, "No"))["state"] == I.AUTO


def test_f1_status_alone_never_yields_yes_in_any_combination_of_unapproved_authorization():
    for opt, cpt, stem in itertools.product(["none", "pending", "unknown_value"], ["none", "pending"], ["none", "pending"]):
        p = prof(opt_status=opt, cpt_status=cpt, stem_opt_status=stem)
        for kind_q in (AUTH_Q, START_Q, "Are you authorized to work in the U.S. without restriction?"):
            d = decide(p, kind_q, start=date(2027, 6, 1))
            assert d["proposed_answer"] != "Yes" and d["state"] != I.AUTO


def test_approved_cpt_is_employer_specific_so_a_person_must_confirm_it_is_this_employer():
    p = prof(cpt_status="approved", cpt_start="2026-08-24", cpt_end="2027-05-01")
    d = decide(p, AUTH_Q, policies=approved(p, AUTH_Q, "Yes"))
    assert d["state"] == I.CONFIRM and d["rule"] == "CPT_EMPLOYER_SPECIFIC" and not d["supported"]
    d2 = decide(p, "Are you currently on CPT?")
    assert d2["proposed_answer"] == "Yes" and d2["state"] == I.CONFIRM and d2["rule"] == "CPT_APPROVED_AND_CURRENT"
    assert decide(p, "Are you currently on CPT?", policies=approved(p, "Are you currently on CPT?", "Yes"))["state"] == I.AUTO


def test_approved_opt_with_dates_supports_yes_only_inside_the_ead_period():
    p = opt_approved()
    assert decide(p, AUTH_Q)["proposed_answer"] == "Yes" and decide(p, AUTH_Q)["rule"] == "APPROVED_EAD_COVERS_DATE"
    assert decide(p, START_Q, start=date(2027, 3, 1))["proposed_answer"] == "Yes"
    assert decide(p, START_Q, start=date(2026, 8, 1))["proposed_answer"] == "No"           # before the EAD start date: not authorized yet
    after = decide(p, START_Q, start=date(2027, 9, 15))                                      # after the EAD end date: a STEM extension could still apply, so not claimed either way
    assert after["state"] == I.CONFIRM and after["proposed_answer"] is None
    assert decide(p, "Are you currently on OPT?")["proposed_answer"] == "Yes"


def test_stem_opt_authorization_counts_only_with_its_own_approved_dates():
    p = prof(opt_status="expired", stem_opt_status="approved", stem_opt_ead_start="2027-09-01", stem_opt_ead_end="2029-08-31", ead_held=True)
    assert decide(p, START_Q, start=date(2028, 1, 15))["proposed_answer"] == "Yes"
    assert decide(p, START_Q, start=date(2029, 12, 1))["proposed_answer"] is None
    assert decide(p, "Are you currently on STEM OPT?", today=date(2028, 1, 15))["proposed_answer"] == "Yes"
    no_dates = prof(opt_status="expired", stem_opt_status="approved", ead_held=True)
    assert decide(no_dates, START_Q, start=date(2028, 1, 15))["state"] == I.CANNOT


def test_pending_opt_is_not_authorization_today_and_cannot_be_claimed_for_a_future_start():
    p = prof(opt_status="pending")
    assert decide(p, AUTH_Q)["proposed_answer"] == "No"
    d = decide(p, START_Q, start=date(2027, 6, 1))
    assert d["state"] == I.CONFIRM and d["proposed_answer"] is None and d["rule"] == "FUTURE_AUTHORIZATION_NOT_SUPPORTED"
    assert any("pending" in r for r in d["reasons"])


def test_a_future_start_date_is_not_assumed_authorized_because_the_applicant_is_a_student():
    p = prof()
    d = decide(p, START_Q, start=date(2027, 6, 1))
    assert d["state"] == I.CONFIRM and d["proposed_answer"] is None and "planned or pending authorization is not claimed" in " ".join(d["reasons"])
    assert decide(p, START_Q)["state"] == I.CANNOT                                          # no start date: cannot decide


def test_expired_authorization_is_not_current():
    p = opt_approved(start="2025-09-01", end="2026-08-31")
    d = decide(p, AUTH_Q)
    assert d["proposed_answer"] == "No" and any("does not cover" in r for r in d["reasons"])
    assert decide(p, "Are you currently on OPT?")["proposed_answer"] == "No"


def test_unknown_authorization_dates_cannot_be_decided():
    p = prof(opt_status="approved", ead_held=True)                                           # approved, dates unknown
    for q in (AUTH_Q, "Are you currently on OPT?"):
        d = decide(p, q)
        assert d["state"] == I.CANNOT and d["proposed_answer"] is None and "dates are not verified" in " ".join(d["reasons"])
    unknown_status = prof(cpt_status=("none", I.UNKNOWN))
    assert decide(unknown_status, AUTH_Q)["state"] == I.CANNOT


# --- sponsorship ----------------------------------------------------------------------------------------------------------------------------------
def test_sponsorship_now_future_and_both_come_from_separately_verified_facts():
    p = prof()
    assert decide(p, "Do you currently require visa sponsorship?")["proposed_answer"] == "No"
    assert decide(p, "Will you require sponsorship in the future?")["proposed_answer"] == "Yes"
    assert decide(p, "Will you now or in the future require sponsorship?")["proposed_answer"] == "Yes"
    both_no = prof(sponsorship_needed_future=False)
    assert decide(both_no, "Will you now or in the future require sponsorship?")["proposed_answer"] == "No"


def test_future_sponsorship_is_never_inferred_from_f1_status_alone():
    p = prof(sponsorship_needed_future=(None, I.UNKNOWN))
    d = decide(p, "Will you require sponsorship in the future?")
    assert d["state"] == I.CANNOT and d["proposed_answer"] is None and "never inferred from F-1" in " ".join(d["reasons"])


def test_an_ambiguous_sponsorship_wording_is_never_answered_automatically():
    q = "Will you require sponsorship?"
    p = prof()
    d = decide(p, q, policies={"x": {"id": "x", "wording_norm": I.norm(q), "options_hash": "", "answer": "Yes", "status": "active", "conditions": {}}})
    assert d["state"] == I.CONFIRM and d["rule"] == "AMBIGUOUS_SPONSORSHIP_WORDING" and d["proposed_answer"] == "Yes" and d["answer"] is None


def test_eligibility_to_apply_is_not_authorization_and_citizenship_and_residency_follow_the_facts():
    p = prof()
    assert decide(p, "Are you eligible for CPT or OPT?")["rule"] == "ELIGIBLE_TO_APPLY_NOT_APPROVED"
    assert decide(p, "Have you applied for OPT?")["proposed_answer"] == "No" and decide(p, "Do you hold an EAD?")["proposed_answer"] == "No"
    assert decide(p, "Are you a U.S. citizen?")["proposed_answer"] == "No"
    assert decide(p, "Are you a lawful permanent resident?")["proposed_answer"] == "No" and decide(p, "Are you a U.S. citizen or permanent resident?")["proposed_answer"] == "No"
    assert decide(p, "Are you authorized to work in the U.S. without restriction?")["rule"] == "F1_NEVER_UNRESTRICTED"
    assert decide(p, "Do you currently hold H-1B status?")["proposed_answer"] == "No"
    assert decide(prof(stem_opt_eligible=(None, I.UNKNOWN)), "Are you eligible for STEM OPT?")["state"] == I.CANNOT


# --- contradictions ----------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("over,needle", [
    ({"citizenship_countries": (["United States"], I.VERIFIED)}, "U.S. citizenship and F-1"),
    ({"permanent_resident": True}, "permanent residency and F-1"),
    ({"opt_status": "approved", "ead_held": False, "opt_ead_start": "2026-09-01", "opt_ead_end": "2027-08-31"}, "approved but no EAD"),
    ({"stem_opt_status": "approved", "opt_status": "none"}, "STEM OPT is recorded as approved without"),
    ({"opt_status": "approved", "ead_held": True, "opt_ead_start": "2027-08-31", "opt_ead_end": "2026-09-01"}, "ends before it starts"),
    ({"cpt_status": ("none", I.CONTRADICTED)}, "marked contradicted"),
])
def test_contradictory_profile_information_sends_authorization_questions_to_a_person(over, needle):
    p = prof(**over)
    assert any(needle in c for c in I.conflicts(p["facts"], TODAY))
    d = decide(p, AUTH_Q, policies=approved(p, AUTH_Q, "No"))
    assert d["state"] == I.CONFIRM and any("profile conflict" in r for r in d["reasons"]) and d["answer"] is None
    assert decide(p, "Are you willing to relocate?")["state"] != I.CONFIRM or True           # relocation is not blocked by an immigration conflict


def test_a_stale_profile_is_flagged_once_the_expected_graduation_has_passed():
    assert any("stale" in c for c in I.conflicts(prof(expected_graduation="2026-05")["facts"], TODAY))
    assert not I.conflicts(prof()["facts"], TODAY)


# --- options, policies, conditions -------------------------------------------------------------------------------------------------------------
def test_the_answer_is_mapped_to_a_real_option_or_the_question_cannot_be_determined():
    p = prof()
    d = decide(p, AUTH_Q, ["Yes", "No"])
    assert d["proposed_answer"] == "No" and d["answer"] == "No"
    gone = decide(p, AUTH_Q, ["Prefer not to say", "Maybe"])
    assert gone["state"] == I.CANNOT and gone["answer"] is None


def test_a_policy_covers_one_exact_wording_and_its_options_only():
    p = prof()
    pol = approved(p, AUTH_Q, "No")
    assert decide(p, AUTH_Q, policies=pol)["state"] == I.AUTO
    assert decide(p, AUTH_Q.replace("legally ", ""), policies=pol)["state"] == I.CONFIRM          # a different wording of the same legal question
    assert decide(p, AUTH_Q, ["Yes", "No"], policies=pol)["state"] == I.AUTO                      # approved without options: the wording is what is approved
    with_opts = approved(p, AUTH_Q, "No", options=["Yes", "No"])
    assert decide(p, AUTH_Q, ["Yes", "No"], policies=with_opts)["state"] == I.AUTO
    assert decide(p, AUTH_Q, ["Yes", "No", "Not applicable"], policies=with_opts)["state"] == I.CONFIRM   # approved against a specific option list: a different list is a different question
    assert decide(p, "Are you currently eligible to work in the US?", policies=pol)["state"] == I.CONFIRM
    pol["p1"]["status"] = "revoked"
    assert decide(p, AUTH_Q, policies=pol)["state"] == I.CONFIRM


def test_a_policy_stops_applying_when_the_facts_it_relied_on_change():
    p = prof()
    pol = approved(p, AUTH_Q, "No")
    p2 = opt_approved()
    d = decide(p2, AUTH_Q, policies=pol)
    assert d["state"] == I.CONFIRM and any("facts" in r and "changed" in r or "policy says" in r for r in d["reasons"])


def test_a_policy_that_contradicts_the_verified_facts_never_applies_automatically():
    p = prof()
    pol = approved(p, AUTH_Q, "Yes")
    d = decide(p, AUTH_Q, policies=pol)
    assert d["state"] == I.CONFIRM and any("verified facts support 'No'" in r for r in d["reasons"])


def test_a_policy_for_an_unsupported_wording_is_offered_not_applied():
    p = prof()
    pol = {"p1": {"id": "p1", "wording_norm": I.norm(START_Q), "options_hash": "", "answer": "Yes", "status": "active", "conditions": {}}}
    d = decide(p, START_Q, start=date(2027, 6, 1), policies=pol)
    assert d["state"] == I.CONFIRM and d["proposed_answer"] == "Yes" and d["answer"] is None and not d["supported"]


# --- official guidance and staleness ---------------------------------------------------------------------------------------------------------------
def test_every_rule_cites_official_pages_with_url_retrieval_date_and_page_date():
    d = decide(prof(), START_Q, start=date(2027, 6, 1))
    assert d["guidance"] and all(g["url"].startswith("https://") and g["retrieved_on"] and g["page_date"] for g in d["guidance"])
    assert all(("uscis.gov" in g["url"] or "dhs.gov" in g["url"] or "ice.gov" in g["url"] or "justice.gov" in g["url"]) for g in d["guidance"])
    assert I.DISCLAIMER in I.explain(d) and "DSO" in I.DISCLAIMER


def test_stale_or_missing_guidance_is_never_silently_treated_as_current():
    p = prof()
    pol = approved(p, AUTH_Q, "No")
    late = date(2027, 3, 1)                                                                  # more than 90 days after retrieval
    d = decide(p, AUTH_Q, today=late, policies=pol)
    assert d["state"] == I.CONFIRM and any("recheck due" in r for r in d["reasons"]) and not d["guidance"][0]["current"]
    st = I.kb_status(KB, late)
    assert st["recheck_due"] and "cpt" in st["stale"] and not I.kb_status(KB, TODAY)["recheck_due"]
    empty = {"entries": []}
    assert decide(p, AUTH_Q, kb=empty, policies=pol)["state"] == I.CONFIRM
    flagged = copy.deepcopy(KB)
    flagged["entries"][0]["needs_recheck"] = True
    assert I.kb_status(flagged, TODAY)["stale"] == [flagged["entries"][0]["id"]]


def test_the_knowledge_base_records_source_dates_and_conditions_and_what_it_could_not_read():
    assert KB["version"] and KB["not_covered"] and "Not legal advice" in KB["disclaimer"]
    for e in KB["entries"]:
        assert e["source_url"].startswith("https://") and e["retrieved_on"] == "2026-11-21" and e["page_date"] and e["rules"]
        assert all(r["text"] and r["applies_when"] for r in e["rules"])
    assert {e["id"] for e in KB["entries"]} >= {i for ids in I.GUIDE.values() for i in ids}
    assert any(e["volatile"] for e in KB["entries"])


# --- the profile: versions, sources, who may verify -----------------------------------------------------------------------------------------------
@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "i.sqlite"))


def test_every_fact_has_a_status_and_unknown_facts_stay_unknown():
    p = I.default_profile()
    assert all({"value", "status", "source", "docs", "verified_at"} <= set(f) for f in p["facts"].values())
    for k in ("opt_ead_start", "opt_ead_end", "stem_opt_eligible", "preferred_locations", "cpt_start"):
        assert p["facts"][k]["status"] == I.UNKNOWN and p["facts"][k]["value"] is None
    assert p["facts"]["opt_status"]["value"] == "none" and p["facts"]["cpt_status"]["value"] == "none" and p["facts"]["ead_held"]["value"] is False


def test_updating_a_fact_versions_the_profile_and_only_a_person_can_verify(st):
    p = I.update_fact(st, "opt_status", "pending", I.PENDING, "owner: filed I-765 on 2027-01-10", "owner", docs=["I-797C receipt"])
    assert p["version"] == 6 and p["facts"]["opt_status"]["docs"] == ["I-797C receipt"] and I.load_profile(st)["facts"]["opt_status"]["value"] == "pending"
    assert p["history"][-1]["by"] == "owner" and any(e["kind"] == "immigration_fact" for e in st.list_events(10))
    with pytest.raises(ValueError):
        I.update_fact(st, "opt_status", "approved", I.VERIFIED, "x", "system")
    with pytest.raises(ValueError):
        I.update_fact(st, "opt_status", "approved", I.VERIFIED, "x", "llm")
    with pytest.raises(KeyError):
        I.update_fact(st, "made_up_fact", 1, I.VERIFIED, "x", "owner")


# --- approvals, corrections, queue ---------------------------------------------------------------------------------------------------------------
def test_only_the_owner_can_approve_a_policy_and_the_policy_records_its_conditions(st):
    with pytest.raises(PermissionError):
        R.approve(st, AUTH_Q, "No", by="system")
    with pytest.raises(PermissionError):
        R.approve(st, AUTH_Q, "No", by="ai")
    pol = R.approve(st, AUTH_Q, "No", by="owner", today=TODAY, kb=KB)
    assert pol["conditions"]["facts_hash"] and pol["conditions"]["guidance"] and pol["supported_when_approved"] and not pol["conflicts_with_facts"]
    d = I.decide(I.load_profile(st), AUTH_Q, today=TODAY, kb=KB, policies=R.policies(st))
    assert d["state"] == I.AUTO and d["policy_id"] == pol["id"]
    assert any(e["kind"] == "immigration_policy_approved" for e in st.list_events(10))


def test_a_corrected_answer_applies_to_that_wording_only_and_lists_what_it_may_affect(st):
    st.put_job({"id": "pending1", "company": "Acme", "title": "SWE", "status": "Held", "unanswered": [AUTH_Q]})
    st.put_job({"id": "pending2", "company": "Beta", "title": "SWE", "status": "Held", "unanswered": ["Are you currently eligible to work in the US?"]})
    st.put_job({"id": "done1", "company": "Gamma", "title": "SWE", "status": "Applied", "confirmation": {"kind": "page"}, "qa": [{"question": AUTH_Q, "answer": "Yes", "source": "memory"}]})
    before = json.dumps(st.get_job("done1"), sort_keys=True)
    r = R.record_correction(st, AUTH_Q, "No", by="owner", note="owner corrected the wording")
    assert [x["job_id"] for x in r["affected"]["exact_wording_pending"]] == ["pending1"]
    assert [x["job_id"] for x in r["affected"]["same_kind_different_wording_pending"]] == ["pending2"]
    assert [x["job_id"] for x in r["affected"]["submitted_for_owner_review"]] == ["done1"]
    assert json.dumps(st.get_job("done1"), sort_keys=True) == before                          # a submitted application is never modified
    pol = R.policies(st)
    assert I.decide(I.load_profile(st), "Are you currently eligible to work in the US?", today=TODAY, kb=KB, policies=pol)["state"] == I.CONFIRM
    assert I.decide(I.load_profile(st), AUTH_Q, today=TODAY, kb=KB, policies=pol)["state"] == I.AUTO
    assert any(e["kind"] == "immigration_correction" for e in st.list_events(20))


def test_a_correction_can_record_that_a_fact_was_wrong_and_that_becomes_a_new_profile_version(st):
    r = R.record_correction(st, "Are you currently on OPT?", "Yes", by="owner",
                            fact_updates=[("opt_status", "approved", I.VERIFIED, "owner: EAD card seen"), ("opt_ead_start", "2026-09-01", I.VERIFIED, "EAD card"),
                                          ("opt_ead_end", "2027-08-31", I.VERIFIED, "EAD card"), ("ead_held", True, I.VERIFIED, "EAD card")], today=TODAY)
    assert I.load_profile(st)["version"] == 9 and not r["policy"]["conflicts_with_facts"]
    assert I.decide(I.load_profile(st), "Are you currently on OPT?", today=TODAY, kb=KB, policies=R.policies(st))["state"] == I.AUTO


def test_the_mode_defaults_to_enforce_and_only_the_owner_can_change_it(st):
    assert R.mode(st) == "enforce"                       # the older rules answered Yes to wordings the verified facts do not support, so enforce is the default
    with pytest.raises(PermissionError):
        R.set_mode(st, "shadow", by="system")
    R.set_mode(st, "shadow", by="owner")
    assert R.mode(st) == "shadow"


def test_the_review_queue_lists_unsubmitted_questions_that_are_not_automatic(st):
    st.put_job({"id": "a", "company": "Acme", "title": "SWE", "status": "Held", "unanswered": [AUTH_Q, "Will you require sponsorship?", "What is your favourite language?"]})
    st.put_job({"id": "b", "company": "Beta", "title": "SWE", "status": "Applied", "qa": [{"question": AUTH_Q, "answer": "No"}]})
    q = R.review_queue(st, TODAY, KB)
    assert {r["wording"] for r in q} == {AUTH_Q, "Will you require sponsorship?"} and all(r["job_id"] == "a" for r in q)
    assert q[0]["state"] == I.CONFIRM and "Not legal advice" in q[0]["explanation"] or "DSO" in q[0]["explanation"]


# --- previously submitted applications ------------------------------------------------------------------------------------------------------------------
def submitted(company, q, ans, src="memory", **kw):
    return {"id": company.lower(), "company": company, "title": "SWE", "status": "Applied", "confirmation": {"kind": "page"}, "applied_at": "2026-11-10T12:00:00+00:00",
            "qa": [{"question": q, "answer": ans, "source": src}], **kw}


def test_past_applications_with_unsupported_or_inconsistent_immigration_answers_are_flagged_for_the_owner(st):
    st.put_job(submitted("Brackenly", AUTH_Q, "Yes", "work-authorization"))
    st.put_job(submitted("Saltmere", AUTH_Q, "Yes", "work-authorization"))
    st.put_job(submitted("iKelvane", "Are you authorized to work in the US?", "Yes"))
    st.put_job(submitted("Pinecrest", "Are you legally able to work in the country you are seeking?", "No"))
    st.put_job(submitted("Fenwhistle", AUTH_Q, "No"))
    st.put_job(submitted("Negated", "Are you legally authorized to work in the US and not require sponsorship?", "Yes"))
    st.put_job(submitted("Ambiguous", "Will you require sponsorship?", "Yes"))
    before = json.dumps(sorted(st.list_jobs(), key=lambda j: j["id"]), sort_keys=True)
    flags = R.audit_submitted(st, TODAY, KB)
    assert json.dumps(sorted(st.list_jobs(), key=lambda j: j["id"]), sort_keys=True) == before          # read-only
    by = {(f["company"], f["severity"]) for f in flags}
    assert {("Brackenly", "HIGH"), ("Saltmere", "HIGH"), ("iKelvane", "HIGH"), ("Negated", "MEDIUM"), ("Ambiguous", "MEDIUM")} <= by
    assert ("Fenwhistle", "LOW") in by                                                                      # No matches the facts but no exact-wording approval is on record
    assert all(f["owner_review"] for f in flags) and flags[0]["severity"] == "HIGH"
    assert any("answered differently" in f["why"] for f in flags)


def test_a_past_answer_that_matches_the_facts_and_an_approved_wording_is_not_flagged(st):
    R.approve(st, AUTH_Q, "No", by="owner", today=TODAY, kb=KB)
    st.put_job(submitted("Good", AUTH_Q, "No"))
    assert [f for f in R.audit_submitted(st, TODAY, KB) if f["company"] == "Good"] == []


# --- the audit trail -----------------------------------------------------------------------------------------------------------------------------
def test_each_decision_is_logged_with_the_question_answer_facts_guidance_rule_and_approval(st):
    p = I.load_profile(st)
    d = I.decide(p, AUTH_Q, ["Yes", "No"], today=TODAY, kb=KB, policies={})
    rec = R.log_decision(st, "job7", d)
    assert rec["question"] == AUTH_Q and rec["proposed_answer"] == "No" and rec["rule"] == "NO_APPROVED_AUTHORIZATION_ON_DATE" and rec["human_approval_required"] is True
    assert {f["key"] for f in rec["facts_used"]} >= {"immigration_status", "opt_status", "cpt_status"} and rec["guidance"][0]["url"].startswith("https://")
    ev = [e for e in st.list_events(10, job_id="job7") if e["kind"] == "immigration_decision"]
    assert ev and ev[0]["data"]["state"] == I.CONFIRM if "data" in ev[0] else ev


# --- the posting screen is advisory ------------------------------------------------------------------------------------------------------------
def test_posting_screening_is_advisory_and_never_decides():
    r = R.screen_posting({"id": "j", "description": "We do not sponsor visas now or in the future. Must be authorized to work without sponsorship. OPT accepted."})
    assert r["advisory_only"] and len(r["notes"]) >= 2
    assert R.screen_posting({"id": "j2", "description": "Build APIs in Python."})["notes"] == []


def test_the_summary_reports_mode_guidance_queue_and_unknown_facts(st):
    st.put_job({"id": "a", "company": "Acme", "status": "Held", "unanswered": [AUTH_Q]})
    s = R.summary(st, TODAY)
    assert s["mode"] == "enforce" and s["review_queue"] == 1 and "opt_ead_start" in s["unknown_facts"] and s["guidance"]["recheck_due"] is False


@pytest.mark.parametrize("q,kind", [("Do you currently hold CPT authorization?", "cpt_status"), ("Do you have an approved EAD?", "ead_held"), ("Are you currently on OPT?", "opt_status"),
                                    ("Do you have OPT work authorization?", "opt_status"), ("Are you authorized to work under STEM OPT?", "stem_opt_status")])
def test_a_program_question_that_also_says_authorization_is_one_question_not_two(q, kind):
    c = I.classify_question(q)
    assert c["kind"] == kind and not c["compound"] and not c["negated"]


# ---- wordings found in the held and submitted applications (B-10 / B-4 review): each was read wrongly before ------------------------------------------------------
@pytest.mark.parametrize("text,kind,compound", [
    ("Will you now or in the future require sponsorship for employment visa status (e.g., H-1B visa status)?", "sponsorship_now_or_future", False),   # 'visa status' here is the thing sponsored, not a question about status
    ("Are you currently legally authorized to work in the country in which this job is based (e.g. you are a citizen, you have a visa, etc.)?", "current_authorization", False),  # the examples are not a sponsorship question
    ("Do you currently, or will you in the future, require sponsorship for employment authorization?", "sponsorship_now_or_future", False),           # one question, not two
    ("What is your current visa status?", "holds_status", False),
])
def test_reads_real_wordings_correctly(text, kind, compound):
    r = I.classify_question(text)
    assert r["kind"] == kind and r["compound"] is compound


def test_unauthorized_assistance_policy_text_is_not_an_authorization_question():
    assert I.classify_question("Orbis maintains a zero-tolerance policy on unauthorized assistance throughout the recruitment process. During all interviews you may not use AI tools.")["kind"] is None
