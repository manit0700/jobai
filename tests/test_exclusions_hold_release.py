"""Exclusions apply to Ready to Submit too, match any case and spacing, record who and when, and owner removals stick against the Learning
agent. Approve on a POSSIBLE_REPOST or WRITING_POLICY hold releases it at once, never for a job whose submission is uncertain, claimed,
unresolved or already sent, and never submits anything."""
import importlib
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from jobai import exclusions, formdiag as fd, hold_release, improve, pipeline, repost, unresolved, writing_policy
from jobai.config import load_config
from jobai.store import SqliteStore

JD = "Build REST APIs in Python with FastAPI and Docker. PostgreSQL and React. Entry level welcome. Visa sponsorship available."


def open_job(jid, company="Acme Corp", status="Not applied", **kw):
    return {"id": jid, "company": company, "title": "Software Engineer", "description": JD, "ats": "greenhouse", "has_jd": True, "match": 95,
            "sponsorship": "silent", "posted": date.today().isoformat(), "url": f"https://boards.example.test/{jid}",
            "apply_url": f"https://boards.example.test/{jid}", "status": status, "attempts": 0, "matched": [], "missing": [], "type": "New Grad",
            "source": "t", "location": "Austin, TX", **kw}


def held(jid, code, **kw):
    return open_job(jid, status="Held", last_code=code, last_reason="held", hold=fd.hold_card(code, "held"), attempts=1, **kw)


@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "x.sqlite"))


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "o.sqlite"))
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "s3cret")
    import jobai.dashboard.app as m
    m = importlib.reload(m)
    c = TestClient(m.app, follow_redirects=False)
    r = c.post("/login", data={"password": "pw"})
    c.cookies.set("jobai_session", r.cookies["jobai_session"])
    return c, m


# --- D3 b: case and whitespace ---------------------------------------------------------------------------------------------------------
def test_company_and_host_matching_ignores_case_and_spacing(st):
    st.set_setting("blocked_companies", ["  acme   CORP "])
    st.set_setting("blocked_hosts", ["WWW.Jobs.Example.COM"])
    check = exclusions.matcher(st)
    assert check({"company": "Acme Corp"})["kind"] == "company"
    assert check({"company": "ACME\tcorp"})["kind"] == "company"
    assert check({"company": "Acme Corporation"}) is None
    assert check({"company": "Other", "url": "https://jobs.example.com/1"})["kind"] == "host"
    st.put_job(open_job("n1", company="ACME corp"))
    st.put_job(open_job("n2", company="Other Co"))
    assert {j["id"] for j in pipeline.pick_candidates(st, load_config(), 10)} == {"n2"}


def test_the_api_dedupes_and_removes_any_spelling(client):
    c, m = client
    assert c.post("/api/exclusions", json={"add": {"kind": "company", "value": "Acme Corp"}}).json()["changed"] is True
    assert c.post("/api/exclusions", json={"add": {"kind": "company", "value": "  ACME   corp"}}).json()["changed"] is False
    m.store.put_job(open_job("n1", company="acme CORP"))
    d = c.get("/api/jobs/n1/readiness").json()
    assert d["excluded"]["company"] is True and "EXCLUDED" in {b["code"] for b in d["blocking"]}
    r = c.post("/api/exclusions", json={"remove": {"kind": "company", "value": "acme corp "}})
    assert r.json()["changed"] is True and r.json()["companies"] == []


# --- D3 a: Ready to Submit -----------------------------------------------------------------------------------------------------------------
def test_an_exclusion_skips_a_ready_to_submit_job_without_changing_its_record(st):
    st.put_job(open_job("r1", status="Ready to Submit", approved=True, qa_check={"verdict": "PASS"}))
    cfg = load_config()
    assert [j["id"] for j in pipeline.pick_candidates(st, cfg, 5)] == ["r1"]
    before = st.get_job("r1")
    exclusions.add(st, "company", "ACME CORP", by="dashboard")
    assert pipeline.pick_candidates(st, cfg, 5) == []
    assert pipeline.pick_candidates(st, cfg, 5) == []                                     # twice: the reason is recorded once
    got = st.get_job("r1")
    assert got["status"] == "Ready to Submit" and got["approved"] is True and got["qa_check"] == before["qa_check"]
    assert got["excluded_skip"]["kind"] == "company" and "excluded by the owner" in got["excluded_skip"]["why"]
    assert len([e for e in st.list_events(50, "r1") if e["kind"] == "exclusion_skipped"]) == 1
    exclusions.remove(st, "company", "acme corp", by="dashboard")
    assert [j["id"] for j in pipeline.pick_candidates(st, cfg, 5)] == ["r1"]               # picked again exactly as it was
    assert st.get_job("r1")["excluded_skip"] is None and st.get_job("r1")["status"] == "Ready to Submit"


def test_readiness_explains_an_excluded_ready_job(client):
    c, m = client
    m.store.put_job(open_job("r1", status="Ready to Submit", approved=True))
    c.post("/api/exclusions", json={"add": {"kind": "host", "value": "boards.example.test"}})
    pipeline.pick_candidates(m.store, m.cfg, 5)
    d = c.get("/api/jobs/r1/readiness").json()
    assert d["excluded"]["host"] == "boards.example.test" and d["excluded"]["skipped_in_run"]["kind"] == "host"
    assert any(b["code"] == "EXCLUDED" and "site boards.example.test" in b["detail"] for b in d["blocking"])


# --- D3 c: who and when --------------------------------------------------------------------------------------------------------------------
def test_who_added_an_exclusion_and_when_with_an_event_on_add_and_remove(client):
    c, m = client
    m.store.set_setting("blocked_hosts", ["old.example.com"])                              # made before by/at was recorded
    v = c.post("/api/exclusions", json={"add": {"kind": "company", "value": "Beta"}}).json()
    row = v["entries"]["company"][0]
    assert row["value"] == "Beta" and row["by"] == "dashboard" and row["at"] and row["source"] == "owner"
    assert v["entries"]["host"] == [{"value": "old.example.com", "by": None, "at": None, "source": None}]
    c.post("/api/exclusions", json={"remove": {"kind": "company", "value": "beta"}})
    ev = [e for e in m.store.list_events(20) if e["kind"] == "exclusion_changed"]
    assert [e["action"] for e in ev] == ["remove", "add"] and all(e["by"] == "dashboard" and e["at"] for e in ev)
    rem = c.get("/api/exclusions").json()["removed"]["company"]
    assert rem[0]["by"] == "dashboard" and rem[0]["at"] and exclusions.key("company", rem[0]["value"]) == "beta"


# --- D3 d: owner removals stick ------------------------------------------------------------------------------------------------------------
def _hold(st, job):
    improve.record_application(st, job, SimpleNamespace(outcome="held", reason="required fields with no safe answer", code="", unanswered=[]))


def _wall(st, job):
    improve.record_application(st, job, SimpleNamespace(outcome="held", reason="login or account", code=fd.AUTH_REQUIRED, unanswered=[]))


def test_the_learning_agent_does_not_re_add_a_company_the_owner_removed(st):
    job = open_job("x1", company="Mossbank Health")
    _hold(st, job); _hold(st, job)
    assert "Mossbank Health" in improve.blocked_companies(st)
    assert exclusions.view(st)["company"][0]["source"] == "learning"
    exclusions.remove(st, "company", "MOSSBANK health", by="dashboard")
    for _ in range(4):
        _hold(st, job)
    assert not improve.blocked_companies(st)
    exclusions.add(st, "company", "Mossbank Health", by="dashboard")                           # the owner can add it back themselves
    assert not exclusions.removed_by_owner(st, "company", "Mossbank Health") and "Mossbank Health" in improve.blocked_companies(st)


def test_the_learning_agent_does_not_re_add_a_host_the_owner_removed(st):
    job = {**open_job("x2", company="Foo"), "ats": "other", "url": "https://careers.foo.com/1", "apply_url": "https://careers.foo.com/1"}
    for _ in range(3):
        _wall(st, job)
    assert "careers.foo.com" in improve.blocked_hosts(st)
    exclusions.remove(st, "host", "Careers.Foo.com", by="dashboard")
    for _ in range(5):
        _wall(st, job)
    assert "careers.foo.com" not in improve.blocked_hosts(st)


# --- D4: release on Approve ------------------------------------------------------------------------------------------------------------------
def test_approve_releases_a_possible_repost_at_once_and_nothing_is_submitted(client):
    c, m = client
    m.store.put_job(open_job("a1", status="Applied", applied_at="2026-11-20T10:00:00+00:00"))
    m.store.put_job(held("p1", fd.POSSIBLE_REPOST, repost_of="a1", repost_from="Not applied", repost_held_at="2026-11-25T00:00:00+00:00"))
    d = c.get("/api/jobs/p1/readiness").json()
    assert d["release"]["approve_releases"] is True and "same job" in d["release"]["plain"] and d["duplicate"]["possible_repost"]["of"] == "a1"
    assert any(b["code"] == fd.POSSIBLE_REPOST and "same job" in b["detail"] for b in d["blocking"])
    r = c.post("/api/jobs/p1/approve").json()
    assert r["ok"] is True and r["status"] == "Not applied" and r["hold"] is None and r["release"]["released"] is True
    assert r["lifecycle"] in ("ELIGIBLE", "VERIFIED")
    j = m.store.get_job("p1")
    assert j["hold"] is None and j["last_code"] is None and j["repost_cleared"]["anchors"] == ["a1"]
    kinds = [e["kind"] for e in m.store.list_events(20, "p1")]
    assert "owner_approved" in kinds and "hold_released" in kinds and "repost_approved" in kinds
    ev = next(e for e in m.store.list_events(20, "p1") if e["kind"] == "owner_approved")
    assert ev["released"] is True and ev["released_to"] == "Not applied" and ev["hold_code"] == fd.POSSIBLE_REPOST
    assert repost.release_approved_reposts(m.store) == 0                                    # nothing left for the next run
    assert m.store.get_job("a1")["status"] == "Applied" and not j.get("applied_at")


@pytest.mark.parametrize("extra,why", [
    ({"submit_claim": {"token": "t", "at": "2026-11-25T00:00:00+00:00"}}, "submit claim"),
    ({"last_code": "SUBMIT_UNCONFIRMED"}, "Submit may already"),
    ({"recovery_state": "SUBMISSION_UNCONFIRMED"}, "Submit may already"),
    ({"last_reason": "submit clicked, but no confirmation was seen"}, "Submit may already"),
])
def test_release_is_refused_for_an_uncertain_or_claimed_job(client, extra, why):
    c, m = client
    job = held("p1", fd.POSSIBLE_REPOST, repost_of="a1", repost_from="Not applied")
    job.update(extra)
    if "last_code" in extra:
        job["hold"] = fd.hold_card(fd.POSSIBLE_REPOST, "held")                                  # the card says repost; the record says unconfirmed
    m.store.put_job(job)
    r = c.post("/api/jobs/p1/approve").json()
    assert r["status"] == "Held" and r["release"]["released"] is False and why in r["release"]["why_not"]
    assert m.store.get_job("p1")["status"] == "Held" and not m.store.get_job("p1").get("repost_cleared")
    assert c.get("/api/jobs/p1/readiness").json()["release"]["approve_releases"] is False


def test_release_is_refused_for_a_job_on_the_unresolved_list(client, monkeypatch):
    c, m = client
    m.store.put_job(held("p1", fd.POSSIBLE_REPOST, repost_of="a1", repost_from="Not applied"))
    monkeypatch.setattr(unresolved, "_load", lambda: (frozenset({"p1"}), frozenset()))
    r = c.post("/api/jobs/p1/approve").json()
    assert r["release"]["released"] is False and "unresolved" in r["release"]["why_not"] and m.store.get_job("p1")["status"] == "Held"


def test_release_is_refused_for_a_sent_application(st):
    job = {**held("s1", fd.POSSIBLE_REPOST, repost_of="a1"), "status": "Applied"}
    st.put_job(job)
    assert "already sent" in hold_release.refusal(st, job)
    assert hold_release.release(st, "s1")["released"] is False and st.get_job("s1")["status"] == "Applied"


def test_approve_releases_a_writing_policy_hold_only_once_the_policy_allows_cover_letters(client):
    c, m = client
    m.store.put_job(held("w1", fd.WRITING_POLICY, cover_withheld="the writing policy holds cover_letter"))
    d = c.get("/api/jobs/w1/readiness").json()
    assert d["release"]["approve_releases"] is False and "cover letter" in d["release"]["plain"]
    r = c.post("/api/jobs/w1/approve").json()
    assert r["status"] == "Held" and r["release"]["released"] is False and "writing policy" in r["release"]["why_not"]
    writing_policy.approve(m.store, {"cover_letter": "auto"}, 200, by="owner")
    r = c.post("/api/jobs/w1/approve").json()
    assert r["status"] == "Not applied" and r["release"]["released"] is True
    j = m.store.get_job("w1")
    assert j["attempts"] == 0 and j["policy_retried"] is True and j["hold"] is None and j["last_code"] is None
