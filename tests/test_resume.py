import re
import shutil
from pathlib import Path

import pytest

from jobai import bank
from jobai.config import load_config
from tests.tooling import needs_resume_tools    # skipped without tectonic and poppler
from jobai.resume import detect_track, render_tex, tailor, build_skill_lines, esc

JD_AI = ("Software Engineer, AI Agents. Build LLM applications with Python, FastAPI, RAG, LangChain, "
         "vector databases, Postgres, Docker. REST APIs, Git. Bonus: AWS, Go.")


def test_bank_bullets_one_line():
    for p in bank.PROJECTS.values():
        assert all(len(b) <= 115 for b, _ in p["bullets"])
    for e in bank.EXPERIENCE:
        assert all(len(b) <= 115 for b in e["bullets"])


def test_track_detection():
    assert detect_track("AI Engineer", JD_AI) == "AI"
    assert detect_track("Backend Engineer", "Build REST microservices in Python and FastAPI") == "Backend"
    assert detect_track("Machine Learning Engineer", "Train models with TensorFlow and scikit-learn") == "ML"
    assert detect_track("Software Engineer", "Write great code") == "SWE"


def test_jd_spelling_mirrored_and_no_invented_skills():
    lines = dict((n, s) for n, s, _ in build_skill_lines("AI", JD_AI))
    assert "Postgres" in lines["Databases"].split(", ")[0]          # JD said Postgres
    all_text = " ".join(lines.values()).lower()
    assert "aws" not in all_text and "golang" not in all_text        # never claim gaps


def test_exactly_three_bullets_per_project_and_job():
    cfg = load_config()
    tex = render_tex("AI", "AI Engineer", JD_AI, 6, cfg)
    assert len(re.findall(r"\\resumeProject\n\{", tex)) == 3
    blocks = re.findall(r"\\begin\{itemize\}(.*?)\\end\{itemize\}", tex, re.S)
    assert len(blocks) == 5 and all(b.count("\\item") == 3 for b in blocks)
    assert cfg.applicant_email in tex and "alex.example.resume" not in tex


def test_escape():
    assert esc("A & B 100% #1 a_b") == r"A \& B 100\% \#1 a\_b"
    assert esc("file diff flow") == "f\\kern0pt ile dif\\kern0pt f f\\kern0pt low"


@needs_resume_tools
def test_tailor_end_to_end(tmp_path):
    cfg = load_config()
    job = {"id": "t1", "company": "Acme AI", "title": "Software Engineer, AI Agents", "description": JD_AI}
    r = tailor(job, cfg, workdir=tmp_path)
    assert r["pages"] == 1 and r["ok"], r
    assert r["ymax"] >= 700, r
    assert r["coverage"] >= 80, r
    assert Path(r["pdf"]).name == "Alex Example - Software Engineer, AI Agents.pdf"


def test_measure_without_poppler_stops_with_a_clear_reason(tmp_path, monkeypatch):
    import jobai.resume as r
    monkeypatch.setattr(r.shutil, "which", lambda t: None)
    with pytest.raises(RuntimeError, match="poppler"):
        r.measure(tmp_path / "x.pdf")
