"""jobai init: the answers file writes config and a draft profile in a temporary JOBAI_HOME; work authorization is never read from the resume."""
import os
import stat
import tomllib
import zipfile

import pytest
import yaml

from jobai import onboard

RESUME = """Jane Q Example
jane@example.org | +1 555 010 0199 | linkedin.com/in/jane-example
US Citizen. Authorized to work. F-1 OPT, no sponsorship required. Veteran. Female.
Skills: Python, SQL, Docker
Example State University, BS Computer Science
"""


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "jobai-home"
    monkeypatch.setenv("JOBAI_HOME", str(h))
    return h


def _resume(tmp_path, suffix=".txt"):
    p = tmp_path / f"resume{suffix}"
    p.write_text(RESUME, encoding="utf-8")
    return p


def _run(home, answers):
    out = []
    r = onboard.run(answers=answers, say=out.append)
    return r, "\n".join(out)


def test_answers_file_creates_config_and_draft_profile(home, tmp_path):
    r, text = _run(home, {"applicant_email": "jane@example.org", "resume": str(_resume(tmp_path)), "confirm_resume_fields": ["name", "email", "skills"],
                          "preferences": {"titles": ["Software Engineer"], "remote": "remote", "excluded_companies": ["Acme"]}})
    conf = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    assert conf["applicant_email"] == "jane@example.org"
    assert (conf["daily_cap"], conf["total_limit"], conf["allowed_ats"]) == (3, 10, ["greenhouse"])
    assert conf["auto_submit"] is False and conf["store"] == "sqlite"
    assert conf["llm"]["provider"] == "none" and conf["dashboard"]["host"] == "127.0.0.1"
    assert conf["writing_policy"] == {"requested_auto": [], "max_words": 200, "applied": False}
    prof = yaml.safe_load((home / "profile.yml").read_text(encoding="utf-8"))
    assert prof["status"] == "draft"
    assert prof["identity"]["name"] == "Jane Q Example" and prof["identity"]["email"] == "jane@example.org"
    assert prof["skills"] == ["Python", "SQL", "Docker"]
    assert prof["identity"]["phone"] == "" and prof["identity"]["linkedin"] == ""        # proposed but not confirmed: stays empty
    assert prof["education"] == []
    assert prof["preferences"]["excluded_companies"] == ["Acme"]
    assert (home / "resumes" / "resume.txt").exists()
    assert "Real submissions are OFF" in text and "local-submit-approve" in text
    assert r["done"] == list(onboard.SECTIONS)


def test_immigration_and_self_id_empty_when_not_answered(home, tmp_path):
    _run(home, {"applicant_email": "jane@example.org", "resume": str(_resume(tmp_path)), "confirm_resume_fields": list(onboard.RESUME_FIELDS + onboard.LIST_FIELDS)})
    prof = yaml.safe_load((home / "profile.yml").read_text(encoding="utf-8"))
    assert set(prof["work_authorization"]) == set(onboard.WORK_AUTH)
    assert all(v is None for v in prof["work_authorization"].values())                     # the resume says "US Citizen", "F-1": never inferred
    assert all(v is None for v in prof["self_id"].values())
    assert prof["ask_each_time"] == []


def test_sensitive_answers_ask_and_decline(home, tmp_path):
    _run(home, {"applicant_email": "jane@example.org", "work_authorization": {"authorized_to_work": True, "requires_sponsorship_now": "ask", "visa_status": "decline"},
                "self_id": {"gender": "decline", "veteran": "ask"}})
    prof = yaml.safe_load((home / "profile.yml").read_text(encoding="utf-8"))
    wa = prof["work_authorization"]
    assert wa["authorized_to_work"] == "yes" and wa["requires_sponsorship_now"] is None and wa["visa_status"] == onboard.DECLINE
    assert wa["work_country"] is None
    assert prof["self_id"]["gender"] == onboard.DECLINE
    assert prof["ask_each_time"] == ["self_id.veteran", "work_authorization.requires_sponsorship_now"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_permissions_are_owner_only(home, tmp_path):
    _run(home, {"applicant_email": "jane@example.org", "resume": str(_resume(tmp_path))})
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    for f in ("config.toml", "profile.yml", "onboarding.json", "resumes/resume.txt"):
        assert stat.S_IMODE((home / f).stat().st_mode) == 0o600, f
    assert stat.S_IMODE((home / "resumes").stat().st_mode) == 0o700


def test_auto_submit_never_enabled_and_answers_validated(home):
    _run(home, {"applicant_email": "jane@example.org", "auto_submit": True})
    assert tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))["auto_submit"] is False
    for bad in ({"limits": {"daily_cap": 0}}, {"limits": {"allowed_ats": ["nosuchats"]}}, {"applicant_email": "not-an-email"},
                {"writing_policy": {"auto": ["essays"]}}, {"llm": {"provider": "mystery"}}, {"preferences": {"remote": "sometimes"}}):
        with pytest.raises(ValueError):
            onboard.run(answers=bad, say=lambda *_: None)


def test_writing_policy_request_is_recorded_not_applied(home):
    _, text = _run(home, {"applicant_email": "jane@example.org", "writing_policy": {"auto": ["routine_textarea"], "max_words": 120}})
    conf = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    assert conf["writing_policy"] == {"requested_auto": ["routine_textarea"], "max_words": 120, "applied": False}
    assert "writing-policy approve --auto=routine_textarea --max-words=120" in text
    assert not (home / "jobai.sqlite").exists()                                            # init records no approval in the store


def test_interactive_confirms_each_field_and_resumes(home, tmp_path):
    resume = _resume(tmp_path)
    answers = iter(["jane@example.org", "3", "10", "greenhouse", str(resume),
                    "y",            # name
                    "n",            # email proposed -> rejected, stays empty
                    "e", "+1 555 000 0000",   # phone edited
                    ])

    def first(prompt):
        try:
            return next(answers)
        except StopIteration:
            raise KeyboardInterrupt                                                         # the user stops half-way
    with pytest.raises(KeyboardInterrupt):
        onboard.run(input_fn=first, say=lambda *_: None)
    assert onboard._load_state(home)["done"] == ["config"]                                  # config saved before the interruption

    rest = iter(["", str(resume), "y", "n", "e", "+1 555 000 0000"] + [""] * 60)            # "" = continue; then Enter for everything else
    onboard.run(input_fn=lambda p: next(rest), say=lambda *_: None)
    prof = yaml.safe_load((home / "profile.yml").read_text(encoding="utf-8"))
    assert prof["identity"]["name"] == "Jane Q Example"
    assert prof["identity"]["email"] == ""
    assert prof["identity"]["phone"] == "+1 555 000 0000"
    assert all(v is None for v in prof["work_authorization"].values())
    assert onboard._load_state(home)["done"] == list(onboard.SECTIONS)


def test_extract_docx_and_tex(tmp_path):
    d = tmp_path / "r.docx"
    with zipfile.ZipFile(d, "w") as z:
        z.writestr("word/document.xml", "<w:document><w:p><w:t>Jane Q Example</w:t></w:p><w:p><w:t>jane@example.org</w:t></w:p></w:document>")
    text, problem = onboard.extract_text(d)
    assert problem == "" and onboard.propose_fields(text)["email"] == "jane@example.org"
    t = tmp_path / "r.tex"
    t.write_text("% comment\n\\textbf{Jane Q Example}\\\\\n\\href{mailto:jane@example.org}{jane@example.org}\n", encoding="utf-8")
    text, _ = onboard.extract_text(t)
    assert "Jane Q Example" in text and "comment" not in text


def test_propose_fields_never_includes_sensitive_keys():
    p = onboard.propose_fields(RESUME)
    assert not set(p) & (set(onboard.WORK_AUTH) | set(onboard.SELF_ID))


def test_toml_roundtrip():
    d = {"a": "x \"q\" \\ é", "n": 3, "b": False, "l": ["p", "q"], "t": {"k": "v"}}
    assert tomllib.loads(onboard.dump_toml(d)) == d


def test_init_warns_at_the_end_when_no_skills_were_confirmed(home, tmp_path):
    _, text = _run(home, {"applicant_email": "jane@example.org", "resume": str(_resume(tmp_path)), "confirm_resume_fields": ["name", "email"]})
    assert yaml.safe_load((home / "profile.yml").read_text(encoding="utf-8"))["skills"] == []
    assert "lists no skills" in text and "NONE will be selected" in text
    _, text = _run(home, {"applicant_email": "jane@example.org", "resume": str(_resume(tmp_path)), "confirm_resume_fields": ["name", "email", "skills"]})
    assert "lists no skills" not in text


def test_interactive_education_line_with_commas_stays_one_entry(home, tmp_path):
    """Typed education lines contain commas ("University, B.S. Statistics, 2025"); they are separated by ';', not split on ','."""
    answers = iter(["jane@example.org", "3", "10", "greenhouse", "",          # no resume: every field is typed
                    "Jane Q Example", "", "", "", "", "", "",                    # name, then the other identity fields left empty
                    "Python, SQL",                                              # skills: comma-separated
                    "Example State University, B.S. Statistics, 2025; Example Community College, A.A., 2023"] + [""] * 60)
    out: list[str] = []
    onboard.run(input_fn=lambda p: next(answers), say=out.append)
    prof = yaml.safe_load((home / "profile.yml").read_text())
    assert prof["skills"] == ["Python", "SQL"]
    assert prof["education"] == ["Example State University, B.S. Statistics, 2025", "Example Community College, A.A., 2023"]
    assert not any("was read from your resume" in s for s in out)               # nothing was read, so it does not claim it was


def test_proposed_phone_keeps_its_opening_parenthesis():
    assert onboard.propose_fields("Jane Q Example\njane@example.org | (555) 010-0199")["phone"] == "(555) 010-0199"
    assert onboard.propose_fields("Jane Q Example\n+1 555 010 0199")["phone"] == "+1 555 010 0199"
    assert onboard.propose_fields("Jane Q Example\n+1 (555) 010-0199")["phone"] == "+1 (555) 010-0199"
