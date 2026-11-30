"""The fact base, triage, citation validation and the verified-answer cache behind the Answer assistant."""
from jobai import llm, llm_assist, profile_kb
from jobai.answers import build_profile
from jobai.config import load_config
from jobai.store import SqliteStore
from tests import applicant as F
from tests.devdata import DEV_TERMS as T, needs_evidence    # needs the developer's evidence folder: skipped without it

JOB = {"id": "j", "company": "Acme", "title": "Software Engineer", "description": "Build APIs in Python."}


def f(label, type="text", options=None):
    return {"label": label, "type": type, "options": options or []}


def ask(monkeypatch, tmp_path, reply, field, store=None, name="k.sqlite"):
    st = store or SqliteStore(str(tmp_path / name))
    monkeypatch.setattr(llm, "try_json", lambda *a, **k: reply)
    why: dict = {}
    return llm_assist.assist(st, load_config(), JOB, field, why), why, st


def kb():
    return llm_assist._kb(load_config())


@needs_evidence
def test_every_fact_has_an_id_tier_and_source():
    facts = kb()
    assert len(facts) > 40 and len({x.id for x in facts}) == len(facts)
    assert {x.tier for x in facts} >= {"resume", "profile", "github", "prose"}
    assert all(x.source and x.text for x in facts)
    assert any(x.id == "profile.gpa" and "3.2" in x.text for x in facts)


@needs_evidence
def test_retrieval_finds_the_supporting_fact():
    ids = [x.id for x in profile_kb.retrieve(kb(), "What is your cumulative GPA?")]
    assert "profile.gpa" in ids and T["edu_kb"] in ids


def test_triage_escalates_legal_commitment_and_unsupported_questions():
    t = profile_kb.triage
    assert t("Are you currently authorized to work in the United States?")[0] == "escalate"
    assert t("I consent to the processing of my personal data")[1] == "legal_consent"
    assert t("Would you like to receive communications via SMS?")[1] == "legal_consent"
    assert t("What percentage of travel are you willing to accept")[1] == "personal_commitment"
    assert t("Provide your best result on SAT")[1] == "credential_or_score"
    assert t("Upload transcripts", "file")[0] == "escalate"
    assert t("What is your Turkish proficiency level")[1] == "self_rating_or_language"
    assert t("Why do you want to work at Acme?")[0] == "generate"
    assert t("Which onsite location would you like to apply to", "select", ["Austin", "Seattle"])[0] == "generate"


@needs_evidence
def test_supported_answer_with_a_cited_trusted_fact_is_filled(monkeypatch, tmp_path):
    a, why, _ = ask(monkeypatch, tmp_path, {"answer": "3.2", "confidence": 0.95, "sources": ["profile.gpa"]}, f("What is your cumulative GPA?"))
    assert a and a.value == "3.2" and why["route"] == "generate" and why["sources"] == ["profile.gpa"]


@needs_evidence
def test_answer_without_citation_or_with_an_invented_number_is_escalated(monkeypatch, tmp_path):
    a, why, _ = ask(monkeypatch, tmp_path, {"answer": "I improved latency by 73%.", "confidence": 0.95, "sources": []}, f("What are you most proud of?", "textarea"))
    assert a is None and why["reason"] == "validation_failed"
    a, why, _ = ask(monkeypatch, tmp_path, {"answer": "I improved latency by 73%.", "confidence": 0.95, "sources": [T["platform_kb"]]},
                    f("What are you most proud of?", "textarea"))
    assert a is None and any("73" in p for p in why["problems"])


@needs_evidence
def test_unsupported_claims_are_rejected_even_with_a_citation(monkeypatch, tmp_path):
    a, why, _ = ask(monkeypatch, tmp_path, {"answer": "I completed a summer internship building APIs.", "confidence": 0.95, "sources": [T["assistant_kb"]]},
                    f("Tell us about yourself"))
    assert a is None and why["reason"] == "validation_failed"


@needs_evidence
def test_only_untrusted_facts_cannot_support_an_answer(monkeypatch, tmp_path):
    a, why, _ = ask(monkeypatch, tmp_path, {"answer": "I like Python projects.", "confidence": 0.95, "sources": ["gh.laser-microphone-ml"]}, f("Tell us about yourself"))
    assert a is None and any("unverified" in p for p in why["problems"])


def test_escalated_questions_never_reach_the_model(monkeypatch, tmp_path):
    called = []
    monkeypatch.setattr(llm, "try_json", lambda *a, **k: called.append(1) or {"answer": "Yes", "confidence": 1, "sources": [T["edu_kb"]]})
    st = SqliteStore(str(tmp_path / "e.sqlite"))
    for label in ("Are you currently authorized to work in the United States?", "I consent to receive SMS messages", "What is your SAT score?",
                  "What is your English proficiency level?", "What percentage of travel are you willing to accept?"):
        why: dict = {}
        assert llm_assist.assist(st, load_config(), JOB, f(label), why) is None and why["route"] == "escalate"
    assert called == []


@needs_evidence
def test_a_validated_short_answer_is_reused_for_the_next_employer(monkeypatch, tmp_path):
    a, _, st = ask(monkeypatch, tmp_path, {"answer": "3.2", "confidence": 0.95, "sources": ["profile.gpa"]}, f("What is your cumulative GPA?"))
    assert a and a.value == "3.2"
    monkeypatch.setattr(llm, "try_json", lambda *a, **k: (_ for _ in ()).throw(AssertionError("the model must not be called")))
    why: dict = {}
    b = llm_assist.assist(st, load_config(), {**JOB, "company": "Other Corp"}, f("What is your cumulative GPA?"), why)
    assert b and b.value == "3.2" and why["route"] == "reuse"


@needs_evidence
def test_the_cache_is_dropped_when_the_underlying_fact_changes(monkeypatch, tmp_path):
    _, _, st = ask(monkeypatch, tmp_path, {"answer": "3.2", "confidence": 0.95, "sources": ["profile.gpa"]}, f("What is your cumulative GPA?"))
    cache = st.get_setting("answer_cache")
    key = next(iter(cache)); cache[key]["hash"] = "stale"; st.set_setting("answer_cache", cache)
    monkeypatch.setattr(llm, "try_json", lambda *a, **k: None)
    assert llm_assist.assist(st, load_config(), JOB, f("What is your cumulative GPA?")) is None


@needs_evidence
def test_essays_are_never_cached(monkeypatch, tmp_path):
    _, _, st = ask(monkeypatch, tmp_path, {"answer": f"I built {T['assistant_name']}, a RAG assistant, and want to build APIs at Acme.", "confidence": 0.9, "sources": [T["assistant_kb"]]},
                   f("Why Acme?", "textarea"))
    assert not st.get_setting("answer_cache")


@needs_evidence
def test_resume_and_profile_agree_on_the_facts_the_answers_rely_on():
    p = build_profile(load_config())
    assert p["school"] == F.SCHOOL and p["grad_date"] == F.GRAD_DATE


# --- regressions from reviewing the real 36-job run: answers that were wrong or unsupported ----------------------------------
@needs_evidence
def test_education_completion_and_recent_graduate_questions_are_decided_from_evidence_not_blanket_escalation():
    from jobai import evidence
    for q in ("What is the highest level of education you have completed?", "Recent graduate from a US university (BS or MS), or within 1 year of graduating"):
        assert profile_kb.triage(q)[0] == "generate"                 # no longer a blanket escalation: evidence.decide reads the exact wording
    assert evidence.decide("What is the highest level of education you have completed?", ["High school", "Bachelor's degree"]).status == evidence.ESCALATE
    d = evidence.decide("Recent graduate from a US university (BS or MS), or within 1 year of graduating", ["Yes", "No"])
    assert d.answer == "Yes" and "months away" in d.reason           # the developer's graduation is within 12 months of today (evidence quoted)


def test_data_sharing_and_future_opening_consents_are_escalated():
    for q in ("If you are open to other locations, are we authorized to share your information with other teams?",
              "Would you like to be considered for other openings that you may be qualified for?"):
        assert profile_kb.triage(q) == ("escalate", "legal_consent")


def test_bare_option_labels_fragments_and_opaque_ids_are_not_questions():
    for q in ("No programming experience", "Second example:", "Full-time", "Select", "mwunssXL8P"):
        assert profile_kb.triage(q) == ("escalate", "not_a_real_question"), q
    assert profile_kb.triage("Most Recent Employer*")[0] == "generate" and profile_kb.triage("Why Tallowmere")[0] == "generate"


@needs_evidence
def test_yes_to_an_internship_or_open_source_question_needs_a_supporting_fact(monkeypatch, tmp_path):
    q = "Have you had Internship at a tech or SaaS company; open source contributions"
    a, why, _ = ask(monkeypatch, tmp_path, {"answer": "YES", "confidence": 0.9, "sources": [T["platform_kb"]]}, f(q))
    assert a is None or a.value in ("NO", "No")                                  # decided from the owner's confirmed record, never from the model's YES
    assert why["category"] == "internships" and why["route"] in ("evidence", "escalate")
    ok, why2, _ = ask(monkeypatch, tmp_path, {"answer": "YES", "confidence": 0.9, "sources": ["skills.tools"], "support": "supported",
                                                   "evidence": [{"id": "skills.tools", "quote": "GitHub"}]}, f("Experience with GitHub for version control?"), name="k2.sqlite")
    assert ok is not None


@needs_evidence
def test_the_education_fact_uses_the_owner_graduation_date_not_the_stale_resume_date():
    edu = next(x for x in kb() if x.id == T["edu_kb"])
    assert T["grad_text"] in edu.text and "not yet graduated" in edu.text and "2026" not in edu.text


def _yn(monkeypatch, tmp_path, reply, label="Do you have experience with GitHub for version control?", options=("Yes", "No"), name="yn.sqlite"):
    return ask(monkeypatch, tmp_path, reply, f(label, "radio", list(options)), name=name)


@needs_evidence
def test_a_factual_yes_needs_a_verified_quote_and_support(monkeypatch, tmp_path):
    base = {"answer": "Yes", "confidence": 0.95, "sources": ["skills.tools"]}
    a, why, _ = _yn(monkeypatch, tmp_path, {**base, "support": "supported", "evidence": [{"id": "skills.tools", "quote": "GitHub"}]})
    assert a and a.value == "Yes" and why["evidence"][0]["quote"] == "GitHub"                      # the evidence reference is recorded
    for i, reply in enumerate(({**base}, {**base, "support": "insufficient", "evidence": []}, {**base, "support": "supported", "evidence": []},
                               {**base, "support": "supported", "evidence": [{"id": "skills.tools", "quote": "Kubernetes operator certification"}]})):
        a, why, _ = _yn(monkeypatch, tmp_path, reply, name=f"yn{i}.sqlite")
        assert a is None and why["reason"] == "validation_failed", reply


@needs_evidence
def test_a_no_never_comes_from_absence_of_evidence(monkeypatch, tmp_path):
    base = {"answer": "No", "confidence": 0.95, "sources": ["skills.tools"], "evidence": [{"id": "skills.tools", "quote": "GitHub"}]}
    a, why, _ = _yn(monkeypatch, tmp_path, {**base, "support": "supported"}, label="Do you have experience with Kubernetes operators?")
    assert a is None and any("rules the thing out" in p for p in why["problems"])
    a, why, _ = _yn(monkeypatch, tmp_path, {**base, "support": "insufficient"}, label="Do you have experience with Kubernetes operators?", name="yn2.sqlite")
    assert a is None


@needs_evidence
def test_a_choice_answer_must_be_a_real_option_and_unsupported_widgets_are_escalated(monkeypatch, tmp_path):
    a, why, _ = ask(monkeypatch, tmp_path, {"answer": "Python", "confidence": 0.9, "sources": ["profile.preferred_language"]},
                    f("Which language do you prefer for interviews?", "select", ["Java", "C++"]))
    assert a is None
    a, why, _ = ask(monkeypatch, tmp_path, {"answer": "x", "confidence": 0.9, "sources": [T["edu_kb"]]}, f("Which team interests you most?", "select", []), name="w.sqlite")
    assert a is None and why["reason"] == "choice_field_without_options"
    a, why, _ = ask(monkeypatch, tmp_path, {"answer": "x", "confidence": 0.9, "sources": [T["edu_kb"]]}, f("Pick your slider value", "slider", []), name="w2.sqlite")
    assert a is None and why["reason"] == "unsupported_widget"


@needs_evidence
def test_factual_questions_are_decided_from_evidence_and_recorded(monkeypatch, tmp_path):
    a, why, _ = ask(monkeypatch, tmp_path, None, f("Have you completed at least a bachelor's degree in a relevant field?", "radio", ["Yes", "No"]))
    assert a and a.value == "No" and a.rule == "evidence" and why["route"] == "evidence" and T["grad_text"] in why["evidence"][0]["quote"]
    a, why, _ = ask(monkeypatch, tmp_path, None, f("Have you completed an internship?", "radio", ["Yes", "No"]), name="i.sqlite")
    assert a and a.value == "No" and why["category"] == "internships" and "owner confirmed" in why["evidence"][0]["quote"]


# --- regressions from auditing the second 36-job run ------------------------------------------------------------------------
@needs_evidence
def test_currently_completing_a_degree_is_yes_and_ranges_of_years_are_read():
    from jobai import evidence
    q = "Have you completed, or are you currently completing, a degree, bootcamp, or equivalent training in software engineering?"
    d = evidence.decide(q, ["YES", "NO"])
    assert d.status == evidence.ANSWER and d.answer == "YES" and d.evidence
    d = evidence.decide("Recent graduate from a US university (BS or MS), or within 1–2 years of graduation", ["YES", "NO"])
    assert d.answer == "YES" and "months away" in d.reason


@needs_evidence
def test_a_reviewer_revision_that_adds_an_unsupported_number_or_name_is_discarded(monkeypatch, tmp_path):
    def fake(store, cfg, prompt, system="", **k):
        if "REVIEWER" in system:
            return {"ok": False, "problems": [], "revised": f"I built {T['platform_name']} with 800+ API endpoints and Kubernetes. " + "word " * 5}
        return {"answer": f"I built {T['platform_name']}, a local-first multi-agent platform. " + "word " * 5, "confidence": 0.9, "sources": [T["platform_kb"]]}
    monkeypatch.setattr(llm, "try_json", fake)
    st = SqliteStore(str(tmp_path / "rv.sqlite"))
    from jobai import writing_policy
    writing_policy.approve(st, {"routine_textarea": "auto"}, 400, "test")          # long text is used only under an approved writing policy
    a = llm_assist.assist(st, load_config(), JOB, f("What are you most proud of?", "textarea"))
    assert a and "800" not in a.value and "Kubernetes" not in a.value                       # the writer's validated draft stands, not the reviewer's embellishment


@needs_evidence
def test_names_not_in_the_cited_facts_are_rejected():
    fs = [x for x in llm_assist._kb(load_config()) if x.id == T["platform_kb"]]
    assert profile_kb.unsupported_names(f"I built {T['platform_name']} with FastAPI.", fs, "Why?") == []
    assert profile_kb.unsupported_names(f"I used {T['backend_name']} and Vercel.", fs, "Why?")


def test_personal_workflow_and_opinion_questions_are_never_generated():
    for q in ("What is your current workflow for development?", "What is your hottest SWE take?", "How do you approach debugging?"):
        assert profile_kb.triage(q) == ("escalate", "personal_opinion_or_practice"), q


def test_quoted_evidence_must_bear_on_the_question():
    assert profile_kb.quote_bears_on("AI-assisted coding tools", "Experience with AI-assisted development tools (Cursor, Copilot)")
    assert not profile_kb.quote_bears_on("Skilled in Python, Java, C++, JavaScript", "Experience with AI-assisted development tools (Cursor, Copilot)")


def test_a_one_word_label_over_a_list_of_options_is_not_a_known_question():
    assert profile_kb.triage("Search", "combobox", ["Alpha", "Beta"]) == ("escalate", "not_a_real_question")
    assert profile_kb.triage("Search", "combobox", ["+1 US - United States", "+44 GB - United Kingdom"])[0] == "generate"      # phone codes are decided by evidence.decide


# --- P6-2: ranking claims and multi-part capability claims --------------------------------------------------------------
SKILLS_QUOTE = "Skilled in Python, Java, C++, JavaScript, TypeScript, SQL"


@needs_evidence
def test_a_ranking_question_is_not_answered_from_an_unranked_skill_list(monkeypatch, tmp_path):
    opts = ["C", "C++", "Python", "Java"]
    a, why, _ = ask(monkeypatch, tmp_path, {"answer": "Python", "confidence": 0.9, "sources": ["summary.master-summary"]},
                    f("What is your strongest coding language?", "combobox", opts))
    assert a is None and why["reason"] == "validation_failed" and any("ranking" in p for p in why["problems"])


@needs_evidence
def test_a_ranking_question_the_owner_answered_himself_is_still_answered(monkeypatch, tmp_path):
    a, why, _ = ask(monkeypatch, tmp_path, {"answer": "Python", "confidence": 0.9, "sources": ["profile.preferred_language"]},
                    f("What is your strongest coding language?", "select", ["Java", "Python"]))
    assert a and a.value == "Python"


@needs_evidence
def test_the_ranking_rule_covers_the_cache_so_an_old_cached_answer_cannot_bypass_it(monkeypatch, tmp_path):
    st = SqliteStore(str(tmp_path / "c.sqlite"))
    label = "What is your strongest coding language?"
    facts = [x for x in kb() if x.id == "summary.master-summary"]
    st.set_setting("answer_cache", {profile_kb.norm_q(label) if hasattr(profile_kb, "norm_q") else llm_assist.norm_q(label):
                                    {"value": "Python", "sources": ["summary.master-summary"], "hash": profile_kb.facts_hash(facts)}})
    monkeypatch.setattr(llm, "try_json", lambda *a, **k: None)
    why: dict = {}
    assert llm_assist.assist(st, load_config(), JOB, f(label, "select", ["Java", "Python"]), why) is None and why.get("route") != "reuse"


def test_a_multi_part_yes_needs_every_part_covered_by_a_quoted_fact():
    label = "Able to read documentation, debug systematically, and own your work through completion"
    assert profile_kb.uncovered_clauses(label, ["debugging, testing, and Git-based development."])                # only one clause covered
    quotes = ["Read the API documentation and wrote runbooks", "debugging, testing", "ownership and follow-through to completion"]
    assert profile_kb.uncovered_clauses(label, quotes) == []
    assert profile_kb.uncovered_clauses("Do you have experience with Python", [SKILLS_QUOTE]) == []             # a single clause is the existing rule's business


@needs_evidence
def test_a_yes_to_a_multi_part_claim_with_one_supported_part_is_escalated(monkeypatch, tmp_path):
    reply = {"answer": "YES", "confidence": 0.95, "sources": ["summary.master-summary"], "support": "supported",
             "evidence": [{"id": "summary.master-summary", "quote": "debugging, testing, and Git-based development"}]}
    a, why, _ = ask(monkeypatch, tmp_path, reply, f("Able to read documentation, debug systematically, and own your work through completion", "radio", ["YES", "NO"]))
    assert a is None and any("documentation" in p for p in why["problems"])


def test_bracketed_examples_are_one_claim_not_extra_clauses():
    label = "Experience with AI-assisted development tools (Cursor, GitHub Copilot, Claude Code, etc.)"
    assert profile_kb.uncovered_clauses(label, ["AI-assisted coding tools"]) == []
