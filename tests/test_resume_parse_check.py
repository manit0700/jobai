"""The independent PDF readability check: a real tailored resume passes; each kind of unreadable or misleading PDF fails; a critical failure blocks the
resume from being attached, while a layout warning is only reported."""
import json
import re
import subprocess
from pathlib import Path

import pytest

from jobai import bank, resume, resume_check, resume_gate, resume_parse_check as P
from jobai.config import load_config
from tests.tooling import needs_resume_tools    # skipped without tectonic and poppler

pytestmark = needs_resume_tools    # tailor() also runs pdfinfo
FIX = Path(__file__).parent / "fixtures" / "jd_eval" / "dev.json"


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    post = next(p for p in json.loads(FIX.read_text(encoding="utf-8"))["postings"] if p["company"] == "Ambermoss Credit")
    job = {k: post[k] for k in ("id", "company", "title", "description")}
    r = resume.tailor(job, load_config(), workdir=tmp_path_factory.mktemp("built"))
    bullets = [b for p in r["edits"]["projects"] for b in p["bullets"]] + [b for e in bank.EXPERIENCE for b in e["bullets"]]
    return job, r, bullets


def compile_tex(tex: str, d: Path) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    (d / "t.tex").write_text(tex, encoding="utf-8")
    subprocess.run(["tectonic", "-o", str(d), str(d / "t.tex")], capture_output=True, timeout=180)
    return d / "t.pdf"


def run(pdf, bullets=None):
    return {c["name"]: c for c in P.check(pdf, name=resume.APPLICANT_NAME, headings=resume.HEADINGS, bullets=bullets)}


def test_a_real_tailored_resume_passes_every_check(built):
    _, r, bullets = built
    res = run(r["pdf"], bullets)
    assert set(res) == {"text layer", "contact", "headings", "bullets", "columns", "tiny text"}
    assert all(c["ok"] for c in res.values()), {k: v["detail"] for k, v in res.items() if not v["ok"]}


def test_a_missing_heading_is_caught(built, tmp_path):
    _, r, _ = built
    tex = Path(r["tex"]).read_text(encoding="utf-8").replace("\\section{Projects}", "\\vspace{4pt}", 1)
    res = run(compile_tex(tex, tmp_path / "noheading"))
    assert not res["headings"]["ok"] and "projects" in res["headings"]["detail"]


def test_tiny_hidden_text_is_caught(built, tmp_path):
    _, r, _ = built
    tex = Path(r["tex"]).read_text(encoding="utf-8").replace("\\section{Summary}", "\\section{Summary}\n{\\tiny Kubernetes Terraform Scala}\n", 1)
    res = run(compile_tex(tex, tmp_path / "tiny"))
    assert not res["tiny text"]["ok"]


def test_a_bullet_that_is_not_on_the_page_is_caught(built):
    _, r, bullets = built
    res = run(r["pdf"], bullets + ["Led a team of ten engineers at a large search company."])
    assert not res["bullets"]["ok"]


def test_two_columns_of_sentences_are_caught(tmp_path):
    sentence = "Built and shipped backend services with clear tests and documentation for other teams to use daily. " * 3
    col = "\\begin{minipage}[t]{0.47\\textwidth}" + sentence + "\\par " + sentence + "\\end{minipage}"
    tex = ("\\documentclass[10pt,letterpaper]{article}\\usepackage[margin=0.55in]{geometry}\\begin{document}\\begin{center}{\\Large Alex Example}\\\\"
           "a@example.com \\quad (555) 010-0100\\end{center}\\vspace{60pt}\\section*{Summary}\\noindent " + col + "\\hfill" + col + "\\end{document}")
    res = run(compile_tex(tex, tmp_path / "twocol"))
    assert not res["columns"]["ok"]


def test_contact_problems_are_caught(tmp_path):
    body = "\\section*{Summary} " + "Some plain text for the page. " * 80
    no_email = compile_tex("\\documentclass{article}\\begin{document}Alex Example\\par (555) 010-0100\\par " + body + "\\end{document}", tmp_path / "noemail")
    other_first = compile_tex("\\documentclass{article}\\begin{document}Curriculum Vitae\\par Alex Example\\par x@example.org (555) 010-0100\\par " + body + "\\end{document}", tmp_path / "first")
    assert not run(no_email)["contact"]["ok"] and not run(other_first)["contact"]["ok"]


def test_a_page_without_a_text_layer_is_caught(tmp_path):
    pdf = compile_tex("\\documentclass{article}\\pagestyle{empty}\\begin{document}\\rule{5cm}{5cm}\\end{document}", tmp_path / "image")
    res = P.check(pdf, name="Alex Example", headings=resume.HEADINGS, bullets=[])
    assert len(res) == 1 and not res[0]["ok"] and res[0]["name"] == "text layer" and res[0]["critical"] is True


def test_each_check_says_whether_it_is_critical(built):
    _, r, bullets = built
    res = run(r["pdf"], bullets)
    assert {n for n, c in res.items() if c["critical"]} == {"text layer", "contact", "headings", "bullets", "tiny text"}
    assert res["columns"]["critical"] is False


def test_a_real_resume_passes_the_gate_with_the_parse_check_blocking(built):
    job, r, _ = built
    checks = {c["name"]: c for c in resume_gate.verify(job, r, load_config())}
    assert checks["ats_parse"]["ok"] and checks["ats_parse"]["critical"] is True
    assert checks["ats_parse_warnings"]["ok"] and checks["ats_parse_warnings"]["critical"] is False
    assert {"claims", "applicant", "job", "file", "attached"} <= set(checks)      # attachment, versioning and the other checks are unchanged
    assert not resume_gate.failed(list(checks.values()))


@pytest.mark.parametrize("name", ["text layer", "contact", "headings", "bullets", "tiny text"])
def test_a_critical_readability_failure_blocks_the_resume(built, monkeypatch, name):
    job, r, _ = built
    monkeypatch.setattr(P, "check", lambda *a, **k: [{"name": name, "ok": False, "critical": True, "detail": "unreadable"}])
    after = resume_gate.verify(job, r, load_config())
    blocked = resume_gate.failed(after)
    assert [c["name"] for c in blocked] == ["ats_parse"] and name in blocked[0]["detail"]


def test_a_layout_warning_is_reported_but_does_not_block(built, monkeypatch):
    job, r, _ = built
    monkeypatch.setattr(P, "check", lambda *a, **k: [{"name": "columns", "ok": False, "critical": False, "detail": "3 rows read as two columns"}])
    after = {c["name"]: c for c in resume_gate.verify(job, r, load_config())}
    assert after["ats_parse"]["ok"] and not after["ats_parse_warnings"]["ok"] and "columns" in after["ats_parse_warnings"]["detail"]
    assert not resume_gate.failed(list(after.values()))


def test_a_parse_check_that_crashes_blocks_instead_of_passing(built, monkeypatch):
    job, r, _ = built
    def boom(*a, **k):
        raise RuntimeError("parser died")
    monkeypatch.setattr(P, "check", boom)
    assert [c["name"] for c in resume_gate.failed(resume_gate.verify(job, r, load_config()))] == ["ats_parse"]


def _rebuilt(r, tex, d):
    pdf = compile_tex(tex, d)
    return dict(r, pdf=str(pdf), tex=str(d / "t.tex"), version={**r["version"], "pdf_sha256": resume.sha256_file(pdf)})


def test_a_real_unreadable_pdf_is_blocked_from_attachment_end_to_end(built, tmp_path):
    """No mocks: a resume whose hidden text uses only approved words passes the claims check, and only the readability check stops it, in the gate and in QA."""
    from jobai import qa
    job, r, _ = built
    tex = Path(r["tex"]).read_text(encoding="utf-8").replace("\\section{Summary}", "\\section{Summary}\n{\\tiny Python FastAPI}\n", 1)
    res = _rebuilt(r, tex, tmp_path / "hidden")
    checks = resume_gate.verify(job, res, load_config())
    assert next(c for c in checks if c["name"] == "claims")["ok"]
    assert [c["name"] for c in resume_gate.failed(checks)] == ["ats_parse"]
    q = qa.check_resume_integrity(job, res, [])
    assert not q["ok"] and q["level"] == "BLOCK" and "tiny text" in q["detail"]
    assert qa.check_resume_integrity(job, r, [])["ok"]                         # the untouched resume still goes through


def test_a_missing_heading_is_blocked_end_to_end(built, tmp_path):
    job, r, _ = built
    tex = Path(r["tex"]).read_text(encoding="utf-8").replace("\\section{Projects}", "\\vspace{4pt}", 1)
    blocked = resume_gate.failed(resume_gate.verify(job, _rebuilt(r, tex, tmp_path / "nohead"), load_config()))
    assert "ats_parse" in [c["name"] for c in blocked]


def test_existing_factual_checks_still_stop_an_invented_bullet(built, tmp_path):
    """The new check adds a reading; it does not replace the two fact checks, which still reject an invented claim."""
    job, r, _ = built
    tex = Path(r["tex"]).read_text(encoding="utf-8")
    at = tex.index("\\item ")
    bad = tex[:at] + "\\item Software Engineering Intern at Google, shipped ranking features.\n    " + tex[at:]
    assert resume_check.validate_render(bad, r["track"], [])
    pdf = compile_tex(bad, tmp_path / "invented")
    res = dict(r, pdf=str(pdf), version={**r["version"], "pdf_sha256": resume.sha256_file(pdf)})
    claims = next(c for c in resume_gate.verify(job, res, load_config()) if c["name"] == "claims")
    assert not claims["ok"] and re.search(r"intern", claims["detail"])
