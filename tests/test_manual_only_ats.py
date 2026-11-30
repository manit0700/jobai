"""Owner decision 2026-11-28: SmartRecruiters is manual-only. Its application form sits behind bot protection (DataDome) that the engine never
tries to get past, so it is never picked for an automatic application (Not applied pool or an approved dry run), never a pilot platform, and is
prepared for the owner to apply by hand instead (status Manual with a tailored resume). Fictional data only."""
from __future__ import annotations

import pytest

from jobai import pilot, pipeline, pipeline_pick
from jobai.config import load_config
from jobai.sourcing import AUTO_ATS, MANUAL_ATS
from jobai.store import SqliteStore
from tests.test_apply_safety import open_job

CFG = load_config()
SR = {"ats": "smartrecruiters", "url": "https://jobs.smartrecruiters.com/Orbit/7439", "apply_url": "https://jobs.smartrecruiters.com/Orbit/7439"}


@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "m.sqlite"))


def test_smartrecruiters_is_manual_only_not_automatic():
    assert "smartrecruiters" in MANUAL_ATS and "smartrecruiters" not in AUTO_ATS


def test_a_smartrecruiters_job_is_never_picked_for_an_automatic_application(st):
    st.put_job(open_job("gh1", company="Acme"))
    st.put_job(open_job("sr1", company="Orbit", **SR))
    st.put_job({**open_job("sr2", company="Nimbus", **SR), "status": "Ready to Submit", "approved": True})   # even an approved dry run
    ids = {j["id"] for j in pipeline_pick.pick_candidates(st, CFG, 10)}
    assert "gh1" in ids and not ids & {"sr1", "sr2"}


def test_a_pilot_cannot_allow_a_manual_only_site(st):
    with pytest.raises(ValueError, match="manual-only"):
        pilot.start(st, "owner", allowed_ats=["greenhouse", "SmartRecruiters"], daily_cap=1, total_limit=1)


def test_a_smartrecruiters_job_is_prepared_for_the_owner_to_apply_by_hand(st, tmp_path, monkeypatch):
    from jobai import blobs, employment
    pdf = tmp_path / "r.pdf"; pdf.write_bytes(b"%PDF-1.4 m")
    monkeypatch.setattr(pipeline, "tailor", lambda j, c: {"ok": True, "pdf": str(pdf), "tex": "r.tex", "track": "SWE", "coverage": 80, "version": {}})
    monkeypatch.setattr(pipeline, "review", lambda j, r, m: {"verdict": "apply", "transcript": ["ok"], "agents": []})
    monkeypatch.setattr(blobs, "publish", lambda *a, **k: None)
    monkeypatch.setattr(employment, "screen", lambda store, jobs, say: jobs)
    st.put_job(open_job("sr1", company="Orbit", **SR))
    assert pipeline.queue_manual(st, CFG, {**pipeline.strategy(st, CFG), "manual_cap": 5}) == 1
    j = st.get_job("sr1")
    assert j["status"] == "Manual" and j["resume_pdf"] == str(pdf) and not j.get("applied_at")
