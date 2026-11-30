"""Wave B: match skills, the graduating-class filter, the own-employer patterns, reply drafts and prep fallbacks come from profile.yml /
bank.yml. With the developer fixture loaded they equal what the code used to hard-code (golden_wave_b.json, generated from the old code);
with no profile nothing personal is assumed and nothing crashes."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

from jobai import evidence, filters, gmail_sync, prep
from jobai import profile as P

from tests import applicant as F

ROOT = Path(__file__).resolve().parents[1]
DEV = ROOT / "tests" / "fixtures" / "profile_dev"


def _golden():
    return json.loads((DEV / "golden_wave_b.json").read_text(encoding="utf-8"))


def _dev_yaml(name: str) -> dict:
    return yaml.safe_load((DEV / name).read_text(encoding="utf-8")) if (DEV / name).exists() else {}


_CLASS_TEXTS = [t.format(y=y) for y in range(2000, 2036) for t in (
    "Open to the Class of {y}.", "class of {y}", "{y} new grads welcome", "{y} graduates", "{y} grad", "graduating in {y}",
    "graduated by May {y}", "graduation between Dec {y}", "May {y} graduates", "December {y} grad", "Spring {y} graduates", "fall {y} grad",
    "Class of {y} and 2027 grads", "Class of {y}; also open to 2028", "We hired {y} interns", "Founded in {y}.", "summer {y} graduate program")]


def _employer_questions(prof: dict, near_misses: bool = False) -> list[str]:
    """Questions naming the applicant's own school, employer and roles, plus ones that must not match (built from the profile, never typed).
    near_misses adds one question per employment_history pattern: the pattern's own text, or for a whole-word pattern ("\\bxyz\\b") a longer
    word that merely starts with it ("xyzh state"), so the word boundary is exercised."""
    edu = (prof.get("education") or [{}])[0]
    school, short = str(edu.get("school", "")).lower(), str(edu.get("school_short", "")).lower()
    roles = [str(e.get("role", "")).split(",")[0].lower() for e in prof.get("_experience", [])]
    qs = [f"have you worked at the {school}?", f"are you a current employee of {short}?", f"have you worked at {short}'s library?"] if school else []
    qs += [f"are you a former {r}?" for r in roles if r]
    if prof.get("current_role", {}).get("title"):
        qs.append(f"have you worked as an {prof['current_role']['title'].lower()} here?")
    if near_misses:
        for pat in (prof.get("employment_history") or {}).get("patterns") or []:
            word = re.fullmatch(r"\\b(\w+)\\b", str(pat))
            qs.append(f"have you worked at {word.group(1)}h state?" if word else f"have you worked at the {pat}?")
    return qs + ["have you been employed by carrowfeast?", "are you currently a glimmerfall employee?", "have you worked at marrowdale state?",
                 "are you a former employee of wexmoor?", "currently employed by acme utility", "have you worked at the university of marrowdale?"]


def _with_experience(prof: dict, bank: dict) -> dict:
    return {**prof, "_experience": bank.get("experience") or []}


# --- equivalence with the developer fixture (developer-only: skipped without tests/fixtures/profile_dev) -------------------------------------
@pytest.mark.usefixtures("dev_profile_class")
class TestGoldenWaveB:
    def test_match_skills_are_unchanged(self):
        from jobai import filters
        G = _golden()
        assert filters.MY_SKILLS == set(G["my_skills"])
        assert filters.OTHER_SKILLS == set(G["other_skills"])
        assert filters._ALL == set(G["my_skills"]) | set(G["other_skills"])
        assert filters.SKILL_VOCABULARY == filters._ALL                   # the generic vocabulary is exactly the old union

    @pytest.mark.parametrize("text", _CLASS_TEXTS)
    def test_graduating_class_filter_matches_exactly_what_it_used_to(self, text):
        from jobai import filters
        G = _golden()
        old = bool(re.search(G["old_class"], text, re.I)) and not re.search(G["current_class"], text)
        new = bool(filters.OLD_CLASS and re.search(filters.OLD_CLASS, text, re.I)) and not re.search(filters.CURRENT_CLASS, text)
        assert new == old, text

    @pytest.mark.parametrize("q", _employer_questions(_with_experience(_dev_yaml("profile.yml"), _dev_yaml("bank.yml")), near_misses=True))
    def test_own_employer_patterns_match_exactly_what_they_used_to(self, q):
        from jobai import evidence
        assert bool(evidence.own_employer_rx().search(q)) == bool(re.search(_golden()["employer_rx"], q)), q

    def test_reply_drafts_are_unchanged(self):
        from jobai import gmail_sync
        G = _golden()
        job = G["reply_job"]
        assert gmail_sync.reply_draft(job, "interview") == G["reply_interview"]
        assert gmail_sync.reply_draft(job, "oa") == G["reply_oa"]
        assert gmail_sync.reply_draft(job, "rejected") is None

    def test_prep_fallbacks_are_unchanged(self):
        from jobai import prep
        G = _golden()
        assert prep.DESIGN["Full Stack"] == G["prep_design_full_stack"]
        gap = next(g for g in prep._stack("We use Kotlin and Python.")["gaps"] if g["skill"] == "kotlin")
        close, ramp = prep._CLOSE.get("kotlin") or G["prep_gap_default"]
        assert gap["talking_point"] == prep._GAP.format(s="kotlin", close=close, ramp=ramp)

    def test_product_code_holds_none_of_the_developers_values(self):
        prof = _dev_yaml("profile.yml")
        edu = prof["education"][0]
        words = [p.replace("\\b", "") for p in prof["employment_history"]["patterns"] if re.fullmatch(r"(\\b)?[a-z]+(\\b)?", p)]
        leaks = (prof["identity"]["first_name"], prof["identity"]["last_name"], prof["identity"]["phone"][-8:], edu["school_short"],
                 prof["reply_drafts"]["time_zone"], *[w if len(w) > 4 else w.upper() for w in words])
        for mod in (filters, gmail_sync, evidence, prep):
            src = Path(mod.__file__).read_text(encoding="utf-8")
            for leak in leaks:
                assert leak not in src, (mod.__name__, leak)


# --- the same views with the session's fictional profile ---------------------------------------------------------------------------------
def test_graduating_class_verdict_in_check_eligibility():
    assert filters.GRADUATING_CLASS == int(F.GRAD_YEAR) == 2027
    e = filters.check_eligibility("Software Engineer", "For the Class of 2025.", "Full-time")
    assert not e.ok and any("earlier graduating class" in r for r in e.reasons)
    assert filters.check_eligibility("Software Engineer", "For the Class of 2025 or 2027.", "Full-time").ok


def test_match_skills_are_the_fictional_profile_skills():
    assert filters.MY_SKILLS == {s.lower() for s in F.PROFILE["skills"]}
    assert not (filters.MY_SKILLS & filters.OTHER_SKILLS)


@pytest.mark.parametrize("q", _employer_questions(_with_experience(F.PROFILE, F.BANK)))
def test_own_employer_patterns_follow_the_fictional_profile(q):
    edu = F.PROFILE["education"][0]
    own = any(x in q for x in (edu["school"].lower(), edu["school_short"].lower(), "peer tutor", F.TITLE.lower()))
    assert bool(evidence.own_employer_rx().search(q)) == own, q


def test_reply_drafts_use_the_fictional_profile():
    d = gmail_sync.reply_draft({"title": "Software Engineer", "company": "Acme"}, "interview")
    assert F.NAME in d and F.PROFILE["reply_drafts"]["time_zone"] in d and F.PROFILE["reply_drafts"]["interview_context"] in d
    assert gmail_sync.reply_draft({"title": "Software Engineer", "company": "Acme"}, "rejected") is None


# --- the profile views ---------------------------------------------------------------------------------------------------------------------
def _prof(tmp_path: Path, data: dict) -> P.Profile:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "profile.yml").write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return P.Profile(tmp_path)


def test_match_skills_are_lowercased_and_skip_empty_entries(tmp_path):
    assert P.match_skills(_prof(tmp_path, {"skills": [" Python", "SQL", "", "ask_each_time", "React Native"]})) == {"python", "sql", "react native"}
    assert P.match_skills(P.Profile(None)) == set()


def test_graduating_class_is_optional_and_validated(tmp_path):
    assert P.graduating_class(_prof(tmp_path / "a", {"preferences": {"graduating_class": 2030}})) == 2030
    assert P.graduating_class(_prof(tmp_path / "b", {"preferences": {}})) is None
    with pytest.raises(P.ProfileError):
        P.graduating_class(_prof(tmp_path / "c", {"preferences": {"graduating_class": "soon"}}))
    assert filters.old_class_pattern(None) is None
    old, cur = filters.old_class_pattern(2030)
    assert re.search(old, "class of 2029", re.I) and not re.search(old, "class of 2030", re.I) and re.search(cur, "2031 grads")


def test_employer_patterns_add_the_current_role_and_reject_bad_regex(tmp_path):
    p = _prof(tmp_path / "a", {"employment_history": {"patterns": [r"\bacme\b"]}, "current_role": {"company": "Example Coffee Co.", "title": "Barista"}})
    assert P.employer_patterns(p) == [r"\bacme\b", re.escape("example coffee co."), "barista"]
    with pytest.raises(P.ProfileError):
        P.employer_patterns(_prof(tmp_path / "b", {"employment_history": {"patterns": ["(unclosed"]}}))


def test_examples_carry_the_new_fields(tmp_path):
    ex = ROOT / "examples"
    d = tmp_path / "ex"
    d.mkdir()
    (d / "profile.yml").write_text((ex / "profile.example.yml").read_text(encoding="utf-8"), encoding="utf-8")
    (d / "bank.yml").write_text((ex / "bank.example.yml").read_text(encoding="utf-8"), encoding="utf-8")
    p = P.Profile(d)
    assert P.match_skills(p) == {"python", "sql", "react"} and P.graduating_class(p) == 2028
    assert P.employer_patterns(p)[:2] == ["example coffee", "barista"]
    assert P.reply_drafts(p)["time_zone"] == "Central Time" and P.reply_drafts(p)["name"] == "Alex Example"


def test_product_code_no_longer_holds_these_personal_values():
    for mod, leaks in ((filters, ("2027", "202[78]", "B-9")), (evidence, ("2027",)), (prep, ("pharmacy", "related backend, database and Python work"))):
        src = Path(mod.__file__).read_text(encoding="utf-8")
        for leak in leaks:
            assert leak not in src, (mod.__name__, leak)


# --- no profile at all: a fresh install ------------------------------------------------------------------------------------------------------
def test_with_no_profile_nothing_personal_is_assumed_and_nothing_crashes(tmp_path):
    (tmp_path / "profile").mkdir()
    script = textwrap.dedent("""
        from jobai import evidence, filters, gmail_sync, prep
        assert filters.MY_SKILLS == set() and filters.OTHER_SKILLS == set(filters.SKILL_VOCABULARY)
        assert filters.GRADUATING_CLASS is None and filters.OLD_CLASS is None
        pct, mine, missing = filters.score_match("Software Engineer", "Python, SQL, React and Docker. Class of 2024 new grads.")
        assert pct == 0 and mine == [] and "python" in missing
        e = filters.check_eligibility("Software Engineer", "Open to the Class of 2024 new grads.", "Full-time")
        assert e.ok and not any("graduating class" in r for r in e.reasons), e
        job = {"title": "Software Engineer", "company": "Acme"}
        d = gmail_sync.reply_draft(job, "interview")
        assert d.endswith("schedule.\\n\\nBest,") and "For context" not in d and "Time" not in d, d
        assert gmail_sync.reply_draft(job, "oa").endswith("need it.\\n\\nBest,")
        assert evidence.own_employer_rx() is None
        owner = {"owner_confirmed": {"employment_history_complete": True}}
        assert evidence.decide("Have you worked at Carrowfeast?", ["Yes", "No"], owner).status == evidence.ESCALATE
        assert prep.DESIGN["Full Stack"][0].startswith("Design an admin dashboard")
        gap = prep._stack("We use Kotlin.")["gaps"][0]["talking_point"]
        assert "Closest real experience" not in gap and gap.startswith("I have not used kotlin"), gap
        print("OK")
    """)
    env = {**os.environ, "JOBAI_HOME": str(tmp_path), "JOBAI_PROFILE_DIR": str(tmp_path / "profile"),
           "PYTHONPATH": os.pathsep.join([str(ROOT / "src"), os.environ.get("PYTHONPATH", "")])}
    r = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=120, cwd=tmp_path, encoding="utf-8", errors="replace")
    assert r.returncode == 0 and r.stdout.strip().endswith("OK"), r.stderr[-2000:]
