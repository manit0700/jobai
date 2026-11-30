from jobai import llm, llm_assist, writing_policy
from jobai.config import load_config
from jobai.store import SqliteStore
from tests import applicant as F
from tests.devdata import DEV_TERMS as T, needs_evidence    # needs the developer's evidence folder: skipped without it

JOB = {"id": "j", "company": "Acme", "title": "Software Engineer", "description": "Build APIs in Python on AWS."}


def allow_all(st):
    """These tests exercise the model guardrails, so long text is let through by an approved broad writing policy (see test_writing_policy)."""
    writing_policy.approve(st, {c: "auto" for c in writing_policy.CATEGORIES}, 400, "test")
    return st


def run(monkeypatch, tmp_path, reply, field):
    st = allow_all(SqliteStore(str(tmp_path / "a.sqlite")))
    monkeypatch.setattr(llm, "try_json", lambda *a, **k: reply)
    return llm_assist.assist(st, load_config(), JOB, field)


def f(label, type="textarea", options=None):
    return {"label": label, "type": type, "options": options or []}


@needs_evidence
def test_essay_answered(monkeypatch, tmp_path):
    a = run(monkeypatch, tmp_path, {"answer": f"I built {T['assistant_name']} and want to build APIs.", "confidence": 0.9, "sources": [T["assistant_kb"]]}, f("Why Acme?"))
    assert a and a.rule == "llm-text"
    (tmp_path / "nopolicy").mkdir()
    monkeypatch.setattr(llm, "try_json", lambda *a, **k: {"answer": f"I built {T['assistant_name']} and want to build APIs.", "confidence": 0.9, "sources": [T["assistant_kb"]]})
    st = SqliteStore(str(tmp_path / "nopolicy" / "a.sqlite"))
    assert llm_assist.assist(st, load_config(), JOB, f("Why Acme?")) is None            # without an approved writing policy the essay is held as a draft
    assert list(st.get_setting("answer_drafts").values())[0]["status"] == "pending_approval"


def test_forbidden_topics_never_reach_the_model(monkeypatch, tmp_path):
    called = []
    monkeypatch.setattr(llm, "try_json", lambda *a, **k: called.append(1) or {"answer": "Yes", "confidence": 1})
    st = SqliteStore(str(tmp_path / "b.sqlite"))
    for label in ("Are you a U.S. citizen?", "Do you have a criminal record?", "Expected salary", "Do you hold a security clearance?",
                  "How many years of experience with Java do you have?", "Disability status"):
        assert llm_assist.assist(st, load_config(), JOB, f(label, "text")) is None
    assert called == []


@needs_evidence
def test_low_confidence_null_and_unlisted_skill_rejected(monkeypatch, tmp_path):
    assert run(monkeypatch, tmp_path, {"answer": "ok", "confidence": 0.3, "sources": [T["assistant_kb"]]}, f("Why Acme?")) is None
    assert run(monkeypatch, tmp_path, {"answer": None, "confidence": 0.9}, f("Why Acme?")) is None
    assert run(monkeypatch, tmp_path, {"answer": "I have used AWS and Kafka daily.", "confidence": 0.95, "sources": [T["assistant_kb"]]}, f("Tell us about your experience")) is None
    # naming the role's tools while describing the role is fine; claiming them is not
    ok = run(monkeypatch, tmp_path, {"answer": "The role builds backend services on AWS. My FastAPI and PostgreSQL work fits it.", "confidence": 0.9, "sources": [T["platform_kb"], T["backend_kb"]]}, f("Why Acme?"))
    assert ok is not None


@needs_evidence
def test_choice_must_match_an_option(monkeypatch, tmp_path):
    a = run(monkeypatch, tmp_path, {"answer": "Python", "confidence": 0.9, "sources": ["profile.preferred_language"]}, f("Preferred language", "select", ["Java", "Python"]))
    assert a and a.value == "Python" and a.rule == "llm-choice"
    (tmp_path / "x").mkdir()                                       # a fresh store: the first answer is now cached, which is tested elsewhere
    assert run(monkeypatch, tmp_path / "x", {"answer": "Rust", "confidence": 0.9, "sources": ["profile.preferred_language"]}, f("Preferred language", "select", ["Java", "Python"])) is None


@needs_evidence
def test_llm_unavailable_means_none(monkeypatch, tmp_path):
    assert run(monkeypatch, tmp_path, None, f("Why Acme?")) is None


def test_filter_has_no_word_fragment_false_positives(monkeypatch, tmp_path):
    ok = ("Why do you want to work at Brightfern Health?", "Do you have experience with Visual Studio?",
          "How do you embrace feedback?", "Tell us about a project you are proud of", "Why this role at Pagewright Technologies?")
    for q in ok:
        assert not llm_assist.FORBIDDEN.search(q), q
    bad = ("Are you legally authorized to work in the US?", "Will you require visa sponsorship?", "Do you have a criminal record?",
           "What is your race?", "Do you have any medical conditions? health condition", "What is your expected salary?")
    for q in bad:
        assert llm_assist.FORBIDDEN.search(q), q


@needs_evidence
def test_cover_letter_and_two_agent_review(monkeypatch, tmp_path):
    from jobai import llm
    calls = []
    def fake(store, cfg, prompt, system="", **k):
        calls.append(system[:20])
        if "REVIEWER" in system:
            return {"ok": False, "problems": ["claimed AWS"], "revised": f"Dear Hiring Team,\n\nI built {T['assistant_name']}.\n\n" + F.NAME}
        return {"answer": f"Dear Hiring Team,\n\nI built {T['assistant_name']} and used AWS daily. " + "word " * 120 + "\n\n" + F.NAME, "confidence": 0.9}
    monkeypatch.setattr(llm, "try_json", fake)
    st = allow_all(SqliteStore(str(tmp_path / "c.sqlite")))
    a = llm_assist.assist(st, load_config(), {**JOB, "id": "j"}, {"label": "Cover Letter", "type": "textarea", "options": []})
    # first draft claimed AWS in the first person: rejected by the guard, so nothing is sent unreviewed
    assert a is None
    def fake2(store, cfg, prompt, system="", **k):
        if "REVIEWER" in system:
            return {"ok": False, "problems": ["too long"], "revised": f"Dear Hiring Team,\n\nI built {T['assistant_name']}, a RAG assistant.\n\n" + F.NAME}
        return {"answer": f"Dear Hiring Team,\n\nI built {T['assistant_name']}. " + "word " * 120 + "\n\n" + F.NAME, "confidence": 0.9, "sources": [T["assistant_kb"], T["assistant_sub_kb"]]}
    monkeypatch.setattr(llm, "try_json", fake2)
    b = llm_assist.assist(st, load_config(), {**JOB, "id": "j"}, {"label": "Cover Letter", "type": "textarea", "options": []})
    assert b and "RAG assistant" in b.value                          # the reviewer's version won
    assert any(e["kind"] == "agent" and "reviewer" in e["text"] for e in st.list_events(10, "j"))


@needs_evidence
def test_deep_technical_questions_are_held_and_planned(monkeypatch, tmp_path):
    from jobai import llm, learning
    monkeypatch.setattr(llm, "try_json", lambda *a, **k: {"answer": None, "confidence": 0.1} if "Question:" in a[2] else
                        {"topic": "Transformer post-training", "honest_answer_today": "I trained a PyTorch LSTM+CNN.", "skills": ["LoRA", "SFT", "evaluation"],
                         "mini_project": "Fine-tune a small model on the spoken-digit data.", "resources": ["Hugging Face course"], "weeks": 3})
    st = SqliteStore(str(tmp_path / "d.sqlite"))
    assist_fn = llm_assist.make_assist(st, load_config(), {**JOB, "id": "j"})
    q = {"label": "Briefly describe a transformer-based model you've post-trained at scale.", "type": "textarea", "options": []}
    assert assist_fn(q) is None                                       # never fabricated
    assert list(st.get_setting("learning_backlog").values())[0]["count"] == 1
    assert learning.plan_missing(st, load_config())["new_plans"] == 1
    plan = list(st.get_setting("learning_plans").values())[0]
    assert plan["topic"] == "Transformer post-training" and plan["weeks"] == 3


def test_eligibility_and_availability_commitments_are_never_answered_by_the_model():
    """Live Pinecrest: the model answered 'employment eligible countries' and 'expected to be available for meetings' on its own."""
    from jobai.llm_assist import FORBIDDEN
    blocked = ["In which of the following employment eligible countries (https://example.com/eligible-countries) are you located?",
               "Are you eligible to work in the United States?", "Do you have the right to work in Canada?", "Are you legally permitted to work in the UK?",
               "Do you require a work permit?", "What is your current work visa status?",
               "I understand that all employees for this position will be expected to be available for meetings during US Pacific hours.",
               "Are you available for meetings during East Coast time zone overlap?"]
    for q in blocked:
        assert FORBIDDEN.search(q), q
    allowed = ["What is your preferred programming language for your interviews?", "Describe the most interesting thing you've built with an LLM.",
               "How would you rate your familiarity with artificial intelligence?", "Which of these cloud platforms have you used?"]
    for q in allowed:
        assert not FORBIDDEN.search(q), q
