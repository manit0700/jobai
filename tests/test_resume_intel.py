"""Resume Agent upgrade: requirements are parsed from the posting, mapped to verified evidence only, drive which real bullets are shown, and the finished
PDF is proven (claims, applicant, job, file, upload) before an application may carry it. Six representative postings (tests/fixtures/jd) cover software,
backend, full-stack, ML, data and generative-AI engineering. The applicant data is the owner's approved bank; nothing is submitted anywhere."""
import hashlib
import re
import subprocess
from pathlib import Path

import pytest

from jobai import bank, evidence_map, jdparse, optimize, qa, resume, resume_gate, resume_score
from jobai.config import load_config
from jobai.filters import OTHER_SKILLS, _present
from jobai.resume_check import validate_render
from tests import applicant as F
from tests.devdata import DEV_TERMS as T, needs_evidence    # needs the developer's evidence folder: skipped without it
from tests.tooling import needs_resume_tools    # skipped without tectonic and poppler

FIX = Path(__file__).parent / "fixtures" / "jd"
NAMES = ["swe", "backend", "fullstack", "aiml", "dataeng", "genai"]


def load(name):
    raw = (FIX / f"{name}.txt").read_text(encoding="utf-8").splitlines()
    return raw[0].split(":", 1)[1].strip(), "\n".join(raw[1:])


def reqs(name):
    title, desc = load(name)
    return {(m.req.kind, m.req.key): m for m in evidence_map.map_requirements(jdparse.parse(title, desc))}


@pytest.fixture(scope="module")
def cfg():
    return load_config()


@pytest.fixture(scope="module")
def built(cfg, tmp_path_factory):
    """One real tailored resume per fixture posting (compiled to PDF once for the whole module)."""
    out = {}
    for n in NAMES:
        title, desc = load(n)
        job = {"id": f"fx-{n}", "company": "Fixture Co", "title": title, "description": desc}
        out[n] = (job, resume.tailor(job, cfg, workdir=tmp_path_factory.mktemp(n)))
    return out


# --- phase 3: reading the posting -------------------------------------------------------------------------------------------------------
def test_levels_come_from_the_section_each_line_sits_under():
    r = reqs("backend")
    assert r[("tech", "python")].req.level == "required" and r[("tech", "docker")].req.level == "required"
    assert r[("concept", "rest_api")].req.level == "responsibility" and r[("concept", "testing")].req.level == "responsibility"
    assert r[("tech", "kafka")].req.level == "preferred" and r[("concept", "distributed")].req.level == "preferred"


def test_a_what_you_need_heading_is_a_requirements_heading():
    assert reqs("genai")[("tech", "python")].req.level == "required"


def test_benefits_and_about_text_is_not_read_as_requirements():
    assert ("tech", "go") not in reqs("swe")            # "a Go team offsite" under Benefits
    assert ("tech", "python") in reqs("swe")


def test_a_capitalised_everyday_word_is_a_technology_after_an_experience_cue():
    assert ("tech", "spark") in reqs("aiml") and ("tech", "spark") in reqs("dataeng")
    assert ("tech", "go") not in jdparse.terms_in("We go beyond the usual.") and ("tech", "spark") not in {t for t in jdparse.terms_in("a spark of joy")}


def test_the_same_idea_in_different_words_is_one_requirement():
    for phrase in ("retrieval-augmented generation", "RAG pipelines", "vector search and embeddings"):
        assert ("concept", "rag") in jdparse.terms_in(f"Experience with {phrase}")
    assert ("concept", "ci_cd") in jdparse.terms_in("own our continuous integration and delivery")


def test_the_title_counts_as_required():
    assert jdparse.parse("Python Developer", "")[0].level == "required"


# --- phase 2: only verified evidence supports a claim -----------------------------------------------------------------------------------
@pytest.mark.parametrize("name", NAMES)
def test_a_skill_he_lacks_is_never_direct_and_never_claimable(name):
    for m in reqs(name).values():
        if m.req.kind == "tech" and m.req.key in OTHER_SKILLS and m.req.key not in {"go"}:
            assert m.status != "direct" and not m.claimable, (name, m.req.key)


def test_classification_direct_transferable_unsupported():
    b, d = reqs("backend"), reqs("dataeng")
    assert b[("tech", "python")].status == "direct" and b[("tech", "postgresql")].status == "direct"
    assert b[("tech", "graphql")].status == "transferable" and "not claimed" in b[("tech", "graphql")].note
    assert b[("tech", "kafka")].status == "unsupported" and b[("tech", "rabbitmq")].status == "unsupported"
    assert d[("tech", "airflow")].status == "unsupported" and d[("tech", "spark")].status == "transferable"
    assert d[("concept", "data_pipelines")].status == "transferable"
    assert reqs("swe")[("tech", "aws")].status == "transferable" and not reqs("swe")[("tech", "aws")].claimable


def test_transferable_needs_directly_supported_evidence_behind_it(monkeypatch):
    monkeypatch.setattr(evidence_map, "index", lambda: {})
    monkeypatch.setattr(evidence_map, "_on_skill_list", lambda t: False)
    assert evidence_map.classify(jdparse.Req("graphql", "GraphQL", "tech", "required")).status == "unsupported"


def test_evidence_comes_only_from_the_approved_bank():
    ids = {e.id.split("#")[0].split(":")[0] for e in evidence_map.evidence()}
    assert ids <= {"skill", "summary", "exp", *bank.PROJECTS}
    assert all(e.text for e in evidence_map.evidence())


def test_no_internship_or_certification_exists_in_the_verified_material():
    """The owner confirmed none (ledger); disputed internships must never come back through the bank, the template or a spelling variant."""
    assert not resume_gate.FORBIDDEN & resume_gate.vocabulary()


# --- phase 4: bullets ----------------------------------------------------------------------------------------------------------------------
def test_a_bullet_keeps_its_words_and_only_changes_to_an_equivalent_spelling():
    b = "Migrated data to PostgreSQL with Prisma ORM; fixed production connection pooling, env config, and deploy issues."
    assert evidence_map.in_jd_spelling(b, "we run Postgres in production") == b.replace("PostgreSQL", "Postgres")
    assert evidence_map.in_jd_spelling(b, "we run PostgreSQL") == b
    assert evidence_map.in_jd_spelling(b, "we run MongoDB") == b
    assert b.replace("PostgreSQL", "Postgres") in evidence_map.variants(b)


def test_every_variant_is_the_same_claim():
    for p in bank.PROJECTS.values():
        for b, _ in p["bullets"]:
            for v in evidence_map.variants(b):
                assert re.sub(r"Postgre(?:SQL|s)|RESTful|REST|sklearn|scikit-learn", "X", v) == re.sub(r"Postgre(?:SQL|s)|RESTful|REST|sklearn|scikit-learn", "X", b)


def test_the_postings_spelling_is_rendered_and_still_validates(cfg):
    tex = resume.render_tex("Backend", "Backend Engineer", "Backend Engineer\nWe use Postgres and FastAPI. Python.", 6, cfg)
    assert "Postgres" in tex and validate_render(tex, "Backend") == []


# --- selection follows the posting ---------------------------------------------------------------------------------------------------
def shown_projects(name):
    title, desc = load(name)
    return resume.plan_selection(resume.detect_track(title, desc), title, f"{title}\n{desc}")["projects"]


@needs_evidence
def test_postings_of_different_kinds_get_different_evidence():
    sets = {n: tuple(shown_projects(n)) for n in NAMES}
    assert len(set(sets.values())) >= 4, sets
    assert T["bank_aiml"] in shown_projects("aiml") and T["bank_fullstack"] in shown_projects("fullstack")
    assert T["bank_genai"] in shown_projects("genai") and T["bank_backend"] in shown_projects("backend")


def test_with_nothing_to_go_on_the_track_keeps_its_usual_projects():
    sel = resume.plan_selection("Backend", "Engineer", "Engineer\nWe are a friendly company.")
    assert sel["projects"] == bank.TRACK_PROJECTS["Backend"]


def test_selection_is_deterministic():
    title, desc = load("backend")
    a = resume.plan_selection("Backend", title, desc)
    b = resume.plan_selection.__wrapped__("Backend", title, desc)
    assert (a["projects"], a["bullets"]) == (b["projects"], b["bullets"])


def test_the_best_supported_bullet_is_shown_for_a_required_technology():
    title, desc = load("aiml")
    sel = resume.plan_selection("ML", title, f"{title}\n{desc}")
    shown = [bank.PROJECTS[k]["bullets"][i][0] for k in sel["projects"] for i in sel["bullets"][k]]
    assert any("PyTorch" in b for b in shown) and any("MobileNetV2" in b or "transfer-learning" in b for b in shown)


# --- phase 9: factual accuracy, formatting and the gate on six real builds -----------------------------------------------------------
@needs_resume_tools
@pytest.mark.parametrize("name", NAMES)
@needs_evidence
def test_every_built_resume_passes_every_gate(name, built, cfg):
    job, r = built[name]
    checks = resume_gate.verify(job, r, cfg)
    assert resume_gate.failed(checks) == [], [c for c in checks if not c["ok"]]
    assert r["ok"] and r["pages"] == 1 and r["problems"] == []


@needs_resume_tools
@pytest.mark.parametrize("name", NAMES)
def test_no_skill_he_lacks_appears_in_the_pdf(name, built):
    text = resume_gate.pdf_text(built[name][1]["pdf"])
    for s in OTHER_SKILLS - {"go", "swiftui"}:
        assert not _present(s, text), (name, s)


@needs_resume_tools
@pytest.mark.parametrize("name", NAMES)
def test_every_bullet_in_the_pdf_is_a_bank_bullet_word_for_word(name, built):
    """Including its numbers: the page shows 95.1% and 800+ exactly as the owner approved them, never a rounded or invented figure."""
    flat = " ".join(resume_gate.pdf_text(built[name][1]["pdf"]).split())
    for p in built[name][1]["edits"]["projects"]:
        for b in p["bullets"]:
            assert b in flat, (name, b)
    for e in bank.EXPERIENCE:
        for b in e["bullets"]:
            assert b in flat, (name, b)


@needs_resume_tools
@pytest.mark.parametrize("name", NAMES)
def test_no_word_is_split_across_lines_for_an_ats(name, built):
    """A hyphenated line break ("Type-" / "Script") reaches an ATS as two fragments and misses the keyword."""
    assert not re.search(r"\w-\s*$", resume_gate.pdf_text(built[name][1]["pdf"]), re.M)


@needs_resume_tools
@pytest.mark.parametrize("name", NAMES)
@needs_evidence
def test_dates_headings_and_contact_parse(name, built, cfg):
    text = resume_gate.pdf_text(built[name][1]["pdf"])
    lines = [x.strip().lower() for x in text.splitlines()]
    at = [lines.index(h) for h in resume.HEADINGS]
    assert at == sorted(at) and cfg.applicant_email in text and F.NAME in text and "Expected " + F.GRAD_DATE in text
    assert not re.search(r"\b\d{1,2}/\d{4}\b|\b\d{4}-\d{2}\b", text)


@needs_resume_tools
def test_the_version_records_what_the_match_looked_like(built):
    job, r = built["backend"]
    v = r["version"]
    assert v["job_id"] == job["id"] and len(v["pdf_sha256"]) == 64 and v["projects"] and 0 <= v["score"] <= 100
    assert set(v["features"]) == {"required", "responsibility", "preferred"} and "default_projects" in v
    assert v["pdf_sha256"] == hashlib.sha256(Path(r["pdf"]).read_bytes()).hexdigest()


# --- phase 6: the score is an explained estimate -------------------------------------------------------------------------------------
@needs_resume_tools
@pytest.mark.parametrize("name", NAMES)
def test_the_score_explains_itself_and_says_what_it_is_not(name, built):
    s = built[name][1]["score"]
    assert "not an employer ATS score" in s["scale"] and 0 <= s["overall"] <= 100
    assert set(s["components"]) == set(resume_score.WEIGHTS) and all(c["why"] for c in s["components"].values())


def test_unsupported_requirements_lower_required_coverage_without_adding_claims():
    base = evidence_map.map_requirements(jdparse.parse("Software Engineer", "Requirements:\n- Python\n- PostgreSQL"))
    more = evidence_map.map_requirements(jdparse.parse("Software Engineer", "Requirements:\n- Python\n- PostgreSQL\n- Kafka\n- Terraform"))
    a, b = evidence_map.summarize(base)["required"]["score"], evidence_map.summarize(more)["required"]["score"]
    assert a == 1.0 and b < a
    assert "Kafka" in evidence_map.summarize(more)["unsupported"]


def test_clarity_flags_long_keyword_stuffed_or_repeated_bullets():
    ok, _ = resume_score.clarity(["Built a REST API in FastAPI with PostgreSQL and tests."])
    long, why = resume_score.clarity(["Built " + "x" * 200])
    stuffed, why2 = resume_score.clarity(["Python Java C++ SQL React Node Docker Kubernetes Redis FastAPI Flask"])
    rep, why3 = resume_score.clarity(["Built a thing.", "Built a thing."])
    assert ok == 1.0 and long < ok and stuffed < ok and rep < ok and why and why2 and why3


# --- phase 7: the gate blocks what must not be sent ---------------------------------------------------------------------------------
def tampered(r, find, replace, tmp):
    tex = Path(r["tex"]).read_text(encoding="utf-8")
    assert find in tex, find                                  # the tampering must actually change the resume
    tex = tex.replace(find, replace)
    t = Path(tmp) / "t.tex"
    t.write_text(tex, encoding="utf-8")
    return {**r, "pdf": str(resume.compile_tex(t))}


@needs_resume_tools
def test_an_invented_employer_or_internship_in_the_pdf_is_caught(built, cfg, tmp_path):
    job, r = built["backend"]
    bad = tampered(r, F.EXPERIENCE[0]["role"], "Software Engineering Intern at Google", tmp_path)
    failed = {c["name"] for c in resume_gate.failed(resume_gate.verify(job, bad, cfg))}
    assert "claims" in failed and "file" in failed


@needs_resume_tools
def test_an_invented_metric_in_the_pdf_is_caught(built, cfg, tmp_path):
    job, r = built["backend"]
    metric = re.search(r"\d+\+ API endpoints", F.PROJECTS[F.FIRST_PROJECT]["bullets"][0]["text"]).group(0)      # e.g. "300+ API endpoints"
    bad = tampered(r, metric, "9000+ API endpoints", tmp_path)
    assert "claims" in {c["name"] for c in resume_gate.failed(resume_gate.verify(job, bad, cfg))}


@needs_resume_tools
def test_a_resume_for_another_job_or_a_changed_posting_is_blocked(built, cfg):
    job, r = built["backend"]
    assert "job" in {c["name"] for c in resume_gate.failed(resume_gate.verify({**job, "id": "other"}, r, cfg))}
    assert "job" in {c["name"] for c in resume_gate.failed(resume_gate.verify({**job, "description": job["description"] + "\nAlso Kafka."}, r, cfg))}


@needs_resume_tools
@needs_evidence
def test_another_applicants_or_missing_identity_is_blocked(built, cfg, tmp_path):
    job, r = built["swe"]
    wrong = tampered(r, F.NAME, "Jordan Rivera", tmp_path)
    assert "applicant" in {c["name"] for c in resume_gate.failed(resume_gate.verify(job, wrong, cfg))}


@needs_resume_tools
def test_a_missing_or_empty_pdf_is_blocked(built, cfg, tmp_path):
    job, r = built["swe"]
    empty = tmp_path / "e.pdf"; empty.write_bytes(b"")
    assert resume_gate.failed(resume_gate.verify(job, {**r, "pdf": str(empty)}, cfg))
    assert resume_gate.failed(resume_gate.verify(job, {**r, "pdf": str(tmp_path / "none.pdf")}, cfg))


@needs_resume_tools
@needs_evidence
def test_the_file_the_form_uploaded_must_be_the_tailored_one(built, cfg):
    job, r = built["swe"]
    good = {"file_sha256": hashlib.sha256(Path(r["pdf"]).read_bytes()).hexdigest(), "file_name": Path(r["pdf"]).name}
    assert resume_gate.failed(resume_gate.verify(job, r, cfg, good)) == []
    other = {"file_sha256": "0" * 64, "file_name": "Old_Resume.pdf"}
    assert "attached" in {c["name"] for c in resume_gate.failed(resume_gate.verify(job, r, cfg, other))}


@needs_resume_tools
@needs_evidence
def test_qa_blocks_on_a_failed_resume_check_and_passes_a_good_one(built):
    job, r = built["fullstack"]
    ok = qa.check_resume_integrity(job, r, [])
    assert ok["ok"]
    bad = qa.check_resume_integrity({**job, "id": "other"}, r, [])
    assert not bad["ok"] and bad["level"] == "BLOCK" and "resume failed verification" in bad["detail"]
    rows = [{"source": "resume", "status": "filled", "file_sha256": "f" * 64, "file_name": "x.pdf"}]
    assert qa.check_resume_integrity(job, r, rows)["level"] == "BLOCK"


@needs_resume_tools
def test_qa_pre_submission_scores_a_resume_failure_as_a_block(built):
    job, r = built["swe"]
    res = qa.pre_submission({**job, "id": "other"}, {}, [], r, {"body_text": "Fixture Co", "title": "Fixture Co", "url": "https://x.test"})
    assert res["verdict"] == "BLOCK" and any(c["name"] == "resume_integrity" and not c["ok"] for c in res["checks"])


def test_a_legacy_result_without_a_pdf_is_not_newly_blocked_by_the_file_check():
    c = qa.check_resume_integrity({"id": "j"}, {"coverage": 100, "ok": True, "edits": {}}, [])
    assert c["ok"] and c["severity"] == "warn"


def test_the_applier_records_the_hash_of_the_file_it_uploads(tmp_path):
    from jobai import applier
    f = tmp_path / "r.pdf"; f.write_bytes(b"%PDF-test")
    assert applier._file_sha(f) == hashlib.sha256(b"%PDF-test").hexdigest() and applier._file_sha(tmp_path / "missing") == ""


# --- phase 8: measuring effect without pretending to know cause ----------------------------------------------------------------------
def test_outcome_dimensions_include_the_resume_features_and_old_resumes_are_unknown():
    new = optimize.dimensions({"resume_version": {"bank": "abc123456", "score": 82, "default_projects": False, "features": {"required": {"score": 0.9}}}})
    assert new["resume_required_cov"] == "80-99%" and new["resume_projects"] == "posting-driven" and new["resume_score"] == "75-89"
    old = optimize.dimensions({"resume_version": {"bank": "abc123456"}})
    assert old["resume_required_cov"] == "unknown" and old["resume_projects"] == "unknown" and old["resume_score"] == "unknown"


def test_a_resume_difference_is_reported_as_association_not_cause():
    def g(n, k):
        return optimize._group(n, k, 0)
    report = {"cohort": {"n": 80}, "groups": {"resume_projects": {"posting-driven": g(40, 20), "track default": g(40, 4)}}}
    text = optimize.findings(report)[0]["text"]
    assert "association, not proof" in text and "Any change is yours to make" in text


def test_too_few_applications_gives_no_conclusion():
    assert "No conclusion" in optimize.findings({"cohort": {"n": 12}, "groups": {}})[0]["text"]


@needs_evidence
def test_the_template_graduation_date_matches_the_owner_verified_ledger():
    import json
    from jobai import evidence_store
    led = json.loads((evidence_store.ref_dir() / "profile_ledger.json").read_text(encoding="utf-8"))
    assert "2027" in json.dumps(led["education"]) and "Expected May 2027" in resume.TEMPLATE.read_text(encoding="utf-8")
