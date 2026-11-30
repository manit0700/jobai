"""Learning agent. Deep-technical application questions (post-training a transformer at scale, graph theory work...)
must stay unanswered because the applicant has no such work, and a made-up answer would be dishonest. Instead of dropping them,
the agents log each one and, with the configured model, write a short plan to build the missing skill truthfully, so the gaps become study.
The prompt's background comes from the applicant's own bank.yml project titles (see plan_system)."""
from __future__ import annotations

import re

from . import llm
from .answers import norm_q
from .config import Config

DEEP = re.compile(r"post-?train|at scale|graph (theory|algorithm)|combinatorial|distributed (system|training)|"
                  r"architecture,? (dataset|training)|research (paper|publication)|publication|patent|most significant (work|project)|"
                  r"transformer|reinforcement learning|compiler|kernel|\bcuda\b|llm training|pre-?train|fine-?tun|"
                  r"low[- ]latency|concurrency|lock-?free|operating system|embedded|firmware|signal processing|computer vision pipeline", re.I)

_PLAN_INTRO = """You write short, honest study plans for a computer-science student who was asked a deep-technical application question
they cannot truthfully answer yet."""
_PLAN_FORMAT = """Reply as JSON:
{"topic": short name, "honest_answer_today": one sentence they can truthfully say about their closest real experience,
 "skills": [3 to 5 specific things to learn], "mini_project": a 2 to 3 week project that builds directly on one of their real repos and would
 make the answer true, "resources": [3 to 5 well-known free resources by name only, such as courses, books or docs; never invent URLs], "weeks": number}"""


def _background(projects: dict | None = None) -> str:
    """'Their real projects: <title> (<subtitle>); ...' from the applicant's bank.yml project titles, or '' when the bank has none (nothing is invented)."""
    from . import bank
    parts = []
    for p in (bank.PROJECTS if projects is None else projects).values():
        title = " ".join(str((p or {}).get("title") or "").split())
        if not title:
            continue
        name, _, what = title.partition(" -- ")
        parts.append(f"{name.strip()} ({what.strip()})" if what.strip() else name.strip())
    return f"Their real projects: {'; '.join(parts)}." if parts else ""


def plan_system(projects: dict | None = None) -> str:
    """The study-plan prompt. The applicant's background is built from their own bank.yml, never typed into the code."""
    bg = _background(projects)
    return "\n".join(x for x in (_PLAN_INTRO, bg, _PLAN_FORMAT) if x)


PLAN_SYSTEM = plan_system()


def is_deep(question: str) -> bool:
    return bool(DEEP.search(question or ""))


def record_gap(store, question: str, company: str) -> None:
    backlog = dict(store.get_setting("learning_backlog", {}))
    key = norm_q(question)
    if not key:
        return
    e = backlog.setdefault(key, {"question": question[:400], "count": 0, "companies": []})
    e["count"] += 1
    if company and company not in e["companies"] and len(e["companies"]) < 6:
        e["companies"].append(company)
    store.set_setting("learning_backlog", backlog)


def plan_missing(store, cfg: Config, max_new: int = 4) -> dict:
    backlog = store.get_setting("learning_backlog", {})
    plans = dict(store.get_setting("learning_plans", {}))
    made = 0
    for key, e in sorted(backlog.items(), key=lambda kv: -kv[1]["count"]):
        if key in plans or made >= max_new:
            continue
        r = llm.try_json(store, cfg, f"Question they were asked and could not answer truthfully:\n{e['question']}", PLAN_SYSTEM, max_tokens=900)
        if r and r.get("skills"):
            plans[key] = r
            made += 1
            store.add_event(None, "agent", agent="Learning agent", text=f"Wrote a study plan for “{e['question'][:80]}”: {r.get('topic', '')}, about {r.get('weeks', '?')} weeks.")
    if made:
        store.set_setting("learning_plans", plans)
    return {"backlog": len(backlog), "new_plans": made, "plans": len(plans)}
