"""Phase 12: the self-test the release script runs from the NEW image, against the live data, before any traffic or job moves to it.

It reads and writes nothing it should not: the store is wrapped so that any attempt to write raises, and a check that tried to write fails. It
proves the things that break a release quietly: the new code cannot read data written by the old code, the resume compiler or the browser is
missing from the image, the resume bank is damaged, or a setting the new code needs is absent."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

CHECKS = ("config", "live_data", "bank", "resume_compile", "browser", "environment", "applicant_evidence")
SAMPLE = {"id": "selftest", "company": "Selftest Co", "title": "Software Engineer, New Grad",
          "description": "Build REST APIs in Python with FastAPI and Docker. PostgreSQL and React. Entry level."}


class ReadOnly:
    """A store that can only be read. Any write raises, so a check that tried to change live data fails loudly instead of changing it."""
    _OK = ("get_", "list_", "count")

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        if not name.startswith(self._OK):
            raise PermissionError(f"the self-test is read-only; refused store.{name}")
        return getattr(self._inner, name)


def _run(name: str, fn) -> dict:
    try:
        return {"name": name, "ok": True, "detail": str(fn())[:240]}
    except Exception as e:  # noqa: BLE001 - every failure is a result, never a crash
        return {"name": name, "ok": False, "detail": f"{type(e).__name__}: {str(e)[:200]}"}


def check_config(cfg, store) -> str:
    assert cfg.applicant_email and "@" in cfg.applicant_email, "no applicant email"
    assert cfg.deadline > cfg.start_date, "the sprint deadline is not after its start"
    return f"{cfg.store} store; min_match {cfg.min_match}; daily cap {cfg.daily_cap}"


def check_live_data(cfg, store) -> str:
    """The new code reads every job and setting the old code wrote, and builds the control view and the strategy from them."""
    from . import controlcenter, pipeline, provenance
    jobs = store.list_jobs()
    for j in jobs:
        provenance.gaps(j)
    d = controlcenter.build(store, cfg=cfg)
    assert {"attention", "alerts", "sources", "listings", "eligibility", "evidence", "resumes", "optimization"} <= set(d), "control view incomplete"
    pipeline.strategy(store, cfg)
    return f"{len(jobs)} jobs read; control view builds"


def check_bank(cfg, store) -> str:
    from . import bank, resume_check
    rep = resume_check.bank_report()
    assert not rep["problems"], f"bank problems: {rep['problems'][:2]}"
    assert not rep["conflicts"], f"bank claims skills listed as lacking: {rep['conflicts']}"
    return f"bank {bank.fingerprint()} is consistent"


def check_resume_compile(cfg, store) -> str:
    """A resume builds in THIS image and passes the finished-PDF gate there, including the blocking readability check: the image's own LaTeX and
    pdftotext versions decide what a parser reads, so a release whose resumes would all be blocked fails here, before any traffic moves."""
    from . import resume, resume_gate
    with tempfile.TemporaryDirectory() as d:
        r = resume.tailor(dict(SAMPLE), cfg, workdir=Path(d))
        assert r["ok"], f"resume problems: {r['problems'][:2]}"
        pdf = Path(r["pdf"]) if r.get("pdf") else None
        assert pdf is not None and pdf.exists(), "no PDF produced"
        bad = resume_gate.failed(resume_gate.verify(dict(SAMPLE), r, cfg))
        assert not bad, "resume gate failed in this image: " + "; ".join(f"{c['name']}: {c['detail']}" for c in bad)[:180]
    return "a resume validates, compiles to one page and passes the PDF gate (claims, applicant, job, file, readability)"


def _launch():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True, executable_path=os.getenv("CHROMIUM_PATH") or None)
        try:
            pg = b.new_page()
            pg.goto("about:blank")
            return b.version
        finally:
            b.close()


def check_browser(cfg, store) -> str:
    return f"chromium {_launch()} starts"


def check_environment(cfg, store) -> str:
    missing = [k for k in ("GMAIL_TOKEN_SECRET",) if cfg.store == "firestore" and not os.getenv(k)]
    assert not missing, f"missing environment: {missing}"
    return "required environment present"


def check_applicant_evidence(cfg, store) -> str:
    """The verified applicant evidence must be present in the image under test, and its sources must not contradict each other. Without it the answer and resume checks run blind."""
    from . import evidence_store, truth
    ev = evidence_store.ensure(strict=True)                       # downloads (when a bucket is configured) and verifies every file against the manifest; raises if anything is off
    r = truth.check(cfg)
    assert r["available"], "applicant evidence is missing from this image: " + "; ".join(r["ledger"]["missing"] or ["empty ledger"])
    assert not r["conflicts"], f"applicant facts disagree: {r['conflicts'][:2]}"
    return f"evidence verified against the manifest ({ev['source']}, signature: {ev['signature']}) and consistent"


_FN = {"config": check_config, "live_data": check_live_data, "bank": check_bank, "resume_compile": check_resume_compile,
       "browser": check_browser, "environment": check_environment, "applicant_evidence": check_applicant_evidence}


def run(cfg, store, skip: tuple[str, ...] = ()) -> dict:
    ro = ReadOnly(store)
    results = [_run(n, lambda n=n: _FN[n](cfg, ro)) for n in CHECKS if n not in skip]
    return {"ok": all(r["ok"] for r in results), "checks": results}
