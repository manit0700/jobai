"""Phase 6: eligibility is one explainable verdict (eligible / ineligible / needs_review), the wordings that rule out an F-1 student are caught,
and match scores are not moved by everyday English words that happen to be skill names."""
from datetime import date

import httpx
import pytest

from jobai import capability, decision, pipeline, recovery, sourcing
from jobai.config import load_config
from jobai.filters import _present, check_eligibility, graduate_degree_required, outside_us, score_match, years_required
from jobai.store import SqliteStore

T = "Software Engineer, New Grad"


def verdict(text, title=T, **kw):
    return check_eligibility(title, text, "New Grad", **kw)


# --- wordings that rule the role out -------------------------------------------------------------------------------------------------
INELIGIBLE = [
    "U.S. citizenship is required for this role.", "Must be a United States citizen.", "US Citizens and Green Card holders only.",
    "Applicants must be U.S. citizens or permanent residents.", "Ability to obtain and maintain a security clearance is required.",
    "Candidates must be eligible for a Secret clearance.", "Public Trust clearance required.", "Only candidates who are U.S. citizens will be considered.",
    "This position is subject to export control regulations and requires US person status.",
    "We cannot sponsor H-1B visas.", "We will not sponsor H-1B petitions for this role.", "We are not able to sponsor visas at this time.",
    "Sponsorship is not available for this position.", "Not eligible for visa sponsorship.", "We do not sponsor work visas.", "No H-1B sponsorship.",
    "This role does not offer immigration sponsorship.", "We are unable to provide sponsorship for employment visas.",
    "Candidates must be authorized to work in the US without employer sponsorship, now or in the future.",
    "Must be legally authorized to work in the United States without company sponsorship.",
    "Eligibility to work in the US without visa sponsorship is required.", "You must not require sponsorship now or in the future.",
    "Applicants will not now or in the future require visa sponsorship.",
    "Class of 2025 graduates only.", "Open to December 2025 graduates.", "This is for the class of 2026.",
    "At least three years of professional experience is required.", "Experience: 3+ years building backend services.", "Requires 5 years of experience.",
    "Minimum of 3 years' experience in Python.", "We require a Master's degree in Computer Science.", "PhD in a related field is required.",
]


@pytest.mark.parametrize("text", INELIGIBLE)
def test_these_wordings_rule_the_role_out(text):
    e = verdict(text)
    assert e.state == "ineligible" and not e.ok and e.reasons, (text, e)


# --- wordings that must NOT rule it out -----------------------------------------------------------------------------------------------
ELIGIBLE = [
    "We sponsor visas for the right candidates.", "Open to candidates requiring sponsorship.", "Plan C: we move fast. Go beyond expectations.",
    "No prior experience required; 0-2 years of experience.", "2+ years of experience in Python.", "Class of 2027 graduates welcome.",
    "Class of 2026 and 2027 graduates welcome.", "No security clearance is required.", "Security clearance is not required for this role.",
    "This role does not require a security clearance.", "Bachelor's degree required; Master's degree preferred.", "Bachelor's or Master's degree in CS required.",
    "You will work with U.S. customers.", "Use of secret keys and tokens must be handled securely.", "The company has served customers for 25 years.",
    "We are an Equal Opportunity Employer; citizenship status is not a factor.", "Experience with Python (3 projects) and Docker.",
]


@pytest.mark.parametrize("text", ELIGIBLE)
def test_these_wordings_do_not_rule_the_role_out(text):
    e = verdict(text)
    assert e.state == "eligible" and e.ok and not e.reasons, (text, e.reasons)


@pytest.mark.parametrize("text", ["Security clearance preferred.", "TS/SCI clearance a plus.", "Candidates must be authorized to work in the US on a permanent basis.",
                                  "Must have unrestricted work authorization."])
def test_ambiguous_wording_needs_review_and_says_what_to_clarify(text):
    e = verdict(text)
    assert e.state == "needs_review" and not e.ok and e.reasons and e.sponsorship != "denied", (text, e)


def test_a_hard_reason_wins_over_a_review_reason():
    e = verdict("Security clearance preferred. We cannot sponsor visas.")
    assert e.state == "ineligible" and any("sponsor" in r for r in e.reasons)


def test_the_reasons_quote_the_posting():
    assert "U.S. citizenship is required" in verdict("U.S. citizenship is required.").reasons[0]


# --- experience and degree helpers -----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text,n", [("3+ years of experience", 3), ("five years of professional experience", 5), ("Experience: 4 years", 4),
                                    ("at least three years", 3), ("0-2 years of experience", 0), ("1 year of experience", 1), ("no years", 0),
                                    ("2 years of experience, 5+ years of experience in leadership", 5)])
def test_years_required(text, n):
    assert years_required(text) == n


@pytest.mark.parametrize("text,want", [("Master's degree required", True), ("PhD is a must", True), ("Master's degree preferred", False),
                                       ("Bachelor's degree required, Master's degree preferred", False), ("Bachelor's or Master's required", False),
                                       ("Master's degree or equivalent experience required", False), ("We require a PhD in Physics", True)])
def test_graduate_degree_required(text, want):
    assert graduate_degree_required(text) is want


# --- outside the United States --------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("title,loc,out", [(T, "Bangalore, India", True), (T, "Toronto, ON, Canada", True), ("AI Resident UK/EMEA", "", True),
                                           (T + " (EMEA)", "", True), (T, "London, UK; New York, NY", False), (T, "Paris, TX", False), (T, "Indianapolis, IN", False),
                                           (T, "Austin, TX", False), (T, "Remote - US", False), (T, "", False), ("Software Engineer, EU/US", "", False)])
def test_outside_us(title, loc, out):
    assert bool(outside_us(title, loc)) is out


def test_a_role_outside_the_us_is_ineligible_with_the_place_named():
    e = check_eligibility("AI Resident UK/EMEA", "Python and LLM work.", "New Grad")
    assert e.state == "ineligible" and "outside the United States" in e.reasons[0]


# --- match scores -------------------------------------------------------------------------------------------------------------------------
def test_everyday_words_do_not_move_the_match_score():
    prose = "Go to market. Go beyond expectations. The rest of the team will react quickly. Plan C. Express your views. A spark of swift change."
    assert score_match("Software Engineer", prose) == (0, [], [])


@pytest.mark.parametrize("text,skill", [("We use Python, Go and Rust", "go"), ("Experience with C/C++ and Python", "c"), ("RESTful services", "rest"),
                                        ("MongoDB, Express.js, React", "express"), ("Apache Spark and Kafka", "spark"), ("Swift and Kotlin for iOS apps", "swift"),
                                        ("Flutter and Dart apps", "dart"), ("AWS Lambda and S3", "lambda"), ("LLM agents with RAG", "agents"),
                                        ("React and Node.js", "react")])
def test_the_technical_form_of_a_skill_still_counts(text, skill):
    pct, mine, missing = score_match("Software Engineer", text)
    assert skill in mine + missing, (text, mine, missing)


def test_the_plain_skill_check_used_for_truthfulness_is_unchanged():
    assert _present("go", "built services in Go") and _present("react", "react quickly") and _present("spark", "a Spark job")


# --- the verdict applied to jobs -----------------------------------------------------------------------------------------------------------
@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "p6.sqlite"))


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr(sourcing, "fetch_description", lambda *a, **k: "")


BASE = {"company": "Acme", "location": "Austin, TX", "posted": date.today().isoformat(), "source": "SimplifyJobs", "apply_url": "", "category": "Software",
        "sponsorship_hint": "", "ats": "other", "title": T}
JD = "Build Python APIs with FastAPI and Docker. "


def ingest(st, *posts):
    return sourcing.ingest(st, load_config(), list(posts), client=httpx.Client())


def post(n, desc, **kw):
    return {**BASE, "company": f"{n.title()} Systems", "url": f"https://x.test/{n}", "description": desc, **kw}       # one company per posting: same company and title would dedupe


def stored(st, n):
    return st.get_job(sourcing.job_id_for(f"https://x.test/{n}"))


def test_ingest_stores_the_verdict_and_routes_each_state(st):
    s = ingest(st, post("ok", JD), post("no", JD + "U.S. citizenship is required."), post("maybe", JD + "Security clearance preferred."),
               post("far", JD, location="Bangalore, India"))
    assert (s["eligible"], s["review"], s["skipped"]) == (1, 1, 2)
    ok, no, maybe, far = (stored(st, n) for n in ("ok", "no", "maybe", "far"))
    assert ok["status"] == "Not applied" and ok["eligibility"]["state"] == "eligible" and ok["eligibility"]["reasons"] == []
    assert no["status"] == "Skipped" and no["eligibility"]["state"] == "ineligible" and "citizenship" in no["skip_reasons"][0]
    assert maybe["status"] == "Held" and maybe["last_code"] == decision.REVIEW_CODE and maybe["last_reason"].startswith("needs clarification")
    assert maybe["eligibility"]["state"] == "needs_review" and maybe["skip_reasons"] == []
    assert not far or far["status"] == "Skipped"                                 # screened out before it is stored, or stored as skipped


def test_a_description_found_later_is_judged_the_same_way(st, monkeypatch):
    ingest(st, post("a", ""), post("b", ""), post("c", ""))
    texts = {"https://x.test/a": JD, "https://x.test/b": JD + "No H-1B sponsorship.", "https://x.test/c": JD + "TS/SCI clearance a plus."}
    monkeypatch.setattr(sourcing, "fetch_description", lambda client, url, ats, cache=None: texts[url])
    assert sourcing.backfill(st) == 3
    a, b, c = (stored(st, n) for n in "abc")
    assert (a["status"], b["status"], c["status"]) == ("Not applied", "Skipped", "Held")
    assert c["last_code"] == decision.REVIEW_CODE and b["eligibility"]["state"] == "ineligible" and a["eligibility"]["state"] == "eligible"


def test_a_held_review_job_is_not_requeued_by_recovery(st):
    ingest(st, post("m", JD + "Security clearance preferred."))
    recovery.run(st)
    assert stored(st, "m")["status"] == "Held"


# --- the existing queue is re-judged when it is picked ------------------------------------------------------------------------------------
def queued(st, jid, title=T, desc=JD, **kw):
    st.put_job({"id": jid, "company": jid.title(), "title": title, "description": desc, "ats": "greenhouse", "has_jd": True, "match": 95, "sponsorship": "silent",
                "posted": date.today().isoformat(), "url": f"https://x.test/{jid}", "apply_url": f"https://x.test/{jid}", "status": "Not applied", "attempts": 0,
                "matched": [], "missing": [], "type": "New Grad", "source": "t", "location": "Austin, TX", **kw})


def test_picking_skips_what_the_stricter_rules_now_rule_out_and_holds_what_is_unclear(st):
    queued(st, "fine"); queued(st, "nosponsor", desc=JD + "No H-1B sponsorship."); queued(st, "unclear", desc=JD + "Security clearance preferred.")
    ids = {j["id"] for j in pipeline.pick_candidates(st, load_config(), 10)}
    assert st.get_job("nosponsor")["status"] == "Skipped" and st.get_job("unclear")["status"] == "Held"
    assert st.get_job("unclear")["last_code"] == decision.REVIEW_CODE
    assert "nosponsor" not in ids and "unclear" not in ids and "fine" in ids


@pytest.mark.parametrize("title,loc", [("Thermal Engineer I", "Long Beach, CA"), ("GNC Performance Engineer I", "Long Beach, CA"), ("AI Resident UK/EMEA", "")])
def test_the_roles_found_in_the_production_audit_are_not_applied_to(title, loc):
    a = capability.assess({"title": title, "description": "Python and LLM work with APIs, SQL and data pipelines. " * 3, "location": loc, "company": "Acme"})
    assert a["verdict"] == "cannot" and a["cannot"]


def test_capability_reports_review_separately_from_cannot():
    a = capability.assess({"title": T, "description": JD * 3 + "Security clearance preferred.", "company": "Acme", "location": "Austin, TX"})
    assert a["verdict"] != "cannot" and a["review"] and a["cannot"] == []
