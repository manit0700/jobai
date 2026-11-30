"""Phase 7: a tailored resume holds only approved content (checked before it is compiled), is version-stamped, and a stuck or invalid build is a
failure of that one job, never of the batch."""
from pathlib import Path

import pytest

from jobai import bank, evidence_map, resume, resume_check
from jobai.config import load_config
from jobai.resume_check import ResumeInvalid, validate_render
from tests.devdata import DEV_TERMS as T, needs_evidence    # needs the developer's evidence folder: skipped without it
from tests.tooling import needs_resume_tools    # skipped without tectonic and poppler

TRACKS = list(bank.SUMMARIES)
JD = "Build REST APIs in Python with FastAPI and Docker. PostgreSQL, React, Node.js and microservices. Agile team."


@pytest.fixture(scope="module")
def cfg():
    return load_config()


def render(cfg, track="SWE", title="Software Engineer, New Grad", jd=JD, n=6, extra=None):
    return resume.render_tex(track, title, jd, n, cfg, extra)


# --- the bank -------------------------------------------------------------------------------------------------------------------------
@needs_evidence
def test_the_bank_is_unchanged_since_it_was_last_reviewed():
    """A tripwire, not a lock: an edit to any claim changes the fingerprint and fails here until the owner has seen the change and this value is
    updated on purpose (see JOB_AI_DECISIONS.md)."""
    assert bank.fingerprint() == "a43c56a2f5038005"


def test_the_bank_has_no_structural_problems():
    assert resume_check.bank_report()["problems"] == []


def test_no_skill_on_the_resume_is_listed_as_one_he_lacks():
    """B-9 closed 2026-11-19: the owner confirmed Next.js, PyTorch and Redis, which now sit in filters.MY_SKILLS. Any new conflict between the bank
    and filters.OTHER_SKILLS fails here."""
    assert resume_check.bank_report()["conflicts"] == []


def test_the_fingerprint_changes_when_any_claim_changes(monkeypatch):
    before = bank.fingerprint()
    monkeypatch.setitem(bank.SUMMARIES, "SWE", bank.SUMMARIES["SWE"] + " Led a team of 40.")
    assert bank.fingerprint() != before


# --- a real render holds only approved content --------------------------------------------------------------------------------------
@pytest.mark.parametrize("track", TRACKS)
def test_every_track_renders_only_approved_content(cfg, track):
    assert validate_render(render(cfg, track), track) == []


@pytest.mark.parametrize("n", [3, 5, 9])
def test_every_skill_group_count_renders_only_approved_content(cfg, n):
    assert validate_render(render(cfg, n=n), "SWE") == []


def test_the_also_familiar_line_is_allowed_for_his_own_skills(cfg):
    assert validate_render(render(cfg, extra=["agile", "microservices"]), "SWE", ["agile", "microservices"]) == []


# --- and anything else is caught -------------------------------------------------------------------------------------------------------
def first_bullet(track="SWE"):
    return bank.PROJECTS[bank.TRACK_PROJECTS[track][0]]["bullets"][0][0]


def test_an_invented_bullet_is_caught(cfg):
    tex = render(cfg).replace(resume.esc(first_bullet()), "Led a team of 40 engineers to ship a payments platform.")
    assert any("not in the bank" in p for p in validate_render(tex, "SWE"))


@needs_evidence
def test_a_bullet_moved_to_the_wrong_project_is_caught(cfg):
    other = bank.PROJECTS[T["bank_aiml"]]["bullets"][0][0]
    tex = render(cfg).replace(resume.esc(first_bullet()), resume.esc(other))
    assert any("not in the bank for" in p for p in validate_render(tex, "SWE"))


def test_a_skill_that_is_not_in_the_bank_is_caught(cfg):
    tex = render(cfg).replace("\\textbf{Languages:}\nPython", "\\textbf{Languages:}\nRust, Python")
    assert any("'Rust'" in p for p in validate_render(tex, "SWE"))


@pytest.mark.parametrize("extra", [["go"], ["kafka"], ["terraform", "agile"]])
def test_an_extra_keyword_he_does_not_have_is_caught(cfg, extra):
    tex = render(cfg, extra=extra)
    assert any("own skill list" in p for p in validate_render(tex, "SWE", extra))


def test_a_changed_summary_is_caught(cfg):
    tex = render(cfg).replace(resume.esc(bank.SUMMARIES["SWE"]), "Senior engineer with ten years of experience.")
    assert any("summary" in p for p in validate_render(tex, "SWE"))


@needs_evidence
def test_a_changed_job_title_is_caught(cfg):
    tex = render(cfg).replace(T["job_title"], "Software Engineering Intern")
    assert any("experience entry" in p for p in validate_render(tex, "SWE"))


@needs_evidence
def test_a_project_that_is_not_in_the_bank_is_caught(cfg):
    tex = render(cfg).replace(resume.esc(bank.PROJECTS[T["bank_backend"]]["title"]), "QuantumPay -- Payments Platform")
    assert any("not in the bank" in p for p in validate_render(tex, "SWE"))


def test_a_wrong_track_is_caught_by_its_summary(cfg):
    assert any("summary" in p for p in validate_render(render(cfg, "ML"), "AI"))


def test_any_three_different_bank_projects_are_allowed_but_not_two_or_repeats(cfg):
    """Projects follow the posting now, so the track's usual three are no longer required; three DIFFERENT bank projects always are."""
    tex = render(cfg)
    assert validate_render(tex, "SWE") == []
    blocks = tex.split("\\resumeProject\n")
    assert any("projects shown" in p for p in validate_render(blocks[0] + "\\resumeProject\n" + blocks[1] + "\\resumeProject\n" + blocks[2].split("\\section{Experience}")[0] + "\\section{Experience}" + blocks[3].split("\\section{Experience}")[1], "SWE"))


# --- the tailor refuses to build an invalid resume ----------------------------------------------------------------------------------
def job(**kw):
    return {"id": "j1", "company": "Acme", "title": "Software Engineer, New Grad", "description": JD, **kw}


def test_an_invalid_render_is_never_compiled(cfg, tmp_path, monkeypatch):
    real = resume.render_tex
    monkeypatch.setattr(resume, "render_tex", lambda *a, **k: real(*a, **k).replace(resume.esc(first_bullet()), "Invented achievement."))
    monkeypatch.setattr(resume, "compile_tex", lambda *a, **k: pytest.fail("an invalid resume reached the compiler"))
    with pytest.raises(ResumeInvalid):
        resume.tailor(job(), cfg, workdir=tmp_path)
    assert not list(Path(tmp_path).rglob("*.pdf"))


def test_a_stuck_build_stops_at_its_time_budget(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(resume, "MAX_BUILD_SECONDS", 0)
    monkeypatch.setattr(resume, "compile_tex", lambda *a, **k: pytest.fail("compiled after the budget ran out"))
    with pytest.raises(RuntimeError, match="time budget"):
        resume.tailor(job(), cfg, workdir=tmp_path)


def test_a_missing_compiler_is_a_clear_failure_not_a_crash(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(resume.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="tectonic is not installed"):
        resume.compile_tex(tmp_path / "x.tex")


# --- keywords and versions ---------------------------------------------------------------------------------------------------------------
def test_everyday_words_are_not_keywords_the_resume_must_mirror():
    prose = "Express interest early. The rest of the team will react quickly. Swift decisions. Plan C."
    assert resume.wanted_skills(prose) == []
    assert {"react", "rest", "node.js"} <= set(resume.wanted_skills("We use React, Node.js and REST APIs."))


@needs_resume_tools
def test_a_build_records_which_engine_bank_and_template_made_it(cfg, tmp_path):
    r = resume.tailor(job(), cfg, workdir=tmp_path)
    v = r["version"]
    assert v["engine"] == resume.ENGINE_VERSION and v["bank"] == bank.fingerprint() and v["track"] == r["track"]
    assert len(v["template"]) == 16 and len(v["jd_sha"]) == 12 and v["built_at"]
    allowed = {v2 for p in bank.PROJECTS.values() for x, _ in p["bullets"] for v2 in evidence_map.variants(x)}
    assert v["bullets"] and all(b in allowed for b in v["bullets"])
    assert r["ok"] or r["problems"]


@needs_resume_tools
def test_the_same_posting_gives_the_same_version_apart_from_the_time(cfg, tmp_path):
    a = resume.tailor(job(), cfg, workdir=tmp_path / "a")["version"]
    b = resume.tailor(job(), cfg, workdir=tmp_path / "b")["version"]
    volatile = {"built_at", "pdf_sha256"}          # a PDF carries its build time, so its file hash differs per build; it identifies the file that was SENT
    assert {k: v for k, v in a.items() if k not in volatile} == {k: v for k, v in b.items() if k not in volatile}
