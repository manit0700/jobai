"""Truthful content bank, loaded from the applicant's bank.yml (see profile.py). Every bullet is a one-liner (<=115 chars) taken from
wording the applicant already approved. The tailoring code only SELECTS and ORDERS from this bank; it never writes new claims.
An empty or missing bank.yml gives an empty bank: nothing is invented to fill it."""
from . import profile as _profile

_B = _profile.current().bank

SUMMARIES: dict = dict(_B.get("summaries") or {})

# (group name, items). Items are only things the applicant has actually used.
SKILL_GROUPS: list = [(str(g["name"]), list(g.get("items") or [])) for g in (_B.get("skill_groups") or [])]

# JD spelling -> how to render it. The tailorer renders the alias the JD used.
ALIASES: dict = {k: list(v) for k, v in (_B.get("aliases") or {}).items()}

# project key -> display + candidate bullets (tags help the JD-overlap scorer)
PROJECTS: dict = {k: {**{f: v for f, v in p.items() if f != "bullets"}, "bullets": [(b["text"], b.get("tags", "")) for b in (p.get("bullets") or [])]}
                  for k, p in (_B.get("projects") or {}).items()}

TRACK_PROJECTS: dict = {k: list(v) for k, v in (_B.get("track_projects") or {}).items()}

EXPERIENCE: list = [dict(e) for e in (_B.get("experience") or [])]

# Comma-separated PHRASES (counted on word boundaries), never single generic words.
TRACK_KEYWORDS = {
    "AI": "llm,llms,rag,langchain,agentic,ai agents,generative ai,genai,prompt engineering,embeddings,vector database,openai,gpt,ai engineer,applied ai,ai",
    "ML": "machine learning,ml engineer,tensorflow,keras,scikit-learn,computer vision,cnn,model training,pytorch,deep learning,neural network",
    "Data": "data engineer,data engineering,etl,data pipeline,data pipelines,analytics,data warehouse,data analyst,spark,airflow,dbt,snowflake",
    "Backend": "backend,back-end,back end,api,apis,rest,microservices,fastapi,flask,express,server-side,distributed systems",
    "Full Stack": "full stack,full-stack,fullstack,frontend,front-end,react,typescript,web application,ui",
    "SWE": "software engineer,software developer,new grad,entry level",
}


def fingerprint() -> str:
    """A short hash of every claim the bank can put on a resume (summaries, skills, aliases, project and job wording, which projects each track
    shows). A resume records it, so anyone can tell which version of the bank produced it; a test pins it so the bank cannot change unnoticed."""
    import hashlib
    import json
    payload = {"summaries": SUMMARIES, "skills": SKILL_GROUPS, "aliases": ALIASES, "track_projects": TRACK_PROJECTS, "experience": EXPERIENCE,
               "projects": {k: {"title": p["title"], "title_ai": p.get("title_ai"), "date": p["date"], "bullets": [b for b, _ in p["bullets"]]}
                            for k, p in PROJECTS.items()}}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]
