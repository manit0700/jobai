"""Safeguards found by the work-authorization audit: wrong-polarity wordings are held even without the new engine, a saved setting cannot rewrite verified facts, and the teach endpoint
refuses immigration wordings."""
import importlib

import pytest
from fastapi.testclient import TestClient

from jobai import answers, eligibility
from jobai.config import load_config
from jobai.store import SqliteStore

CFG = load_config()
BAD = ["Are you legally authorized to work in the US and not require sponsorship?", "Will you NOT require sponsorship?", "I do not require visa sponsorship.",
       "Are you currently authorized to work in the US and will you remain so at the time of hire?"]


def field(label):
    return {"label": label, "name": "", "type": "select", "options": ["Yes", "No"], "required": True, "h": 1}


@pytest.mark.parametrize("q", BAD)
def test_negated_and_combined_wordings_are_never_answered_by_the_rules(q):
    assert eligibility.classify(q) == "ambiguous-wording"
    assert answers.resolve(field(q), answers.build_profile(CFG)) is None


def test_the_ordinary_wordings_are_unchanged():
    p = answers.build_profile(CFG)
    assert eligibility.classify("Will you now or in the future require visa sponsorship?") == "sponsorship-future"
    assert answers.resolve(field("Will you now or in the future require visa sponsorship to work in the United States?"), p).value == "Yes"
    assert eligibility.classify("Are you legally authorized to work in the United States?") == "current-authorization"


def test_a_learned_setting_cannot_override_a_verified_fact_but_can_add_answers():
    p = answers.build_profile(CFG, {"authorized_to_work_us": "Yes", "requires_sponsorship": "No", "us_citizen": "Yes", "full_name": "Someone Else", "favorite_color": "blue"})
    assert p["authorized_to_work_us"] == "No" and p["requires_sponsorship"] == "Yes" and p["us_citizen"] == "No" and p["full_name"] != "Someone Else"
    assert p["favorite_color"] == "blue"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "d.sqlite"))
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "s3cret")
    import jobai.dashboard.app as app_mod
    app_mod = importlib.reload(app_mod)
    c = TestClient(app_mod.app, follow_redirects=False)
    r = c.post("/login", data={"password": "pw"})
    c.cookies.set("jobai_session", r.cookies["jobai_session"])
    return c, app_mod


@pytest.mark.parametrize("q", ["Are you legally authorized to work in the United States?", "Will you require sponsorship?", "Are you a U.S. citizen?", "Do you hold an EAD?",
                               "Are you eligible to work in the country where this role is located?"])
def test_the_teach_endpoint_refuses_immigration_wordings_and_still_teaches_the_rest(client, q):
    c, m = client
    r = c.post("/api/qa/teach", json={"question": q, "answer": "Yes"})
    assert r.status_code == 409 and "Immigration Answers" in r.json()["detail"] and not m.store.get_setting("qa_memory")
    ok = c.post("/api/qa/teach", json={"question": "What is your preferred programming language?", "answer": "Python"})
    assert ok.status_code == 200 and m.store.get_setting("qa_memory")


# --- self-identification is answered only with per-job approvals, never from taught (global) memory -----------------------------------------------------------------
SELF_ID = ["What is your gender?", "Please select your race", "Are you Hispanic or Latino?", "Are you a protected veteran?",
           "Do you have a disability or chronic condition?", "What is your sexual orientation?"]


@pytest.mark.parametrize("q", SELF_ID)
def test_the_teach_endpoint_refuses_self_identification_wordings(client, q):
    c, m = client
    r = c.post("/api/qa/teach", json={"question": q, "answer": "Decline to self-identify"})
    assert r.status_code == 409 and "self-identification" in r.json()["detail"] and not m.store.get_setting("qa_memory")


def eeo_field(label, options):
    return {"label": label, "name": "", "type": "select", "options": options, "required": False, "h": 1}


@pytest.mark.parametrize("q,opts", [("What is your gender?", ["Male", "Female", "Decline to self-identify"]),
                                    ("Are you Hispanic or Latino?", ["Yes", "No", "Decline to self-identify"]),
                                    ("Veteran status", ["I am not a protected veteran", "I identify as a protected veteran", "Decline"]),
                                    ("Disability status", ["Yes, I have a disability", "No, I do not have a disability", "I do not wish to answer"])])
def test_a_saved_memory_answer_never_answers_a_self_id_question(q, opts):
    p = answers.build_profile(CFG, {"_memory": {answers.norm_q(q): opts[0]}})
    assert answers.resolve(eeo_field(q, opts), p) is None               # no approval for this job: not answered, whatever memory says
    p.update(_job_id="j1", _approved_answers={"j1": {"self_id": {"answers": {answers._eeo_category(q.lower(), opts): opts[1]}}}})
    a = answers.resolve(eeo_field(q, opts), p)
    assert a is not None and a.rule == "owner-approved-self-id" and a.value == opts[1]    # the per-job approval decides, not memory


def test_memory_still_answers_ordinary_questions():
    q = "Which office would you prefer to work from?"
    p = answers.build_profile(CFG, {"_memory": {answers.norm_q(q): "Dallas"}})
    a = answers.resolve({"label": q, "name": "", "type": "text", "options": [], "required": True, "h": 1}, p)
    assert a is not None and a.rule == "memory" and a.value == "Dallas"


def test_forget_writes_an_audit_event_without_the_answer(client):
    c, m = client
    assert c.post("/api/qa/teach", json={"question": "Which office would you prefer?", "answer": "Dallas-SECRET-ANSWER"}).status_code == 200
    assert c.post("/api/qa/forget", json={"question": "Which office would you prefer?"}).status_code == 200
    ev = [e for e in m.store.list_events(20) if e["kind"] == "qa_forget"]
    assert ev and ev[0]["question_key"] == "which office would you prefer" and ev[0]["existed"] is True
    assert "Dallas-SECRET-ANSWER" not in str(ev)
