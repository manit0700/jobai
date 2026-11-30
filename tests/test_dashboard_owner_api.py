"""Owner JSON API: writing policy, held answer drafts, per-job readiness, exclusions, pilot counters. Login on every route, same-site writes only,
read-back after writes, audit events without answer text."""
import importlib

import pytest
from fastapi.testclient import TestClient

DRAFT_Q = "How does this position fit with your career goals?"
OWNER_TEXT = "Owner-edited text: I want to build production software with a strong team. EXACT-OWNER-WORDS-7731."


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "o.sqlite"))
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "s3cret")
    import jobai.dashboard.app as m
    m = importlib.reload(m)
    m.store.put_job({"id": "h1", "company": "Acme", "title": "Software Engineer", "status": "Held", "ats": "greenhouse", "url": "https://boards.greenhouse.io/acme/jobs/1",
                     "last_code": "MISSING_REQUIRED_ANSWER", "last_reason": "required fields with no safe answer", "unanswered": [DRAFT_Q + "*"],
                     "hold": {"code": "MISSING_REQUIRED_ANSWER", "title": "Needs an answer", "who": "you", "next_action": "answer", "detail": "", "awaiting": [DRAFT_Q]},
                     "qa_check": {"verdict": "FIX", "score": 75, "reasons": ["required question empty"]}, "attempts": 1})
    c = TestClient(m.app, follow_redirects=False)
    return c, m


def sign_in(c):
    r = c.post("/login", data={"password": "pw"})
    c.cookies.set("jobai_session", r.cookies["jobai_session"])
    return c


def hold_draft(m, job_id="h1", question=DRAFT_Q, text="Drafted from verified facts."):
    from jobai import answer_drafts
    answer_drafts.record(m.store, m.store.get_job(job_id), question, {"text": text, "sources": ["profile:school"]}, "2026-11-25T10:00:00+00:00")


NEW_ROUTES = [("GET", "/api/writing-policy"), ("POST", "/api/writing-policy/approve"), ("POST", "/api/writing-policy/revoke"),
              ("GET", "/api/answer-drafts"), ("POST", "/api/answer-drafts/approve"), ("GET", "/api/jobs/h1/readiness"),
              ("GET", "/api/exclusions"), ("POST", "/api/exclusions")]


@pytest.mark.parametrize("method,path", NEW_ROUTES)
def test_every_new_route_needs_the_login(client, method, path):
    c, _ = client
    assert c.request(method, path, json={} if method == "POST" else None).status_code == 401


@pytest.mark.parametrize("path,body", [("/api/writing-policy/approve", {"auto": ["routine_textarea"], "max_words": 150}),
                                       ("/api/writing-policy/revoke", {}), ("/api/answer-drafts/approve", {"job_id": "h1", "question": DRAFT_Q, "text": "x"}),
                                       ("/api/exclusions", {"add": {"kind": "company", "value": "Acme"}})])
def test_a_cross_site_write_is_refused_and_changes_nothing(client, path, body):
    c, m = client
    sign_in(c)
    r = c.post(path, json=body, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    assert m.store.get_setting("writing_policy") is None and not m.store.get_setting("blocked_companies") and not m.store.get_setting("approved_answers")


# --- writing policy ------------------------------------------------------------------------------------------------------------------
def test_writing_policy_defaults_approve_and_revoke(client):
    c, m = sign_in(client[0]), client[1]
    v = c.get("/api/writing-policy").json()
    assert v["policy"]["approved"] is False and set(v["policy"]["categories"].values()) == {"hold"} and v["max_words_range"] == [20, 400]
    r = c.post("/api/writing-policy/approve", json={"auto": ["routine_textarea", "cover_letter"], "max_words": 150})
    assert r.status_code == 200
    p = r.json()["policy"]
    assert p["approved"] is True and p["by"] == "dashboard" and p["max_words"] == 150
    assert p["categories"] == {"routine_textarea": "auto", "cover_letter": "auto", "why_company": "hold", "career_goals": "hold"}
    assert m.store.get_setting("writing_policy")["categories"]["cover_letter"] == "auto"                 # stored, not just echoed
    ev = [e for e in m.store.list_events(20) if e["kind"] == "writing_policy_approved"]
    assert ev and ev[0]["by"] == "dashboard"
    r = c.post("/api/writing-policy/revoke")
    assert r.status_code == 200 and r.json()["policy"]["approved"] is False and set(r.json()["policy"]["categories"].values()) == {"hold"}
    assert [e for e in m.store.list_events(20) if e["kind"] == "writing_policy_revoked"][0]["by"] == "dashboard"


@pytest.mark.parametrize("body", [{}, {"auto": [], "max_words": 100}, {"auto": "cover_letter", "max_words": 100}, {"auto": ["essays"], "max_words": 100},
                                  {"auto": ["cover_letter"], "max_words": 5}, {"auto": ["cover_letter"], "max_words": 999}, {"auto": ["cover_letter"], "max_words": True},
                                  {"auto": ["cover_letter"], "max_words": "150"}, {"auto": ["cover_letter"]}, [1, 2]])
def test_a_bad_writing_policy_is_refused_with_400_and_nothing_is_stored(client, body):
    c, m = sign_in(client[0]), client[1]
    assert c.post("/api/writing-policy/approve", json=body).status_code == 400
    assert m.store.get_setting("writing_policy") is None


# --- held answer drafts --------------------------------------------------------------------------------------------------------------
def test_pending_drafts_are_listed_with_their_category(client):
    c, m = sign_in(client[0]), client[1]
    assert c.get("/api/answer-drafts").json() == {"drafts": [], "count": 0}
    hold_draft(m)
    d = c.get("/api/answer-drafts").json()
    assert d["count"] == 1
    row = d["drafts"][0]
    assert row["job_id"] == "h1" and row["company"] == "Acme" and row["title"] == "Software Engineer" and row["question"] == DRAFT_Q
    assert row["category"] == "career_goals" and row["draft"] == "Drafted from verified facts." and row["created_at"] and row["approvable"] is True


def test_approving_a_draft_stores_the_exact_owner_text_and_requeues_a_job_held_only_for_it(client):
    c, m = sign_in(client[0]), client[1]
    hold_draft(m)
    r = c.post("/api/answer-drafts/approve", json={"job_id": "h1", "question": DRAFT_Q, "text": OWNER_TEXT})
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["approved"] is True and b["requeued"] is True and b["status"] == "Not applied" and b["still_blocking"] == []
    from jobai.answers import norm_q
    assert m.store.get_setting("approved_answers")["h1"]["essays"][norm_q(DRAFT_Q)]["text"] == OWNER_TEXT        # word for word
    assert c.get("/api/answer-drafts").json()["count"] == 0                                                        # no longer pending
    evs = m.store.list_events(50)
    kinds = {e["kind"] for e in evs}
    assert {"answer_draft_approved", "answer_draft_requeued"} <= kinds
    for e in evs:
        if e["kind"] in ("answer_draft_approved", "answer_draft_requeued", "status"):
            assert "EXACT-OWNER-WORDS" not in str(e)                                                                 # the audit trail carries no answer text


def test_a_job_with_another_open_question_is_not_requeued_and_says_what_still_blocks(client):
    c, m = sign_in(client[0]), client[1]
    m.store.put_job({**m.store.get_job("h1"), "unanswered": [DRAFT_Q, "Describe a hard bug you fixed*"]})
    hold_draft(m)
    b = c.post("/api/answer-drafts/approve", json={"job_id": "h1", "question": DRAFT_Q, "text": OWNER_TEXT}).json()
    assert b["approved"] is True and b["requeued"] is False and b["status"] == "Held" and b["still_blocking"] == ["Describe a hard bug you fixed"]


def test_an_uncertain_submission_is_never_requeued_by_a_draft_approval(client):
    c, m = sign_in(client[0]), client[1]
    m.store.put_job({**m.store.get_job("h1"), "submit_claim": {"token": "tok-secret-123", "at": "2026-11-25T10:00:00+00:00"}})
    hold_draft(m)
    b = c.post("/api/answer-drafts/approve", json={"job_id": "h1", "question": DRAFT_Q, "text": OWNER_TEXT}).json()
    assert b["approved"] is True and b["requeued"] is False and m.store.get_job("h1")["status"] == "Held"


@pytest.mark.parametrize("q", ["Will you now or in the future require visa sponsorship?", "Are you legally authorized to work in the United States?",
                               "What is your gender?", "Are you Hispanic or Latino?", "Please describe your veteran status", "Are you a U.S. citizen?"])
def test_immigration_and_self_id_wordings_are_refused_with_409(client, q):
    c, m = sign_in(client[0]), client[1]
    hold_draft(m, question=q)
    r = c.post("/api/answer-drafts/approve", json={"job_id": "h1", "question": q, "text": "Yes"})
    assert r.status_code == 409
    assert not m.store.get_setting("approved_answers")
    assert c.get("/api/answer-drafts").json()["drafts"][0]["approvable"] is False


@pytest.mark.parametrize("body,code", [({"job_id": "h1", "question": DRAFT_Q}, 400), ({"job_id": "h1", "question": DRAFT_Q, "text": "   "}, 400),
                                       ({"job_id": "h1", "question": DRAFT_Q, "text": "x" * 4001}, 400), ({"job_id": "h1", "question": 7, "text": "x"}, 400),
                                       ({"job_id": "nope", "question": DRAFT_Q, "text": "x"}, 404), ({"job_id": "h1", "question": "Why us?", "text": "x"}, 404)])
def test_bad_draft_approvals_are_refused_and_nothing_is_stored(client, body, code):
    c, m = sign_in(client[0]), client[1]
    hold_draft(m)
    assert c.post("/api/answer-drafts/approve", json=body).status_code == code
    assert not m.store.get_setting("approved_answers") and m.store.get_job("h1")["status"] == "Held"


# --- readiness ------------------------------------------------------------------------------------------------------------------------
def test_readiness_reports_hold_qa_questions_pilot_and_claim_without_the_token(client):
    c, m = sign_in(client[0]), client[1]
    m.store.put_job({**m.store.get_job("h1"), "submit_claim": {"token": "tok-secret-123", "at": "2026-11-25T10:00:00+00:00"}})
    hold_draft(m)
    before = m.store.get_job("h1")
    r = c.get("/api/jobs/h1/readiness")
    assert r.status_code == 200
    d = r.json()
    assert d["status"] == "Held" and d["hold"]["code"] == "MISSING_REQUIRED_ANSWER" and d["qa_check"]["verdict"] == "FIX"
    assert d["unanswered"] == [{"question": DRAFT_Q, "approved_for_this_job": False, "taught": False, "draft_pending": True, "refused_as_free_text": False}]
    assert d["pilot"] == {"active": False, "allows": True}
    assert d["submit_claim"]["exists"] is True and "tok-secret-123" not in r.text
    codes = {b["code"] for b in d["blocking"]}
    assert {"MISSING_REQUIRED_ANSWER", "QA_FIX", "UNANSWERED", "SUBMIT_CLAIM"} <= codes
    assert m.store.get_job("h1") == before                                                   # read-only
    assert c.get("/api/jobs/missing/readiness").status_code == 404


def test_readiness_shows_a_duplicate_a_pilot_platform_and_an_exclusion(client):
    c, m = sign_in(client[0]), client[1]
    m.store.put_job({"id": "a1", "company": "Beta", "title": "Backend Engineer", "status": "Applied", "ats": "greenhouse", "url": "https://boards.greenhouse.io/beta/jobs/9"})
    m.store.put_job({"id": "n1", "company": "Beta", "title": "Backend Engineer", "status": "Not applied", "ats": "lever", "url": "https://jobs.lever.co/beta/1"})
    from jobai import pilot
    pilot.start(m.store, "owner")
    assert c.post("/api/exclusions", json={"add": {"kind": "host", "value": "https://jobs.lever.co/beta/1"}}).json()["changed"] is True
    d = c.get("/api/jobs/n1/readiness").json()
    assert d["pilot"] == {"active": True, "allows": False}
    assert d["duplicate"]["same_position_as"]["id"] == "a1"
    assert d["excluded"]["host"] == "jobs.lever.co"
    assert {"PILOT_PLATFORM", "DUPLICATE", "EXCLUDED"} <= {b["code"] for b in d["blocking"]}


# --- exclusions -----------------------------------------------------------------------------------------------------------------------
def test_exclusions_add_and_remove_reuse_the_settings_the_picker_reads(client):
    c, m = sign_in(client[0]), client[1]
    from jobai import improve
    m.store.set_setting("blocked_hosts", ["learned.example.com"])               # one the learning agent added stays listed
    assert c.get("/api/exclusions").json()["hosts"] == ["learned.example.com"]
    r = c.post("/api/exclusions", json={"add": {"kind": "company", "value": "  acme "}})
    assert r.status_code == 200 and r.json()["value"] == "Acme" and r.json()["companies"] == ["Acme"]        # the stored spelling, so the picker matches it
    assert "Acme" in improve.blocked_companies(m.store)
    assert c.post("/api/exclusions", json={"add": {"kind": "company", "value": "Acme"}}).json()["changed"] is False
    r = c.post("/api/exclusions", json={"add": {"kind": "host", "value": "https://www.Careers.Example.com/jobs/1"}})
    assert r.json()["value"] == "careers.example.com" and "careers.example.com" in improve.blocked_hosts(m.store)
    ev = [e for e in m.store.list_events(20) if e["kind"] == "exclusion_changed"]
    assert len(ev) == 2 and ev[0]["by"] == "dashboard" and ev[0]["list"] == "host"
    r = c.post("/api/exclusions", json={"remove": {"kind": "company", "value": "ACME"}})
    assert r.json()["changed"] is True and r.json()["companies"] == [] and not improve.blocked_companies(m.store)
    assert c.post("/api/exclusions", json={"remove": {"kind": "host", "value": "nothere.example.com"}}).json()["changed"] is False


@pytest.mark.parametrize("body", [{}, {"add": {"kind": "company", "value": "A"}, "remove": {"kind": "company", "value": "A"}}, {"add": "Acme"},
                                  {"add": {"kind": "title", "value": "x"}}, {"add": {"kind": "company", "value": ""}}, {"add": {"kind": "company", "value": 5}},
                                  {"add": {"kind": "company", "value": "bad\x00name"}}, {"add": {"kind": "host", "value": "not a host"}},
                                  {"add": {"kind": "host", "value": "localhost"}}, {"add": {"kind": "company", "value": "x" * 301}}, {"drop": {"kind": "company", "value": "A"}}])
def test_bad_exclusion_input_is_refused_with_400_and_nothing_is_stored(client, body):
    c, m = sign_in(client[0]), client[1]
    assert c.post("/api/exclusions", json=body).status_code == 400
    assert not m.store.get_setting("blocked_companies") and not m.store.get_setting("blocked_hosts")


def test_a_full_exclusion_list_refuses_more_with_409(client):
    c, m = sign_in(client[0]), client[1]
    from jobai.dashboard import owner_api
    m.store.set_setting("blocked_hosts", [f"h{i}.example.com" for i in range(owner_api.MAX_EXCLUSIONS)])
    assert c.post("/api/exclusions", json={"add": {"kind": "host", "value": "one-more.example.com"}}).status_code == 409


# --- pilot counters -------------------------------------------------------------------------------------------------------------------
def test_the_pilot_view_shows_used_remaining_and_daily_room(client):
    c, m = sign_in(client[0]), client[1]
    v = c.get("/api/pilot").json()
    assert v["used"] == 0 and v["remaining"] is None and v["used_today"] == 0 and v["daily_room"] == m.cfg.daily_cap
    assert c.post("/api/pilot/start", json={"daily_cap": 2, "total_limit": 5}).status_code == 200
    v = c.get("/api/pilot").json()
    assert v["used"] == 0 and v["remaining"] == 5 and v["daily_room"] == min(2, m.cfg.daily_cap)


def test_readiness_carries_the_canonical_state(tmp_path):
    from jobai import state_model
    from jobai.config import load_config
    from jobai.dashboard import owner_api
    from jobai.store import SqliteStore
    st = SqliteStore(str(tmp_path / "r.db"))
    job = {"id": "r1", "company": "Acme", "title": "Engineer", "ats": "greenhouse", "status": "Held", "attempts": 0, "last_code": "SUBMIT_UNCONFIRMED"}
    st.put_job(job)
    cfg = load_config()
    out = owner_api.readiness(st, cfg, st.get_job("r1"))
    assert out["state"] == state_model.derive(st.get_job("r1"), bool(cfg.auto_submit))
    assert out["state"]["state"] == state_model.derive(st.get_job("r1"))["state"]
