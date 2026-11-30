"""A NEW application records everything the product promises, from ingestion through submission: why it matched, the eligibility decision, the posting deadline and provenance,
the resume version with its score, the QA history and the evidence of the outcome. Old records are never back-filled with invented history; this pins the new path only."""
from datetime import date

import pytest

import fake_ats
from jobai import answers, pipeline
from jobai.config import load_config
from jobai.sourcing import ingest
from jobai.store import SqliteStore
from tests.tooling import needs_resume_tools    # skipped without tectonic and poppler

JD = "Build backend services with Python, FastAPI, PostgreSQL, Docker, REST APIs and Git. New grad welcome. Apply by 2099-01-15."


class NoNet:
    def get(self, *a, **k): raise AssertionError("no network: the posting carries its description")


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setenv("DAILY_CAP", "2")
    monkeypatch.setenv("JOBAI_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(answers, "consent_authorized", lambda field, p: True)
    srv, base = fake_ats.serve()
    st = SqliteStore(str(tmp_path / "c.sqlite"))
    st.set_setting("qa_memory", {"are you legally authorized to work in the united states": "No"})
    cfg = load_config()
    post = {"company": "Acme", "ats": "greenhouse", "title": "Software Engineer, New Grad", "location": "Austin, TX", "posted": date.today().isoformat(), "source": "greenhouse board",
            "category": "Software Engineering", "sponsorship_hint": "", "url": "https://boards.greenhouse.io/acme/jobs/777", "description": JD}
    stats = ingest(st, cfg, [post], NoNet(), {})
    assert stats["new"] == 1 and stats["eligible"] + stats["review"] == 1, stats
    from jobai.store import update_job
    j0 = st.list_jobs()[0]
    update_job(st, j0["id"], url=base + "/?co=Acme", apply_url=base + "/?co=Acme")          # ingestion's public-https rule is correct; the test then points the same record at the local employer stand-in
    r = pipeline.run_apply(st, cfg, submit=True, sleep=lambda s: None)
    yield st, r
    srv.shutdown()


@needs_resume_tools
def test_a_new_application_carries_every_record(run):
    st, r = run
    assert r["attempted"] == 1, r
    j = st.list_jobs()[0]
    # ingestion: why it matched, how eligibility was decided, where the posting came from, when it closes
    assert isinstance(j["match"], (int, float)) and isinstance(j["matched"], list) and isinstance(j["missing"], list)
    assert j["eligibility"] and j["eligibility"].get("state")
    assert j["provenance"] and j["identity_key"] and j["deadline"]["deadline"] == "2099-01-15"
    # preparation: which resume, and how it scored
    assert isinstance(j["resume_version"], dict) and j["resume_version"].get("score") is not None and j["resume_version"].get("pdf_sha256"), "the resume version must record its score and the exact PDF"
    assert j["ats_coverage"] is not None and j["resume_pdf"].endswith(".pdf")
    # QA history: every question asked and who answered, plus the checkpoint verdict
    assert j["qa"] and all({"question", "answer", "source"} <= set(q) for q in j["qa"])
    assert (j.get("diag") or {}).get("qa_verdict") == "PASS" and (j["diag"].get("qa_score") is not None)
    # outcome and evidence
    assert j["status"] == "Applied" and j["confirmation"] and j["qa_post"] is not None and j["attempt_at"]


@needs_resume_tools
def test_the_event_trail_has_the_decision_points(run):
    st, _ = run
    kinds = {e["kind"] for e in st.list_events(500)}
    assert {"submit_claim", "apply", "status"} <= kinds
