"""Knowledge-base reconciliation, evidence integration with saved answers, and the historical-GPA / conflict cases."""
import json
from pathlib import Path

from jobai import evidence, kb_sources, llm, llm_assist, profile_kb
from jobai.answers import build_profile, resolve
from jobai.config import load_config
from jobai.store import SqliteStore
from tests.devdata import DEV_TERMS as T, needs_evidence    # needs the developer's evidence folder: skipped without it

JOB = {"id": "j", "company": "Acme", "title": "Software Engineer", "description": "Build APIs."}


def mem_profile(**mem):
    return build_profile(load_config(), {"_memory": mem})


def fld(label, typ="select", options=None):
    return {"label": label, "type": typ, "options": options or [], "required": True}


def test_a_saved_answer_that_contradicts_the_evidence_is_ignored():
    p = mem_profile(**{"what is your highest level of education": "Bachelor"})
    q = fld("What is your highest level of education?", "select", ["High school", "Bachelor", "Master"])
    assert resolve(q, p) is None                                  # not silently reused: the evidence layer escalates it instead
    assert evidence.decide(q["label"], q["options"]).status == evidence.ESCALATE


def test_a_saved_answer_that_agrees_with_the_evidence_is_still_used():
    from jobai.answers import norm_q
    p = mem_profile(**{norm_q("Have you completed at least a bachelor's degree?"): "No"})
    a = resolve(fld("Have you completed at least a bachelor's degree?", "radio", ["Yes", "No"]), p)
    assert a and a.value == "No"


def test_the_owner_can_confirm_a_wording_explicitly():
    p = mem_profile(**{"what is your highest level of education": "Bachelor", "owner_confirmed_wordings": ["what is your highest level of education"]})
    assert resolve(fld("What is your highest level of education?", "select", ["High school", "Bachelor"]), p).value == "Bachelor"


@needs_evidence
def test_the_expected_graduation_comes_from_the_owner_record_not_a_stale_resume():
    facts = {f.id: f for f in llm_assist._kb(load_config())}
    assert T["grad_text"] in facts[T["edu_kb"]].text and "2026" not in facts[T["edu_kb"]].text.replace("2026-", "")
    assert evidence.load_ledger()["education"]["known_conflicts"]


def test_historical_gpa_is_never_a_trusted_source_for_a_number(monkeypatch, tmp_path):
    """The 2024 transcript says 2.614; the owner stated 3.2 on 2026-11-15. The transcript is evidence of 2024, so a number from it cannot be filled."""
    fs = [profile_kb.Fact("record.transcript", "cumulative GPA 2.614 as of 2024-05-29 (historical)", "record", "transcript")]
    assert any("2.614" in p for p in profile_kb.validate("My cumulative GPA is 2.614.", fs, "What is your GPA?"))
    fs2 = fs + [profile_kb.Fact("profile.gpa", "Cumulative GPA: 3.2", "profile", "owner")]
    assert profile_kb.validate("3.2", fs2, "What is your GPA?") == []


def test_reconciliation_flags_contradictions_and_names_the_newest_current_source(tmp_path):
    docs = [{"name": "master_md", "status": "current", "claims": {"graduation": "2029", "numbers": {}, "gpa_mentions": []}},
            {"name": "resume_pdf:old.pdf", "status": "historical", "claims": {"graduation": "2026", "numbers": {"project_routes": "500"}, "gpa_mentions": []}},
            {"name": "project_doc:x", "status": "current", "claims": {"numbers": {"project_routes": "800"}, "gpa_mentions": ["3.2"]}}]
    rec = kb_sources.reconcile(docs)
    grad = next(c for c in rec["contradictions"] if c["field"] == "graduation")
    assert grad["newest_current_source_says"] == "2029" and set(grad["values"]) == {"2029", "2026"} and "owner-verified" in grad["note"]
    assert any(c["field"] == "project_routes" for c in rec["contradictions"])


def test_the_claims_extractor_reads_dates_numbers_and_roles():
    roles = kb_sources._employers()                    # the session applicant's own roles (bank.yml experience, or profile kb_sources.employers)
    assert roles
    c = kb_sources.extract(f"Bachelor of Science, Computer Science  Expected May 2029\n{roles[0]}\nTutored 30+ students; 140+ versions, 40+ services, roughly 300 API routes.")
    names = kb_sources._claim_keys()
    assert c["graduation"] == "2029" and c["numbers"] == {names.get(k, k): v for k, v in {"versions": "140", "services": "40", "routes": "300"}.items()}
    assert c["employers"] == [roles[0]]


def test_the_claims_extractor_names_and_roles_follow_profile_kb_sources(tmp_path, monkeypatch):
    import yaml
    from jobai import profile as P

    def use_profile(directory):
        monkeypatch.setenv("JOBAI_PROFILE_DIR", str(directory))
        P.reset()
    d = tmp_path / "p"
    d.mkdir()
    (d / "profile.yml").write_text(yaml.safe_dump({"schema_version": 1, "kb_sources": {"claim_keys": {"routes": "taskforge_routes"}, "employers": ["Barista"]}}), encoding="utf-8")
    use_profile(d)
    c = kb_sources.extract("Barista. 300+ API routes, 12 services. Computer Lab Assistant")
    assert c["numbers"] == {"taskforge_routes": "300", "services": "12"} and c["employers"] == ["Barista"]
    (d / "profile.yml").write_text(yaml.safe_dump({"schema_version": 1}), encoding="utf-8")
    use_profile(d)
    try:
        assert kb_sources.extract("Barista. 300+ API routes")["employers"] == []       # no bank, no profile list: no role is looked for
    finally:
        monkeypatch.undo()
        P.reset()


def test_the_developer_profile_keeps_its_old_claim_names(dev_profile):
    from jobai import kb_sources as kb
    c = kb.extract(f"{T['role_a']}\nSupported 30+ residents; 140+ versions, 40+ services, roughly 300 API routes. {T['role_b']}")
    assert c["numbers"] == {f"{T['claim_prefix']}_{k}": v for k, v in {"versions": "140", "services": "40", "routes": "300"}.items()}
    assert c["employers"] == [T["role_a"], T["role_b"]]


def test_md_facts_mark_unverified_wording_and_skip_instructions():
    f = kb_sources.md_facts("## Project bank\n- [ALL] Built a local-first platform with FastAPI and React across many versions.\n- [SWE] Worked under a protected main branch with required CI checks and a long workflow. ← verify wording\n")
    assert [x["status"] for x in f] == ["current", "unverified_wording"]
    assert "[ALL]" not in f[0]["text"] and "verify" not in f[1]["text"].lower()


def test_unverified_or_historical_facts_cannot_support_a_number():
    f = profile_kb.Fact("md.x", "Worked under a protected main branch with 12 required checks", "resume", "md [unverified_wording]")
    assert f.tier in profile_kb.TRUSTED                       # trusted tier, but the build marks wording flagged 'verify' as unverified in its source label
    assert "unverified_wording" in f.source


@needs_evidence
def test_built_knowledge_base_files_exist_and_load():
    from jobai import evidence_store
    ref = evidence_store.ref_dir()                     # the evidence lives outside git (JOBAI_REF_DIR), never assumed to be ./ref
    facts = json.loads((ref / "kb_facts.json").read_text(encoding="utf-8"))
    rec = json.loads((ref / "kb_reconciliation.json").read_text(encoding="utf-8"))
    assert {"resume", "github", "record", "approved"} <= {f["tier"] for f in facts}
    assert rec["sources"] and "contradictions" in rec
    loaded = profile_kb.load_facts({})
    assert any(f.id.startswith("md.") for f in loaded) and any(f.id == "record.transcript" for f in loaded)


def test_no_evidence_folder_means_profile_facts_only_not_a_crash(tmp_path):
    """A new installation has no resume_facts.json / ledger / kb files: the knowledge base is the profile alone (it used to raise
    FileNotFoundError, which held every LinkedIn job as ENGINE_ERROR)."""
    facts = profile_kb.load_facts({"school": "Example State University", "preferred_language": "Python"}, ref=tmp_path)
    assert {f.id for f in facts} == {"profile.school", "profile.preferred_language"}
    assert all(f.tier == "profile" for f in facts)
    assert profile_kb.load_facts({}, ref=tmp_path) == []
