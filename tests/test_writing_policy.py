"""The owner's writing policy (writing_policy.py): generated long text is submitted only under an approved policy, per category and length;
everything else is held as a draft the owner can approve for one job (answer_drafts.approve_draft). No network: the model is mocked."""
import pytest

from jobai import answer_drafts, approvals, cli, llm, llm_assist, writing_policy as W
from jobai.answers import build_profile, norm_q, resolve
from jobai.config import load_config
from jobai.store import SqliteStore
from tests.devdata import DEV_TERMS as T, needs_evidence    # needs the developer's evidence folder: skipped without it

JOB = {"id": "j", "company": "Acme", "title": "Software Engineer", "description": "Build APIs in Python on AWS."}
ROUTINE = "What are you most proud of?"
TEXT = f"I built {T['platform_name']}, a local-first multi-agent platform. " + "word " * 5
REPLY = {"answer": TEXT, "confidence": 0.9, "sources": [T["platform_kb"]]}


@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "w.sqlite"))


def f(label, type="textarea"):
    return {"label": label, "type": type, "options": [], "required": True}


def ask(st, monkeypatch, label, reply=REPLY):
    monkeypatch.setattr(llm, "try_json", lambda *a, **k: reply)
    why: dict = {}
    return llm_assist.assist(st, load_config(), JOB, f(label), why), why


def kinds(st):
    return [e["kind"] for e in st.list_events(200)]


@needs_evidence
def test_the_default_policy_holds_everything_and_keeps_the_validated_text_as_a_draft(st, monkeypatch):
    pol = W.get(st)
    assert pol["approved"] is False and set(pol["categories"].values()) == {"hold"}
    a, why = ask(st, monkeypatch, ROUTINE)
    assert a is None and why["route"] == "hold" and why["reason"].startswith("writing_policy: no writing policy approved")
    (entry,) = st.get_setting("answer_drafts").values()
    assert entry["status"] == "pending_approval" and entry["draft"].startswith(f"I built {T['platform_name']}") and entry["sources"] == [T["platform_kb"]]


@needs_evidence
def test_an_approved_policy_lets_a_routine_textarea_through(st, monkeypatch):
    W.approve(st, {"routine_textarea": "auto"}, 120, "owner, in chat")
    a, why = ask(st, monkeypatch, ROUTINE)
    assert a is not None and a.rule == "llm-text" and a.value.startswith(f"I built {T['platform_name']}") and why["writing_category"] == "routine_textarea"
    assert not st.get_setting("answer_drafts")


@needs_evidence
def test_unsupported_text_is_still_rejected_under_a_broad_policy(st, monkeypatch):
    W.approve(st, {c: "auto" for c in W.CATEGORIES}, 400, "owner")
    a, why = ask(st, monkeypatch, ROUTINE, {"answer": "I have used AWS and Kafka daily.", "confidence": 0.95, "sources": [T["assistant_kb"]]})
    assert a is None and why["route"] == "escalate"                       # the evidence checks run first, whatever the policy says


@needs_evidence
def test_why_company_stays_held_when_its_category_is_hold(st, monkeypatch):
    W.approve(st, {"routine_textarea": "auto", "why_company": "hold"}, 200, "owner")
    a, why = ask(st, monkeypatch, "Why Acme?")
    assert a is None and why["writing_category"] == "why_company" and "holds why_company" in why["reason"]
    called = []
    monkeypatch.setattr(llm, "try_json", lambda *a, **k: called.append(1) or REPLY)
    assert llm_assist.make_assist(st, load_config(), JOB)(f("Why do you want to work here?")) is None
    assert called == []                                                   # a held motivation question still never reaches the model
    assert any(d["question"] == "Why do you want to work here?" for d in st.get_setting("answer_drafts").values())


def test_a_motivation_question_reaches_the_model_only_when_its_category_is_auto(st, monkeypatch):
    W.approve(st, {"why_company": "auto"}, 200, "owner")
    called = []
    monkeypatch.setattr(llm_assist, "assist", lambda *a, **k: called.append(1) or None)
    llm_assist.make_assist(st, load_config(), JOB)(f("Why do you want to work here?"))
    assert called == [1]
    called.clear()
    llm_assist.make_assist(st, load_config(), JOB)(f("What are your career goals?"))   # career_goals is still hold
    assert called == []


@needs_evidence
def test_over_length_text_is_held(st, monkeypatch):
    W.approve(st, {"routine_textarea": "auto"}, 20, "owner")
    long = {**REPLY, "answer": f"I built {T['platform_name']}, a local-first multi-agent platform. " + "word " * 30}
    a, why = ask(st, monkeypatch, ROUTINE, long)
    assert a is None and "over the policy limit of 20" in why["reason"]


@pytest.mark.parametrize("question", ["Please describe your visa status", "Explain whether you will need sponsorship", "Are you authorized to work in the U.S.?",
                                      "Tell us about your gender identity", "Describe your veteran status", "Describe your race or ethnicity"])
def test_immigration_and_self_id_wordings_are_never_auto(st, question):
    W.approve(st, {c: "auto" for c in W.CATEGORIES}, 400, "owner")
    d = W.decide(st, W.classify(question), "I am a careful engineer who builds things that work. " * 3, question)
    assert d["use"] is False and "never written automatically" in d["reason"]
    assert W.decide(st, "routine_textarea", "My visa sponsorship needs are none at all for this job role here.", ROUTINE)["use"] is False


@needs_evidence
def test_revoke_returns_to_hold_and_every_change_is_audited(st, monkeypatch):
    W.approve(st, {"routine_textarea": "auto"}, 120, "owner, in chat")
    assert W.decide(st, "routine_textarea", TEXT)["use"] is True
    pol = W.revoke(st, "owner, in chat")
    assert pol["approved"] is False and set(pol["categories"].values()) == {"hold"}
    assert W.decide(st, "routine_textarea", TEXT)["use"] is False
    a, _ = ask(st, monkeypatch, ROUTINE)
    assert a is None
    ev = {e["kind"]: e for e in st.list_events(200)}
    assert ev["writing_policy_approved"]["by"] == "owner, in chat" and ev["writing_policy_approved"]["categories"]["routine_textarea"] == "auto"
    assert ev["writing_policy_revoked"]["by"] == "owner, in chat"


@pytest.mark.parametrize("cats,mw,by", [({"essays": "auto"}, 100, "o"), ({"routine_textarea": "yes"}, 100, "o"), ({}, 100, "o"),
                                         ({"routine_textarea": "auto"}, 19, "o"), ({"routine_textarea": "auto"}, 401, "o"),
                                         ({"routine_textarea": "auto"}, True, "o"), ({"routine_textarea": "auto"}, 100, " ")])
def test_approve_validates_and_writes_nothing_when_refused(st, cats, mw, by):
    with pytest.raises(ValueError):
        W.approve(st, cats, mw, by)
    assert st.get_setting(W.SETTING) is None and "writing_policy_approved" not in kinds(st)


def test_a_malformed_stored_policy_falls_back_to_hold(st):
    st.set_setting(W.SETTING, {"approved": "yes", "categories": {"routine_textarea": "always"}, "max_words": 5000})
    pol = W.get(st)
    assert pol["approved"] is False and pol["categories"]["routine_textarea"] == "hold" and pol["max_words"] == W.DEFAULT["max_words"]


def test_classification():
    assert W.classify("Cover Letter") == "cover_letter"
    assert W.classify("How does this position fit with your career goals?") == "career_goals"
    assert W.classify("Where do you see yourself in five years?") == "career_goals"
    assert W.classify("Why do you want to work here?") == "why_company"
    assert W.classify("Why Acme?") == "why_company"
    assert W.classify("Describe a project you are proud of") == "routine_textarea"


@needs_evidence
def test_an_approved_draft_is_used_word_for_word_for_that_job_only(st, monkeypatch):
    a, _ = ask(st, monkeypatch, ROUTINE)
    assert a is None                                                      # held under the default policy
    edited = f"I built {T['platform_name']}, a local-first multi-agent platform, and I’d highlight its approval-gated governance.\nThank you."
    answer_drafts.approve_draft(st, "j", ROUTINE, edited, "owner, in chat")
    (entry,) = st.get_setting("answer_drafts").values()
    assert entry["status"] == "approved" and entry["approved_text"] == edited and entry["edited"] is True
    prof = lambda jid: build_profile(load_config(), {"_job_id": jid, "_approved_answers": st.get_setting(approvals.SETTING, {})})   # noqa: E731
    assert approvals.essay_for(prof("j"), ROUTINE) == edited
    got = resolve(f(ROUTINE + " *"), prof("j"))
    assert got.value == edited and got.rule == "owner-approved-essay"
    assert approvals.essay_for(prof("other"), ROUTINE) is None and resolve(f(ROUTINE), prof("other")) is None
    assert "answer_draft_approved" in kinds(st)


def test_approve_draft_refuses_without_a_held_draft_or_for_immigration_wording(st):
    with pytest.raises(ValueError):
        answer_drafts.approve_draft(st, "j", ROUTINE, "text", "owner")
    q = "Explain your visa sponsorship situation"
    answer_drafts.record(st, JOB, q, {"text": "x", "sources": []}, "2026-11-26T00:00:00Z")
    with pytest.raises(ValueError):
        answer_drafts.approve_draft(st, "j", q, "No sponsorship needed.", "owner")
    assert not st.get_setting(approvals.SETTING) and st.get_setting("answer_drafts")[f"j:{norm_q(q)}"]["status"] == "pending_approval"


def test_the_cli(st, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "open_store", lambda c: st)
    assert cli.main(["jobai", "writing-policy", "show"]) == 0
    assert cli.main(["jobai", "writing-policy", "approve", "--auto=routine_textarea"]) == 2                      # --by is required
    assert cli.main(["jobai", "writing-policy", "approve", "--auto=routine_textarea", "--by=o"]) == 2           # --max-words is required
    assert cli.main(["jobai", "writing-policy", "approve", "--auto=essays", "--max-words=100", "--by=o"]) == 2  # unknown category
    assert W.get(st)["approved"] is False
    assert cli.main(["jobai", "writing-policy", "approve", "--auto=routine_textarea,cover_letter", "--max-words=150", "--by=owner (cli)"]) == 0
    pol = W.get(st)
    assert pol["approved"] and pol["categories"] == {"routine_textarea": "auto", "cover_letter": "auto", "why_company": "hold", "career_goals": "hold"}
    assert cli.main(["jobai", "writing-policy", "revoke", "--by=owner (cli)"]) == 0 and W.get(st)["approved"] is False
    answer_drafts.record(st, JOB, ROUTINE, {"text": TEXT, "sources": []}, "2026-11-26T00:00:00Z")
    (tmp_path / "t.txt").write_text("Exact text.\n", encoding="utf-8")
    assert cli.main(["jobai", "approve-draft", "--job=j", f"--question={ROUTINE}", f"--text-file={tmp_path / 't.txt'}"]) == 2     # --by required
    assert cli.main(["jobai", "approve-draft", "--job=j", f"--question={ROUTINE}", f"--text-file={tmp_path / 't.txt'}", "--by=owner (cli)"]) == 0
    assert st.get_setting(approvals.SETTING)["j"]["essays"][norm_q(ROUTINE)]["text"] == "Exact text.\n"


def test_the_applier_leaves_a_required_cover_letter_upload_empty_and_holds_it_when_no_letter_is_given(tmp_path):
    """What the apply run relies on when the writing policy withholds the letter: the slot is never given the resume or anything else,
    and a required one is reported as waiting (the job is held, never submitted)."""
    from playwright.sync_api import sync_playwright
    from jobai import applier
    resume = tmp_path / "r.pdf"; resume.write_bytes(b"%PDF-1.4 r")
    html = ('<form><label for="r">Resume/CV *</label><input id="r" name="resume" type="file" required>'
            '<label for="c">Cover Letter *</label><input id="c" name="cover" type="file" required></form>')
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        try:
            page = b.new_page()
            page.set_content(html)
            _filled, req, _opt = applier.fill_form(page, build_profile(load_config(), {}), str(resume), None, cover=None)
            files = page.evaluate("[...document.querySelectorAll('input[type=file]')].map(i => i.files.length)")
        finally:
            b.close()
    assert any("Cover Letter" in q for q in req) and files == [1, 0]
