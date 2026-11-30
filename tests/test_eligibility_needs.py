"""The job filters follow the applicant's own work-authorization facts (profile.eligibility_needs), not one built-in assumption.

Unknown facts count as the restrictive case, so a blank profile filters exactly as cautiously as before. Fictional applicants only."""
from __future__ import annotations

import pytest
import yaml

from jobai import fit, profile, sponsorship
from jobai.filters import block_kind, check_eligibility

NEEDS_VISA = {"needs_sponsorship": True, "us_citizen": False, "us_person": False, "clearance": False}
CITIZEN = {"needs_sponsorship": False, "us_citizen": True, "us_person": True, "clearance": False}
CLEARED = {**CITIZEN, "clearance": True}
NO_SPONSOR_ONLY = {"needs_sponsorship": False, "us_citizen": False, "us_person": False, "clearance": False}   # e.g. an EAD holder

NO_SPONSOR_JD = "Build APIs in Python. We are unable to sponsor visas now or in the future."
CITIZEN_JD = "Build APIs in Python. Must be a U.S. citizen."
CLEARANCE_JD = "Build APIs in Python. Active security clearance required."
ITAR_JD = "Build APIs in Python. This work is subject to ITAR."
UNRESTRICTED_JD = "Build APIs in Python. You must be authorized to work in the United States on a permanent basis."


def E(jd, needs, hint="", company=""):
    return check_eligibility("Software Engineer", jd, "New Grad", hint, company, needs=needs)


def test_block_kind_names_the_fact_each_phrase_asks_for():
    assert block_kind("security clearance") == "clearance"
    assert block_kind("ts/sci") == "clearance"
    assert block_kind("ITAR") == "us_person"
    assert block_kind("U.S. persons") == "us_person"
    assert block_kind("must be a U.S. citizen") == "us_citizen"
    assert block_kind("green card holders only") == "us_citizen"


def test_applicant_who_needs_sponsorship_is_still_blocked_by_no_sponsorship():
    e = E(NO_SPONSOR_JD, NEEDS_VISA)
    assert not e.ok and e.state == "ineligible" and e.sponsorship == "denied"
    assert any("no sponsorship" in r for r in e.reasons)


@pytest.mark.parametrize("needs", [CITIZEN, NO_SPONSOR_ONLY])
def test_applicant_who_needs_no_sponsorship_is_not_blocked_by_no_sponsorship(needs):
    e = E(NO_SPONSOR_JD, needs)
    assert e.ok and e.state == "eligible"
    assert e.sponsorship == "denied"                       # still recorded: the posting does rule sponsorship out
    assert any("do not need it" in c for c in e.cautions)


def test_source_hint_no_sponsorship_follows_the_profile():
    assert not E("Build APIs.", NEEDS_VISA, hint="does not offer sponsorship").ok
    assert E("Build APIs.", NO_SPONSOR_ONLY, hint="does not offer sponsorship").ok


def test_citizenship_requirement_blocks_unless_the_profile_says_citizen():
    assert not E(CITIZEN_JD, NEEDS_VISA).ok
    assert not E(CITIZEN_JD, NO_SPONSOR_ONLY).ok          # needing no sponsorship is not citizenship
    e = E(CITIZEN_JD, CITIZEN)
    assert e.ok and any("you meet it" in c for c in e.cautions)
    assert not E("Build APIs.", NO_SPONSOR_ONLY, hint="U.S. citizenship required").ok
    assert E("Build APIs.", CITIZEN, hint="U.S. citizenship required").ok


def test_clearance_needs_a_clearance_even_for_a_citizen():
    assert not E(CLEARANCE_JD, CITIZEN).ok
    assert E(CLEARANCE_JD, CLEARED).ok


def test_itar_passes_a_us_person():
    assert not E(ITAR_JD, NEEDS_VISA).ok
    assert E(ITAR_JD, CITIZEN).ok
    assert E(ITAR_JD, {**NO_SPONSOR_ONLY, "us_person": True}).ok


def test_defense_contractor_blocks_unless_citizen():
    assert not E("Build APIs.", NEEDS_VISA, company="Lockheed Martin").ok
    e = E("Build APIs.", CITIZEN, company="Lockheed Martin")
    assert e.ok and any("defense" in c for c in e.cautions)


def test_unrestricted_authorization_wording_needs_review_only_when_sponsorship_is_needed():
    assert E(UNRESTRICTED_JD, NEEDS_VISA).state == "needs_review"
    assert E(UNRESTRICTED_JD, CITIZEN).state == "eligible"


def test_other_filters_do_not_change_with_the_profile():
    for needs in (NEEDS_VISA, CITIZEN):
        assert not check_eligibility("Software Engineer Intern", "", "Intern", needs=needs).ok
        assert not check_eligibility("Senior Software Engineer", "", "New Grad", needs=needs).ok


# --- the profile view ------------------------------------------------------------------------------------------------------------------
def _profile_dir(tmp_path, work_authorization: dict):
    d = tmp_path / "profile"
    d.mkdir()
    (d / "profile.yml").write_text(yaml.safe_dump({"schema_version": 1, "status": "confirmed",
                                                   "identity": {"first_name": "Alex", "last_name": "Example", "email": "alex@example.com"},
                                                   "work_authorization": work_authorization}), encoding="utf-8")
    return d


@pytest.mark.parametrize("wa, expected", [
    ({}, NEEDS_VISA),                                                          # blank: restrictive
    ({"requires_sponsorship_now": "No", "requires_sponsorship_future": None}, NEEDS_VISA),   # future unknown: still restrictive
    ({"requires_sponsorship_now": "No", "requires_sponsorship_future": "Yes"}, NEEDS_VISA),
    ({"requires_sponsorship_now": "No", "requires_sponsorship_future": "No"}, NO_SPONSOR_ONLY),
    ({"requires_sponsorship_now": "No", "requires_sponsorship_future": "No", "us_citizen": "Yes"}, CITIZEN),
    ({"us_citizen": "Yes", "clearance": "Yes"}, {"needs_sponsorship": True, "us_citizen": True, "us_person": True, "clearance": True}),
    ({"us_person": "Yes"}, {**NEEDS_VISA, "us_person": True}),
    ({"us_citizen": "decline_to_answer"}, NEEDS_VISA),
])
def test_eligibility_needs_reads_only_plain_answers(tmp_path, wa, expected):
    assert profile.eligibility_needs(profile.load(_profile_dir(tmp_path, wa))) == expected


def test_default_test_applicant_needs_sponsorship():
    # The fictional default applicant (tests/fixtures/profile_fictional) needs sponsorship later, so existing filter tests keep their meaning.
    assert profile.eligibility_needs() == NEEDS_VISA


# --- fit council and the sponsorship agent -----------------------------------------------------------------------------------------------
GOOD_REPORT = {"ok": True, "coverage": 90, "score": 90, "matched": ["python"], "missing": [], "projects": []}


def _visa_review(monkeypatch, needs):
    monkeypatch.setattr(profile, "eligibility_needs", lambda prof=None: needs)
    job = {"title": "Software Engineer", "description": "Python APIs.", "sponsorship": "denied", "company": "Example Co", "match": 90}
    return fit.review(job, GOOD_REPORT)


def test_fit_visa_veto_follows_the_profile(monkeypatch):
    assert "sponsorship ruled out" in _visa_review(monkeypatch, NEEDS_VISA)["vetoes"]
    clear = _visa_review(monkeypatch, NO_SPONSOR_ONLY)
    assert "sponsorship ruled out" not in clear["vetoes"]
    visa = next(a for a in clear["agents"] if a["role"] == "Visa and eligibility")
    assert visa["score"] == 100


def test_sponsorship_agent_rules_out_by_the_profile():
    denied, restricted = {"status": "denied"}, {"status": "restricted"}
    assert sponsorship._rules_out(denied, NEEDS_VISA)
    assert not sponsorship._rules_out(denied, NO_SPONSOR_ONLY)
    assert sponsorship._rules_out(restricted, NO_SPONSOR_ONLY)
    assert not sponsorship._rules_out(restricted, CITIZEN)
    assert not sponsorship._rules_out({"status": "likely"}, NEEDS_VISA)


def test_sponsorship_ranking_is_neutral_when_not_needed(monkeypatch):
    job = {"title": "Software Engineer", "description": "We are unable to sponsor visas.", "company": "Example Co"}
    assert sponsorship.rank_key(job)[0] == 3                  # denied sorts late for someone who needs sponsorship
    monkeypatch.setattr(profile, "eligibility_needs", lambda prof=None: NO_SPONSOR_ONLY)
    assert sponsorship.rank_key(job) == (0, 0)
