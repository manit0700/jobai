"""Evidence-based decisions for factual application questions (education, internships, certifications, honors, employment).

A question is read for what it literally requires, then checked against the typed facts in ref/profile_ledger.json:
  * YES needs a positive fact with a quote.
  * NO needs a fact that rules the thing out (e.g. the degree is still in progress) or an owner confirmation (`owner_confirmed.*` is true).
  * Missing evidence is never a NO: the question is escalated with exactly what is missing, so it is asked of the owner once.
Nothing here calls a model. A Decision with status 'pass' means "not one of these questions": the caller carries on."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from . import evidence_store, profile as _profile

REF = Path(__file__).resolve().parents[2] / "ref"
ANSWER, ESCALATE, PASS = "answer", "escalate", "pass"
_YES = re.compile(r"^\s*(yes|true)\b", re.I)
_NO = re.compile(r"^\s*(no|false)\b", re.I)


@dataclass
class Decision:
    status: str
    answer: str | None = None
    reason: str = ""
    category: str = ""
    evidence: list[dict] = field(default_factory=list)


def load_ledger(path: Path | None = None) -> dict:
    p = path or evidence_store.ref_dir() / "profile_ledger.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def strict_option(options: list[str], want: str) -> str | None:
    """An option that really exists on the form. Exact (case/space-insensitive) match, or a lone option that begins with the Yes/No word. No fuzzy matching."""
    norm = lambda s: re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", (s or "").lower())).strip()  # noqa: E731
    w = norm(want)
    exact = [o for o in options if norm(o) == w]
    if len(exact) == 1:
        return exact[0]
    if w in ("yes", "no"):
        starts = [o for o in options if norm(o).split(" ")[:1] == [w]]
        if len(starts) == 1:
            return starts[0]
    return None


def _yes_no(options: list[str], yes: bool) -> str | None:
    word = "Yes" if yes else "No"
    return strict_option(options, word) if options else word


def _qualifiers(low: str) -> bool:
    """The question asks for more than bare existence (a kind of company, a length, a field)."""
    return bool(re.search(r"\bat (a|an|least)\b|\bfor (at least|a minimum)|months?|weeks?|years?|software|technical|tech |saas|engineering|relevant|related|paid|full[- ]time|us-based|u\.s\.", low))


def _absent(ledger: dict, key: str, owner_key: str, label: str, what: str, low: str) -> Decision:
    sec, owner = ledger.get(key, {}), (ledger.get("owner_confirmed") or {})
    if sec.get("entries"):
        if _qualifiers(low):
            return Decision(ESCALATE, None, f"the ledger lists {what}, but the question adds conditions that need the owner's judgement", key)
        e = sec["entries"][0]
        return Decision(ANSWER, "Yes", f"the ledger records {what}", key, [{"id": e.get("id", key), "quote": str(e.get("quote", e))[:160]}])
    if owner.get(owner_key) is True:
        return Decision(ANSWER, "No", f"the owner confirmed there is no {what}", key,
                        [{"id": f"ledger.owner_confirmed.{owner_key}", "quote": f"owner confirmed: no {what}"}])
    return Decision(ESCALATE, None, f"no {what} appears in any source searched ({'; '.join(sec.get('searched', [])[:3])}); absence is not proof, so the owner confirms it once", key)


def own_employer_rx(prof=None) -> re.Pattern | None:
    """The applicant's own employers and roles (profile.yml employment_history.patterns, plus current_role company and title). None when the
    profile names none: then no employer question can be told apart from the applicant's own employer, so every one is held."""
    pats = _profile.employer_patterns(prof)
    return re.compile("|".join(pats)) if pats else None


def _employment(low: str, options: list[str], ledger: dict) -> Decision:
    """'Have you worked at X' / 'are you a current employee of X': answerable only because the owner confirmed the ledger's employment history is complete."""
    if (ledger.get("owner_confirmed") or {}).get("employment_history_complete") is not True:
        return Decision(ESCALATE, None, "the owner has not confirmed that the ledger's employment history is complete, so 'never worked there' is not supported", "employment_history")
    own = own_employer_rx()
    if own is None:
        return Decision(ESCALATE, None, "profile.yml names no employer of the applicant's (employment_history.patterns, current_role), so this question may be about one: the owner decides", "employment_history")
    if own.search(low):
        return Decision(ESCALATE, None, "the question may refer to an employer or role in the applicant's own history: the owner decides", "employment_history")
    evid = [{"id": "ledger.owner_confirmed.employment_history_complete", "quote": "owner confirmed: the ledger's roles are the complete employment history"}]
    if options:
        pick = next((o for o in options if re.search(r"\b(have not|haven't|never)\b.{0,25}(worked|been employed)|^no\b|not (a )?(current|former|previous)", o.lower())
                     and not re.search(r"\bi am a (current|previous|former)", o.lower())), None)
        return Decision(ANSWER, pick, "the owner confirmed the complete employment history lists no such employer", "employment_history", evid) if pick else \
            Decision(ESCALATE, None, "no option states never having worked there", "employment_history", evid)
    return Decision(ANSWER, "No", "the owner confirmed the complete employment history lists no such employer", "employment_history", evid)


def decide(label: str, options: list[str] | None = None, ledger: dict | None = None, today: date | None = None) -> Decision:
    options = options or []
    low = (label or "").lower()
    ledger = ledger if ledger is not None else load_ledger()
    edu = (ledger.get("education") or {}).get("in_progress") or {}
    ev_edu = [{"id": e["id"], "quote": e["quote"]} for e in edu.get("evidence", [])]
    yn = not options or {strict_option(options, "Yes") is not None, strict_option(options, "No") is not None} == {True}

    # education: completed / highest level / currently enrolled / recent graduate
    if re.search(r"(highest|current) (level of )?(education|degree)|(level of )?education (you have )?(completed|attained)|highest degree", low):
        pick = next((o for o in options if re.search(r"some college|no degree|in progress|currently (enrolled|pursuing)|undergraduate student", o.lower())), None)
        if pick and edu:
            return Decision(ANSWER, pick, "an option states the in-progress status", "education_level", ev_edu)
        return Decision(ESCALATE, None, "no option says 'in progress / some college', and the degree is not yet conferred, so the owner picks the wording", "education_level", ev_edu)
    if edu and yn and re.search(r"(currently|presently) (completing|pursuing|working (toward|on)|enrolled|studying|in (a|the) (degree|program))|in progress|are you (a )?(current )?(student|undergraduate)", low) \
            and re.search(r"degree|bootcamp|training|program|course|education|student", low):
        return Decision(ANSWER, _yes_no(options, True), "the wording includes 'currently completing/pursuing': the applicant is enrolled in the degree", "enrolled", ev_edu)
    if re.search(r"(have you|did you|do you|will you( have)?)\b.{0,30}(complete|earn|receive|obtain|hold|graduate)\w*.{0,40}\b(bachelor|undergraduate|college degree|four[- ]year|degree)|"
                 r"\b(completed|earned|holds?) (at least )?an? (bachelor|undergraduate|degree)|at least a bachelor", low) and edu:
        if re.search(r"master|phd|doctor|associate|diploma|certificate|will you|by (may|june|august|december|20)", low):
            return Decision(ESCALATE, None, "the question is about another degree or a future date; the owner decides", "education_completed")
        a = _yes_no(options, False) if yn else None
        return Decision(ANSWER, a, "the bachelor's degree is in progress and not conferred, so it is not completed", "education_completed", ev_edu) if a else \
            Decision(ESCALATE, None, "the form has no plain Yes/No option for this", "education_completed", ev_edu)
    if re.search(r"currently (enrolled|pursuing|studying|a student)|are you (a|an) (current )?(student|undergraduate)", low) and edu and yn:
        return Decision(ANSWER, _yes_no(options, True), "the applicant is enrolled in the degree", "enrolled", ev_edu)
    m = re.search(r"within (\d+|one|a)(?:\s*[-\u2013\u2014to]+\s*(\d+))? (year|month)s? (of|before|from) (graduat|your graduation)", low)
    if m and edu and yn and re.search(r"graduat", low):                       # "within 1 year of graduating" / "within 1-2 years of graduation": compare with the expected date
        if not re.fullmatch(r"\d{4}-\d{1,2}", str(edu.get("expected") or "")):
            return Decision(ESCALATE, None, "the ledger has no expected graduation month (YYYY-MM); the owner decides", "graduating_soon", ev_edu)
        n = max({"one": 1, "a": 1}.get(m.group(1)) or int(m.group(1)), int(m.group(2) or 0)); months = n * (12 if m.group(3) == "year" else 1)
        t, (ey, em) = today or date.today(), (int(x) for x in str(edu["expected"]).split("-"))
        left = (ey - t.year) * 12 + (em - t.month)
        if 0 <= left <= months:
            return Decision(ANSWER, _yes_no(options, True), f"expected graduation {edu['expected']} is {left} months away, within the {months} months asked", "graduating_soon", ev_edu)
        return Decision(ESCALATE, None, f"expected graduation is {left} months away, outside the {months} months asked; the owner decides", "graduating_soon", ev_edu)
    if re.search(r"(recent|new)( college)?( or \w+)? graduate|already graduated|have you graduated", low) and edu and yn:
        if re.search(r"or (soon|upcoming|expected)|graduating|within the next|will graduate|expect", low):
            return Decision(ESCALATE, None, "the wording mixes graduated and graduating; the owner decides", "recent_graduate", ev_edu)
        return Decision(ANSWER, _yes_no(options, False), f"read literally: the degree is still in progress (expected {edu.get('expected') or 'date not recorded'})", "recent_graduate", ev_edu)

    # "are you currently employed / working?" names no employer: the applicant may hold current roles, so the employer-history "No" could be false
    if re.search(r"are you (currently|presently) (employed|working)\b|current employment status", low) and not re.search(r"\b(at|for|by|with)\s+\w", low):
        return Decision(ESCALATE, None, "the question asks about current employment in general; how to describe it is the owner's call", "employment_status")
    # "currently" alone is not an employer question ("are you currently residing / located / authorized ..."), so "current" needs a word boundary
    # and "currently work/employed" needs an employer after it
    if re.search(r"have you (ever )?(worked|been employed) (at|for|by)\b|have you (ever )?(worked|been employed) with (us|our|the company|this company)\b|are you (a )?(current|former|previous)\b|currently (work|employed) (at|for|by|with)\b|current(ly)? (a |an )?[\w&. -]{0,30}employee|previously (worked|employed)|former employee|previous employee", low):
        return _employment(low, options, ledger)
    # phone country-code dropdowns (options like "+1 US - United States")
    if options and sum(bool(re.match(r"\s*\+\d+", o)) for o in options) >= max(2, len(options) // 2):
        ph = (ledger.get("contact") or {}).get("phone")
        pick = next((o for o in options if ph and re.match(rf"\s*\{ph['country_code']}\b", o) and ph["country"].lower() in o.lower()), None)
        ev_ph = [{"id": "ledger.contact.phone", "quote": ph["quote"]}] if ph else []
        return Decision(ANSWER, pick, f"the ledger's phone country code is {ph['country_code']}", "phone_country", ev_ph) if pick else Decision(ESCALATE, None, "no phone country fact", "phone_country")
    # relocation: a plain yes/no uses the owner-verified preference; a list of cities is a commitment the owner chooses
    if re.search(r"open to relocat|willing to relocat|relocate (for|to)|relocation\?", low) and not re.search(r"assistance|support|package|require|need", low):
        pref = (ledger.get("preferences") or {}).get("willing_to_relocate")
        if yn and pref:
            return Decision(ANSWER, _yes_no(options, pref["value"] == "Yes"), "the owner-verified profile says the applicant is willing to relocate", "relocation",
                            [{"id": "ledger.preferences.willing_to_relocate", "quote": pref["quote"]}])
        return Decision(ESCALATE, None, "the options name specific cities or conditions: choosing one is a relocation commitment only the owner makes", "relocation")
    # GPA ranges: the stated GPA must fall inside exactly one option, boundaries included as written
    if options and re.search(r"\bgpa\b|grade point", low):
        g = (ledger.get("education") or {}).get("gpa") or {}
        hits = []
        for o in options:
            m = re.search(r"(below|under|less than)\s*([0-4]\.\d+)|([0-4]\.\d+)\s*[-\u2013to]+\s*([0-4]\.\d+)|(above|over|more than)\s*([0-4]\.\d+)", o.lower())
            if not m or not g:
                continue
            v = g["value"]
            ok = (m.group(1) and v < float(m.group(2))) or (m.group(3) and float(m.group(3)) <= v <= float(m.group(4))) or (m.group(5) and v > float(m.group(6)))
            if ok:
                hits.append(o)
        if len(hits) == 1:
            return Decision(ANSWER, hits[0], "the stated GPA falls in exactly one range", "gpa_range", [{"id": "ledger.education.gpa", "quote": g["quote"]}])
        return Decision(ESCALATE, None, "the stated GPA (3.2, undocumented after May 2024) falls in no option or in several: the owner chooses", "gpa_range")
    if re.search(r"coursework|personal projects?|side projects?|class projects?|academic projects?|hobby|bootcamp|projects? (or|and)|or (a )?(project|portfolio)", low):
        return Decision(PASS)          # the question offers projects or coursework as a way to say Yes: a Yes/No on internships alone would misread it; the cited-evidence path decides
    if yn:    # existence of an experience or credential: needs a ledger fact or an owner confirmation
        if re.search(r"\binterns?(hip)?s?\b|co-?op\b", low) and not re.search(r"how many", low):
            return _absent(ledger, "internships", "internships_none", label, "internship", low)
        if re.search(r"certif(ied|ication)|licen[sc]e\b", low) and not re.search(r"i certify|certify that|certify the|certification of accuracy", low):
            return _absent(ledger, "certifications", "certifications_none", label, "certification", low)
        if re.search(r"open[- ]source", low):
            return _absent(ledger, "open_source", "open_source_none", label, "open-source contribution", low)
        if re.search(r"scholarship|fellowship|academic honor|dean'?s list|award", low):
            return _absent(ledger, "honors", "honors_none", label, "scholarship, fellowship or honor", low)
    return Decision(PASS)
