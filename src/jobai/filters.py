"""Eligibility and match scoring for the applicant in profile.yml.

The applicant's own values come from profile.yml: `skills` (MY_SKILLS, the skills match scoring counts as theirs) and
preferences.graduating_class (OLD_CLASS, postings aimed at an earlier graduating class). Without them there is no skill-based boost
(every recognised skill counts as missing) and no graduating-class filter. The eligibility blocks below are not personal settings."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import profile as _profile

# Hard blocks unless the applicant's profile says they meet them (citizenship, clearance, ITAR / U.S. person, green card).
BLOCK = [
    r"u\.?s\.? citizens?(hip)?\s*(only|required)",
    r"must be a u\.?s\.? citizen",
    r"(requires?|require)\s+u\.?s\.? citizenship",
    r"security clearance",
    r"\b(secret|top secret|ts/sci)\b.{0,20}clearance",
    r"\bitar\b",
    r"green card (holders? )?only",
    r"permanent residents? only",
    r"\bu\.?s\.? persons?\b",
    r"export (control|administration)[^.]{0,80}(citizen|permanent resident|u\.?s\.? person)",
    r"top secret|ts/sci|polygraph",
    r"\bu\.?s\.?a?\.?\s+citizenship\s+(is\s+|will be\s+)?(required|needed|mandatory|necessary)",
    r"\b(united states|american)\s+citizenship\s+(is\s+)?(required|needed|mandatory)",
    r"\b(must|need to|have to|should)\s+be\s+(a\s+|an\s+)?(u\.?s\.?a?\.?|united states|american)\s+citizens?",
    r"\b(u\.?s\.?a?\.?|united states)\s+citizens?\s+(or|and|/)\s+(lawful\s+)?(permanent\s+residents?|green\s*card|nationals?)",
    r"\bonly\s+(candidates\s+who\s+are\s+|applicants\s+who\s+are\s+)?(u\.?s\.?a?\.?|united states)\s+citizens?",
    r"\bpublic trust\b",
]
# A block phrase is not a requirement when it is negated ("no security clearance is required") or only a preference ("clearance a plus").
NEGATED_BEFORE = re.compile(r"\b(no|not|without|neither|nor|never|n't|zero)\b[^.\n]{0,25}$", re.I)
NEGATED_AFTER = re.compile(r"^[^.\n]{0,25}\bnot\s+(required|needed|necessary)\b", re.I)
SOFT_NEAR = re.compile(r"\b(prefer\w*|a plus|desirable|bonus|nice to have|ideal\w*|helpful|advantage)\b", re.I)
# Defense / government contractors: excluded outright (roles need citizenship or clearance).
DEFENSE = re.compile(r"\b(anduril|shield ai|palantir|lockheed|northrop|raytheon|rtx|general dynamics|l3harris|bae systems|"
                     r"leidos|booz allen|saic|caci|peraton|mantech|general atomics|sierra nevada|huntington ingalls|"
                     r"parsons|draper|mitre|aerovironment|kratos|saronic|epirus|castelion|hadrian|firestorm|skydio defense)\b", re.I)
# "No sponsorship" is a block for full-time (needs OPT then H-1B), a caution for
# internships (CPT does not need sponsorship).
NO_SPONSOR = [
    r"(will|do|does|would|can|could)\s*(not|n't)\s+(provide|offer|sponsor|support)[^.]{0,50}(visa|sponsorship|h-?1b|immigration|work permit|work authori[sz]ation)",
    r"\bwon't\s+(provide|offer|sponsor|support)[^.]{0,50}(visa|sponsorship|h-?1b|immigration)",
    r"\bno (visa |h-?1b |immigration |employer |company |work )?(visa )?sponsorship\b",
    r"(not|un)\s*able to (provide |offer |support )?(visa |h-?1b |immigration |employment |work )*(sponsor\w*)",
    r"not (be )?(currently )?eligible for (visa |h-?1b |employer |employment |immigration )*sponsorship",
    r"without\s+(requiring\s+|the need (for|of)\s+)?((current or future|now or in the future|employer|company|visa|immigration|any|work)\s+)*sponsorship",
    r"sponsorship (is )?(currently )?not (available|offered|provided)",
    r"\b(must|will|should|shall|do|does|can)\s*not\s+(now\s+or\s+(in\s+the\s+future|later)\s+)?(require|need)\b[^.]{0,30}sponsorship",
]
# Wording that may or may not rule the applicant out: the job waits for the owner instead of being applied to or discarded.
REVIEW = [
    (r"authori[sz]ed to work[^.\n]{0,80}\b(permanent(ly)?|indefinite(ly)?|ongoing|long[- ]term|without (any )?(restriction|limitation)s?)\b",
     "asks for permanent or unrestricted work authorization"),
    (r"\b(must|need to) (have|hold|possess)\b[^.\n]{0,30}\b(unrestricted|permanent)\b[^.\n]{0,20}(authori[sz]ation|right to work|work permit)",
     "asks for unrestricted work authorization"),
]


def old_class_pattern(year: int | None) -> tuple[str, str] | None:
    """(regex for a posting aimed at a graduating class before `year`, regex for `year` or the next one, which cancels it). None = no filter.
    "class of <year>" counts for the 17 years before it; the other wordings ("2026 new grads", "graduating in 2026", "May 2026 grad") for 7."""
    if not year:
        return None
    alt = lambda lo: "(?:" + "|".join(str(y) for y in range(year - 1, year - lo - 1, -1)) + ")"      # noqa: E731
    wide, near = alt(17), alt(7)
    return (rf"class of {wide}\b|\b{near}\s+(?:new\s+)?grad(?:uate)?s?\b|graduat\w+\s+(?:in|by|before|between)\s+\w*\s*{near}\b|"
            rf"\b(?:dec(?:ember)?|may|june?|spring|summer|fall|winter)\s+{near}\s+grad\w*", rf"\b(?:{year}|{year + 1})\b")


GRADUATING_CLASS = _profile.graduating_class()                   # profile.yml preferences.graduating_class (None = no graduating-class filter)
_OLD = old_class_pattern(GRADUATING_CLASS)
OLD_CLASS, CURRENT_CLASS = _OLD if _OLD else (None, None)
# Positive sponsorship evidence in the posting text. "will not provide" must NOT match.
SPONSORS = [
    r"\b(will|can|may|do|does)\s+(provide|offer|support)\s+(visa\s+|h-?1b\s+|immigration\s+)?sponsorship",
    r"(visa|h-?1b|immigration) sponsorship (is )?(available|provided|offered|supported)",
    r"\bwe (do )?sponsor\b",
    r"\b(provide|provides|offer|offers|support|supports)\s+(visa\s+|h-?1b\s+|immigration\s+)?sponsorship",
    r"sponsorship (is )?(available|provided|offered)",
    r"\bopen to (candidates )?(requiring|needing|who require) (visa )?sponsorship",
]
SENIOR_TITLE = r"\b(senior|sr\.?|staff|principal|lead|manager|director|head of|architect|vp|distinguished|fellow)\b"
LEVEL_NUMERAL = r"\b(engineer|developer|scientist|analyst)\s+(ii|iii|iv|v|2|3|4)\b"


@dataclass
class Eligibility:
    ok: bool = True
    reasons: list[str] = field(default_factory=list)   # why not ok
    cautions: list[str] = field(default_factory=list)
    sponsorship: str = "silent"                         # explicit | silent | denied
    state: str = "eligible"                             # eligible | ineligible | needs_review (reasons then say what to clarify); ok is False unless eligible


def _any(patterns: list[str], text: str) -> str | None:
    for p in patterns:
        m = re.search(p, text, re.I)
        if m:
            return m.group(0)
    return None


_CLEARANCE_KIND = re.compile(r"clearance|polygraph|public trust|top secret|ts/sci", re.I)
_US_PERSON_KIND = re.compile(r"\bitar\b|u\.?s\.? persons?|export (control|administration)", re.I)


def block_kind(phrase: str) -> str:
    """Which applicant fact a block phrase asks for: "clearance", "us_person" (ITAR / export control) or "us_citizen"."""
    return "clearance" if _CLEARANCE_KIND.search(phrase) else "us_person" if _US_PERSON_KIND.search(phrase) else "us_citizen"


def _block_hit(text: str, needs: dict | None = None) -> tuple[str, str] | None:
    """First citizenship / clearance phrase that really is a requirement: ("hard", phrase), or ("soft", phrase) when it is only preferred.
    A negated phrase ("no security clearance is required") is not a requirement at all. With `needs` (profile.eligibility_needs), a phrase
    the applicant's own profile already satisfies (a citizen and "U.S. citizens only") is not a block either."""
    soft = None
    for p in BLOCK:
        for m in re.finditer(p, text, re.I):
            before, after = text[max(0, m.start() - 40):m.start()], text[m.end():m.end() + 40]
            if NEGATED_BEFORE.search(before) or NEGATED_AFTER.search(after):
                continue
            if needs and needs.get(block_kind(m.group(0))):
                continue
            if SOFT_NEAR.search(before[-30:] + " " + after[:30]):
                soft = soft or ("soft", m.group(0))
                continue
            return "hard", m.group(0)
    return soft


_WORD_NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}
_NUM = r"(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten)"
_YEARS = [rf"\b{_NUM}\s*(?:\(\d+\)\s*)?\+?\s*(?:-\s*\d+\s*)?(?:or more\s+)?(?:years?|yrs?)\b[^.\n]{{0,60}}(?:experience|exp)",
          rf"\bexperience\W[^.\n]{{0,25}}?\b{_NUM}\s*\+?\s*(?:years?|yrs?)\b",             # "Experience: 3+ years"
          rf"\b(?:minimum|at least|min\.?)\s+(?:of\s+)?{_NUM}\s*\+?\s*(?:years?|yrs?)\b"]


def years_required(text: str) -> int:
    """The largest minimum number of years of experience the posting states (0 when none)."""
    best = 0
    for rx in _YEARS:
        for m in re.finditer(rx, text, re.I):
            g = m.group(1).lower()
            best = max(best, _WORD_NUM.get(g) or int(g))
    return best


def graduate_degree_required(text: str) -> bool:
    """A Master's or PhD stated as required, unless the same sentence also accepts a bachelor's / equivalent or only prefers the higher degree."""
    for seg in re.split(r"[.\n;]", text):
        if re.search(r"(ph\.?d\.?|master'?s)\b", seg, re.I) and re.search(r"\b(requir\w*|must|mandatory)\b", seg, re.I) \
                and not re.search(r"bachelor|\bb\.?[sa]\.?\b|or equivalent|or higher|or related experience|prefer", seg, re.I):
            return True
    return False


NON_US = re.compile(r"\b(uk|u\.k\.|united kingdom|emea|apac|latam|europe|canada|india|germany|france|ireland|london|berlin|munich|paris|dublin|"
                    r"amsterdam|zurich|singapore|australia|sydney|toronto|vancouver|bangalore|bengaluru|hyderabad|pune|mumbai|tokyo|israel|"
                    r"tel aviv|brazil|mexico)\b", re.I)
US_MARK = re.compile(r"united states|\busa?\b|\bu\.s\.|,\s*(?:A[LKZR]|C[AOT]|DE|FL|GA|HI|I[DLNA]|K[SY]|LA|M[EDAINSOT]|N[EVHJMYCD]|O[HKR]|PA|RI|S[CD]|T[NX]|UT|V[AT]|W[AVIY]|DC)\b")


def outside_us(title: str, location: str = "") -> str | None:
    """The place that puts the role outside the United States, when the title or location names one and nothing names the US."""
    for where in (location or "", title or ""):
        m = NON_US.search(where)
        if m and not US_MARK.search(f"{title} {location}"):
            return m.group(0)
    return None


def check_eligibility(title: str, description: str, job_type: str, sponsorship_hint: str = "", company: str = "", location: str = "",
                      needs: dict | None = None) -> Eligibility:
    """Entry-level, full-time roles the applicant can legally take.

    Internships are excluded outright. "No sponsorship" blocks only an applicant who needs sponsorship, and citizenship, U.S.-person and
    clearance requirements block only an applicant whose profile does not say they meet them (`needs`, default
    profile.eligibility_needs(): unknown counts as not meeting them). A requirement the applicant meets becomes a caution. Roles that say
    they sponsor are marked `explicit` so the pipeline can rank them first. The verdict is one of three states: `eligible`, `ineligible`
    (reasons say why), or `needs_review` (the wording could go either way: reasons say what to clarify, and the job waits for the owner)."""
    text = f"{title}\n{description}"
    out = Eligibility()
    review: list[str] = []
    needs = needs if needs is not None else _profile.eligibility_needs()
    sponsor_ok = not needs.get("needs_sponsorship", True)            # True only when the profile says no sponsorship is needed, now or later

    if job_type.lower().startswith("intern") or job_type.lower() == "co-op" \
            or re.search(r"\b(intern|internship|co-?op)\b", title, re.I):
        out.ok = False
        out.reasons.append("internship; entry-level full-time only")

    from .employment import REJECT as _REJECT, from_text as _emp_text
    if (emp := _emp_text(title, description)) and emp[0] in _REJECT:
        out.ok = False
        out.reasons.append(f"{emp[0]} role ({emp[1]}); entry-level full-time only")

    if company and DEFENSE.search(company):
        if needs.get("us_citizen"):
            out.cautions.append("defense/government contractor: roles often need a security clearance")
        else:
            out.ok = False; out.sponsorship = "denied"
            out.reasons.append("defense/government contractor")
    if where := outside_us(title, location):
        out.ok = False
        out.reasons.append(f"based outside the United States ('{where}')")
    hint = sponsorship_hint.lower()
    if "does not offer" in hint or "no sponsorship" in hint:
        out.sponsorship = "denied"
        if sponsor_ok:
            out.cautions.append("source says it does not offer sponsorship (your profile says you do not need it)")
        else:
            out.ok = False
            out.reasons.append("source says it does not offer sponsorship")
    elif "citizenship" in hint:
        if needs.get("us_citizen"):
            out.cautions.append("source says U.S. citizenship required (your profile says you meet it)")
        else:
            out.ok = False; out.sponsorship = "denied"
            out.reasons.append("source says U.S. citizenship required")
    elif "offers sponsorship" in hint:
        out.sponsorship = "explicit"

    if hit := _block_hit(text, needs):
        if hit[0] == "hard":
            out.ok = False; out.sponsorship = "denied"
            out.reasons.append(f"blocked: '{hit[1].strip()}'")
        else:
            review.append(f"citizenship or clearance is only preferred: '{hit[1].strip()}'")
    elif _block_hit(text):
        out.cautions.append(f"asks for citizenship, U.S.-person status or a clearance; your profile says you meet it: '{_block_hit(text)[1].strip()}'")
    hit = _any(NO_SPONSOR, text)
    if hit:
        out.sponsorship = "denied"
        if sponsor_ok:
            out.cautions.append(f"no sponsorship (your profile says you do not need it): '{hit.strip()}'")
        else:
            out.ok = False
            out.reasons.append(f"no sponsorship: '{hit.strip()}'")
    elif out.sponsorship == "silent" and _any(SPONSORS, text):
        out.sponsorship = "explicit"
    if not sponsor_ok:                                               # someone who needs no sponsorship already has unrestricted authorization
        for rx, why in REVIEW:
            if m := re.search(rx, text, re.I):
                review.append(f"{why}: '{m.group(0).strip()[:80]}'")

    if re.search(SENIOR_TITLE, title, re.I):
        out.ok = False; out.reasons.append("senior-level title")
    if re.search(LEVEL_NUMERAL, title, re.I):
        out.ok = False; out.reasons.append("level II+ title")
    if (yrs := years_required(text)) >= 3:
        out.ok = False; out.reasons.append(f"requires {yrs}+ years experience")
    if graduate_degree_required(text):
        out.ok = False; out.reasons.append("graduate degree required")
    if OLD_CLASS and re.search(OLD_CLASS, text, re.I) and not re.search(CURRENT_CLASS, text):
        out.ok = False; out.reasons.append(f"targets an earlier graduating class; the applicant is class of {GRADUATING_CLASS}")
    if out.ok and review:                                              # nothing rules the job out, but something needs a human
        out.ok, out.state, out.reasons = False, "needs_review", review
    elif not out.ok:
        out.state = "ineligible"
    return out


# --- match scoring -------------------------------------------------------

# The skills match scoring recognises in a job description (generic; nobody's own list). Lowercase.
SKILL_VOCABULARY = frozenset({
    # languages
    "c", "c#", "c++", "dart", "go", "golang", "java", "javascript", "kotlin", "php", "python", "ruby", "rust", "scala", "sql",
    "swift", "typescript",
    # web, APIs and frameworks
    ".net", "angular", "api", "apis", "django", "express", "fastapi", "flask", "graphql", "next.js", "node", "node.js",
    "pydantic", "react", "rest", "spring", "streamlit", "vite", "vue", "html", "css",
    # mobile
    "android", "flutter", "ios", "swiftui",
    # data stores and data platforms
    "airflow", "dbt", "dynamodb", "elasticsearch", "hadoop", "kafka", "mongodb", "mysql", "postgres", "postgresql",
    "prisma", "redis", "snowflake", "spark", "sqlite",
    # machine learning and AI
    "agents", "cnn", "embeddings", "faiss", "generative ai", "keras", "langchain", "llm", "llms", "mlops", "multi-agent",
    "numpy", "openai", "opencv", "pandas", "prompt engineering", "pytorch", "rag", "retrieval", "scikit-learn",
    "tensorflow", "vector",
    # cloud, infrastructure and tooling
    "aws", "azure", "ci/cd", "docker", "gcp", "git", "github", "jenkins", "kubernetes", "lambda", "linux", "terraform",
    "unix", "vercel",
    # practices
    "agile", "algorithms", "data structures", "debugging", "microservices", "oop", "testing",
})
MY_SKILLS = _profile.match_skills()                  # profile.yml `skills`, lowercased: the skills the applicant has (empty = no skill boost)
OTHER_SKILLS = set(SKILL_VOCABULARY - MY_SKILLS)     # recognised skills the applicant has not listed
_ALL = MY_SKILLS | OTHER_SKILLS


def _present(skill: str, text: str) -> bool:
    return re.search(rf"(?<![\w+#.]){re.escape(skill)}(?![\w+#]|\.\w)", text, re.I) is not None


_LANGS = r"(?:Python|Java|JavaScript|TypeScript|Rust|C\+\+|C#|Kotlin|Scala|Ruby|PHP|Go|Golang|Node(?:\.js)?|Swift)"
_LIST = r"\s*(?:,|/|&|\band\b|\bor\b)\s*(?:and\s+|or\s+)?"
# Everyday words that are also skills (Go, C, rest, express, react, spark...). Only their technical form counts toward a match score, so
# prose like "go beyond", "the rest of the team" or "express interest" cannot inflate or deflate it. Case matters here.
_EVERYDAY = {"go", "c", "rest", "express", "react", "spark", "swift", "dart", "node", "ruby", "lambda", "vector", "agents", "rag"}
_NEIGHBOUR = "(?i:" + "|".join(re.escape(x) for x in sorted(_ALL - _EVERYDAY, key=len, reverse=True)) + ")"      # any other skill, in any case
_TECHNICAL = {s: re.compile(rx) for s, rx in {
    "go": rf"\bGolang\b|(?<![\w.]){_NEIGHBOUR}{_LIST}Go\b|\bGo{_LIST}{_NEIGHBOUR}(?![\w+#])|\b(?:in|using|written in) Go\b",
    "c": rf"(?<![\w+#.]){_LANGS}{_LIST}C(?![\w+#.])|(?<![\w+#.])C{_LIST}{_LANGS}(?![\w+#])",                    # C counts only beside another language
    "rest": r"\bREST(?:ful)?\b|\brestful\b",
    "express": r"\bExpress(?:\.?js)\b|(?:Node(?:\.js)?|MongoDB|React)" + _LIST + r"Express\b|\bExpress\b" + _LIST + r"(?:Node|MongoDB|React)\b",
    "react": r"\bReact(?:\.?js| Native)?\b(?!\s+(?:to|quickly|fast|swiftly|when|and adapt))",
    "spark": r"\bApache Spark\b|\bPySpark\b|\bSpark" + _LIST + r"(?:Hadoop|Kafka|Hive|Scala|Flink|Airflow|Databricks)\b|\b(?:Hadoop|Kafka|Hive|Scala|Flink|Airflow|Databricks)" + _LIST + r"Spark\b",
    "swift": r"\b(?:iOS|Kotlin|Objective-C|Xcode)\b[^.\n]{0,20}\bSwift\b|\bSwift\b[^.\n]{0,20}\b(?:iOS|Kotlin|Objective-C|Xcode|UIKit)\b|\bin Swift\b|\bSwift (?:developer|programming|language)\b",
    "dart": r"\bDart\b[^.\n]{0,40}\bFlutter\b|\bFlutter\b[^.\n]{0,40}\bDart\b",
    "node": r"\bNodeJS\b|\bNode\b" + _LIST + r"(?:Express|React|TypeScript|JavaScript|MongoDB|npm)\b|\b(?:React|TypeScript|JavaScript|Express|MongoDB)" + _LIST + r"Node\b",
    "ruby": r"\bRuby on Rails\b|\bRuby\b" + _LIST + _LANGS + r"|\b(?:Python|Java|PHP)" + _LIST + r"Ruby\b|\bRuby (?:developer|programming)\b",
    "lambda": r"\bAWS Lambda\b|\blambda functions?\b|\bLambda\b" + _LIST + r"(?:S3|EC2|DynamoDB|SQS|API Gateway)\b",
    "vector": r"\bvector (?:database|db|search|store|embedding|index)s?\b|\bpgvector\b",
    "agents": r"\b(?:AI|LLM|autonomous|multi-?agent|intelligent|software) agents?\b|\bagentic\b|\bagents? (?:framework|workflow)s?\b",
    "rag": r"\bRAG\b",
}.items()}


def _skill_in(skill: str, text: str) -> bool:
    """Is this skill named in the text, as a skill? (Match scoring only; truthfulness checks elsewhere keep the plain, wider `_present`.)"""
    return bool(_TECHNICAL[skill].search(text)) if skill in _TECHNICAL else _present(skill, text)


def score_match(title: str, description: str) -> tuple[int, list[str], list[str]]:
    """Percent of the JD's recognised skills that the applicant lists (MY_SKILLS), minus seniority penalties."""
    text = f"{title}\n{description}"
    found = {s for s in _ALL if _skill_in(s, text)}
    if not found:
        return 0, [], []
    mine = sorted(found & MY_SKILLS)
    missing = sorted(found - MY_SKILLS)
    pct = round(100 * len(mine) / len(found))
    if len(found) < 3:          # too little evidence in the JD to trust a high score
        pct = min(pct, 40)
    if re.search(r"\b([3-9]|1\d)\+?\s*(years|yrs)", text, re.I):
        pct -= 25
    if re.search(r"\b(ph\.?d|master'?s|m\.s\.)\b.{0,30}(required|preferred)?", text, re.I) \
            and re.search(r"(required|must have).{0,40}(ph\.?d|master)", text, re.I):
        pct -= 20
    if re.search(r"\b(senior|staff|principal|lead|manager|director)\b", title, re.I):
        pct -= 40
    return max(0, min(100, pct)), mine, missing


def classify_type(title: str, hint: str = "") -> str:
    t = f"{title} {hint}".lower()
    if re.search(r"\b(intern|internship|co-?op)\b", t):
        return "Intern"
    return "New Grad"
