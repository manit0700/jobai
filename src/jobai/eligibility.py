"""The applicant's employment-eligibility facts, and how application questions about them are answered.

The facts come only from profile.yml (work_authorization.employment_facts; see profile.py). A fact the profile does not state is None, never a
default, and every question that depends on it is held for the owner. Nothing here is ever rounded up in the applicant's favour.

Rules:
  1. never claim CPT or OPT authorization, never claim an approved EAD, and never treat planned OPT as approved OPT
  2. 'now or in the future' sponsorship questions are answered from the facts; a 'now only' wording goes to the owner
  3. present-tense or start-date work-authorization questions and 'which country will you work in' questions are NEVER auto-answered:
     they go to the owner with a suggestion, because the right answer depends on the exact wording and the start date
  4. nothing is fabricated to pass an eligibility screen"""
from __future__ import annotations

import re

from . import profile as _profile

EMPLOYMENT_FACTS = _profile.employment_facts()

SPONSOR = re.compile(r"(require|need|will you|do you).{0,60}sponsor|sponsor.{0,40}(now|future|require|need)|visa sponsorship|sponsorship", re.I)
FUTURE = re.compile(r"\bfuture\b|\blater\b|\bh-?1b\b|\bcontinu\w*|\blong[- ]term\b|\bbeyond\b|\beventual\w*", re.I)
NOW_ONLY = re.compile(r"\b(now|currently|at this time|today|presently|at the time of (application|hire))\b", re.I)
AUTH_WITHOUT_SPONSOR = re.compile(r"authori[sz]ed.{0,80}without.{0,30}sponsor|work.{0,50}without.{0,40}sponsor", re.I)
EAD = re.compile(r"\bead\b|employment authori[sz]ation (document|card)|work permit card|\bi-?766\b", re.I)
CPT_OPT = re.compile(r"\b(cpt|opt|stem[- ]?opt|curricular practical training|optional practical training)\b", re.I)
CPT_OPT_STATUS = re.compile(r"currently|do you (have|hold)|are you (on|currently|authori[sz]ed|approved)|approved|valid|authori[sz]ed (via|under|through)|on (cpt|opt)", re.I)
APPLIED = re.compile(r"\b(have you|did you|are you in the process of|have you already)\b.{0,40}\b(appl(y|ied|ying)|request(ed)?|fil(e|ed)|submit(ted)?)\b", re.I)
FUTURE_AUTH = re.compile(r"(at|by|upon|before)\s+(the\s+)?(time of\s+)?(hire|hiring|joining|your joining|your start|the start|start date|employment start)|"
                         r"\b(on|as of)\s+(your|the)\s+(start|first|joining)\s*(date|day)?|when you (start|join)|after graduat\w*|once you (start|join|graduate)", re.I)
OPT_ELIGIBLE = re.compile(r"\beligib\w*\b", re.I)
AUTH_NOW = re.compile(r"(legally |currently |lawfully )?(authori[sz]ed|eligible|permitted|rights?|entitled) to work|work authori[sz]ation|"
                      r"right to work|(legally|lawfully) (authori[sz]ed|permitted|entitled|able|allowed)( to work)?", re.I)
NOT_AUTH = re.compile(r"(able|allowed|willing|available) to work (on-?site|in[- ]office|remote\w*|hybrid|from|at (our|the)|in (the )?(office|[a-z]+, [a-z]{2})|a |nights|weekends|overtime|shifts?|full|part|\d)", re.I)
COUNTRY_WORK = re.compile(r"employment[- ]eligible countr|which (of the following )?countr\w*.{0,80}(work|located|reside|based)|"
                          r"(countr\w*|location).{0,60}(seeking|plan(ning)?|intend\w*|wish\w*) to work", re.I)


def classify(text: str, options: list[str] | None = None) -> str | None:
    """What kind of eligibility question is this? Order matters: sponsorship wording is decided before authorization wording."""
    t = (text or "").lower()
    try:                                                    # a negated or combined wording ('...and not require sponsorship', 'currently authorized and will remain so at hire') is never decided by a class rule
        from .immigration import classify_question
        c = classify_question(t)
        if c["kind"] is not None and (c["negated"] or c["compound"]):
            return "ambiguous-wording"
    except Exception:  # noqa: BLE001 - the safety check must never break classification
        pass
    if AUTH_WITHOUT_SPONSOR.search(t):
        return "auth-without-sponsorship"
    if re.search(r"\bwill you\b.{0,20}(require|need) work authori[sz]ation( of any kind)?\b", t) and not NOW_ONLY.search(t):
        return "sponsorship-future"                 # "Will you require work authorization of any kind?": they will, beyond student work authorization
    if SPONSOR.search(t):
        if FUTURE.search(t):
            return "sponsorship-future"
        return "sponsorship-now-only" if NOW_ONLY.search(t) else "sponsorship"
    if (CPT_OPT.search(t) or EAD.search(t)) and APPLIED.search(t):
        return "applied-cpt-opt"
    if FUTURE_AUTH.search(t) and (AUTH_NOW.search(t) or CPT_OPT.search(t) or re.search(r"\bauthori[sz]ed\b|\bwork\b", t)):
        return "future-authorization"
    if CPT_OPT.search(t) and OPT_ELIGIBLE.search(t) and not re.search(r"eligible to work|authori[sz]ed", t):
        return "opt-eligible"
    if EAD.search(t):
        return "ead"
    if CPT_OPT.search(t) and CPT_OPT_STATUS.search(t):
        return "cpt-opt"
    if COUNTRY_WORK.search(t):
        return "country-seeking"
    if AUTH_NOW.search(t) and not NOT_AUTH.search(t):
        return "current-authorization"
    return None


def hint(question: str, options: list[str] | None = None) -> str | None:
    """A suggestion shown next to a question that waits for the owner, from profile.yml work_authorization.hints. A suggestion is never filled in."""
    k = classify(question, options)
    key = {"current-authorization": "current_authorization", "country-seeking": "country_seeking", "auth-without-sponsorship": "auth_without_sponsorship"}.get(k)
    if not key:
        return None
    h = _profile.current().get(f"work_authorization.hints.{key}")
    return str(h) if h else None
