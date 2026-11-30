"""Posting extraction: the "About ..." section fix, the whole-term scan of the verified skill bank, and a measured recall bar on labelled postings.

Recall here means: of the skills a posting asks for that the applicant has verified evidence for, how many the extractor recognises. It is measured
against independent labels (tests/fixtures/jd_eval/*.json: fictional postings modeled on the structure of public ones, and their labelled requirements, no applicant data)."""
import json
import re
from pathlib import Path

import pytest

from jobai import bank, evidence_map, jdparse

FIX = Path(__file__).parent / "fixtures" / "jd_eval"


def terms(text):
    return jdparse.terms_in(text)


def keys(title, desc):
    return {(r.kind, r.key): r.level for r in jdparse.parse(title, desc)}


# --- 1. "About ..." headings ---------------------------------------------------------------------------------------------------------------------------------
def test_about_you_opens_requirements_instead_of_being_dropped_as_company_text():
    k = keys("Associate Data Engineer", "About us:\nWe are a healthcare company.\n\nAbout you:\nStrong SQL skills and working knowledge of Python\n")
    assert k.get(("tech", "python")) == "required" and k.get(("tech", "sql")) == "required"


def test_about_the_role_opens_responsibilities():
    k = keys("SWE", "About the role:\nBuild FastAPI services and React front ends\n")
    assert k.get(("tech", "fastapi")) == "responsibility" and k.get(("tech", "react")) == "responsibility"


def test_qualifications_after_an_about_the_team_paragraph_are_kept():
    """A common layout: the qualifications follow the team paragraph without a heading of their own."""
    desc = ("About the team\nWe build tools for recruiters across the company.\n"
            "- 3+ years of front end development using JavaScript, HTML and CSS experience\n- Experience using JavaScript frameworks such as angular and react\n")
    k = keys("Front End Engineer", desc)
    for t in ("javascript", "html", "css", "angular", "react"):
        assert ("tech", t) in k, t
    assert k[("tech", "javascript")] == "required"


def test_company_text_benefits_and_salary_are_still_skipped():
    desc = ("About us\nWe were founded by Rust and Kafka engineers in 2019.\n\nBenefits\nHealth insurance, 401(k), and a $2,000 learning budget for Kubernetes courses.\n"
            "Requirements:\nPython\n")
    k = keys("SWE", desc)
    assert ("tech", "python") in k and ("tech", "rust") not in k and ("tech", "kafka") not in k and ("tech", "kubernetes") not in k


def test_a_benefits_line_with_years_does_not_reopen_requirements():
    k = keys("SWE", "Benefits:\nAfter 2 years of tenure, equity refreshers and a Kubernetes conference stipend\n")
    assert ("tech", "kubernetes") not in k


# --- 2. whole-term scan of the verified skill bank -------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text,expected", [
    ("We test with pytest and Playwright", {("tech", "pytest"), ("tech", "playwright")}),
    ("Jupyter notebooks and VS Code", {("tech", "jupyter notebook"), ("tech", "vs code")}),
    ("UI built with Tailwind CSS", {("tech", "tailwind css")}),
    ("Transfer learning with EfficientNet-B0", {("tech", "transfer learning"), ("tech", "efficientnet-b0")}),
    ("Experience with Postman", {("tech", "postman")}),
])
def test_bank_skills_are_recognised_by_whole_term(text, expected):
    assert expected <= terms(text)


@pytest.mark.parametrize("text,absent", [
    ("JavaScript developers", ("tech", "java")),
    ("postmanship is not a skill", ("tech", "postman")),
    ("monitor Kubernetes and react to incidents", ("tech", "react")),
    ("pytesting is not a word", ("tech", "pytest")),
])
def test_word_boundaries_and_everyday_words_never_create_a_false_skill(text, absent):
    assert absent not in terms(text)


def test_symbols_and_lists_are_handled():
    assert {("tech", "c++"), ("tech", "c#")} <= terms("C++ and C# developers")
    assert ("tech", "react") in terms("frameworks such as angular and react")
    assert ("tech", "prisma orm") not in terms("Prisma ORM") and ("tech", "prisma") in terms("Prisma ORM")       # one skill, not two


@pytest.mark.parametrize("text,concept", [
    ("well tested and extensible code", "testing"), ("test & release features", "testing"), ("backend services, APIs, SDKs", "rest_api"),
    ("you will be writing documentation", "documentation"), ("Document assumptions and business rules", "documentation"),
    ("validate data from partner sources", "data_quality"), ("Strong programming skills", "dsa"), ("database ORM experience", "orm"),
    ("built on top of agent APIs", "agents"), ("AI-native developer tools", "dev_tools"), ("Our team uses GitHub", "version_control"),
])
def test_new_concept_wordings(text, concept):
    assert ("concept", concept) in terms(text)


def test_new_terms_are_classified_from_verified_evidence_only():
    """Recognising more of the posting never makes the resume claim more: a term is claimable only when the applicant's own evidence names it."""
    for key in ("pytest", "playwright", "tailwind css", "postman"):
        m = evidence_map.classify(jdparse.Req(key, jdparse.label_for("tech", key), "tech", "required"))
        assert m.status == "direct" and m.claimable, key
    for key in ("kafka", "terraform", "rust"):                        # skills the owner lists as ones they lack
        m = evidence_map.classify(jdparse.Req(key, key, "tech", "required"))
        assert not m.claimable, key


def test_the_bank_scan_covers_every_skill_bank_entry_somewhere():
    """Each verified bank entry is recognised by some path: a skill list, a concept, or the bank scan."""
    gaps = []
    for _, items in bank.SKILL_GROUPS:
        for it in items:
            if not jdparse.terms_in(it) and not jdparse.terms_in(f"Python, {it}") - jdparse.terms_in("Python"):     # one-letter "C" counts only beside another language
                gaps.append(it)
    assert not gaps, gaps


# --- 3. measured recall on labelled postings ---------------------------------------------------------------------------------------------------------------------
def _norm(s):
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9+#./ ]+", " ", s.lower())).strip()


def _whole(term, text):
    t = _norm(term)
    return bool(t) and re.search(r"(?<![\w+#.])" + re.escape(t).replace(r"\ ", r"[\s-]+") + r"s?(?![\w+#])", text) is not None


BANK_TEXT = _norm(" ".join([b for p in bank.PROJECTS.values() for b, _ in p["bullets"]] + [b for e in bank.EXPERIENCE for b in e["bullets"]]
                           + [i for _, items in bank.SKILL_GROUPS for i in items] + [a for v in bank.ALIASES.values() for a in v]))
AI = {"ml", "llm", "agents", "rag", "vision", "nlp"}


def measure(name):
    data = json.loads((FIX / f"{name}.json").read_text(encoding="utf-8"))
    posts = {p["id"]: p for p in data["postings"]}
    evid = cap = ext = ok = 0
    for g in data["labels"]:
        p = posts[g["id"]]
        reqs = jdparse.parse(p["title"], p["description"])
        got = {(r.kind, r.key) for r in reqs}
        labels = [_norm(r.label) for r in reqs]
        al = g.get("aliases", {})
        for t in dict.fromkeys(g["required"] + g["preferred"] + g["responsibility"]):
            names = [t] + list(al.get(t, []))
            if not any(_whole(n, BANK_TEXT) for n in names if len(_norm(n)) >= 2):
                continue
            evid += 1
            cap += any(_norm(n) == lab or _whole(n, lab) or _whole(lab, _norm(n)) for n in names for lab in labels) \
                or any(jdparse.terms_in(n) & got for n in names) or (_norm(t) in ("ai", "artificial intelligence") and any(k in AI for _, k in got))
        alln = [n for t in g["required"] + g["preferred"] + g["responsibility"] + g.get("soft_skills", []) for n in [t] + list(al.get(t, []))]
        ext += len(reqs)
        ok += sum(1 for r in reqs if any(_norm(n) == _norm(r.label) or _whole(n, _norm(r.label)) or _whole(_norm(r.label), _norm(n)) or (r.kind, r.key) in jdparse.terms_in(n) for n in alln))
    return cap / evid, ok / ext, evid


@pytest.mark.parametrize("name", ["dev", "holdout", "fresh"])      # fresh: labelled after the change was frozen
def test_recall_of_evidence_backed_skills_is_at_least_90_percent_and_precision_stays_high(name):
    recall, precision, n = measure(name)
    assert n >= 50
    assert recall >= 0.90, f"{name}: recall {recall:.1%}"
    assert precision >= 0.90, f"{name}: precision {precision:.1%}"
