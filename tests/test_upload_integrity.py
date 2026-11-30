"""End to end: the file the form actually uploaded must be the tailored resume version the QA checkpoint was given.

A real resume is tailored and compiled once (as in test_resume_intel). The form is a synthetic Lever-style page served from memory; the QA is the
production checkpoint (pipeline.make_qa over a throwaway SQLite store), which reads the upload's sha256 that the applier records (applier.py:440)
and compares it with the tailored PDF (qa.py:118, resume_gate.py:111). A different file means BLOCK, and BLOCK means the Submit button is never
clicked. Nothing leaves the test: every request is answered from memory or aborted."""
from datetime import date
from pathlib import Path

import pytest

from jobai import formdiag as fd
from jobai import pipeline, resume as resume_mod, resume_gate
from jobai.config import load_config
from jobai.store import SqliteStore
from test_ats_matrix import P, page
from test_form_recovery import browser, mount, run  # noqa: F401 - shared fixtures
from tests.tooling import needs_resume_tools    # skipped without tectonic and poppler

JD = Path(__file__).parent / "fixtures" / "jd" / "swe.txt"
URL = "https://jobs.lever.co/fixtureco/abc/apply"
THANKS = "<html><body><h1>Thank you for applying!</h1><p>We have received your application.</p></body></html>"


@pytest.fixture(scope="module")
def tailored(tmp_path_factory):
    raw = JD.read_text(encoding="utf-8").splitlines()
    job = {"id": "fx-upload", "company": "Fixture Co", "title": raw[0].split(":", 1)[1].strip(), "description": "\n".join(raw[1:]),
           "status": "Not applied", "url": URL, "apply_url": URL, "posted": date.today().isoformat(), "attempts": 0, "source": "t"}
    return job, resume_mod.tailor(job, load_config(), workdir=tmp_path_factory.mktemp("tailor"))


def _form():
    return page("lever").replace("<form", "<h1>Software Engineer at Fixture Co</h1><form", 1).replace('<form id="application-form" action="/submit">',
                                                                                                    '<form id="application-form" method="post" action="/submit">', 1)


def _qa(tmp_path, job, result):
    st = SqliteStore(str(tmp_path / "qa.sqlite"))
    st.put_job(dict(job))
    seen = []
    check = pipeline.make_qa(st, job, P, result)
    return (lambda pg, rows: seen.append(check(pg, rows)) or seen[-1]), seen


def _integrity(res):
    return next(c for c in res["checks"] if c["name"] == "resume_integrity")


@needs_resume_tools
def test_an_upload_whose_hash_differs_from_the_tailored_resume_holds_and_submit_is_never_clicked(mount, tailored, tmp_path):
    job, result = tailored
    pdf = Path(result["pdf"])
    older = tmp_path / pdf.name                                             # same name, different bytes: an earlier build of the resume
    older.write_bytes(pdf.read_bytes() + b"\n% an earlier build\n")
    qa_fn, seen = _qa(tmp_path, job, result)
    m = mount([("https://jobs.lever.co/submit", THANKS), (URL, _form())])
    r = run(m, URL, older, tmp_path, profile=P, submit=True, qa_fn=qa_fn, claim_fn=lambda: True)
    up = [q for q in r.qa if q.get("source") == "resume" and q.get("status") == "filled"]
    assert up and up[0]["file_sha256"] == resume_gate.sha256_file(older) != resume_gate.sha256_file(pdf), up      # the applier recorded what it really sent
    assert seen and seen[-1]["verdict"] == "BLOCK", seen and seen[-1]["reasons"]
    c = _integrity(seen[-1])
    assert not c["ok"] and "uploaded a different file" in c["detail"], c
    assert r.outcome == "held" and r.code == fd.QA_BLOCKED and r.confirmation is None, r
    assert m.posts == []                                                    # the Submit button was never clicked


@needs_resume_tools
def test_an_upload_of_the_tailored_resume_itself_passes_the_integrity_check(mount, tailored, tmp_path):
    """Control for the test above: the same run with the right file passes the file comparison, so the hold above is caused by the hash alone."""
    job, result = tailored
    qa_fn, seen = _qa(tmp_path, job, result)
    m = mount([("https://jobs.lever.co/submit", THANKS), (URL, _form())])
    run(m, URL, Path(result["pdf"]), tmp_path, profile=P, submit=False, qa_fn=qa_fn)
    assert seen and _integrity(seen[-1])["ok"], _integrity(seen[-1])
