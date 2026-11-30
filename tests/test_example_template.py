"""examples/resume_template.example.tex is what a new user copies first: a resume built from it must pass the same ATS and claims checks as any
other (no ff/fi/fl ligature glyphs in the text layer, every printed word from the bank or the template). Needs tectonic and poppler."""
import shutil
from pathlib import Path

import pytest

from jobai import resume, resume_check, resume_gate
from jobai.config import load_config
from tests.tooling import needs_resume_tools    # skipped without tectonic and poppler

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "resume_template.example.tex"
JD = ("Software Engineer, AI Agents. Build LLM applications with Python, FastAPI, RAG, LangChain, "
      "vector databases, Postgres, Docker. REST APIs, Git. Bonus: AWS, Go.")
needs_tex = needs_resume_tools


def test_example_template_keeps_the_section_banners_the_renderer_needs():
    src = EXAMPLE.read_text(encoding="utf-8")
    for banner in ("SUMMARY", "EDUCATION", "TECHNICAL SKILLS"):
        assert f"% ====================\n% {banner}" in src
    assert not resume_check.HIDDEN.search(src)


@needs_tex
def test_a_resume_built_from_the_example_template_passes_the_ats_and_claims_checks(tmp_path, monkeypatch):
    monkeypatch.setattr(resume, "TEMPLATE", EXAMPLE)
    monkeypatch.setattr(resume, "OLD_EMAIL", "alex@example.com")            # the email written in the example header
    monkeypatch.setattr(resume_gate, "TEMPLATE", EXAMPLE)
    resume_gate.vocabulary.cache_clear()
    try:
        cfg = load_config()
        job = {"id": "ex1", "company": "Acme AI", "title": "Software Engineer, AI Agents", "description": JD}
        r = resume.tailor(job, cfg, workdir=tmp_path)
        assert not [p for p in r["problems"] if "ligature" in p], r["problems"]
        assert r["ok"], r["problems"]
        text = resume_gate.pdf_text(r["pdf"])
        assert "Springfield" in text                                          # the header city survives as plain letters
        claims = next(c for c in resume_gate.verify(job, r, cfg) if c["name"] == "claims")
        assert claims["ok"], claims
    finally:
        resume_gate.vocabulary.cache_clear()


@pytest.mark.skipif(not shutil.which("tectonic"), reason="needs tectonic")
def test_the_example_template_compiles_on_its_own(tmp_path):
    """A new user previews the template with tectonic before copying it; its placeholder text must be valid LaTeX (no bare '_')."""
    tex = tmp_path / "example.tex"
    tex.write_text(EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    assert resume.compile_tex(tex, timeout=300).exists()
