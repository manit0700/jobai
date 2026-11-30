"""The owner's standing answers for classes of immigration question (immigration_owner_rules.json: the profile folder's copy, else data/).

A rule is a policy the owner approved once for a CLASS of question instead of one wording at a time. It applies only when ALL of these hold:
  1. the question's meaning (the deterministic classification) is one of the rule's kinds, and the wording is inside the rule's scope (no 'eligible', no start date, no future tense,
     no on-campus mix, and for work authorization it must name the United States or sit on a United States job);
  2. every profile fact the rule names still has the value the owner approved it against, with a verified status;
  3. those facts were verified recently (max_fact_age_days), so a changed circumstance is noticed rather than silently carried forward.
When a rule's kind matches but a condition fails, the answer is held for the owner and the reason says which condition failed. The rule never creates a Yes."""
from __future__ import annotations

import json
import re
from datetime import date
from functools import lru_cache
from pathlib import Path

from . import profile as _profile

RULES_PATH = _profile.data_file("immigration_owner_rules")      # the applicant's own copy in the profile folder, else the bundled one
US_STATES = set("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split())
US_WORDS = re.compile(r"\b(united states|u\.?s\.?a?\.?)\b", re.I)


@lru_cache(maxsize=1)
def load_rules(path: str | None = None) -> dict:
    return json.loads(Path(path or RULES_PATH).read_text(encoding="utf-8"))


def is_us_location(location: str | None) -> bool:
    """True only when the posting's location says it is in the United States. Unknown or ambiguous (for example just 'Remote') is False."""
    loc = (location or "").strip()
    if not loc:
        return False
    if US_WORDS.search(loc):
        return True
    return bool(re.search(r",\s*([A-Z]{2})\b", loc) and re.search(r",\s*([A-Z]{2})\b", loc).group(1) in US_STATES)


def _norm_val(v):
    return v.strip().lower() if isinstance(v, str) else v


def _scope_failure(rule: dict, text: str, context: dict) -> str | None:
    t = orig = " ".join((text or "").lower().split())
    sc = rule.get("scope") or {}
    for rx in sc.get("ignore", []):                    # phrases the owner said do not change the meaning ('if required' on a relocation question)
        t = " ".join(re.sub(rx, " ", t).split())
    if sc.get("must_say") and not re.search(sc["must_say"], t):
        return f"the wording does not use the word the owner's rule covers ({sc['must_say']})"
    for bad in sc.get("never_with", []):
        if re.search(bad, t):
            return f"the wording mentions {bad.replace(chr(92), '')!r}, which the owner's rule does not cover (it could change the meaning)"
    if sc.get("us_only") and not (US_WORDS.search(orig) or context.get("us_job")):
        return "the wording does not say the United States and the job is not known to be in the United States"
    return None


def _fact_failure(rule: dict, facts: dict, today: date, max_age: int) -> str | None:
    for key, want in (rule.get("requires_facts") or {}).items():
        f = facts.get(key)
        if not f or f.get("status") not in ("verified", "derived"):
            return f"the fact {key!r} is not verified"
        if _norm_val(f.get("value")) != _norm_val(want):
            return f"the fact {key!r} is now {f.get('value')!r}; the owner approved this rule while it was {want!r}"
        if f.get("status") == "verified":
            try:
                age = (today - date.fromisoformat(str(f.get("verified_at"))[:10])).days
            except ValueError:
                return f"the fact {key!r} has no verification date"
            if age > max_age:
                return f"the fact {key!r} was last verified {age} days ago (limit {max_age}): please reconfirm it"
    return None


_NAMED_PLACE = re.compile(r"relocat\w*\s+(?:to|in|near)\s+(?!the\b|this\b|our\b|that\b|where\b|wherever\b|a\b|an\b|your\b|any\b|another\b|one\b|work\b|the position|the role)([a-z][a-z .,'-]*)")


def _place_failure(rule: dict, text: str, context: dict) -> str | None:
    """A relocation wording that names a place is covered only when that place is where this job is. Naming a different place is a different question."""
    if "relocation" not in rule["kinds"]:
        return None
    t = " ".join((text or "").lower().split())
    m = _NAMED_PLACE.search(t)
    if not m:
        return None
    place = re.sub(r"[?.!*\s]+$", "", m.group(1)).strip(" ,")
    loc = (context.get("job_location") or "").lower()
    if place and loc and all(tok in loc for tok in re.findall(r"[a-z]+", place) if tok not in ("tx", "ca", "ny")) and len(place) > 2:
        return None
    any_us = (rule.get("scope") or {}).get("any_us_place")
    if any_us and _names_us_place(place):
        return None                                    # the owner approved anywhere in the United States: a named city with its U.S. state, or the U.S. itself
    return f"the wording names a place ({place!r}) that is not shown to be this job's location" + (" or a place in the United States" if any_us else "")


def _names_us_place(place: str) -> bool:
    """'Seattle, WA' or 'the U.S.': yes. A bare city name ('Seattle', 'London', 'Paris') is not shown to be in the United States, so it is held."""
    p = (place or "").strip()
    if US_WORDS.search(p):
        return True
    m = re.search(r",\s*([a-z]{2})\b\.?$", p, re.I)
    return bool(m) and m.group(1).upper() in US_STATES


def hold_rule(kind: str, rules: dict | None = None) -> dict | None:
    """The owner's 'always hold' instruction for a class of question, with their preferred answer, or None. These are never answered automatically, whatever else applies."""
    data = rules or load_rules()
    return next((h for h in data.get("always_hold", []) if kind in h["kinds"]), None)


def expiry(facts: dict, today: date, warn_days: int = 14, rules: dict | None = None) -> list[dict]:
    """Standing answers that are expired, or will expire within `warn_days`, because a fact they rest on was verified too long ago. The owner is asked to reconfirm; nothing is changed."""
    data = rules or load_rules()
    limit, out = int(data.get("max_fact_age_days", 90)), []
    for r in data["rules"]:
        dates = []
        for key in r.get("requires_facts", {}):
            f = facts.get(key) or {}
            if f.get("status") == "verified":
                try:
                    dates.append(date.fromisoformat(str(f.get("verified_at"))[:10]))
                except ValueError:
                    dates.append(date.min)
        if not dates:
            continue
        on = min(dates) + __import__("datetime").timedelta(days=limit)
        if on - today <= __import__("datetime").timedelta(days=warn_days):
            out.append({"rule": r["id"], "expires_on": on.isoformat(), "expired": today > on, "oldest_fact_verified": min(dates).isoformat()})
    return out


def evaluate(kind: str, text: str, facts: dict, today: date, context: dict | None = None, rules: dict | None = None) -> dict | None:
    """None when no owner rule is about this kind of question. Otherwise {'rule', 'applies', 'answer', 'why_not'}."""
    data = rules or load_rules()
    for r in data["rules"]:
        if kind not in r["kinds"]:
            continue
        why = _scope_failure(r, text, context or {}) or _place_failure(r, text, context or {}) or _fact_failure(r, facts, today, int(data.get("max_fact_age_days", 90)))
        return {"rule": r, "applies": why is None, "answer": r["answer"], "why_not": why}
    return None
