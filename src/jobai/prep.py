"""Interview preparation agent: builds a prep sheet for jobs at OA / phone / interview stage.
Deterministic, no network, no LLM. Every claim about the applicant comes from bank.yml (bullets, experience, and its prep section) or
llm_assist.FACTS. Skills the applicant lacks are listed as gaps with an honest way to talk about them, never claimed."""
from __future__ import annotations

import re

from . import profile as _profile
from .bank import EXPERIENCE, PROJECTS, TRACK_PROJECTS
from .filters import MY_SKILLS, OTHER_SKILLS, _present
from .store import update_job

STAGE_BY_STATUS = {"OA / Assessment": "oa", "Phone Screen": "phone", "Interviewing": "onsite", "Offer": "onsite"}
PREP_STATUSES = ("OA / Assessment", "Phone Screen", "Interviewing")
# Case-sensitive, because "go" and "c" are ordinary words/letters when lowercased.
CASE_SENSITIVE = {"go": r"(?<![\w.])Go(?![\w-])(?!\s+(to|the|a|an|beyond|above|live|with|for|from|on|in|out|forward|further)\b)", "c": r"(?<![\w+#.])C(?![\w+#]|\.\w)"}

_PREP = _profile.current().bank_get("prep") or {}            # bank.yml prep: the applicant's own interview-prep material

SENIOR_DESIGN = [str(x) for x in (_PREP.get("senior_design") or [])]

# gap skill -> honest one-liner: closest real experience + how they would ramp. Never claims the skill.
_GAP = "I have not used {s} in a project. Closest real experience: {close}. I would ramp up by {ramp}."
_GAP_NO_CLOSE = "I have not used {s} in a project. I would ramp up by {ramp}."      # no bank.yml line says what the closest experience is
_CLOSE = {k: tuple(v) if isinstance(v, list) else v for k, v in (_PREP.get("gap_close") or {}).items()}
# bank.yml prep.gap_close_default: [closest experience, ramp] for a gap skill with no gap_close line. Without it no experience is claimed.
_CLOSE_DEFAULT = tuple(_PREP["gap_close_default"]) if isinstance(_PREP.get("gap_close_default"), list) and len(_PREP["gap_close_default"]) == 2 else None

# Generic review notes, used when bank.yml has no prep.topics (the applicant's own version ties each topic to their projects).
GENERIC_TOPICS = [
    (r"\b(api|apis|rest|restful|fastapi|flask|express)\b", "REST API design", "Status codes, validation, pagination, idempotency."),
    (r"\b(sql|postgres(ql)?|mysql|database|sqlite)\b", "SQL and relational design", "Joins, GROUP BY, indexes, transactions, normalization."),
    (r"\bpython\b", "Python fundamentals", "Dict/set/list complexity, generators, decorators, type hints, exceptions, common stdlib."),
    (r"\b(java|oop|object-oriented)\b", "Object-oriented design", "Inheritance vs composition, interfaces, polymorphism, SOLID basics."),
    (r"\b(llm|llms|rag|langchain|embeddings?|vector|openai|generative ai|agents?)\b", "LLM apps and RAG", "Chunking, embeddings, retrieval, prompt injection, evaluation."),
    (r"\b(machine learning|tensorflow|keras|pytorch|cnn|scikit-learn|deep learning|model)\b", "ML evaluation basics", "Train/val/test splits, leakage, accuracy vs F1, overfitting."),
    (r"\b(react|typescript|javascript|frontend|front-end|next\.js|html|css)\b", "React and TypeScript", "Hooks, state vs props, effects, typing API responses, rendering performance."),
    (r"\b(docker|kubernetes|container|devops|ci/cd|github actions)\b", "Containers and CI", "Images vs containers, Docker Compose, env config, what a GitHub Actions run does."),
    (r"\b(test|testing|pytest|qa|quality)\b", "Testing", "Unit vs integration tests, fixtures, mocking external APIs."),
    (r"\b(azure|aws|gcp|cloud|vercel|deploy\w*)\b", "Deployment basics", "Env vars and secrets, connection pooling, build vs runtime config."),
    (r"\b(microservices?|distributed|scal\w+|backend)\b", "System design lite", "Caching, queues, rate limiting, stateless services, where a single database stops being enough."),
    (r"\b(data pipelines?|etl|pandas|numpy|analytics|data)\b", "Data cleaning and pipelines", "pandas groupby/merge, validation rules, handling missing data."),
]
GENERIC_EXTRA_TOPICS = {
    "Data structures and algorithms": "Hash maps, two pointers, BFS/DFS, heaps, sorting, Big-O; talk through tradeoffs out loud.",
    "Concurrency and async basics": "Threads vs processes, async/await, race conditions, what blocks an event loop.",
}
# (regex on the JD, topic, what to review)
TOPICS = [tuple(t) for t in _PREP["topics"]] if _PREP.get("topics") else GENERIC_TOPICS
TRACK_DEFAULTS = {
    "Backend": ["REST API design", "SQL and relational design", "Python fundamentals", "System design lite", "Testing", "Containers and CI", "Data structures and algorithms", "Concurrency and async basics"],
    "AI": ["LLM apps and RAG", "Python fundamentals", "REST API design", "Testing", "ML evaluation basics", "SQL and relational design", "Data structures and algorithms", "Concurrency and async basics"],
    "ML": ["ML evaluation basics", "Python fundamentals", "Data cleaning and pipelines", "Data structures and algorithms", "SQL and relational design", "Testing", "LLM apps and RAG", "Concurrency and async basics"],
    "Data": ["SQL and relational design", "Data cleaning and pipelines", "Python fundamentals", "Data structures and algorithms", "Testing", "REST API design", "Containers and CI", "Concurrency and async basics"],
    "Full Stack": ["React and TypeScript", "REST API design", "SQL and relational design", "Deployment basics", "Testing", "Data structures and algorithms", "System design lite", "Concurrency and async basics"],
    "SWE": ["Data structures and algorithms", "Python fundamentals", "REST API design", "SQL and relational design", "Testing", "Object-oriented design", "System design lite", "Concurrency and async basics"],
}
EXTRA_TOPICS = {**GENERIC_EXTRA_TOPICS, **(_PREP.get("extra_topics") or {})}

CODING = {
    "Backend": ["Implement an LRU cache with O(1) get and put.", "Write a per-user rate limiter for an API endpoint and explain where the counters live.",
                "Given orders and customers tables, write SQL for the top 3 customers by total spend.", "Merge overlapping intervals and state the complexity."],
    "AI": ["Return the top-k most similar documents for a query given embedding vectors (cosine similarity, no libraries).", "Write a function that chunks text into overlapping windows and explain the trade-offs.",
           "Validate and parse an LLM's JSON reply, retrying with a fixed schema on failure.", "Find the longest substring without repeating characters."],
    "ML": ["Compute precision, recall and F1 from a confusion matrix, by hand.", "Split a dataset by speaker/group so no group appears in both train and test.",
           "Implement k-nearest neighbours for a small dataset and explain the complexity.", "Find the k most frequent elements in a list."],
    "Data": ["With pandas, find the 7-day rolling average of a daily metric per category.", "Write SQL using a window function to rank rows within each group.",
             "Write a validator that reports duplicate and malformed rows in a CSV.", "Group anagrams and state the complexity."],
    "Full Stack": ["Write a debounce function and explain when you would use it.", "Build a React component that fetches a list, handles loading and error states, and filters it.",
                   "Design the REST routes and tables for a to-do app with users.", "Check whether a string of brackets is balanced."],
    "SWE": ["Two Sum: return indices of two numbers adding to a target, then do it in O(n).", "Check whether a string of brackets is balanced.",
            "Implement an LRU cache with O(1) operations.", "Find the number of islands in a grid (BFS or DFS)."],
}
DESIGN = {
    "Backend": ["Design a URL shortener: API, schema, and how you would handle collisions and traffic.", "How would you add background jobs and retries to an API that calls a flaky third-party service?"],
    "AI": ["Design a RAG question-answering service over company documents: ingestion, retrieval, evaluation, failure modes.", "How would you keep an agent that can take actions safe? (approval gates, audit logs, secret scanning)"],
    "ML": ["Design the pipeline for training and serving an image or audio classifier: data, splits, evaluation, monitoring.", "How would you detect that a deployed model's accuracy is drifting?"],
    "Data": ["Design a pipeline that ingests daily CSV logs, validates them, and loads them into PostgreSQL.", "How would you make a nightly data job safe to re-run?"],
    "Full Stack": ["Design an admin dashboard for a small business: pages, API, auth, and state management.", "Where would you put validation, on the client, the server, or both, and why?"],
    "SWE": ["Design a URL shortener at a high level.", "Design a small notification service: API, storage, retries."],
}
DESIGN.update({str(k): [str(q) for q in v] for k, v in (_PREP.get("design") or {}).items() if isinstance(v, list)})      # bank.yml prep.design: per track
DEEP_DIVE = {k: list(v) for k, v in (_PREP.get("deep_dive") or {}).items()}

QUESTIONS_TO_ASK = {
    "Backend": "How are services deployed and monitored, and what does on-call look like for a new engineer?",
    "AI": "How does the team evaluate whether an LLM feature is working well enough to ship?",
    "ML": "How do you track and reproduce model experiments, and who reviews evaluation results?",
    "Data": "How do you validate data quality, and what happens when a pipeline fails overnight?",
    "Full Stack": "How do front-end and back-end engineers split work, and how are API changes coordinated?",
    "SWE": "What kinds of projects do new engineers usually start on?",
}


def _kb(key: str, i: int) -> str:
    return PROJECTS[key]["bullets"][i][0]


def _xp(role: int, i: int) -> str:
    return EXPERIENCE[role]["bullets"][i]


# Short restatements that add no new facts; each is covered by a bank bullet (bank.yml prep.derived). Tests check them for stray numbers.
DERIVED = [str(x) for x in (_PREP.get("derived") or [])]


def _ref(r: str) -> str:
    """A story line: 'project:<key>:<i>', 'experience:<i>:<j>', 'senior_design:<i>' or 'derived:<i>' (an unknown reference raises: never invented)."""
    kind, _, rest = str(r).partition(":")
    if kind == "project":
        key, _, i = rest.rpartition(":")
        return _kb(key, int(i))
    if kind == "experience":
        a, _, b = rest.partition(":")
        return _xp(int(a), int(b))
    if kind == "senior_design":
        return SENIOR_DESIGN[int(rest)]
    if kind == "derived":
        return DERIVED[int(rest)]
    raise ValueError(f"bank.yml prep.stories: unknown reference {r!r}")


def _stories() -> list[dict]:
    return [{"prompt": st["prompt"], "story": st["story"], **{part: [_ref(r) for r in st.get(part) or []] for part in ("situation", "task", "action", "result")}}
            for st in (_PREP.get("stories") or [])]


def known_facts() -> set[str]:
    """Every sentence a behavioral story may use: bank bullets, senior-design facts, and the DERIVED restatements."""
    out = {b for p in PROJECTS.values() for b, _ in p["bullets"]} | {b for e in EXPERIENCE for b in e["bullets"]}
    return out | set(SENIOR_DESIGN) | set(DERIVED)


def _found(skill: str, text: str) -> bool:
    pat = CASE_SENSITIVE.get(skill)
    return bool(re.search(pat, text)) if pat else _present(skill, text)


def _summary(desc: str, title: str, company: str) -> str:
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", desc or "")).strip()
    if not text:
        return f"No job description was captured; the role is {title} at {company}."
    out = ""
    for s in re.split(r"(?<=[.!?])\s+", text):
        out = f"{out} {s}".strip()
        if len(out) >= 220:
            break
    return out if len(out) <= 360 else out[:357].rsplit(" ", 1)[0] + "..."


def _stack(text: str) -> dict:
    found = {s for s in (MY_SKILLS | OTHER_SKILLS) if _found(s, text)}
    have = sorted(found & MY_SKILLS)
    gaps = []
    for s in sorted(found - MY_SKILLS):
        c = _CLOSE.get(s, _CLOSE_DEFAULT)
        point = c if isinstance(c, str) else _GAP.format(s=s, close=c[0], ramp=c[1]) if c else _GAP_NO_CLOSE.format(s=s, ramp="a short hands-on project")
        gaps.append({"skill": s, "talking_point": point})
    return {"you_have": have, "gaps": gaps}


def _topics(text: str, track: str) -> list[dict]:
    chosen: list[dict] = []
    seen: set[str] = set()
    for pat, topic, review in TOPICS:
        if re.search(pat, text, re.I) and topic not in seen:
            chosen.append({"topic": topic, "review": review}); seen.add(topic)
    for topic in TRACK_DEFAULTS.get(track, TRACK_DEFAULTS["SWE"]):
        if len(chosen) >= 8:
            break
        if topic not in seen:
            review = EXTRA_TOPICS.get(topic) or next(r for _, t, r in TOPICS if t == topic)
            chosen.append({"topic": topic, "review": review}); seen.add(topic)
    if "Data structures and algorithms" not in seen and len(chosen) < 12:
        chosen.append({"topic": "Data structures and algorithms", "review": EXTRA_TOPICS["Data structures and algorithms"]})
    return chosen[:12]


def _questions(track: str, text: str, job: dict | None = None) -> list[str]:
    qs = list(CODING.get(track, CODING["SWE"]))[:4] + list(DESIGN.get(track, DESIGN["SWE"]))[:2]
    shown = ((job or {}).get("resume_version") or {}).get("projects") if isinstance((job or {}).get("resume_version"), dict) else None
    keys = [k for k in (shown or []) if k in DEEP_DIVE] or TRACK_PROJECTS.get(track, TRACK_PROJECTS.get("SWE", []))      # the projects on the resume that was sent are the ones the interviewer will ask about
    for key in keys:
        for q in DEEP_DIVE.get(key, []):
            if len(qs) < 9:
                qs.append(q)
    qs.append("Tell me about yourself in two minutes, ending with why this role.")
    return qs[:10]


def _ask(job: dict, track: str) -> list[str]:
    title, company = job.get("title", "this role"), job.get("company", "the company")
    return [f"What would a strong first 90 days look like for the {title} role?", QUESTIONS_TO_ASK.get(track, QUESTIONS_TO_ASK["SWE"]),
            "How does code review work here, and how are new engineers mentored?", f"What are the biggest technical challenges the team behind this role is working on right now?",
            "What does the interview process look like from here, and what is the timeline?", f"What do people who do well at {company} have in common?"]


def _logistics(stage: str) -> str:
    base = "Confirm interview format, length, and tools (video link, shared editor, whiteboard); test audio and camera; have your resume and the job description open."
    if stage == "oa":
        return base + " For the OA: choose the language you are fastest in, check the browser and environment requirements, find a quiet space, and have scratch paper ready."
    return base + " Prepare two or three project stories and the questions to ask."


def build(job: dict) -> dict:
    title, company = job.get("title", ""), job.get("company", "")
    text = f"{title}\n{job.get('description') or ''}"
    track = job.get("track") if job.get("track") in TRACK_DEFAULTS else "SWE"
    stage = STAGE_BY_STATUS.get(job.get("status", ""), "phone")
    stories = _stories()
    return {"company": company, "role": title, "summary": _summary(job.get("description") or "", title, company),
            "stack": _stack(text), "technical_topics": _topics(text, track), "practice_questions": _questions(track, text, job),
            "behavioral": stories, "questions_to_ask": _ask(job, track), "logistics": _logistics(stage), "stage": stage}


def run(store, max_new: int = 10) -> dict:
    made = 0
    for j in store.list_jobs(PREP_STATUSES):
        if j.get("prep"):
            continue
        if made >= max_new:
            break
        p = build(j)
        update_job(store, j["id"], prep=p)
        store.add_event(j["id"], "agent", agent="Interview prep agent", company=j.get("company"), title=j.get("title"),
                        text=f"Built prep for {j.get('company')}: {len(p['practice_questions'])} practice questions, {len(p['stack']['gaps'])} gaps to address.")
        made += 1
    return {"built": made}


def summary(store) -> dict:
    jobs = store.list_jobs(PREP_STATUSES)
    built = sum(1 for j in jobs if j.get("prep"))
    return {"built": built, "pending": len(jobs) - built, "interviews": len(jobs)}


def weak_areas(store) -> list:
    """Topics ranked by miss rate from the setting `prep_practice` ([{topic, correct}]). Empty when no practice yet."""
    stats: dict[str, list[int]] = {}
    for r in store.get_setting("prep_practice", []) or []:
        if not isinstance(r, dict) or not r.get("topic"):
            continue
        s = stats.setdefault(str(r["topic"]), [0, 0])
        s[0] += 1
        s[1] += 0 if r.get("correct") else 1
    out = [{"topic": t, "attempts": a, "misses": m, "miss_rate": round(m / a, 3)} for t, (a, m) in stats.items() if m]
    return sorted(out, key=lambda d: (-d["miss_rate"], -d["attempts"], d["topic"]))
