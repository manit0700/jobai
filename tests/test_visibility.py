import importlib

import pytest
from fastapi.testclient import TestClient

import fake_ats
from jobai.answers import build_profile, norm_q, resolve
from jobai.applier import apply_batch
from jobai.config import load_config
from jobai.pipeline import learn_from_success
from jobai.resume import describe_edits
from jobai.store import SqliteStore

JD = "Software Engineer, AI Agents. Build LLM applications with Python, FastAPI, RAG, Postgres, Docker. Experience with AWS preferred."



@pytest.fixture(autouse=True)
def _owner_authorized_the_fixture_consents(monkeypatch, request):
    """These fixtures carry consent boxes. Production has no global switch, so the tests state the owner's per-wording authorization explicitly."""
    if "consent" in request.node.name and "authorized" not in request.node.name and "explicit" not in request.node.name:
        return                                   # the consent-safety tests exercise the real, strict function
    from jobai import answers
    monkeypatch.setattr(answers, "consent_authorized", lambda field, p: True)

def test_describe_edits_is_plain_data_and_honest_about_gaps():
    rpt = {"covered": ["python", "fastapi", "rag"], "missing": ["aws"], "coverage": 90}
    e = describe_edits("AI", "Software Engineer, AI Agents", JD, 6, rpt)
    assert e["track"] == "AI" and len(e["projects"]) == 3 and all(len(p["bullets"]) == 3 for p in e["projects"])
    assert e["not_claimed"] == ["aws"] and "aws" not in " ".join(i.lower() for g in e["skills"] for i in g["items"])
    assert any("Postgres" in g["items"] for g in e["skills"] if g["group"] == "Databases")      # JD spelling mirrored
    import json; json.dumps(e)                                                                    # storable in Firestore/SQLite


def test_memory_answers_beat_rules_and_match_options():
    P = build_profile(load_config(), {"_memory": {norm_q("What is your preferred work style?*"): "Hybrid"}})
    a = resolve({"label": "What is your preferred work style? *", "type": "select", "options": ["On-site", "Hybrid team", "Remote"], "name": ""}, P)
    assert a.rule == "memory" and a.value == "Hybrid team"
    t = resolve({"label": "What is your preferred work style?", "type": "text", "options": [], "name": ""}, P)
    assert t.value == "Hybrid"
    # a saved answer to a FACTUAL question (education level) that the evidence cannot support is not reused
    P2 = build_profile(load_config(), {"_memory": {norm_q("What is your highest level of education?*"): "Bachelor's"}})
    assert resolve({"label": "What is your highest level of education? *", "type": "select", "options": ["High school", "Bachelor's degree", "Master's"], "name": ""}, P2) is None


def test_only_short_non_company_llm_answers_are_learned(tmp_path):
    st = SqliteStore(str(tmp_path / "m.sqlite"))
    job = {"id": "j", "company": "Acme"}
    qa = [{"question": "Preferred work style?", "answer": "Hybrid", "source": "llm-choice", "status": "filled"},
          {"question": "Highest education?", "answer": "Bachelor's", "source": "llm-choice", "status": "filled"},          # factual: never learned
          {"question": "Do you have experience with Git?", "answer": "Yes", "source": "llm-choice", "status": "filled"},  # Yes/No: decided from evidence each time
          {"question": "Why Acme?", "answer": "Because Acme builds things.", "source": "llm-text", "status": "filled"},
          {"question": "Tell us about yourself", "answer": "x" * 200, "source": "llm-text", "status": "filled"},
          {"question": "Email", "answer": "a@b.c", "source": "rules", "status": "filled"}]
    assert learn_from_success(st, job, qa) == 1
    assert list(st.get_setting("qa_memory")) == [norm_q("Preferred work style?")]


def test_applier_logs_every_question_with_who_answered():
    srv, base = fake_ats.serve()
    try:
        import tempfile, pathlib
        tmp = pathlib.Path(tempfile.mkdtemp()); pdf = tmp / "resume.pdf"; pdf.write_bytes(b"%PDF-1.4 t")
        P = build_profile(load_config(), {"_memory": {norm_q("Are you legally authorized to work in the United States? *"): "No"}})
        items = [{"url": base + "/essay", "resume": str(pdf), "shot": str(tmp / "s.png"),
                  "assist": lambda f: __import__("jobai.answers", fromlist=["Answer"]).Answer("I built TripWeaver.", "llm-text")}]
        res = [r for _, r in apply_batch(items, P, submit=False)][0]
    finally:
        srv.shutdown()
    by = {q["question"]: q for q in res.qa}
    assert by["First Name *"]["answer"] == "Alex" and by["First Name *"]["source"] == "first-name"
    assert any(q["source"] == "resume" for q in res.qa)
    why = next(q for q in res.qa if q["question"].startswith("Why do you want"))
    assert why["source"] == "llm-text" and "TripWeaver" in why["answer"] and why["status"] == "filled"
    assert any(q["source"] == "memory" and "authorized to work" in q["question"] and q["answer"] == "No" for q in res.qa)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "d.sqlite")); monkeypatch.setenv("DASHBOARD_PASSWORD", "pw"); monkeypatch.setenv("SESSION_SECRET", "s")
    import jobai.dashboard.app as m
    m = importlib.reload(m)
    c = TestClient(m.app, follow_redirects=False)
    r = c.post("/login", data={"password": "pw"}); c.cookies.set("jobai_session", r.cookies["jobai_session"])
    return c, m


def test_agents_api_journal_lab_and_teach_flow(client):
    c, m = client
    m.store.put_job({"id": "h", "company": "Acme", "title": "SWE", "status": "Held", "ats": "greenhouse", "has_jd": True, "match": 90,
                     "last_reason": "required fields with no safe answer", "unanswered": ["Describe your favorite algorithm*"],
                     "fit": {"verdict": "apply", "gaps": ["aws", "go"]}, "sponsorship": "silent"})
    m.store.add_event("h", "agent", agent="Resume tailor", company="Acme", title="SWE", text="Picked the AI track.")
    m.store.add_event("h", "llm_assist", company="Acme", question="Why Acme?", answered=True, answer="I built Syllabot.")
    d = c.get("/api/agents").json()
    names = [a["name"] for a in d["cards"]]
    assert names[0] == "Sourcer" and len(names) == 18 and {"Learning agent", "QA agent", "Recovery agent", "Auditor", "Duplicate agent"} <= set(names)
    tailor = next(a for a in d["cards"] if a["name"] == "Resume tailor")
    assert tailor["recent"][0]["text"] == "Picked the AI track." and tailor["working"] is True
    assert d["lab"]["unanswered"][0]["question"] == "Describe your favorite algorithm" and d["lab"]["skill_gaps"][0][1] == 1
    assert any("Syllabot" in j["text"] for j in d["journal"])
    r = c.post("/api/qa/teach", json={"question": "Describe your favorite algorithm*", "answer": "Dijkstra's shortest path."}).json()
    assert r == {"saved": True, "requeued": 1}
    assert m.store.get_job("h")["status"] == "Not applied"
    d2 = c.get("/api/agents").json()
    assert d2["lab"]["memory_size"] == 1 and d2["lab"]["unanswered"] == []
    assert c.post("/api/qa/teach", json={"question": "", "answer": "x"}).status_code == 400
    assert c.get("/agents").status_code == 200
