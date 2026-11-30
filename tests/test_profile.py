"""profile.yml / bank.yml: the golden equivalence with the values that used to be hard-coded, the never-default rule for work authorization and
self-ID, the per-user data-file lookup, export_current, and the fictional examples."""
from __future__ import annotations

import dataclasses
import json
import os
import re
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from jobai import profile as P

from tests import applicant as F

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def _j(x):
    return json.loads(json.dumps(x, default=lambda o: o.isoformat() if hasattr(o, "isoformat") else list(o) if isinstance(o, (set, tuple)) else str(o)))


def _cfg(email=None):
    """The configuration with applicant_email set (default: the session's APPLICANT_EMAIL; under dev_profile the developer's capture email)."""
    from jobai.config import load_config
    return dataclasses.replace(load_config(), applicant_email=os.environ["APPLICANT_EMAIL"] if email is None else email)


def _golden(dev):
    return dev.golden("golden_old_values.json")


@pytest.fixture
def use_profile(monkeypatch):
    """Point the profile at another folder for one test; the session's developer fixture comes back afterwards."""
    def _use(directory):
        monkeypatch.setenv("JOBAI_PROFILE_DIR", str(directory))
        P.reset()
        return P.current()
    yield _use
    P.reset()


def _write(d: Path, profile: dict | None = None, bank: dict | None = None) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    if profile is not None:
        (d / "profile.yml").write_text(yaml.safe_dump(profile, sort_keys=False), encoding="utf-8")
    if bank is not None:
        (d / "bank.yml").write_text(yaml.safe_dump(bank, sort_keys=False), encoding="utf-8")
    return d


def test_session_reads_the_fictional_fixture_not_the_real_home():
    assert Path(os.environ["JOBAI_PROFILE_DIR"]) == P.profile_dir()
    assert P.profile_dir() not in (Path.home() / ".jobai", Path.home() / ".jobai" / "profile")
    assert P.current().get("identity.name") == F.NAME
    assert P.current().data == F.PROFILE and P.current().bank == F.BANK


# --- golden: the developer fixture reproduces exactly what the code used to hard-code (developer-only: skipped without profile_dev) ---------
def test_golden_build_profile_and_facts(dev_profile):
    from jobai import answers, eligibility, immigration
    GOLDEN = _golden(dev_profile)
    p = answers.build_profile(_cfg())
    assert p.pop("email") == dev_profile.email
    assert _j(p) == GOLDEN["build_profile"]
    assert list(p) == [k for k in GOLDEN["build_profile"]] or set(p) == set(GOLDEN["build_profile"])
    assert sorted(answers.PROTECTED_FACTS) == GOLDEN["protected"]
    assert _j(answers.SKILL_SINCE) == GOLDEN["skill_since"]
    assert eligibility.EMPLOYMENT_FACTS == GOLDEN["employment_facts"]
    assert {q: eligibility.hint(q) for q in GOLDEN["hints"]} == GOLDEN["hints"]
    assert immigration.DEFAULT_FACTS == GOLDEN["default_facts"]
    assert immigration.default_profile() == GOLDEN["default_profile"]


def test_golden_bank(dev_profile):
    from jobai import bank
    g = _golden(dev_profile)["bank"]
    assert bank.SUMMARIES == g["summaries"] and bank.ALIASES == g["aliases"] and bank.TRACK_PROJECTS == g["track_projects"]
    assert [list(x) for x in bank.SKILL_GROUPS] == g["skills"] and all(isinstance(x, tuple) for x in bank.SKILL_GROUPS)
    assert _j(bank.PROJECTS) == g["projects"] and all(isinstance(b, tuple) for p in bank.PROJECTS.values() for b in p["bullets"])
    assert bank.EXPERIENCE == g["experience"] and bank.TRACK_KEYWORDS == g["track_keywords"]
    assert bank.fingerprint() == g["fingerprint"]


def test_golden_prompts_lists_and_signatures(dev_profile):
    from jobai import capability, coverletter, followup, llm_assist, prep, recruiter, resume
    GOLDEN = _golden(dev_profile)
    assert llm_assist.FACTS == GOLDEN["llm_facts"] and llm_assist.SYSTEM == GOLDEN["llm_system"]
    assert _j(capability.CAN_DO) == GOLDEN["can_do"] and _j(capability.CANNOT_DO) == GOLDEN["cannot_do"]
    g = GOLDEN["prep"]
    assert prep.SENIOR_DESIGN == g["senior_design"] and _j(prep._CLOSE) == g["close"] and _j(prep.TOPICS) == g["topics"]
    assert prep.EXTRA_TOPICS == g["extra"] and prep.DEEP_DIVE == g["deep_dive"] and prep.DERIVED == g["derived"]
    assert prep._stories() == g["stories"] and sorted(prep.known_facts()) == g["known"]
    assert followup.CONTACT == GOLDEN["followup_contact"] and _j(followup.PROJECT_LINES) == GOLDEN["followup_lines"]
    assert coverletter.PROJECT_LINES == GOLDEN["cover_lines"] and recruiter.HOOKS == GOLDEN["recruiter_hooks"]
    assert resume.APPLICANT_NAME == GOLDEN["resume"]["name"] and resume.OLD_EMAIL == GOLDEN["resume"]["old_email"]
    import hashlib
    assert hashlib.sha256(resume.TEMPLATE.read_text(encoding="utf-8").encode()).hexdigest() == GOLDEN["resume"]["template_sha256"]


JOBS = [
    {"id": "j1", "title": "Software Engineer, New Grad", "company": "Acme", "track": "SWE", "applied_at": "2026-11-01T10:00:00+00:00",
     "status": "Applied", "description": "We build REST APIs in Python and PostgreSQL. Requirements: Python, SQL, Docker. Nice to have: Kubernetes, Go.",
     "sponsorship": "silent", "match": 70, "source": "x"},
    {"id": "j2", "title": "Machine Learning Engineer", "company": "Beta Labs", "track": "ML", "applied_at": "2026-10-01T10:00:00+00:00",
     "status": "Phone Screen", "description": "Requirements: PyTorch, TensorFlow, Spark, Airflow, Scala, AWS. Class of 2027 welcome. Entry level.",
     "sponsorship": "explicit", "match": 60, "source": "board"},
    {"id": "j3", "title": "Senior Backend Engineer", "company": "Gamma", "track": "Backend", "applied_at": "2026-09-01T10:00:00+00:00",
     "status": "Interviewing", "description": "5+ years experience required. Kafka, Java, Spring, GraphQL, Terraform. Firmware embedded FPGA CUDA.",
     "sponsorship": "denied", "match": 40, "source": "board"},
    {"id": "j4", "title": "Full Stack Developer", "company": "Delta", "track": "Full Stack", "status": "OA / Assessment",
     "description": "React TypeScript Node.js Express. Vue and Angular a plus.", "applied_at": "2026-11-20T10:00:00+00:00", "match": 80},
    {"id": "j5", "title": "AI Engineer", "company": "Epsilon", "track": "AI", "status": "Applied", "description": "LLM RAG LangChain agents",
     "applied_at": "2026-11-10T10:00:00+00:00"},
    {"id": "j6", "title": "Data Engineer", "company": "Zeta", "track": "Data", "status": "Applied", "description": "ETL pipelines dbt snowflake SQL pandas",
     "applied_at": "2026-11-10T10:00:00+00:00", "contact_email": "a@b.c"},
]


def test_golden_generated_drafts(dev_profile):
    from jobai import capability, coverletter, fit, followup, prep, recruiter
    GOLDEN = _golden(dev_profile)
    assert {j["id"]: {k: v for k, v in recruiter.compose(j).items() if k != "created_at"} for j in JOBS} == GOLDEN["recruiter"]
    assert _j({j["id"]: {s: followup.draft(j, s) for s in (1, 2, 3)} for j in JOBS}) == GOLDEN["followup"]
    names = [v[0] for v in yaml.safe_load((dev_profile.fixture / "bank.yml").read_text(encoding="utf-8"))["messages"]["followup_project_lines"].values()]
    edits = [{}, {"projects": [{"name": names[4]}, {"name": names[2]}]}, {"projects": [names[5]]}]          # the inputs the golden was captured with
    assert {j["id"]: [coverletter.fallback_text(j, e) for e in edits] for j in JOBS} == GOLDEN["cover_fallback"]
    months = ("January", "February", "March", "April", "May ", "June", "July", "August", "September", "October", "November", "December")
    tex = coverletter.render_tex(_cfg(), "Dear Hiring Team,\n\nBody & text 100%.\n\nSincerely,\nX")
    assert "\n".join(ln for ln in tex.splitlines() if not any(m in ln for m in months) or "Dear" in ln) == GOLDEN["cover_tex"]
    assert _j({j["id"]: prep.build(j) for j in JOBS}) == GOLDEN["prep_build"]
    assert _j({j["id"]: capability.assess(j) for j in JOBS}) == GOLDEN["capability"]
    report = {"coverage": 90, "ok": True, "missing": ["Kubernetes"], "projects": [names[0]]}
    assert _j({j["id"]: fit.review(j, report) for j in JOBS}) == GOLDEN["fit"]


# --- SAFETY: work authorization, sponsorship, citizenship, visa, CPT/OPT/EAD and self-ID are never defaulted ------------------------------------
IDENTITY_ONLY = {"schema_version": 1, "identity": {"name": "Jordan Sample", "first_name": "Jordan", "last_name": "Sample"},
                 "education": [{"school": "Sample Institute of Technology", "grad_year": "2028", "end": [2028, 5]}]}
AUTH_QUESTIONS = ["Will you now or in the future require visa sponsorship?", "Do you currently require sponsorship?",
                  "Are you authorized to work in the US without sponsorship?", "Do you have an EAD?", "Are you currently on CPT or OPT?",
                  "Are you eligible for OPT?", "Have you applied for CPT or OPT?", "Will you be authorized to work at the time of hire?",
                  "Are you a U.S. citizen?", "Do you have an active security clearance?", "Are you a U.S. person under export control regulations?",
                  "What is your visa status?", "What is your country of citizenship?", "Are you legally authorized to work in the United States?"]
SELF_ID_QUESTIONS = ["What is your gender?", "Are you Hispanic/Latino?", "Are you a veteran?", "Do you have a disability?", "What is your race?"]


def test_missing_work_authorization_is_none_never_the_developers(tmp_path, use_profile):
    from jobai import answers
    use_profile(_write(tmp_path / "p", IDENTITY_ONLY))
    p = answers.build_profile(_cfg("alex@example.com"))
    for k in ("authorized_to_work_us", "requires_sponsorship", "us_citizen", "us_person", "clearance", "citizenship_country", "citizenship_text",
              *P.SELF_ID_FIELDS):
        assert p[k] is None, k
    assert all(v is None for k, v in P.rule_facts().items() if k in P.WORK_AUTH_FIELDS)
    blob = json.dumps(p) + json.dumps(P.employment_facts()) + json.dumps(P.immigration_facts()) + json.dumps(P.rule_facts(), default=str)
    for leak in (F.FIRST, F.LAST, F.CITIZENSHIP, "F-1", F.SCHOOL_SHORT, F.ZIP, F.PHONE_DIGITS[:3]):      # nothing from the session's own profile
        assert leak not in blob, leak
    assert set(P.employment_facts()) >= set(P.EMPLOYMENT_FACT_KEYS) and all(v is None for v in P.employment_facts().values())
    f = P.immigration_facts()
    assert set(f) == set(P.IMMIGRATION_FACT_KEYS) and all(x["status"] == "unknown" and x["value"] is None for x in f.values())


@pytest.mark.parametrize("ftype", ["radio", "text"])
def test_missing_facts_hold_every_authorization_and_self_id_question(tmp_path, use_profile, ftype):
    from jobai import answers
    use_profile(_write(tmp_path / "p", IDENTITY_ONLY))
    p = answers.build_profile(_cfg("alex@example.com"))
    for q in AUTH_QUESTIONS + SELF_ID_QUESTIONS:
        f = {"label": q, "type": ftype, "options": ["Yes", "No"] if ftype == "radio" else []}
        assert answers._resolve_rules(dict(f), dict(p)) is None, q
    sel = {"label": "Visa status", "type": "select", "options": ["U.S. Citizen", "F-1 Student Visa", "H-1B"]}
    assert answers._resolve_rules(sel, dict(p)) is None
    country = {"label": "Country of citizenship", "type": "select", "options": ["India", "United States"]}
    assert answers._resolve_rules(country, dict(p)) is None


def test_missing_facts_hold_in_the_immigration_engine_too(tmp_path, use_profile, monkeypatch):
    from jobai import answers, immigration as I
    use_profile(_write(tmp_path / "p", IDENTITY_ONLY))
    monkeypatch.setattr(I, "DEFAULT_FACTS", P.immigration_facts())
    prof = I.default_profile()
    assert prof["version"] == 1 and all(v["status"] == I.UNKNOWN for v in prof["facts"].values())
    kb = I.load_kb()
    for q in AUTH_QUESTIONS:
        d = I.decide(prof, q, ["Yes", "No"], kb=kb)
        assert d["state"] != I.AUTO, (q, d)
    for mode in ("shadow", "enforce"):
        p = answers.build_profile(_cfg("alex@example.com"), {"_immigration": {"mode": mode, "profile": prof, "policies": {}, "kb": kb}})
        for q in AUTH_QUESTIONS:
            assert answers.resolve({"label": q, "type": "radio", "options": ["Yes", "No"]}, p) is None, (mode, q)


def test_missing_facts_give_no_eligibility_hint(tmp_path, use_profile):
    from jobai import eligibility
    use_profile(_write(tmp_path / "p", IDENTITY_ONLY))
    for q in ("Are you legally authorized to work in the United States?", "In which country are you seeking to work?",
              "Are you authorized to work without sponsorship?"):
        assert eligibility.hint(q) is None


def test_a_stated_fact_is_used_and_only_that_one(tmp_path, use_profile):
    from jobai import answers
    prof = {**IDENTITY_ONLY, "work_authorization": {"requires_sponsorship_future": True, "us_citizen": "No"}}      # an unquoted YAML yes is a bool
    use_profile(_write(tmp_path / "p", prof))
    p = answers.build_profile(_cfg("alex@example.com"))
    assert p["requires_sponsorship"] == "Yes"
    f = {"type": "radio", "options": ["Yes", "No"]}
    assert answers._resolve_rules({**f, "label": "Will you now or in the future require visa sponsorship?"}, dict(p)).value == "Yes"
    assert answers._resolve_rules({**f, "label": "Are you authorized to work in the US without sponsorship?"}, dict(p)).value == "No"
    assert answers._resolve_rules({**f, "label": "Are you a U.S. citizen?"}, dict(p)).value == "No"
    assert answers._resolve_rules({**f, "label": "Do you have an EAD?"}, dict(p)) is None          # not stated: still held


# onboard.py (`jobai init`) writes this shape to $JOBAI_HOME/profile.yml: a declined answer is "decline_to_answer"; "ask me each time" is a null value
# listed in ask_each_time. Both must hold, never answer.
ONBOARD_DRAFT = {
    "identity": {"name": "Alex Example", "email": "alex@example.com", "phone": "+1 555 0100", "location": "Springfield, IL", "linkedin": "", "github": "",
                 "website": ""},
    "skills": ["Python", "SQL"], "education": ["Example State University, B.S. Computer Science, 2028"], "confirmed_fields": ["name", "email", "phone"],
    "work_authorization": {"work_country": "United States", "authorized_to_work": "decline_to_answer", "requires_sponsorship_now": None,
                           "requires_sponsorship_future": "decline_to_answer", "visa_status": None},
    "self_id": {"gender": "decline_to_answer", "race_ethnicity": None, "hispanic_latino": None, "veteran": "decline_to_answer", "disability": None},
    "ask_each_time": ["work_authorization.requires_sponsorship_now", "work_authorization.visa_status", "self_id.race_ethnicity",
                      "self_id.hispanic_latino", "self_id.disability"],
    "preferences": {"titles": ["Software Engineer"], "locations": ["Remote"], "remote": "any", "seniority": ["entry"], "salary_floor": None,
                    "excluded_companies": [], "excluded_hosts": []},
    "resume": {"file": "resumes/alex.pdf", "imported_at": "2026-11-26T00:00:00+00:00", "text_extracted": True},
    "status": "draft", "updated_at": "2026-11-26T00:00:00+00:00",
}


def test_onboard_draft_loads_and_decline_or_ask_each_time_holds(tmp_path, use_profile, monkeypatch):
    from jobai import answers
    home = tmp_path / "home"
    _write(home, ONBOARD_DRAFT)
    monkeypatch.delenv("JOBAI_PROFILE_DIR")
    monkeypatch.setenv("JOBAI_HOME", str(home))
    P.reset()
    assert P.profile_dir() == home                                   # onboard's location: $JOBAI_HOME/profile.yml
    p = answers.build_profile(_cfg("alex@example.com"))
    assert p["full_name"] == "Alex Example" and p["phone"] == "+1 555 0100" and p["location"] == "Springfield, IL"
    assert p["linkedin"] is None and p["school"] is None             # empty strings and unparsed education lines are not facts
    for k in ("authorized_to_work_us", "requires_sponsorship", "citizenship_text", *P.SELF_ID_FIELDS):
        assert p[k] is None, k
    assert P.rule_facts()["sponsorship_needed_now"] is None
    for q in AUTH_QUESTIONS + SELF_ID_QUESTIONS:
        assert answers._resolve_rules({"label": q, "type": "radio", "options": ["Yes", "No"]}, dict(p)) is None, q
    P.reset()


@pytest.mark.parametrize("marker", ["decline_to_answer", "ask_each_time", "", "not sure"])
def test_decline_ask_and_unclear_values_never_answer(tmp_path, use_profile, marker):
    from jobai import answers
    wa = {"work_country": "United States", "authorized_to_work": marker, "requires_sponsorship_now": marker, "requires_sponsorship_future": marker,
          "visa_status": marker if marker != "not sure" else None, "us_citizen": marker, "has_ead": marker, "cpt_opt_authorized": marker}
    use_profile(_write(tmp_path / "p", {**IDENTITY_ONLY, "work_authorization": wa}))
    p = answers.build_profile(_cfg("alex@example.com"))
    assert (p["authorized_to_work_us"], p["requires_sponsorship"], p["us_citizen"], p["citizenship_text"]) == (None, None, None, None)
    for q in AUTH_QUESTIONS:
        assert answers._resolve_rules({"label": q, "type": "radio", "options": ["Yes", "No"]}, dict(p)) is None, q


def test_ask_each_time_wins_over_a_stated_value(tmp_path, use_profile):
    from jobai import answers
    prof = {**IDENTITY_ONLY, "work_authorization": {"requires_sponsorship_future": "yes", "requires_sponsorship_now": "no", "us_citizen": "no"},
            "ask_each_time": ["work_authorization.requires_sponsorship_future", "work_authorization.us_citizen"]}
    use_profile(_write(tmp_path / "p", prof))
    p = answers.build_profile(_cfg("alex@example.com"))
    assert p["requires_sponsorship"] is None and p["us_citizen"] is None          # 'now' alone (No) does not answer 'now or in the future'
    assert P.rule_facts()["sponsorship_needed_now"] == "No"


def test_work_authorization_counts_for_the_us_only_when_work_country_is_the_us(tmp_path, use_profile):
    for country, want in (("United States", "No"), ("USA", "No"), ("Canada", None), (None, None), ("US, Canada", None)):
        use_profile(_write(tmp_path / f"p{country}", {**IDENTITY_ONLY, "work_authorization": {"work_country": country, "authorized_to_work": "no"}}))
        assert P.answer_profile()["authorized_to_work_us"] == want, country


def test_protected_facts_cannot_be_overwritten_by_learned_answers():
    from jobai import answers
    p = answers.build_profile(_cfg(), {"requires_sponsorship": "No", "authorized_to_work_us": "Yes", "full_name": "Someone Else", "us_citizen": "Yes"})
    assert (p["requires_sponsorship"], p["authorized_to_work_us"], p["full_name"], p["us_citizen"]) == ("Yes", "No", F.NAME, "No")
    own = P.answer_profile()
    assert (own["requires_sponsorship"], own["authorized_to_work_us"], own["full_name"], own["us_citizen"]) == ("Yes", "No", F.NAME, "No")


def test_empty_profile_folder_holds_contact_questions_too(tmp_path, use_profile):
    from jobai import answers
    use_profile(tmp_path / "nothing-here")
    p = answers.build_profile(_cfg(""))
    for q in ("First Name", "Phone number", "Zip code", "LinkedIn profile", "School", "GPA", "When can you start?", "Salary expectations"):
        assert answers._resolve_rules({"label": q, "type": "text"}, dict(p)) is None, q


# --- schema boundary ---------------------------------------------------------------------------------------------------------------------
def test_bad_files_are_rejected(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "profile.yml").write_text("- just\n- a list\n", encoding="utf-8")
    with pytest.raises(P.ProfileError):
        P.Profile(tmp_path / "a")
    _write(tmp_path / "b", {"schema_version": 99})
    with pytest.raises(P.ProfileError):
        P.Profile(tmp_path / "b")
    _write(tmp_path / "c", {"schema_version": 1, "identity": "Alex"})
    with pytest.raises(P.ProfileError):
        P.Profile(tmp_path / "c")
    _write(tmp_path / "e", {"education": {"school": "X"}})
    with pytest.raises(P.ProfileError):
        P.Profile(tmp_path / "e")
    _write(tmp_path / "d", {"schema_version": 1}, {"schema_version": 1, "skill_since": {"python": "last year"}})
    with pytest.raises(P.ProfileError):
        P.skill_since(P.Profile(tmp_path / "d"))


def test_home_resolution(monkeypatch, tmp_path):
    monkeypatch.delenv("JOBAI_PROFILE_DIR")
    monkeypatch.setenv("JOBAI_HOME", str(tmp_path / "h"))
    assert P.profile_dir() == tmp_path / "h"                          # onboard writes $JOBAI_HOME/profile.yml
    _write(tmp_path / "h" / "profile", {"schema_version": 1})
    assert P.profile_dir() == tmp_path / "h" / "profile"              # a profile/ folder with its own profile.yml is used when present
    monkeypatch.delenv("JOBAI_HOME")
    assert P.profile_dir() in (Path.home() / ".jobai", Path.home() / ".jobai" / "profile")


# --- per-user data files ---------------------------------------------------------------------------------------------------------------
def test_data_files_prefer_the_profile_folder_then_the_bundled_copy(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBAI_PROFILE_DIR", str(tmp_path))
    for kind, name in P.DATA_FILES.items():
        assert P.data_file(kind) == P.BUNDLED_DATA / name
        (tmp_path / name).write_text("{}", encoding="utf-8")
        assert P.data_file(kind) == tmp_path / name


# --- export_current ----------------------------------------------------------------------------------------------------------------------
def test_export_current_writes_a_profile_that_reproduces_the_old_values(tmp_path, dev_profile):
    FIXTURE = dev_profile.fixture
    out = P.export_current(tmp_path / "exp")
    names = {Path(x).name for x in out}
    assert names == {"profile.yml", "bank.yml", *P.DATA_FILES.values()}
    for x in out:
        assert stat.S_IMODE(os.stat(x).st_mode) == 0o600
    assert "PRIVATE developer fixture" not in (tmp_path / "exp" / "profile.yml").read_text(encoding="utf-8")
    exported, fixture = P.Profile(tmp_path / "exp"), P.Profile(FIXTURE)
    assert exported.data == fixture.data and exported.bank == fixture.bank
    assert P.answer_profile(exported) == P.answer_profile(fixture)
    with pytest.raises(FileExistsError):
        P.export_current(tmp_path / "exp")
    assert P.export_current(tmp_path / "exp", include_data=False, overwrite=True)


def test_export_current_never_targets_the_real_home_by_default():
    import inspect
    assert "dest_dir" in inspect.signature(P.export_current).parameters
    assert inspect.signature(P.export_current).parameters["dest_dir"].default is inspect.Parameter.empty


# --- examples: fictional, and blank immigration fields mean the agent asks ---------------------------------------------------------------
def _developer_terms(dev) -> list[str]:
    """Identifying values from the private developer fixture (read from it, never typed here)."""
    d = yaml.safe_load((dev.fixture / "profile.yml").read_text(encoding="utf-8"))
    b = yaml.safe_load((dev.fixture / "bank.yml").read_text(encoding="utf-8"))
    ident, addr, edu = d["identity"], d["address"], d["education"][0]
    terms = [ident["first_name"], ident["last_name"], ident.get("middle_name"), addr["city"], addr["zip"], ident["phone_digits"][:3],
             d["kb_sources"]["github_user"], edu["school_short"], d["work_authorization"]["citizenship_country"], dev.email.split("@")[0]]
    terms += [p["title"].split(" -- ")[0].split()[0] for p in b["projects"].values()][:2]
    return [t for t in terms if t]


def test_examples_and_code_hold_none_of_the_developers_values(dev_profile):
    from jobai import kb_sources
    for name in ("profile.example.yml", "bank.example.yml", "resume_template.example.tex"):
        text = (EXAMPLES / name).read_text(encoding="utf-8")
        for leak in _developer_terms(dev_profile):
            assert leak not in text, (name, leak)
    assert dev_profile_github_user(dev_profile) not in Path(kb_sources.__file__).read_text(encoding="utf-8")


def dev_profile_github_user(dev) -> str:
    return yaml.safe_load((dev.fixture / "profile.yml").read_text(encoding="utf-8"))["kb_sources"]["github_user"]


def test_examples_are_fictional_and_load(tmp_path, use_profile):
    from jobai import answers
    for name in ("profile.example.yml", "bank.example.yml", "resume_template.example.tex"):
        text = (EXAMPLES / name).read_text(encoding="utf-8")
        assert "gmail.com" not in text, name
        assert not re.search(r"[\w.+-]+@(?!example\.(com|org)\b)[\w-]+\.\w+", text), name
    d = tmp_path / "ex"
    d.mkdir()
    (d / "profile.yml").write_text((EXAMPLES / "profile.example.yml").read_text(encoding="utf-8"), encoding="utf-8")
    (d / "bank.yml").write_text((EXAMPLES / "bank.example.yml").read_text(encoding="utf-8"), encoding="utf-8")
    prof = use_profile(d)
    p = answers.build_profile(_cfg("alex@example.com"))
    assert p["full_name"] == "Alex Example"
    for k in ("authorized_to_work_us", "requires_sponsorship", "us_citizen", "us_person", "clearance", "citizenship_country", "citizenship_text",
              *P.SELF_ID_FIELDS):
        assert p[k] is None, k
    assert all(v["status"] == "unknown" for v in P.immigration_facts(prof).values())
    assert prof.bank_get("summaries") and prof.bank_get("projects") and P.skill_since(prof)


# --- kb_sources: paths and GitHub user from profile.yml, no literal home paths -----------------------------------------------------------
def test_kb_sources_come_from_the_profile(tmp_path):
    from jobai import kb_sources
    src = (Path(kb_sources.__file__)).read_text(encoding="utf-8")
    assert "Desktop" not in src and "Path.home() /" not in src
    (tmp_path / "pdfs").mkdir()
    (tmp_path / "pdfs" / "A.pdf").write_text("x", encoding="utf-8")
    (tmp_path / "pdfs" / "A_Cover_Letter.pdf").write_text("x", encoding="utf-8")
    prof = P.Profile(_write(tmp_path / "p", {"schema_version": 1, "kb_sources": {
        "sources": [{"name": "master_md", "path": str(tmp_path / "m.md"), "status": "current"}],
        "pdf_globs": [{"dir": str(tmp_path / "pdfs"), "pattern": "*.pdf", "exclude": "Cover_Letter", "prefix": "resume_pdf:"}],
        "project_dirs": ["~/proj"], "github_user": "alex-example"}}))
    sources, dirs, user = kb_sources._sources_from_profile(prof)
    assert [s[0] for s in sources] == ["master_md", "resume_pdf:A.pdf"] and dirs == [Path.home() / "proj"] and user == "alex-example"
    assert kb_sources._sources_from_profile(P.Profile(tmp_path / "none")) == ([], [], None)


def test_kb_github_is_skipped_without_a_user(monkeypatch):
    from jobai import kb_sources
    monkeypatch.setattr(kb_sources, "GITHUB_USER", None)
    assert kb_sources.github_facts(SimpleNamespace(get=lambda *a, **k: pytest.fail("no GitHub user: nothing may be fetched"))) == []


def test_kb_github_readme_whitespace_is_collapsed(monkeypatch):
    """The README text is folded to single spaces. Before the fix the regex sat inside an f-string: a SyntaxError on Python 3.11
    (kb-build crashed on import) and, on 3.12+, the raw string r'\\s+' matched a literal backslash, so nothing was collapsed."""
    from jobai import kb_sources
    monkeypatch.setattr(kb_sources, "GITHUB_USER", "alex-example")
    repo = {"name": "demo", "fork": False, "language": "Python", "pushed_at": "2026-01-02T00:00:00Z", "description": " A demo. "}
    def get(url, **_):
        if url.endswith("/readme"):
            return SimpleNamespace(status_code=200, text="# Demo\n\n  Line   one\tand\r\ntwo\n")
        return SimpleNamespace(json=lambda: [repo])
    [fact] = kb_sources.github_facts(SimpleNamespace(get=get))
    assert fact["text"] == "GitHub repository demo (Python, pushed 2026-01-02): A demo. # Demo Line one and two", fact["text"]


# --- resume ATS check: an empty applicant email fails closed ------------------------------------------------------------------------------
def _fake_pdf_text(email: str) -> str:
    body = "\n".join([F.NAME, F.PHONE + " | " + email, "Summary", "x " * 400, "Education", "Technical Skills", "Projects", "Experience"])
    return body


@pytest.mark.parametrize("email,ok", [("", False), ("alex@example.com", True)])
def test_ats_email_check_fails_closed_when_email_is_empty(monkeypatch, tmp_path, email, ok):
    from jobai import resume
    text = _fake_pdf_text("alex@example.com")
    monkeypatch.setattr(resume.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=text))
    monkeypatch.setattr(resume, "measure", lambda pdf: (1, 740.0))
    rep = resume.ats_report(tmp_path / "r.pdf", "Software Engineer", _cfg(email))
    assert ("email not parseable" not in rep["problems"]) is ok


def test_an_answer_draft_never_borrows_education_the_profile_does_not_have():
    from jobai import answer_drafts
    d = answer_drafts.draft({"title": "Software Engineer", "company": "Acme", "description": "Python backend"}, {})
    assert F.SCHOOL_SHORT not in d["text"] and "Bachelor" not in d["text"] and F.GRAD_YEAR not in d["text"]
    assert not any(s.startswith("profile:") for s in d["sources"])


# --- schema keys carry no dates: the old dated employment-fact key is still read ------------------------------------------------------------
def test_the_dated_employment_fact_key_is_read_under_its_generic_name(tmp_path):
    assert not any(re.search(r"20\d\d", k) for k in P.EMPLOYMENT_FACT_KEYS)
    old = P.Profile(_write(tmp_path / "old", {"schema_version": 1, "work_authorization": {"employment_facts": {
        "authorization_for_a_start_after_may_2027": "Yes, expected via OPT (not yet approved)"}}}))
    f = P.employment_facts(old)
    assert f["authorization_for_a_start_after_graduation"] == "Yes, expected via OPT (not yet approved)"
    assert "authorization_for_a_start_after_may_2027" not in f
    both = P.Profile(_write(tmp_path / "both", {"schema_version": 1, "work_authorization": {"employment_facts": {
        "authorization_for_a_start_after_may_2027": "old", "authorization_for_a_start_after_graduation": "new"}}}))
    assert P.employment_facts(both)["authorization_for_a_start_after_graduation"] == "new"
