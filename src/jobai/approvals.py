"""Owner approvals that belong to ONE job (owner decision 2026-11-24).

* Essays: the exact text the owner approved for one question on one job. It is filled word for word and never rewritten, shortened
  or reused for another job. A question with no approved text stays held, as before.
* Voluntary self-identification (gender, Hispanic/Latino, race, veteran status, disability): the exact choices the owner approved for
  one job. Without an approval for THAT job, these questions are not answered at all (optional ones are left blank, required ones
  hold the application), so one employer's answers are never carried over to another.

Stored in the setting 'approved_answers':
    {job_id: {"essays":  {norm_q: {"question", "text", "approved_at", "by"}},
              "self_id": {"answers": {category: approved choice}, "approved_at", "by"}}}
Immigration and work-authorization questions can never be approved here: they stay with the immigration engine.
"""
from __future__ import annotations

import re

SETTING = "approved_answers"
SELF_ID_CATEGORIES = ("gender", "hispanic", "race", "veteran", "disability")
# questions that must never be answered from an approved free-text entry
_NOT_AN_ESSAY = re.compile(r"\bauthori[sz]|\bsponsor|\bvisa\b|\bcitizen|immigration|work permit|\bclearance|\bopt\b|\bcpt\b|\bead\b|"
                           r"\bgender\b|\brace\b|ethnic|hispanic|latino|veteran|disabilit|\bsex\b|pronoun|orientation|transgender", re.I)


def _norm_q(q: str) -> str:
    from .answers import norm_q
    return norm_q(q)


def _for_job(p: dict) -> dict:
    return ((p.get("_approved_answers") or {}).get(str(p.get("_job_id") or "")) or {}) if p.get("_job_id") else {}


def essay_for(p: dict, label: str) -> str | None:
    """The owner-approved exact text for this question on this job, or None."""
    if not label or _NOT_AN_ESSAY.search(label):
        return None
    e = (_for_job(p).get("essays") or {}).get(_norm_q(label)) or {}
    text = e.get("text")
    return text if isinstance(text, str) and text.strip() else None


def self_id_for(p: dict, category: str) -> str | None:
    """The owner-approved choice for one self-identification category on this job, or None (not approved: do not answer)."""
    if category not in SELF_ID_CATEGORIES:
        return None
    v = ((_for_job(p).get("self_id") or {}).get("answers") or {}).get(category)
    return v if isinstance(v, str) and v.strip() else None


def approve_essay(store, job_id: str, question: str, text: str, by: str, now: str) -> dict:
    """Record the owner's approval of the exact text. Refuses immigration/demographic questions and empty text; never edits the text."""
    if not job_id or not question or not isinstance(text, str) or not text.strip():
        raise ValueError("job_id, question and the exact approved text are required")
    if _NOT_AN_ESSAY.search(question):
        raise ValueError("immigration, work-authorization and self-identification questions cannot be approved as essays")
    allx = dict(store.get_setting(SETTING, {}) or {})
    entry = dict(allx.get(job_id) or {})
    essays = dict(entry.get("essays") or {})
    essays[_norm_q(question)] = {"question": question[:400], "text": text, "approved_at": now, "by": by}
    entry["essays"] = essays
    allx[job_id] = entry
    store.set_setting(SETTING, allx)
    return essays[_norm_q(question)]


def approve_self_id(store, job_id: str, answers: dict, by: str, now: str) -> dict:
    """Record the owner's self-identification choices for ONE job. Only the five known categories; values are kept exactly as approved."""
    bad = [k for k in answers if k not in SELF_ID_CATEGORIES]
    if not job_id or bad or not answers or not all(isinstance(v, str) and v.strip() for v in answers.values()):
        raise ValueError(f"job_id and approved choices for {SELF_ID_CATEGORIES} are required (unknown: {bad})")
    allx = dict(store.get_setting(SETTING, {}) or {})
    entry = dict(allx.get(job_id) or {})
    entry["self_id"] = {"answers": dict(answers), "approved_at": now, "by": by}
    allx[job_id] = entry
    store.set_setting(SETTING, allx)
    return entry["self_id"]
