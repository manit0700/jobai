"""Career-goal and motivation questions ("How does this position fit with your goals?", "Why do you want to work here?").

Owner decision 2026-11-22: draft a truthful, job-specific answer from verified evidence, then HOLD it for their approval. Such a question is never filled
automatically, never answered from a saved answer written for another employer, and never drafted by a language model. The draft uses only:
  * their verified education facts (school, degree, expected graduation) from the applicant profile, and
  * verified project titles and bullets from the resume bank, chosen for this posting by the same deterministic selection the resume uses.
It is stored under the setting 'answer_drafts' (pending approval) and shown with the hold; the owner edits or approves it before anything is sent."""
from __future__ import annotations

import re

from . import bank

_GOALS = (r"\b(career|professional|long[- ]term|short[- ]term|future)\s+(goals?|aspirations?|objectives?|ambitions?)\b|"
          r"\bfits? (with|into|in with) your (career |professional |long[- ]term )?(goals?|plans?|aspirations?)\b|"
          r"\bwhere do you see yourself\b")
_MOTIVATION = (
    r"\bwhy (do you want|would you like|are you (interested|applying|excited))\b|"
    r"\bwhy (this|our) (role|position|company|team|opportunity)\b|\bwhy (us|join us|[a-z]+ specifically)\b\??$|"
    r"\bwhat (interests|excites|attracts|draws|interested|excited|attracted|drew) you\b.{0,40}\b(role|position|company|team|us|opportunity|here|apply|applying)\b|"
    r"\bwhat (motivates|motivated|prompted) you to apply\b")
CAREER_GOAL = re.compile(_GOALS + "|" + _MOTIVATION, re.I)
GOALS = re.compile(_GOALS, re.I)                 # the career-goal half (writing_policy category career_goals)
MOTIVATION = re.compile(_MOTIVATION, re.I)       # the why-us / why-this-role half (writing_policy category why_company)
MAX_DRAFTS = 200


def is_career_goal(label: str) -> bool:
    return bool(CAREER_GOAL.search(" ".join((label or "").split())))


def draft(job: dict, profile: dict) -> dict:
    """{'text', 'sources'}: a short, factual draft for THIS job. Every sentence comes from verified facts; nothing is invented."""
    from .resume import detect_track, plan_selection
    title, company, desc = job.get("title") or "", job.get("company") or "", job.get("description") or ""
    sel = plan_selection(detect_track(title, desc), title, desc)
    lines, sources = [], ["profile:school", "profile:degree", "profile:grad_date"]
    for key in sel["projects"][:2]:
        proj = bank.PROJECTS[key]
        idx = (sel["bullets"].get(key) or [0])
        first = idx[0] if isinstance(idx, (list, tuple)) and idx else (idx if isinstance(idx, int) else 0)
        bullet = proj["bullets"][first][0]
        name = proj["title"].split(" --")[0].split(" – ")[0].strip()
        lines.append(f"{name}: {bullet[0].lower() + bullet[1:] if bullet[:1].isupper() else bullet}")
        sources.append(f"bank:{key}#{first}")
    role = f"the {title} role" + (f" at {company}" if company else "")
    degree, school, grad = (str(profile.get(k) or "").strip() for k in ("degree", "school", "grad_date"))
    if degree and school and grad:                                   # only the applicant's own recorded education; never a default
        opening = f"I am completing a {degree} at the {school} (expected {grad}) and want to start my career building production software, which is the work {role} involves. "
    else:
        sources = [s for s in sources if not s.startswith("profile:")]
        opening = f"I want to build production software, which is the work {role} involves. "
    text = opening + ("Relevant experience: " + " ".join(f"{ln.rstrip('.')}." for ln in lines) if lines else "")
    return {"text": " ".join(text.split()), "sources": sources}


def record(store, job: dict, question: str, d: dict, now: str) -> dict:
    """Keep the draft for the owner (pending approval). Bounded; the newest drafts are kept."""
    from .answers import norm_q
    drafts = dict(store.get_setting("answer_drafts", {}) or {})
    key = f"{job.get('id', '')}:{norm_q(question)}"
    entry = {"job_id": job.get("id"), "company": job.get("company"), "title": job.get("title"), "question": question[:400], "draft": d["text"][:2000],
             "sources": d["sources"], "status": "pending_approval", "at": now}
    drafts[key] = entry
    if len(drafts) > MAX_DRAFTS:
        for k in sorted(drafts, key=lambda k: drafts[k].get("at") or "")[: len(drafts) - MAX_DRAFTS]:
            drafts.pop(k, None)
    store.set_setting("answer_drafts", drafts)
    store.add_event(job.get("id"), "answer_draft_held", company=job.get("company"), question=question[:200], draft=d["text"][:600], sources=d["sources"])
    return entry


def approve_draft(store, job_id: str, question: str, text: str, by: str) -> dict:
    """The owner approves the exact (possibly edited) text for one held question on one job. The text is stored word for word by
    approvals.approve_essay, so answers fills it for THIS job only; the held draft is marked approved. Refuses when nothing was held."""
    from . import approvals
    from .answers import norm_q
    from .store import now_iso
    if not isinstance(by, str) or not by.strip():
        raise ValueError("by is required: who approved this text, and where")
    drafts = dict(store.get_setting("answer_drafts", {}) or {})
    key = f"{job_id or ''}:{norm_q(question or '')}"
    if key not in drafts:
        raise ValueError(f"no held draft for job {job_id!r} and this question; nothing was approved")
    now = now_iso()
    essay = approvals.approve_essay(store, job_id, question, text, by.strip(), now)
    drafts[key] = {**drafts[key], "status": "approved", "approved_at": now, "by": by.strip()[:200], "approved_text": text[:4000],
                   "edited": text.strip() != (drafts[key].get("draft") or "").strip()}
    store.set_setting("answer_drafts", drafts)
    store.add_event(job_id, "answer_draft_approved", company=drafts[key].get("company"), question=(question or "")[:200], by=by.strip()[:200],
                    words=len(text.split()), edited=drafts[key]["edited"])
    return essay
