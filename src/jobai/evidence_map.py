"""Resume Agent, Phase 2: map every requirement of a posting to the applicant's VERIFIED evidence.

Verified evidence is exactly what the owner approved: the bank (skills, project bullets, job bullets, summaries) and their own skill list. A requirement is

  direct        a skill or bullet of theirs names it (or a recognised synonym of it)
  transferable  nothing names it, but they have directly supported work of the same kind (a curated, conservative table below)
  unsupported   neither

Only `direct` terms may appear on a resume as a claim. `transferable` is reported (and steers which real bullets are shown), never written as a skill:
the resume does not say AWS because they used Azure. Nothing here writes text; it only reads the bank, so it cannot add a claim."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache

from . import bank
from .filters import MY_SKILLS, OTHER_SKILLS
from .jdparse import Req, terms_in

Term = tuple[str, str]

# requirement term -> (terms that must be DIRECTLY supported, the plain-words reason). Languages and frameworks are claimed only when named.
TRANSFERABLE: dict[Term, tuple[list[Term], str]] = {
    ("tech", "aws"): ([("concept", "cloud"), ("tech", "docker")], "cloud deployment on Azure and Vercel with Docker; AWS itself is not claimed"),
    ("tech", "gcp"): ([("concept", "cloud"), ("tech", "docker")], "cloud deployment on Azure and Vercel with Docker; GCP itself is not claimed"),
    ("tech", "terraform"): ([("tech", "docker"), ("concept", "ci_cd")], "containers and CI pipelines; infrastructure-as-code is not claimed"),
    ("tech", "django"): ([("tech", "fastapi"), ("tech", "flask")], "Python web frameworks (FastAPI, Flask); Django itself is not claimed"),
    ("tech", "spring"): ([("tech", "java"), ("concept", "rest_api")], "Java and REST API design; Spring itself is not claimed"),
    ("tech", "graphql"): ([("concept", "rest_api")], "REST API design; GraphQL itself is not claimed"),
    ("tech", "mongodb"): ([("tech", "redis"), ("tech", "postgresql")], "Redis and relational stores; MongoDB itself is not claimed"),
    ("tech", "nosql"): ([("tech", "redis")], "Redis; document or wide-column stores are not claimed"),
    ("tech", "angular"): ([("tech", "react"), ("tech", "typescript")], "React and TypeScript; Angular itself is not claimed"),
    ("tech", "vue"): ([("tech", "react"), ("tech", "typescript")], "React and TypeScript; Vue itself is not claimed"),
    ("tech", "spark"): ([("tech", "pandas"), ("tech", "sql")], "single-machine data processing with pandas and SQL; Spark itself is not claimed"),
    ("tech", "snowflake"): ([("tech", "sql"), ("tech", "postgresql")], "SQL and PostgreSQL; Snowflake itself is not claimed"),
    ("tech", "redshift"): ([("tech", "sql"), ("tech", "postgresql")], "SQL and PostgreSQL; Redshift itself is not claimed"),
    ("tech", "bigquery"): ([("tech", "sql"), ("tech", "postgresql")], "SQL and PostgreSQL; BigQuery itself is not claimed"),
    ("tech", "dbt"): ([("tech", "sql")], "SQL; dbt itself is not claimed"),
    ("tech", "jenkins"): ([("concept", "ci_cd")], "a GitHub Actions CI pipeline; Jenkins itself is not claimed"),
    ("tech", "c#"): ([("tech", "java"), ("concept", "oop")], "Java and object-oriented design; C# itself is not claimed"),
    ("tech", ".net"): ([("tech", "java")], "Java; .NET itself is not claimed"),
    ("tech", "kotlin"): ([("tech", "java")], "Java; Kotlin itself is not claimed"),
    ("tech", "android"): ([("concept", "mobile")], "Flutter mobile development; native Android is not claimed"),
    ("tech", "ios"): ([("concept", "mobile")], "Flutter mobile development; native iOS is not claimed"),
    ("tech", "mlops"): ([("tech", "docker"), ("concept", "ci_cd"), ("concept", "ml")], "Docker, CI and model evaluation; MLOps platforms are not claimed"),
    ("tech", "go"): ([("tech", "java"), ("tech", "c++")], "typed, compiled languages (Java, C++); Go itself is not claimed"),
    ("tech", "rust"): ([("tech", "c++"), ("tech", "c")], "systems languages (C, C++); Rust itself is not claimed"),
    ("concept", "microservices"): ([("concept", "backend"), ("concept", "rest_api")], "a multi-service backend behind a REST API; no separate microservice architecture claim"),
    ("concept", "distributed"): ([("concept", "backend")], "multi-service backend work; no distributed-systems or scale claim"),
    ("concept", "data_pipelines"): ([("tech", "pandas"), ("tech", "sql")], "data preparation with pandas and SQL; no ETL platform claim"),
    ("concept", "full_stack"): ([("concept", "frontend"), ("concept", "backend")], "front-end and back-end work in the same projects"),
}


@dataclass(frozen=True)
class Evidence:
    id: str            # "skill:Docker", "example_project#1", "exp:Example Role#0", "summary:AI"
    kind: str          # skill | bullet | experience | summary | skill-list
    text: str


@lru_cache(maxsize=1)
def evidence() -> tuple[Evidence, ...]:
    out: list[Evidence] = []
    for _, items in bank.SKILL_GROUPS:
        for it in items:
            out.append(Evidence(f"skill:{it}", "skill", " ".join({it, *bank.ALIASES.get(it, [])})))
    for key, p in bank.PROJECTS.items():
        for i, (b, _tags) in enumerate(p["bullets"]):                   # the tags are search hints, not claims: only the sentence counts
            out.append(Evidence(f"{key}#{i}", "bullet", b))
    for e in bank.EXPERIENCE:
        for i, b in enumerate(e["bullets"]):
            out.append(Evidence(f"exp:{e['role']}#{i}", "experience", b))
    for t, s in bank.SUMMARIES.items():
        out.append(Evidence(f"summary:{t}", "summary", s))
    return tuple(out)


@lru_cache(maxsize=1)
def index() -> dict[Term, tuple[str, ...]]:
    """term -> the ids of the evidence that names it."""
    idx: dict[Term, list[str]] = {}
    for ev in evidence():
        for t in terms_in(ev.text):
            idx.setdefault(t, []).append(ev.id)
    return {t: tuple(v) for t, v in idx.items()}


# concept -> the entries of the owner's own skill list that stand for it
SKILL_LIST_FOR_CONCEPT = {"agile": ["agile"], "dsa": ["data structures", "algorithms"], "oop": ["oop"], "microservices": ["microservices"], "ci_cd": ["ci/cd"],
                          "testing": ["testing"], "debugging": ["debugging"], "version_control": ["git", "github"], "rest_api": ["rest", "api", "apis"],
                          "llm": ["llm", "llms", "openai"], "rag": ["rag", "retrieval", "vector", "embeddings"], "agents": ["agents", "multi-agent"],
                          "vision": ["cnn", "opencv"]}


def _on_skill_list(term: Term) -> bool:
    """They list it as one of their own skills (the same list the resume's 'Also familiar with' line is limited to)."""
    kind, key = term
    if kind == "concept":
        return any(k in MY_SKILLS and k not in OTHER_SKILLS for k in SKILL_LIST_FOR_CONCEPT.get(key, []))
    return key in MY_SKILLS and key not in OTHER_SKILLS


@dataclass
class Match:
    req: Req
    status: str                       # direct | transferable | unsupported
    evidence: list[str] = field(default_factory=list)
    note: str = ""
    claimable: bool = False           # may the resume name this term? (direct only)

    @property
    def term(self) -> Term:
        return (self.req.kind, self.req.key)


def classify(req: Req) -> Match:
    term = (req.kind, req.key)
    ids = list(index().get(term, ()))
    if req.kind == "tech" and req.key in OTHER_SKILLS and req.key not in MY_SKILLS:
        ids = []                                                       # the owner lists these as skills they lack: no wording of a bullet can make them claimed
    if ids:
        return Match(req, "direct", ids, "named in the owner's own verified evidence", True)
    if _on_skill_list(term):
        return Match(req, "direct", ["skill-list"], "on the owner's own skill list (not in any bullet)", True)
    if term in TRANSFERABLE:
        needed, why = TRANSFERABLE[term]
        have = [t for t in needed if index().get(t) or _on_skill_list(t)]
        if have:
            return Match(req, "transferable", [i for t in have for i in index().get(t, ())][:6], why, False)
    return Match(req, "unsupported", [], "no verified evidence", False)


def map_requirements(reqs: list[Req]) -> list[Match]:
    return [classify(r) for r in reqs]


def summarize(matches: list[Match]) -> dict:
    """Weighted coverage by level, plus the plain lists the owner reads. An INTERNAL estimate of fit with the posting, never an employer score."""
    def cov(level: str) -> dict:
        ms = [m for m in matches if m.req.level == level]
        w = sum(m.req.weight for m in ms)
        got = sum(m.req.weight * {"direct": 1.0, "transferable": 0.5, "unsupported": 0.0}[m.status] for m in ms)
        return {"n": len(ms), "direct": sum(m.status == "direct" for m in ms), "transferable": sum(m.status == "transferable" for m in ms),
                "unsupported": sum(m.status == "unsupported" for m in ms), "score": round(got / w, 3) if w else None}
    return {"required": cov("required"), "responsibility": cov("responsibility"), "preferred": cov("preferred"), "mentioned": cov("mentioned"),
            "direct": sorted(m.req.label for m in matches if m.status == "direct"),
            "transferable": {m.req.label: m.note for m in matches if m.status == "transferable"},
            "unsupported": sorted(m.req.label for m in matches if m.status == "unsupported")}


# --- what a single bullet is worth for THIS posting --------------------------------------------------------------------------------
@lru_cache(maxsize=512)
def _terms(text: str) -> frozenset[Term]:
    return frozenset(terms_in(text))


def bullet_gain(text: str, matches: list[Match], covered: set[Term]) -> float:
    """Weight of the requirements this bullet newly supports (those already covered by a bullet picked before it count for nothing)."""
    have, gain = _terms(text), 0.0
    for m in matches:
        if m.term in covered or m.status == "unsupported":
            continue
        if m.status == "direct" and m.term in have:
            gain += m.req.weight
        elif m.status == "transferable":
            needed = TRANSFERABLE[m.term][0]
            if any(t in have for t in needed):
                gain += 0.5 * m.req.weight
    return gain


def covered_by(text: str, matches: list[Match]) -> set[Term]:
    have = _terms(text)
    return {m.term for m in matches if m.status != "unsupported" and (m.term in have or (m.status == "transferable" and any(t in have for t in TRANSFERABLE[m.term][0])))}


# --- wording the JD uses for something they really did -------------------------------------------------------------------------------
# Closed list of equivalent spellings. A bullet may be shown with the posting's spelling only when it is the SAME words with one of these swapped, so
# the meaning cannot change. (Skills already do this through bank.ALIASES.)
SPELLINGS: list[tuple[str, str]] = [("PostgreSQL", "Postgres"), ("REST API", "RESTful API"), ("REST APIs", "RESTful APIs"), ("scikit-learn", "sklearn")]


def variants(bullet: str) -> set[str]:
    """The bullet itself and every form reachable by swapping equivalent spellings (one at a time, then all together)."""
    out = {bullet}
    for a, b in SPELLINGS:
        for x, y in ((a, b), (b, a)):
            out |= {re.sub(rf"(?<![\w.]){re.escape(x)}(?![\w])", y, v) for v in list(out)}
    return out


def in_jd_spelling(bullet: str, jd_text: str) -> str:
    """The bullet with the posting's spelling of a technology it already names ('Postgres' for 'PostgreSQL' when the posting says Postgres)."""
    low, text = jd_text.lower(), bullet
    for a, b in SPELLINGS:
        for bank_form, alt in ((a, b), (b, a)):
            if re.search(rf"(?<![\w.]){re.escape(bank_form)}(?![\w])", text) and re.search(rf"(?<![\w.]){re.escape(alt.lower())}(?![\w])", low) \
                    and not re.search(rf"(?<![\w.]){re.escape(bank_form.lower())}(?![\w])", low):
                text = re.sub(rf"(?<![\w.]){re.escape(bank_form)}(?![\w])", alt, text)
    return text
