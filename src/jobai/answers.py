"""Answer application-form questions from the applicant's profile (profile.yml, see profile.py). Deterministic: a field
with no matching rule, or whose fact the profile does not state, is returned as None and the caller holds the job instead of
guessing. Legal declarations live in profile.yml so they are visible and editable; work-authorization and self-ID values are never defaulted."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime

from . import eligibility, profile as _profile
from .config import Config
from .filters import _present


@dataclass
class Answer:
    value: str | bool
    rule: str
    alts: tuple = ()          # extra search terms to try, in order (e.g. "Bachelor" for a degree dropdown)
    auth: dict | None = None  # the immigration engine's audit record for this question, when it recognised one (see immigration.py)


LEGACY_IMMIGRATION_RULES = {"future-authorization", "work-authorization", "sponsorship", "sponsorship-future", "sponsorship-now", "auth-without-sponsorship", "no-ead", "opt-eligible", "no-cpt-opt",
                            "not-applied-cpt-opt", "visa-status"}      # older rules about authorization, sponsorship and status: in enforce mode they answer only through the engine

PROTECTED_FACTS = {"authorized_to_work_us", "requires_sponsorship", "us_citizen", "clearance", "us_person", "citizenship_text", "citizenship_country", "first_name", "last_name", "full_name",
                   "email", "phone", "phone_digits", "phone_country_code", "grad_year", "edu_start", "edu_end", "gpa", "willing_to_relocate"}      # owner-verified facts: the learned-answers setting may not override them


def build_profile(cfg: Config, learned: dict | None = None) -> dict:
    """The applicant's answer profile from profile.yml. Email is the configured applicant email. A fact the file does not state is None and
    every rule that needs it holds the question (work authorization, sponsorship, citizenship, visa and self-ID are never defaulted).
    Consent is never accepted on the owner's behalf: there is NO global switch, the owner authorizes each exact consent wording, one at a time
    (store setting `authorized_consents`, a list of normalised question wordings). Anything not on that list is left for the owner."""
    base = _profile.answer_profile()
    p = {k: base[k] for k in ("first_name", "last_name", "full_name")}
    p["email"] = cfg.applicant_email
    p.update({k: v for k, v in base.items() if k not in p})
    p.update({k: v for k, v in (learned or {}).items() if k not in PROTECTED_FACTS})      # a saved setting can add answers, never rewrite who they are or what they are authorized to do
    p.pop("accept_application_consents", None)          # the old all-consents flag is no longer honoured, whatever a stored setting says
    return p


CONSENT_WORDS = re.compile(r"privacy|terms|policy|consent|data (processing|sharing|protection)|share (my|your) (information|data)|personal (data|information)|"
                           r"legal|certify|attest|acknowledg|future (opportunit|role|position|opening)|other (opportunit|role|position|opening)|talent (pool|community)|contact me", re.I)
DECLINE = re.compile(r"decline|prefer not|do not wish|don.t wish|(do not|don.t) want to answer|not to (say|answer|disclose|identify)|choose not|rather not", re.I)
YES = re.compile(r"^\s*yes\b", re.I)
NO = re.compile(r"^\s*no\b", re.I)


def pick_option(options: list[str], want: str) -> str | None:
    """Choose the option label that best matches `want` (Yes/No/state/etc.)."""
    if not options:
        return None
    w = want.lower().strip()
    if w == "yes":
        for o in options:
            if YES.search(o):
                return o
    if w == "no":
        for o in options:
            if NO.search(o):
                return o
    for o in options:
        if o.lower().strip() == w:
            return o
    contained = [(n, o) for o in options if w in o.lower() and (n := _extra_words(w, o)) is not None]
    return min(contained, key=lambda t: t[0])[1] if contained else None      # the closest option, not the first one that happens to contain the text


_NEGATION = {"not", "no", "non", "never", "without", "none", "dont", "don't", "cannot", "unable", "neither"}


def _extra_words(want: str, option: str) -> int | None:
    """How many words an option adds to the wanted text, or None when it is a look-alike rather than the same choice.
    'United States of America' and 'Texas (TX)' are the wanted choice; 'United States Minor Outlying Islands' (three extra words) and
    'Not Hispanic or Latino' (a negation) are different choices that merely contain it."""
    core = re.sub(r"[\(\[].*?[\)\]]", " ", option.lower())
    wt = set(re.findall(r"[a-z0-9']+", want))
    extras = [t for t in re.findall(r"[a-z0-9']+", core) if t not in wt]
    if len(extras) > 2 or set(extras) & (_NEGATION | _INSTITUTION):
        return None                      # 'Not X' is never X; 'The Example State College' is a different school from 'Example State'
    return len(extras)


_GENERIC = {"university", "college", "institute", "school", "degree", "program"}
_INSTITUTION = {"university", "college", "institute", "institution", "school", "academy", "polytechnic", "conservatory", "seminary"}
_NAME_FILLER = {"the", "of", "at", "and", "for", "in"}
_GENERIC_QUAL = {"high", "secondary", "graduate", "law", "medical", "business", "community", "junior", "technical", "public", "private", "state",
                 "accredited", "online", "year", "four", "two", "research", "engineering", "nursing", "trade", "vocational", "us", "american", "foreign"}


def _first_line(o: str) -> str:
    """A rich typeahead option ('Example State University / United States / example.edu') is named by its first line."""
    s = (o or "").strip()
    return s.splitlines()[0].strip() if s else ""


def _name_toks(x: str) -> list[str]:
    core = re.sub(r"[\(\[].*?[\)\]]", " ", (x or "").lower())
    t = re.findall(r"[a-z0-9&]+(?:'[a-z]+)?", re.sub(r"'s\b", "", core))
    return t[1:] if t and t[0] == "the" else t


def _name_key(x: str) -> str:
    """'The Example State University' and 'example state university' are the same name."""
    return " ".join(_name_toks(x))


def fuzzy_option(options: list[str], terms: list[str]) -> str | None:
    """Best option by word overlap with any term (handles 'Bachelor's degree' vs 'Bachelor's').
    An option must contain every DISTINCTIVE word of the term (a long, non-generic word such as 'Riverton'): word overlap alone
    once picked 'The Example State University at Lakeview' for 'Example State University at Riverton'."""
    def toks(x): return {t for t in re.findall(r"[a-z0-9']+", x.lower()) if len(t) > 1}
    for term in terms:                        # a rich multi-line option whose FIRST line is exactly the term (school / country / domain lines)
        k = _name_key(term)
        hits = [o for o in options if k and "\n" in o.strip() and _name_key(_first_line(o)) == k]
        if hits:
            return hits[0] if len(hits) == 1 else None          # the same name twice (two campuses, two cities): ambiguous, held
    best, best_score = None, 0.0
    for term in terms:
        tt = toks(term)
        if not tt:
            continue
        need = {t for t in tt if len(t) >= 5 and t not in _GENERIC}
        for o in options:
            ot = toks(o)
            if not ot or not need <= ot:
                continue
            if (ot - tt) & (_NEGATION | _INSTITUTION) or (len(ot) > len(tt) + 2 and len(tt) < 4):
                continue                      # 'Not X' is never X; 'X College' is not 'X University'; a short term ('United States') is not a long look-alike ('United States Minor Outlying Islands')
            score = len(tt & ot) / max(len(tt), 1) * (1.0 if len(ot) <= len(tt) + 2 else 0.8)
            if score > best_score:
                best, best_score = o, score
    return best if best_score >= 0.5 else None


def _school_names(school: str | None, aliases=(), short: str | None = None) -> list[str]:
    return [n for n in dict.fromkeys([school, short, *aliases]) if n and _name_key(n)]


def _is_our_school(name: str, school: str | None, aliases=(), short: str | None = None) -> bool:
    """`name` is the applicant's school: one of its names, the full name followed by a part of it ('... College of Engineering'), or a reordering
    made only of its own words that holds every word of one of its names. A name with a word the school's names never use is another school."""
    names = _school_names(school, aliases, short)
    toks = _name_toks(name)
    if not names or not toks:
        return False
    key, keys = " ".join(toks), [_name_key(n) for n in names]
    if key in keys or (school and (key + " ").startswith(_name_key(school) + " ")):
        return True
    known = {t for k in keys for t in k.split()} | _NAME_FILLER
    return set(toks) <= known and any((need := set(k.split()) - _NAME_FILLER) and need <= set(toks) for k in keys)


def pick_school(options: list[str], school: str | None, aliases=(), short: str | None = None) -> str | None:
    """The option that IS the applicant's school, or None (held). In order: the full name exactly; an option holding the full name plus a little
    (a campus); one of the school's other names exactly; an option made only of the school's own words; a word-overlap match that adds no word of
    another institution. A short alias never selects a sibling that merely contains it ('Example State' is not 'The Example State College'), and
    two different equally good candidates are ambiguous: held."""
    names = _school_names(school, aliases, short)
    if not options or not names:
        return None
    full, keys = _name_key(names[0]), [_name_key(n) for n in names]
    known = {t for k in keys for t in k.split()} | _NAME_FILLER

    def unique(hits: list[str]) -> str | None:
        return hits[0] if len(hits) == 1 else None

    hits = [o for o in options if _name_key(_first_line(o)) == full]
    if hits:
        return unique(hits)
    near = [(n, o) for o in options if f" {full} " in f" {_name_key(_first_line(o))} " and (n := _extra_words(full, _first_line(o).lower())) is not None]
    if near:
        best = min(n for n, _ in near)
        return unique([o for n, o in near if n == best])
    for k in keys[1:]:
        hits = [o for o in options if _name_key(_first_line(o)) == k]
        if hits:
            return unique(hits)
    own = [o for o in options if _is_our_school(_first_line(o), school, aliases, short)]
    if own:
        return unique(own)
    o = fuzzy_option([_first_line(x) for x in options], names)
    if o is None:
        return None
    extras = set(_name_toks(o)) - known
    if extras & (_INSTITUTION | _NEGATION) or any(len(t) >= 5 for t in extras):
        return None                                   # a distinctive word the school's names never use: another school
    return next((x for x in options if _first_line(x) == o), None)


_SCHOOL_Q = re.compile(r"\b(?:attend\w*|enrol\w*|student|graduated?|graduates|alumn\w*|studying|studied)\b")
_SCHOOL_CUT = re.compile(r"\s+(?:and|or|but|who|which|with|for|during|currently|now|as|in|within|this|next|last|since|before|after|while|program|campus)\b"
                         r"|[?,;:!()/]|\.(?:\s|$)")
_GENERIC_LEAD = {"a", "an", "any", "your", "our", "this", "that", "one", "some", "another", "other", "such", "least", "most", "all", "each", "no"}
HOLD = "hold"


def _looks_named(name: str) -> bool:
    """'University of Miami', 'Ohio State', 'Example Community College' name a school; 'a university', 'high school', 'the university' do not."""
    t = _name_toks(name)
    if not t or t[0] in _GENERIC_LEAD:
        return False
    plain = _INSTITUTION | _NAME_FILLER | _GENERIC_QUAL | {"technology", "science", "sciences", "arts"}
    for i, x in enumerate(t):
        if x in _INSTITUTION or (x in ("state", "tech") and i == len(t) - 1):
            if any(w not in plain for w in t[:i]):
                return True                                   # 'Example State University', 'Ohio State'
            after = t[i + 1:]
            if x in _INSTITUTION and len(after) >= 2 and after[0] in ("of", "at") and after[1] not in plain | _GENERIC_LEAD:
                return True                                   # 'University of Miami' (not 'the university you attend')
    return False


def which_school(text: str, school: str | None, aliases=(), short: str | None = None, patterns=()) -> str | None:
    """'Are you a student / recent graduate of <school>?': "Yes" when <school> is the applicant's, "No" when it names another school, HOLD when it
    cannot tell (no school patterns, or a name their patterns match that is not one of their school's names), None when the question names no school."""
    m = _SCHOOL_Q.search(text)
    if not m:
        return None
    for c in re.finditer(r"\b(?:of|at|from)\s+(?:the\s+)?", text[m.end(): m.end() + 80]):
        rest = text[m.end() + c.end(): m.end() + c.end() + 100]
        name = _SCHOOL_CUT.split(rest, 1)[0].strip(" '\"-")
        if not name:
            continue
        if _is_our_school(name, school, aliases, short):
            return "Yes"
        if not _looks_named(name):
            continue
        if not patterns or re.search("|".join(patterns), name):
            return HOLD                               # nothing to tell it apart, or a look-alike of their school ('Riverton Baptist University'): held
        return "No"
    return None


def _decline(options: list[str]) -> str | None:
    return next((o for o in options if DECLINE.search(o)), None)



# Earliest verified evidence per skill (bank.yml): the applicant's repositories and coursework record. Years are computed
# from these dates, never guessed. Skills with no evidence answer 0.
SKILL_SINCE = _profile.skill_since()          # bank.yml skill_since: earliest verified evidence per skill
SKILL_ALIAS = {"js": "javascript", "ts": "typescript", "postgres": "postgresql", "node": "node.js", "nodejs": "node.js",
               "cpp": "c++", "reactjs": "react", "react.js": "react", "nextjs": "next.js"}
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]


def skill_years(skill: str, today: date | None = None) -> int:
    since = SKILL_SINCE.get(SKILL_ALIAS.get(skill, skill))
    return int((((today or date.today()) - since).days / 365.25) + 0.5) if since else 0


def find_skill(text: str) -> str | None:
    names = sorted(set(SKILL_SINCE) | set(SKILL_ALIAS), key=len, reverse=True)
    for n in names:
        if _present(n, text):
            return SKILL_ALIAS.get(n, n)
    return None


def _band(o: str):
    """Parse an option like '3.0-3.29', '2.99 or below', '5+ years' into (lo, hi, lo_open, hi_open)."""
    t = o.lower().replace("\u2013", "-").replace("\u2014", "-")
    nums = []
    for m in re.finditer(r"(\d[\d,]*(?:\.\d+)?)\s*(k)?\b", t):
        n = float(m.group(1).replace(",", ""))
        nums.append(n * 1000 if m.group(2) else n)
    if not nums:
        return None
    if re.search(r"less than|under|below\b(?! or)|<", t) and not re.search(r"or below", t):
        return (float("-inf"), nums[0], False, True)
    if re.search(r"or below|or less|and below|up to|at most|max", t):
        return (float("-inf"), nums[0], False, False)
    if re.search(r"more than|above\b(?! or)|over|>", t) and not re.search(r"or above", t):
        return (nums[0], float("inf"), True, False)
    if re.search(r"\+|or more|or above|and above|at least|min", t):
        return (nums[0], float("inf"), False, False)
    if len(nums) >= 2 and re.search(r"-|\bto\b", t):
        return (nums[0], nums[1], False, False)
    return (nums[0], nums[0], False, False)


def pick_band(options: list[str], value: float) -> str | None:
    """Choose the range option that contains value; for shared edges prefer the band that starts at it."""
    hits = []
    for o in options:
        b = _band(o)
        if not b:
            continue
        lo, hi, lo_open, hi_open = b
        if (value > lo if lo_open else value >= lo) and (value < hi if hi_open else value <= hi):
            hits.append((0 if value < hi else 1, hi - lo, o))
    return min(hits)[2] if hits else None


SALARY_Q = re.compile(r"salary|compensation|pay (rate|range|expect)|expected pay|hourly rate|desired (pay|salary)|rate expectation|expected (annual|hourly|base)|expected rate", re.I)
SALARY_NEGOTIABLE = "Negotiable"
SALARY_NOT_EXPECTATION = re.compile(r"deferred|forms? of (deferred )?compensation|current(ly)? (salary|compensation|base|pay|earn|receive|have)|present (salary|compensation)|"
                                    r"(previous|prior|last|most recent) (salary|compensation|pay)|salary history|do you (currently )?(have|receive|earn)|unvested|equity you|bonus you", re.I)
_MONEY = r"\$\s?(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s?([kK])?"
_RANGE = re.compile(_MONEY + r"\s*(?:-|–|—|to)\s*" + _MONEY.replace(r"\$\s?", r"\$?\s?", 1) + r"(?:\s*(?:usd|USD))?(?:\s*(?:/|per|an|a)\s*(year|yr|annum|hour|hr))?", re.I)
_HOURLY_Q = re.compile(r"hour|/\s*hr|per hr|hrly", re.I)
_NUMERIC_Q = re.compile(r"numbers? only|numeric|digits only|whole number|without (symbols|commas|\$)|no (symbols|commas|letters)", re.I)


def _money(num: str, k: str | None) -> float:
    return float(num.replace(",", "")) * (1000 if k else 1)


def posted_salary_range(description: str | None) -> dict | None:
    """The pay range the posting itself states ({'low', 'high', 'unit'}), or None. Owner decision 2026-11-22: salary may be derived from an explicitly posted range,
    never invented. Only one distinct, plausible range counts: several ranges (levels, locations) or an implausible one is not 'explicitly posted' for this application."""
    found = set()
    for m in _RANGE.finditer(description or ""):
        lo, hi = _money(m.group(1), m.group(2)), _money(m.group(3), m.group(4) or m.group(2))
        unit = "hour" if (m.group(5) or "").lower() in ("hour", "hr") or hi < 400 else "year"
        ok = (15 <= lo <= hi <= 250) if unit == "hour" else (30_000 <= lo <= hi <= 500_000)
        if ok and hi <= lo * 3:
            found.add((int(lo), int(hi), unit))
    return dict(zip(("low", "high", "unit"), found.pop())) if len(found) == 1 else None


def salary_answer(text: str, field: dict, p: dict) -> "Answer | None":
    """'Negotiable' unless the form needs a figure; a figure only from the posting's own range; otherwise held (None)."""
    ftype, options = field.get("type", "text"), field.get("options") or []
    expect = p.get("salary_expectation")
    if not expect:
        return None                                         # the profile states no salary expectation: held, never invented
    negotiable = bool(re.search(r"negotiab|open|flexible|discuss", str(expect), re.I))
    rng = posted_salary_range(p.get("_job_description"))
    if rng and (rng["unit"] == "hour") != bool(_HOURLY_Q.search(text)) and re.search(r"hour|annual|year|per", text):
        rng = None                                          # the form asks per hour and the posting states per year (or the reverse): no conversion is guessed
    mid = (rng["low"] + rng["high"]) / 2 if rng else None
    if options:
        if rng:
            o = pick_band(options, mid)
            if o:
                return Answer(o, "salary-posted-range")
        o = next((x for x in options if re.search(r"negotiab|open|flexible|discuss|prefer not", x, re.I)), None) if negotiable else None
        return Answer(o, "salary-negotiable") if o else None
    if ftype == "number" or _NUMERIC_Q.search(text):
        return Answer(str(int(round(mid))), "salary-posted-range") if rng else None
    if re.search(r"\brange\b|\bminimum\b|\bmin\b.{0,5}\bmax\b", text) and rng:
        return Answer(f"{rng['low']}-{rng['high']}", "salary-posted-range")
    return Answer(str(expect), "salary-negotiable") if negotiable else None


TRAVEL_Q = re.compile(r"\btravel\w*\b", re.I)
TRAVEL_ASK = re.compile(r"willing|able\b|open to|comfortable|available|how much|level|amount|percent|%|frequen|extent|requir|up to|can you|are you|do you", re.I)
TRAVEL_NOT = re.compile(r"international|abroad|overseas|outside (of )?(the )?(u\.?s|united states|country)|passport|visa\b|restrict|travel ban|travel document|commut|relocat|"
                        r"reimburs|expense|stipend|allowance|per diem|have you (ever )?travel|travel history|travel (time|distance)|how far|driver'?s licen|own (car|vehicle)", re.I)
_PCT = re.compile(r"(\d{1,3})\s?%")


def travel_answer(text: str, field: dict) -> "Answer | None":
    """Owner decision 2026-11-22: work-related travel, any amount. International travel, documents, restrictions and costs are different questions and are not answered."""
    if not (TRAVEL_Q.search(text) and TRAVEL_ASK.search(text)) or TRAVEL_NOT.search(text):
        return None
    ftype, options = field.get("type", "text"), field.get("options") or []
    if options:
        o = next((x for x in options if re.search(r"\b(any|all|unlimited|extensive|no limit|as (needed|required)|whatever)\b|100\s?%|\byes\b", x, re.I)), None)
        if o is None:
            pct = [(int(m.group(1)), x) for x in options if (m := _PCT.search(x))]
            o = max(pct)[1] if pct else None
        return Answer(o, "travel-any") if o else None
    if ftype == "checkbox":
        return Answer(True, "travel-any")
    return Answer("Yes, any amount of work-related travel", "travel-any")


# how an approved short answer reads on forms that word their options differently (only ever applied to an approved answer)
_EEO_PICKS = {
    ("hispanic", "no"): (r"^\s*no\b", r"not hispanic", r"non-?hispanic", r"\bi am not\b"),
    ("veteran", "no"): (r"not a (protected )?veteran", r"^\s*no\b", r"\bi am not\b", r"\bnot\b.{0,15}veteran"),
    ("disability", "no"): (r"no,? ?(i )?(do not|don.t|have not|haven.t|never)", r"^\s*no\b", r"do not have", r"don.t have", r"not have a disability"),
    ("gender", "male"): (r"^\s*male\b", r"^\s*man\b"),
}


def _eeo_category(text: str, options: list[str]) -> str | None:
    blob = text + " " + " ".join(options)
    generic_ethnicity = re.search(r"ethnicit", text) and re.search(r"hispanic|latino", blob, re.I) and \
        any(re.search(r"not hispanic|non-?hispanic", o, re.I) for o in options)
    if re.search(r"transgender|sexual orientation|lgbt", text):
        return None                                          # never one of the approved categories: not answered
    if re.search(r"hispanic|latino|latinx", text) or generic_ethnicity:
        return "hispanic"
    if re.search(r"veteran|military|armed forces", text):
        return "veteran"
    if re.search(r"disabilit|chronic condition|impairment", text):
        return "disability"
    if re.search(r"\brace\b|ethnicit|african american|\basian\b|pacific islander|native american|american indian", text):
        return "race"
    if re.search(r"\bgender\b|\bsex\b|\bfemale\b|\bmale\b", text):
        return "gender"
    return None


def _eeo(text: str, options: list[str], ftype: str, field: dict, p: dict):
    """Voluntary self-identification (owner decision 2026-11-24): answered ONLY with the choices the owner approved for THIS job
    (approvals.self_id_for). With no approval for the job, nothing is answered: an optional question is left blank and a required
    one holds the application. Nothing is inferred and nothing is carried over from another employer."""
    from . import approvals
    cat = _eeo_category(text, options)
    want = approvals.self_id_for(p, cat) if cat else None
    if not want:
        return None
    declined = bool(DECLINE.search(want))
    if options:
        o = next((x for x in options if x.strip().lower() == want.strip().lower()), None)
        if o is None and declined:
            o = _decline(options)
        if o is None:                                        # a short approved answer ("No", "Male") on a form that words its options differently
            for rx in _EEO_PICKS.get((cat, want.strip().lower()), ()):
                o = next((x for x in options if re.search(rx, x, re.I)), None)
                if o:
                    break
        if o is None and not declined:                       # the same choice worded shorter or longer ("No, I do not have a disability" ...)
            w = " ".join(want.lower().split())
            o = next((x for x in options if len(x.strip()) >= 8 and (w.startswith(" ".join(x.lower().split())) or " ".join(x.lower().split()).startswith(w))), None)
        if o is None and not declined and not _EEO_PICKS.get((cat, want.strip().lower())):
            o = pick_option(options, want)
        return Answer(o, "owner-approved-self-id") if o else None          # no option says what they approved: leave it, never guess
    if ftype == "combobox":                                  # options not readable yet: type the approved choice (and decline wordings if declined)
        alts = (want, "Decline", "Prefer not", "I don't wish to answer", "I do not want to answer") if declined else (want,)
        return Answer(want, "owner-approved-self-id", alts=alts)
    return Answer(want, "owner-approved-self-id")


def norm_q(label: str) -> str:
    """Normalise a question so the same question on different forms maps to one memory key."""
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9' ]+", " ", (label or "").lower())).strip()[:160]


def _start_band(options: list[str], p: dict, today: date | None = None) -> str | None:
    """Choose the "within N days/weeks" or "more than N days/weeks/months" option that their real start date (profile start_date,
    e.g. "May 2027") falls into. Returns None unless exactly one band clearly contains it: never a guess."""
    m = re.match(r"([A-Za-z]+)\s+(\d{4})", str(p.get("start_date", "")))
    if not m:
        return None
    try:
        start = datetime.strptime(f"{m.group(1)[:3]} 1 {m.group(2)}", "%b %d %Y").date()
    except ValueError:
        return None
    gap = (start - (today or date.today())).days
    unit = {"day": 1, "week": 7, "month": 30}
    best, best_n = None, -1
    for o in options:
        mm = re.search(r"(more than|over|after|at least)\s+(\d+)\s*(day|week|month)", o, re.I)
        if mm:
            n = int(mm.group(2)) * unit[mm.group(3).lower()]
            if n <= gap and n > best_n:
                best, best_n = o, n
    return best


_ZERO_BAND = re.compile(r"^\s*(0\b|zero|none|no (prior|professional|work)|less than (1|one)|under (1|one)|<\s*1|0\s*(-|\u2013|to)\s*1\b)", re.I)
_NEVER = re.compile(r"^\s*(no\b|never)|\bnever\b|\bhave not\b|\bhaven.t\b|not (currently|previously|been)", re.I)


def consent_authorized(field: dict, p: dict) -> bool:
    """True only when the owner authorized THIS exact consent wording (see `authorized_consents`). No global flag exists."""
    return norm_q(field.get("label", "")) in {norm_q(x) for x in (p.get("authorized_consents") or [])}


def owner_profile(store, cfg) -> dict:
    """The applicant profile with everything the owner has saved: learned answers, approved memory, and the consent wordings they authorized."""
    from . import dedupe, immigration, immigration_review
    from .store import SUBMITTED_STATUSES
    applied = {dedupe.norm_company(j.get("company") or "") for j in store.list_jobs() if j.get("status") in SUBMITTED_STATUSES or int(j.get("attempts") or 0) > 0}
    return build_profile(cfg, {**store.get_setting("learned_answers", {}), "_memory": store.get_setting("qa_memory", {}), "_applied_companies": sorted(applied - {""}),
                               "authorized_consents": list(store.get_setting("authorized_consents", []) or []),
                               "_approved_answers": dict(store.get_setting("approved_answers", {}) or {}),   # per-job approvals (approvals.py); used only with that job's _job_id
                               "_immigration": {"mode": immigration_review.mode(store), "profile": immigration.load_profile(store), "policies": immigration_review.policies(store),
                                                "kb": immigration.load_kb()}})


def memory_conflicts(field: dict, mem, p: dict) -> bool:
    """A saved answer to a factual question (education level, internship, certification, honors, employment) must agree with the typed evidence.
    If the evidence layer decides that question, the saved answer is ignored unless it matches the decision or the owner confirmed that exact wording."""
    from . import evidence
    label = field.get("label", "")
    if norm_q(label) in set((p.get("_memory") or {}).get("owner_confirmed_wordings") or []):
        return False
    d = evidence.decide(label, field.get("options") or [])
    if d.status == evidence.PASS:
        return False
    if d.status == evidence.ANSWER and d.answer and str(mem).strip().lower().startswith(d.answer.strip().lower()[:2]):
        return False                                        # the saved answer agrees with the evidence
    return True


def _start_date(p: dict):
    from datetime import date
    m = re.match(r"([A-Za-z]+)\s+(\d{4})", str(p.get("start_date", "")))
    months = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
    if not m or m.group(1)[:3].lower() not in months:
        return None
    return date(int(m.group(2)), months.index(m.group(1)[:3].lower()) + 1, 1)         # the earliest day of the month they say they can start


def resolve(field: dict, p: dict) -> Answer | None:
    """The rule engine's answer, with the immigration engine's decision beside it. In SHADOW mode (the default) the answer is exactly what the rules gave and the decision is
    only recorded on it. In ENFORCE mode a question the engine recognises is answered only when the engine says AUTO_ANSWER_APPROVED; otherwise it is held for the owner."""
    ans = _resolve_rules(field, p)
    eng = p.get("_immigration")
    if not eng:
        return ans
    label = field.get("label") or ""
    try:
        from . import immigration as imm
        if imm.classify_question(label)["kind"] is None:
            if eng.get("mode") == "enforce" and ans is not None and ans.rule in LEGACY_IMMIGRATION_RULES:
                p.setdefault("_auth_held", []).append({"question": label[:300], "state": imm.CONFIRM, "rule": "LEGACY_RULE_WITHOUT_ENGINE_READING", "reasons": [f"the older rule {ans.rule!r} answered a wording the immigration engine could not read, so it is held"]})
                return None
            return ans
        options = field.get("options") or None
        from . import immigration_owner
        dec = imm.decide(eng["profile"], label, options, start_date=_start_date(p), kb=eng["kb"], policies=eng["policies"],
                         context={"us_job": immigration_owner.is_us_location(p.get("_location")), "job_location": p.get("_location")})
        rec = imm.audit_record(dec)
    except Exception:  # noqa: BLE001 - the engine must never break form filling: shadow keeps the rule answer, enforce holds the question
        return None if eng.get("mode") == "enforce" else ans
    if eng.get("mode") == "enforce":
        if dec["state"] != imm.AUTO or not dec["answer"]:
            p.setdefault("_auth_held", []).append(rec)
            return None
        return Answer(dec["answer"], "immigration-engine", auth=rec)
    if ans is not None:
        ans.auth = rec
    else:
        p.setdefault("_auth_held", []).append(rec)
    return ans


# words that name a graduation term OTHER than the applicant's, by the month the degree ends (spring is the original May rule)
_OTHER_TERMS = {"spring": r"summer|fall|autumn|winter|august|december|\bdec\b", "summer": r"spring|fall|autumn|winter|december|\bdec\b|\bmay\b",
                "fall": r"spring|summer|\bmay\b|august"}


def _term(month: int) -> str:
    return "spring" if 3 <= month <= 5 else "summer" if 6 <= month <= 8 else "fall"


def _resolve_rules(field: dict, p: dict) -> Answer | None:
    """Return the answer for one form field, or None when no safe answer exists."""
    label = (field.get("label") or "").lower()
    name = (field.get("name") or "").lower()
    ftype = field.get("type", "text")
    options = field.get("options") or []
    from .answer_drafts import is_career_goal
    from .approvals import essay_for
    approved = essay_for(p, field.get("label") or "") if ftype in ("text", "textarea") else None
    if approved is not None:
        return Answer(approved, "owner-approved-essay")      # the owner approved this exact text for THIS job (2026-11-24): filled word for word
    if is_career_goal(field.get("label") or ""):
        return None                                         # career goals and motivation: drafted from verified evidence and held for the owner (2026-11-22), never filled or reused
    mem = (p.get("_memory") or {}).get(norm_q(field.get("label", "")))
    if mem is not None and memory_conflicts(field, mem, p):
        mem = None                                          # a saved answer that the evidence layer cannot support (or contradicts) is never reused
    if mem is not None and (_eeo_category(f"{label} {name}".strip(), options) or re.search(r"transgender|sexual orientation|lgbt", label)):
        mem = None                                          # self-identification is answered only from this job's approvals (the self-ID branch below), never from global memory
    if mem is not None and ftype != "file":                 # taught by the owner or learned from a past success
        alts = [x.strip() for x in str(mem).split("|") if x.strip()]
        if options:
            lead = re.match(r"\s*(yes|no)\b", str(mem), re.I)          # "Yes. I have flexible availability..." answers a Yes/No control with its first word
            o = (pick_option(options, lead.group(1)) if lead else None) or next((c for a in alts if (c := pick_option(options, a))), None) or fuzzy_option(options, alts)
            if o:
                return Answer(o, "memory")
        elif ftype == "checkbox":
            return Answer(str(mem).lower() in ("true", "yes", "checked", "1"), "memory")
        else:
            return Answer(str(mem), "memory", alts=(str(mem),) if ftype == "combobox" else ())
    if options and (not label or label in [o.lower() for o in options]):
        label = " ".join(o.lower() for o in options)        # no question text found: classify by its choices
    text = f"{label} {name}".strip()

    R = _profile.rule_facts()
    st = R["standing"]                                      # standing answers the owner gave once (profile.yml standing_answers); missing = held

    def choose(want: str | None, rule: str) -> Answer | None:
        if want is None:
            return None                                     # the profile does not state this fact: hold, never guess
        if ftype in ("select", "radio", "combobox") and options:
            o = pick_option(options, want)
            return Answer(o, rule) if o else None
        return Answer(want, rule)

    # --- marketing / SMS / recruiting-email opt-ins asked as yes-no questions: always decline ---------
    if ftype in ("radio", "select", "combobox") and options and re.search(
            r"marketing|\bsms\b|text message|receive (updates|communications|emails?|messages?|texts?)|"
            r"recruitment communications|communications from (us|our)|job alerts?|talent (community|network)|newsletter|"
            r"updated my preference|opt[- ]?(in|out)|preference", text):
        o = next((x for x in options if x.strip().lower().startswith("no")), None)
        return Answer(o, "no-marketing") if o else choose("No", "no-marketing")
    # --- questions with a safe fixed answer ----------------------------------------------------------
    if re.search(r"(do you )?(require|need) (relocation|relocation (assistance|support|package))|relocation (assistance|support) (required|needed)", text):
        return choose(st.get("relocation_assistance_needed"), "relocation")
    if options and st.get("entry_level") == "Yes" and re.search(r"designed for (new )?(grad|college|early|entry)|new graduates? (or|and)|early[- ]career (role|position)|this (role|position) is (for|open to) (new|recent)", text):
        o = next((x for x in options if re.search(r"^(yes|i (understand|confirm|acknowledge|agree)|confirm|understood|acknowledge)", x.strip(), re.I)
                  and not CONSENT_WORDS.search(x)), None)            # a role-fit confirmation is a fact (they are entry-level); a privacy/terms agreement is not
        if o:
            return Answer(o, "entry-level-confirm")
        o = next((x for x in options if re.search(r"^\s*(0\b|zero|none|no (prior|professional)|less than (1|one)|0\s*[-\u2013]\s*1|under (1|one))", x, re.I)), None)
        if o and p.get("years_experience") == "0":            # verified: no professional full-time experience (years_experience = 0)
            return Answer(o, "entry-level-experience")
    if re.search(r"when (would|could|can|will) you (be able to |be available to |like to )?start|(accept|receive|offer(?:ed)?).{0,80}\bstart|"
                 r"how soon.{0,30}start|notice period|(earliest|available).{0,20}start", text):
        if not p.get("start_date"):
            return None
        if ftype in ("select", "radio", "combobox") and options and not pick_option(options, p["start_date"]):
            o = _start_band(options, p)                        # "within two weeks / more than 60 days of accepting": pick the band their real start date falls in
            return Answer(o, "start-date-band") if o else None
        return choose(p["start_date"], "start-date")

    if ftype in ("select", "radio", "combobox") and len(options) == 1 and consent_authorized(field, p) and \
            re.search(r"^(i (acknowledge|agree|consent|accept|have read|understand)|yes|agree|accept)\b|acknowledge receipt", options[0].strip(), re.I) and \
            re.search(r"privacy|notice|terms|policy|acknowledg|consent|agree", text):
        return Answer(options[0], "consent")                   # a one-choice acknowledgement (e.g. "I acknowledge receipt of the Applicant Privacy Notice.")

    # --- consent boxes -------------------------------------------------------
    if ftype == "checkbox":
        if re.search(r"sms|text message|marketing|newsletter|promotion|talent (community|network)|future (opportunit|job)|"
                     r"receive (updates|communications)", text):
            return Answer(False, "no-marketing")
        if consent_authorized(field, p) and re.search(
                r"(agree|acknowledge|consent|certify|confirm|understand|read).{0,100}(privacy|terms|true|accurate|"
                r"correct|information|policy|application|notice)", text):
            return Answer(True, "consent")
        if consent_authorized(field, p) and field.get("required") and re.fullmatch(r"\W*(i agree|i accept|i acknowledge|i understand|agree|accept)\W*", label.strip()):
            return Answer(True, "consent")                     # a bare required "I agree" box
        return None

    # --- EEO / demographic: always decline to self-identify -------------------
    if re.search(r"pronoun", text):
        d = _decline(options)
        if d:
            return Answer(d, "eeo-decline")
        if ftype in ("text", "textarea"):
            return Answer("Prefer not to say", "eeo-decline")        # never guess someone's pronouns
        if ftype == "combobox":
            return Answer("I prefer not to say", "eeo-decline", alts=("prefer not", "not to say", "decline"))
        return Answer("", "skip") if not field.get("required") else None
    if re.search(r"non-?compete|non-?disclosure|restrictive covenant|bound by any (agreement|contract)", text):
        return choose(st.get("non_compete"), "no-restrictions")
    if re.search(r"gender|race|ethnic|hispanic|latino|latinx|veteran|military|armed forces|disabilit|chronic condition|sexual orientation|"
                 r"transgender|protected class|lgbt|demographic|\bsex\b|\bfemale\b|\bmale\b|african american|\basian\b|pacific islander|"
                 r"native american|american indian|impairment", text):
        return _eeo(text, options, ftype, field, p)

    # --- employment history with the company, preferred language, years-of-experience bands ------------------------------------
    if options and ftype in ("select", "radio", "combobox") and re.search(r"(ever|previously|currently|formerly).{0,50}(employed|worked|contracted|engaged).{0,70}(by|for|at|with)", text):
        if p.get("previously_employed_here") != "No":
            return None
        o = next((x for x in options if _NEVER.search(x)), None)
        return Answer(o, "prior-employee") if o else None        # "I have never been employed by X..." style choices
    if re.search(r"preferred (programming |coding )?language|(programming|coding) language.{0,40}(prefer|interview|primary|most comfortable)|primary (programming |coding) language", text):
        if not p.get("preferred_language"):
            return None
        if options:
            o = pick_option(options, p["preferred_language"])
            return Answer(o, "preferred-language") if o else None
        return Answer(p["preferred_language"], "preferred-language")
    if options and ftype in ("select", "radio", "combobox") and re.search(r"years of (professional |work |relevant |industry )?experience|how many years.{0,40}experience", text) \
            and p.get("years_experience") == "0":
        o = next((x for x in options if _ZERO_BAND.search(x)), None)
        if o:
            return Answer(o, "years-exp-band")                   # verified: no professional full-time experience

    if re.search(r"(country|place|city|state|town) of birth|born in|birth ?place|where (were|are) you born", text):
        return None                                              # not a verified fact: never answered with where they live now

    # --- country of citizenship / nationality: a verified fact (profile.yml), answered only when the question asks WHICH country -----------
    if re.search(r"(country|countries|region|nation)\b.{0,60}(citizen|nationality)|(citizen|nationality).{0,40}(country|countries|region)|"
                 r"^\s*(country of )?(citizenship|nationality)\s*\*?\s*$|which country.{0,40}citizen|citizen of (which|what) (country|nation)|"
                 r"what is your nationality|your nationality", text) \
            and not re.search(r"\b(not (included|in)|any country|u\.?s\.? citizen|permanent resident|green card|status)\b", text):
        home = p.get("citizenship_country")
        if not home:
            return None                                          # not stated in the profile: held for the owner
        if options and ftype in ("select", "radio", "combobox"):
            o = next((x for x in options if x.strip().lower() == home.lower() or re.match(rf"^{re.escape(home)}\b", x.strip(), re.I)), None)
            return Answer(o, "citizenship-country") if o else None          # an exact choice (India), never a look-alike such as 'British Indian Ocean Territory'
        return Answer(home, "citizenship-country", alts=(home,))

    # --- sponsorship and work authorization: the exact wording decides (eligibility.py); anything ambiguous goes to the owner -----
    kind = eligibility.classify(text, options)
    if kind in ("sponsorship", "sponsorship-future"):
        return choose(p["requires_sponsorship"], "sponsorship")
    if kind == "auth-without-sponsorship":
        rs = p.get("requires_sponsorship")
        return choose({"Yes": "No", "No": "Yes"}.get(rs), "auth-without-sponsorship")      # unknown sponsorship need: held, never 'Yes'
    # the owner's statements in profile.yml work_authorization; each one missing holds the question
    if kind == "ead":
        return choose(R["has_ead"], "no-ead")                   # holds an EAD?
    if kind == "cpt-opt":
        return choose(R["cpt_opt_authorized"], "no-cpt-opt")    # CPT or OPT authorized now? planned OPT is not approved OPT
    if kind == "sponsorship-now-only":
        return choose(R["sponsorship_needed_now"], "sponsorship-now")
    if kind == "opt-eligible":
        return choose(R["opt_eligible_to_apply"], "opt-eligible")
    if kind == "applied-cpt-opt":
        return choose(R["cpt_opt_applied"], "not-applied-cpt-opt")
    if kind == "future-authorization":
        return choose(R["authorized_at_future_start"], "future-authorization")
    if kind in ("current-authorization", "country-seeking"):
        return None                                             # never auto-answered: present-tense authorization, start-date eligibility and intended work country go to the owner
    if re.search(r"citizen of any country|not included in the following|countr(y|ies) of citizenship", text):
        return None                                           # depends on a country list they have not supplied: hold
    if re.search(r"u\.?s\.? person|export (control|compliance|administration)|\bitar\b", text):
        return choose(p["us_person"], "us-person")
    if re.search(r"security clearance|clearance (eligib|level|status)|active clearance|clearance\(s\)", text):
        return choose(p["clearance"], "clearance")
    if re.search(r"(u\.?s\.?|united states|american) citizen|citizen of the (u|united)|permanent resident|green card|protected individual|"
                 r"lawful permanent", text):
        return choose(p["us_citizen"], "citizenship")
    if re.search(r"citizenship|nationality|visa status|immigration status|type of visa|work status", text):
        if ftype in ("text", "textarea") or not options:
            return Answer(p["citizenship_text"], "visa-status", alts=R["visa_status_alts"]) if p.get("citizenship_text") else None
        o = next((x for rx in R["visa_status_options"] for x in options if re.search(rx, x, re.I)), None)
        return Answer(o, "visa-status") if o else None

    # --- where the applicant lives (profile.yml location.home_area_patterns) -------------------------------
    if re.search(r"(do you|are you|currently).{0,25}(live|reside|located|based|living)", text) and \
            not re.search(r"relocat|willing|open to|^\s*(which|what|where)\b", text):
        if not R["home_area_patterns"]:
            return None
        home = re.search("|".join(R["home_area_patterns"]), text)
        return choose("Yes" if home else "No", "lives-where")

    # --- questions about THIS job / accommodations / prior employment -----------
    if re.search(r"what (full[- ]time )?(job|position|role|title)s?\b.{0,30}(applying|interested)|"
                 r"(position|role|job)s? (are )?you('re| are) applying (for|to)|which (position|role|job)", text) and p.get("_job_title"):
        return Answer(p["_job_title"], "job-title")
    if re.search(r"with or without (a )?(reasonable )?accommodation|perform the essential functions", text):
        return choose(st.get("essential_functions"), "essential-functions")
    if re.search(r"(previously|ever|before|already)\b.{0,25}\bappl(ied|y)|have you applied (to|with|at) (us|this)|prior application", text) and \
            not re.search(r"\b(opt|cpt|visa|sponsor\w*|h-?1b|ead|green card|permit|grant|scholarship|loan|asylum)\b", text):
        from . import dedupe
        co = dedupe.norm_company(p.get("_company") or "")
        if not co or p.get("_applied_companies") is None:
            return None                                          # which company this is, or what was applied to before, is not known: never guess
        return choose("Yes" if co in set(p["_applied_companies"]) else "No", "prior-application-records")      # answered from JobAI's own records only
    if re.search(r"ever (worked|been employed|been an employee|interned)|previously (worked|employed)", text):
        return choose(p.get("previously_employed_here"), "prior-employee")
    if re.search(r"\bknow (anyone|anybody|someone|somebody|any (current )?employees?)\b.{0,40}\b(work|employ)", text) and \
            not re.search(r"family|relative|related to", text):
        if ftype not in ("select", "radio", "combobox") or not options:
            return None                                          # a text box ('who do you know?') is the owner's to write
        from . import dedupe
        co = dedupe.norm_company(p.get("_company") or "")
        nobody = {dedupe.norm_company(c) for c in (st.get("knows_nobody_at") or []) if c}
        return choose("No", "knows-nobody-at-company") if co and co in nobody else None    # owner answers per company (2026-11-28): never generalized
    if re.search(r"family member|relative|related to (an? )?(employee|anyone)|friend.{0,20}employ", text) and \
            re.search(r"employ|work", text):
        return choose(st.get("relative_employee"), "no-relative-employee")
    if re.search(r"referr?ed by|employee referral|referral (name|source)", text) and field.get("type") in ("text", "textarea"):
        return None if field.get("required") else Answer("", "no-referral")
    if re.search(r"(willing|able|comfortable|open) to (commute|relocate|work (on-?site|in[- ]office|from))|"
                 r"commute to|work on-?site|(be|working|come|being) (in|into) (the|an|our) office|in[- ]office (requirement|\d)|"
                 r"days (a|per) week (in|on)|reliable transportation", text):
        return choose(st.get("willing_to_commute_or_work_onsite"), "commute-relocate")
    if re.search(r"(on-?site|in[- ]office|in[- ]person|in the office|at the office|\boffice\b).{0,40}\b(5|five)[- ]days?\b|\b(5|five)[- ]days?\b.{0,40}(on-?site|in[- ]office|in[- ]person|in the office|\boffice\b)|"
                 r"\bwork (fully )?in[- ]person\b|\bfully on-?site\b|monday (to|through|-) friday.{0,30}(office|on-?site|in[- ]person)", text) \
            and not re.search(r"relocat|commut\w* (allowance|stipend|reimburs)|remote", text):
        return choose(st.get("onsite_five_days"), "onsite-five-days")      # owner's standing answer on five-day onsite attendance

    # --- facts the owner supplied -----------------------------------------------
    if re.search(r"\b(gpa|grade point)\b", text):
        if re.search(r"doctor|ph\.?d|graduate|master|postgrad", text) and not re.search(r"undergrad", text):
            return choose("N/A", "gpa-not-applicable")
        if not p.get("gpa"):
            return None
        if options:
            o = pick_band(options, float(p["gpa"]))
            return Answer(o, "gpa") if o else None
        return Answer(p["gpa"], "gpa")
    if SALARY_Q.search(text) and SALARY_NOT_EXPECTATION.search(text):
        return None                                     # current, past or deferred pay is a fact about them, not an expectation: held, never 'Negotiable' or a figure
    if SALARY_Q.search(text):
        return salary_answer(text, field, p)
    if st.get("travel") == "any" and (t_ans := travel_answer(text, field)) is not None:
        return t_ans
    if re.search(r"how many years|years? of|yrs? of|\byears?\b.{0,20}experience|experience.{0,25}\byears?\b", text) and \
            re.search(r"experience|work(ed)? with|using|proficien|hands-on|\byears?\b", text):
        pro = bool(re.search(r"professional|industry|commercial|full[- ]time|work experience|employment", text))
        sk = find_skill(text)
        if sk or (pro and not re.search(r"software|engineering|programming|development|overall|total|any", text)):
            if pro and not str(p.get("years_experience") or "").isdigit():
                return None                                      # professional years not stated in the profile: held
            yrs = int(p["years_experience"]) if pro else skill_years(sk) if sk else 0
            if options:
                o = pick_band(options, float(yrs))
                return Answer(o, "skill-years") if o else None
            return Answer(str(yrs), "skill-years")
    if find_skill(label.strip()) == SKILL_ALIAS.get(label.strip(), label.strip()) and options and any("year" in o.lower() for o in options):
        o = pick_band(options, float(skill_years(find_skill(label.strip()))))          # a skill row in a proficiency matrix
        return Answer(o, "skill-years") if o else None
    if re.search(r"\b(zip|postal)\b", text):
        return choose(p["zip"], "zip")
    if re.search(r"\bcounty\b", text):
        return choose(p["county"], "county")
    if re.search(r"have you (added|entered|included|provided).{0,50}(full )?(legal )?name|including all middle names|full legal name and surname", text):
        return choose(st.get("legal_name_complete"), "legal-name-confirm")
    if re.search(r"middle initial", text):
        return choose(p["middle_initial"], "middle-initial")
    if re.search(r"middle name", text):
        return choose(p["middle_name"], "middle-name")
    if re.search(r"(full )?legal name|name as (it )?appears", text) and not re.search(r"first|last|sur|given|family", text):
        return choose(p["legal_name"], "legal-name")
    dm = re.search(r"\b(start|begin|from|end|to|finish|graduation|completion)\b.{0,20}\b(month|year)\b|\b(month|year)\b.{0,12}\b(start|end)\b", text)
    if dm:
        which = "end" if re.search(r"\b(end|to|finish|graduation|completion)\b", text) else "start"
        part = "month" if "month" in text else "year"
        ctx = f"{field.get('sec', '')} {text}".lower()
        job = re.search(r"experience|employ|work history|position|job", ctx) and not re.search(r"educat|school|degree|universit|college", ctx)
        if job:
            ym = R["job_start"] if which == "start" else None                  # current job: no end date
            if which == "start" and ym is None:
                return None
        else:
            ym = p.get("edu_start") if which == "start" else p.get("edu_end")
            if ym is None:
                return None
        if ym:
            y, mo = ym
            if part == "month":
                name = MONTHS[mo - 1]
                return choose(name, "date-part") if options else Answer(name, "date-part", alts=(name, f"{mo:02d}", str(mo), name[:3]))
            return choose(str(y), "date-part") if options else Answer(str(y), "date-part")
    if re.search(r"graduat", text) and re.search(r"20\d\d|summer|fall|spring|winter|december|may\b", text):
        gy, gm = p.get("grad_year"), (p.get("edu_end") or (None, None))[1]
        if not gy or not gm:
            return None
        yrs = re.findall(r"20\d\d", text)
        no_season = re.search(_OTHER_TERMS[_term(gm)], text)
        yes = (gy in yrs or not yrs) and not no_season
        if yrs and gy not in yrs:
            yes = False
        return choose("Yes" if yes else "No", "graduation-term")
    ws = which_school(text, p.get("school"), R["school_aliases"], R.get("school_short"), R["school_patterns"])
    if ws == HOLD:
        return None                                         # it names a school this profile cannot tell apart from their own: held
    if ws:
        return choose(ws, "which-school")
    if re.search(r"(attending|enrolled|student|graduate).{0,30}(of|at)\s+(the )?(university|college|institute)", text):
        if not R["school_patterns"]:
            return None
        return choose("Yes" if re.search("|".join(R["school_patterns"]), text) else "No", "which-school")
    if re.search(r"(any|current|pending|competing|other) offers?|offer deadline|decision timeline|upcoming offer", text):
        return choose(p["has_offers"], "offers")
    if re.search(r"\bfinra\b|series (7|63|65|66)|securities licen", text):
        return choose(p["finra"], "finra")
    if re.search(r"(interested|willing|open|happy|comfortable).{0,25}(working|work|being).{0,25}(out of|in|at|from)?.{0,20}(hq|headquarters|office|location|on-?site|hybrid|remote)", text):
        return choose(st.get("open_to_work_location"), "work-location")

    # --- contact & links -------------------------------------------------------
    rules: list[tuple[str, str, str]] = [
        (r"how did you (first )?(hear|find|learn|come)|where did you (first )?(hear|find|learn)|how you (heard|found)", "how_heard", "how-heard"),
        (r"first name|given name|\bfname\b", "first_name", "first-name"),
        (r"last name|surname|family name|\blname\b", "last_name", "last-name"),
        (r"preferred (first )?name", "first_name", "preferred-name"),
        (r"full name|^name\b|your name|legal name", "full_name", "full-name"),
        (r"e-?mail", "email", "email"),
        (r"(phone|mobile|dial(ing)?|calling) ?(country )?code|country (calling |dial(ing)? )?code", "phone_country_code", "phone-country-code"),
        (r"phone|mobile|telephone|cell", "phone", "phone"),
        (r"linkedin", "linkedin", "linkedin"),
        (r"github", "github", "github"),
        (r"leetcode", "leetcode", "leetcode"),
        (r"other (links?|websites?|urls?)|additional (links?|websites?|urls?)|^links?\b|your links", "website", "portfolio-link"),
        (r"portfolio|website|personal (site|url|page)|\burl\b|blog", "website", "website"),
        (r"current (company|employer)|present employer|employer name|company name|name of (your )?(company|employer)", "current_company", "company"),
        (r"current (job )?title|job title", "current_title", "title"),
        (r"school|university|college|institution", "school", "school"),
        (r"degree", "degree", "degree"),
        (r"major|field of study|discipline", "major", "major"),
        (r"graduat\w* (date|year|month)|expected graduation|date of graduation", "grad_date", "grad-date"),
        (r"\bcity\b", "city", "city"),
        (r"\bstate\b|province", "state", "state"),
        (r"country", "country", "country"),
        (r"location|where are you (based|located)|current location|address", "location", "location"),
        (r"years of (professional |work |relevant |industry )?experience|years.{0,15}(of )?experience", "years_experience", "years-exp"),
        (r"relocat", "willing_to_relocate", "relocate"),
        (r"remote|hybrid|on-?site|in[- ]office", "open_to_remote", "work-mode"),
        (r"18 years|over 18|at least 18|legal age", "is_18_or_older", "age"),
        (r"previously (worked|employed)|former employee|worked (for|at) .{0,40}before", "previously_employed_here", "prior-employee"),
        (r"start date|available to start|earliest.{0,20}start|when can you start", "start_date", "start-date"),
        (r"salary|compensation|pay expectation", "salary_expectation", "salary"),
        (r"how did you (first )?(hear|find|learn|come)|source of application|where did you (first )?(hear|find|learn)|how you (heard|found)", "how_heard", "how-heard"),
    ]
    if ftype in ("text", "textarea") and not options and re.search(r"twitter|instagram|facebook|tiktok|dribbble|behance|\bx\.com", text):
        return None                                         # social accounts they do not use: leave blank, never paste another link
    for rx, key, rule in rules:
        if re.search(rx, text):
            val = p.get(key)
            if val is None or val == "":
                return None                                      # the profile does not state it: held
            if key == "years_experience" and options and ftype in ("select", "radio", "combobox"):
                return None                                      # a band was not found above; a substring match would pick '10+' for '0'
            if options and ftype in ("select", "radio", "combobox") and key in ("degree", "school", "major"):
                alts = {"degree": R["degree_aliases"], "school": R["school_aliases"], "major": R["major_aliases"]}[key]
                if key == "school":
                    o = pick_school(options, val, alts, R.get("school_short"))       # never a sibling school that merely contains a short alias
                elif key == "major":                                   # a short alias ('Computer') once picked 'Computer Graphics' for Computer Science:
                    norm = lambda x: " ".join(str(x or "").lower().split())         # noqa: E731 - exact on the major or an alias, else every
                    o = next((c for a in (val, *alts) for c in options if norm(c) == norm(a)), None) or fuzzy_option(options, [val])   # distinctive word of the major
                else:
                    o = next((c for a in (val, *alts) if (c := pick_option(options, a))), None) or fuzzy_option(options, [val, *alts])
                return Answer(o, rule) if o else None            # the choices are known: answer with one of THEM, or nothing
            if key == "degree":
                return Answer(val, rule, alts=R["degree_aliases"])
            if key == "school":
                return Answer(val, rule, alts=R["school_aliases"])
            if key == "major":
                return Answer(val, rule, alts=R["major_aliases"])
            if key == "city":
                return Answer(val, rule, alts=R["city_alts"])
            if key == "state" and ftype == "combobox":
                return Answer(p["state_name"], rule, alts=R["state_alts"]) if p.get("state_name") else None
            if key == "state" and ftype in ("select", "combobox"):
                o = next((c for w in (p.get("state_name"), p.get("state")) if w and (c := pick_option(options, w))), None)
                return Answer(o, rule) if o else None
            if key == "phone" and re.search(r"digits|numeric|\bnumber only", text):
                val = p.get("phone_digits")
                if not val:
                    return None
            if key == "phone_country_code" and options:
                cands = [o for o in options if val in re.findall(r"\+\d{1,4}\b", o)]
                if len(cands) > 1:                               # +1 is shared (Canada, United States, ...): only the profile's own country decides
                    o = pick_option(cands, p["country"]) if p.get("country") else None
                    return Answer(o, rule) if o else None
                return Answer(cands[0], rule) if cands else None
            if key in ("how_heard",):
                if options:
                    o = next((x for x in options if re.search(re.escape(val), x, re.I)), None) or \
                        next((x for x in options if re.search(r"job board|online|website|internet|other", x, re.I)), None)
                    return Answer(o, rule) if o else None
                return Answer(val, rule, alts=(val, "Job Board", "Online", "Internet", "Website", "Other"))
            if key in ("relocate",) or isinstance(val, str) and val in ("Yes", "No"):
                return choose(val, rule)
            return choose(val, rule) if options else Answer(val, rule)

    return None   # unknown: caller decides (optional -> skip, required -> hold)
