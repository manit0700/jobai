"""The owner's writing policy: which kinds of generated long text may be submitted without a per-job approval.

Stored in the setting 'writing_policy':
    {"approved": bool, "approved_at": iso or None, "by": str or None,
     "categories": {"routine_textarea": "auto"|"hold", "cover_letter": ..., "why_company": ..., "career_goals": ...},
     "max_words": int}

Default: not approved and every category "hold", so nothing a model writes is submitted until the owner approves a policy.
Even under an approved policy, generated text is used only when its category is "auto" and it is within max_words; the
evidence, quote and fact checks in llm_assist still run first and still reject unsupported text. Immigration,
work-authorization, sponsorship and self-identification wordings are never in scope (approvals._NOT_AN_ESSAY).
Every approve and revoke writes an audit event."""
from __future__ import annotations

import re

from .approvals import _NOT_AN_ESSAY

SETTING = "writing_policy"
CATEGORIES = ("routine_textarea", "cover_letter", "why_company", "career_goals")
VALUES = ("auto", "hold")
MIN_WORDS, MAX_WORDS = 20, 400
DEFAULT = {"approved": False, "approved_at": None, "by": None, "categories": {c: "hold" for c in CATEGORIES}, "max_words": 200}

_COVER = re.compile(r"cover letter", re.I)
_WHY = re.compile(r"^\s*why\b|\bwhat (interests|excites|attracts|draws|motivates|motivated|prompted)\b", re.I)   # "Why Acme?" and similar, beyond the held patterns


def _now() -> str:
    from .store import now_iso
    return now_iso()


def get(store) -> dict:
    """The stored policy merged over the safe default. Anything malformed falls back to "hold"."""
    raw = store.get_setting(SETTING, None) or {}
    cats = dict(DEFAULT["categories"])
    for k, v in (raw.get("categories") or {}).items():
        if k in cats and v in VALUES:
            cats[k] = v
    mw = raw.get("max_words")
    ok_mw = isinstance(mw, int) and not isinstance(mw, bool) and MIN_WORDS <= mw <= MAX_WORDS
    return {"approved": raw.get("approved") is True, "approved_at": raw.get("approved_at"), "by": raw.get("by"),
            "categories": cats, "max_words": mw if ok_mw else DEFAULT["max_words"]}


def approve(store, categories: dict, max_words: int, by: str) -> dict:
    """Record the owner's approval. Only known categories and values; categories not named stay "hold"."""
    if not isinstance(categories, dict) or not categories:
        raise ValueError(f"categories must be a non-empty mapping of {CATEGORIES} to {VALUES}")
    bad = [k for k in categories if k not in CATEGORIES] + [f"{k}={v}" for k, v in categories.items() if v not in VALUES]
    if bad:
        raise ValueError(f"unknown category or value: {bad}; allowed {CATEGORIES} with {VALUES}")
    if not isinstance(max_words, int) or isinstance(max_words, bool) or not MIN_WORDS <= max_words <= MAX_WORDS:
        raise ValueError(f"max_words must be an integer from {MIN_WORDS} to {MAX_WORDS}")
    if not isinstance(by, str) or not by.strip():
        raise ValueError("by is required: who approved the policy, and where")
    pol = {"approved": True, "approved_at": _now(), "by": by.strip()[:200],
           "categories": {**DEFAULT["categories"], **categories}, "max_words": max_words}
    store.set_setting(SETTING, pol)
    store.add_event(None, "writing_policy_approved", by=pol["by"], at=pol["approved_at"], categories=pol["categories"], max_words=max_words)
    return pol


def revoke(store, by: str) -> dict:
    """Back to the default: nothing generated is submitted without a per-job approval."""
    at = _now()
    pol = {**DEFAULT, "categories": dict(DEFAULT["categories"]), "revoked_at": at, "revoked_by": (by or "").strip()[:200] or "unknown"}
    store.set_setting(SETTING, pol)
    store.add_event(None, "writing_policy_revoked", by=pol["revoked_by"], at=at)
    return get(store)


def classify(label: str) -> str:
    """Which policy category a long-text question falls under. Ambiguous wording goes to the stricter motivation categories."""
    q = " ".join((label or "").split())
    if _COVER.search(q):
        return "cover_letter"
    from .answer_drafts import GOALS, MOTIVATION        # the same patterns that already hold career-goal and why-us questions
    if GOALS.search(q):
        return "career_goals"
    if MOTIVATION.search(q) or _WHY.search(q):
        return "why_company"
    return "routine_textarea"


def category_is_auto(store, category: str) -> bool:
    """True only when an approved policy sets this category to "auto" (the length check still happens on the final text)."""
    pol = get(store)
    return pol["approved"] and pol["categories"].get(category) == "auto"


def decide(store, category: str, text: str, question: str = "") -> dict:
    """{"use": bool, "reason": str}: use only when the policy is approved, the category is "auto" and the text is within max_words."""
    if category not in CATEGORIES:
        return {"use": False, "reason": f"unknown writing category '{category}'"}
    if _NOT_AN_ESSAY.search(question or "") or _NOT_AN_ESSAY.search(text or ""):
        return {"use": False, "reason": "immigration, work-authorization, sponsorship or self-identification wording is never written automatically"}
    if not isinstance(text, str) or not text.strip():
        return {"use": False, "reason": "no text"}
    pol = get(store)
    if not pol["approved"]:
        return {"use": False, "reason": "no writing policy approved by the owner"}
    if pol["categories"][category] != "auto":
        return {"use": False, "reason": f"the writing policy holds {category}"}
    n = len(text.split())
    if n > pol["max_words"]:
        return {"use": False, "reason": f"{n} words is over the policy limit of {pol['max_words']}"}
    return {"use": True, "reason": f"{category} is auto under the policy approved by {pol['by']} at {pol['approved_at']}"}
