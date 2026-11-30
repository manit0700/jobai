"""The applicant's fact base for the Answer assistant: every fact has an id, a tier and a source, so an answer can be traced and checked.

Tiers (strongest first):  resume = ref/resume_facts.json | profile = the owner-verified fields in answers.build_profile |
github = public repo metadata (ref/github_repos.json) | prose = the older FACTS paragraph in llm_assist (unverified against the resume).
Only resume and profile facts may supply a number, an employer or a credential in an answer.

retrieve()  picks the few facts that bear on one question.     triage()    decides generate vs escalate before any model call.
validate()  checks a drafted answer against the facts it cites; a failed check means the question is escalated, never filled."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import evidence_store

REF = Path(__file__).resolve().parents[2] / "ref"
TRUSTED = ("resume", "profile")
_WORD = re.compile(r"[a-z0-9+#.]{2,}")
_STOP = set("the a an and or of to for in on at with is are was were be you your do does did have has this that what which how why "
            "please describe tell us about any other if yes no select one all apply it as by from".split())
_NUM = re.compile(r"\d[\d,]*(?:\.\d+)?")


@dataclass
class Fact:
    id: str
    text: str
    tier: str
    source: str
    tags: set[str] = field(default_factory=set)

    @property
    def tokens(self) -> set[str]:
        return {t for t in _WORD.findall((self.text + " " + " ".join(self.tags)).lower()) if t not in _STOP}


def _bullets(prefix: str, obj: dict, label: str, source: str) -> list[Fact]:
    tech = obj.get("technologies") or []
    head = f"{label}" + (f" ({obj.get('displayDates')})" if obj.get("displayDates") else "")
    out = [Fact(f"{prefix}", head + (f". Technologies: {', '.join(tech)}" if tech else ""), "resume", source, {t.lower() for t in tech})]
    for b in obj.get("bullets") or []:
        out.append(Fact(f"{prefix}.{b['id']}", f"{head}: {b['text']}", "resume", source, {t.lower() for t in tech} | {t.lower() for t in b.get("tags", [])}))
    return out


def load_facts(profile: dict | None = None, ref: Path | None = None) -> list[Fact]:
    ref = ref or evidence_store.ref_dir()
    facts: list[Fact] = []
    rf_path = ref / "resume_facts.json"                                       # optional: an installation without an evidence folder uses the profile alone
    rf = json.loads(rf_path.read_text(encoding="utf-8")) if rf_path.exists() else {}
    for s in rf.get("summaries", []):
        facts.append(Fact(f"summary.{s['id']}", s["text"], "resume", "resume_facts.json", set(s.get("tags", []))))
    for e in rf.get("education", []):
        when = f"expected {(profile or {}).get('grad_date')}, not yet graduated" if (profile or {}).get("grad_date") else e.get("displayDates", "")
        facts.append(Fact(f"edu.{e['id']}", f"{e['degree']}, {e['school']} ({when})", "resume", "resume_facts.json + profile grad_date", {"education", "degree", "university"}))
    for e in rf.get("experience", []):
        facts += _bullets(f"exp.{e['id']}", e, f"{e['title']}, {e['company']}", "resume_facts.json")
    for p in rf.get("projects", []):
        facts += _bullets(f"proj.{p['id']}", p, f"Project {p['name']}", "resume_facts.json")
    for e in rf.get("leadership", []):
        facts += _bullets(f"lead.{e['id']}", e, f"{e['title']}, {e['company']}", "resume_facts.json")
    for g in rf.get("skillGroups", []):
        facts.append(Fact(f"skills.{g['name'].lower().replace(' ', '-')}", f"{g['name']}: {', '.join(g['items'])}", "resume", "resume_facts.json",
                          {i.lower() for i in g["items"]}))
    for a in rf.get("achievements", []):
        facts.append(Fact(f"ach.{a['id']}", a["text"], "resume", "resume_facts.json", set(a.get("tags", []))))
    p = profile or {}
    for key, label in (("school", "School"), ("degree", "Degree"), ("grad_date", "Expected graduation"), ("gpa", "Cumulative GPA"),
                       ("location", "Home location"), ("preferred_language", "Preferred programming language"),
                       ("willing_to_relocate", "Willing to relocate"), ("open_to_remote", "Open to remote work"),
                       ("linkedin", "LinkedIn"), ("github", "GitHub"), ("website", "Portfolio website")):
        if p.get(key):
            facts.append(Fact(f"profile.{key}", f"{label}: {p[key]}", "profile", "answers.build_profile (owner-verified)", {key.replace('_', ' ')}))
    for e in (led := _ledger(ref)).get("employment", []):                       # typed, quoted facts with their source
        facts.append(Fact(e["id"], f"{e['quote']} ({e['employer']}; {e['source']})", "profile", "profile_ledger.json", {"employment", "work", "job"}))
    edu = (led.get("education") or {}).get("in_progress") or {}
    for e in edu.get("evidence", []):
        facts.append(Fact(e["id"], f"{e['quote']} ({e['source']})", "profile", "profile_ledger.json", {"education", "degree", "graduation", "university"}))
    for k, v in (led.get("owner_confirmed") or {}).items():
        if v is True and not k.startswith("_"):
            facts.append(Fact(f"ledger.owner_confirmed.{k}", f"The owner confirmed: {k.replace('_', ' ')}", "profile", "profile_ledger.json owner_confirmed", {k.split('_')[0]}))
    kb = ref / "kb_facts.json"                                                 # built by `jobai.cli kb-build` from every source on the owner's Mac
    if kb.exists():
        for f in json.loads(kb.read_text(encoding="utf-8")):
            facts.append(Fact(f["id"], f["text"], f["tier"], f"{f['source']} [{f.get('status', '')}]", set(f.get("tags", []))))
    gh = ref / "github_repos.json"
    if gh.exists() and not kb.exists():
        for r in json.loads(gh.read_text(encoding="utf-8")):
            facts.append(Fact(f"gh.{r['name']}", f"GitHub repository {r['name']} ({r.get('language') or 'n/a'}): {r.get('description') or 'no description'}",
                              "github", "api.github.com public repository metadata", {(r.get("language") or "").lower(), r["name"].lower()}))
    return facts


def _ledger(ref: Path | None = None) -> dict:
    ref = ref or evidence_store.ref_dir()
    p = ref / "profile_ledger.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def facts_hash(facts: list[Fact]) -> str:
    return hashlib.sha1("|".join(sorted(f"{f.id}:{f.text}" for f in facts)).encode()).hexdigest()[:12]


def retrieve(facts: list[Fact], question: str, k: int = 8) -> list[Fact]:
    q = {t for t in _WORD.findall(question.lower()) if t not in _STOP}
    scored = []
    for f in facts:
        hit = q & f.tokens
        if hit:
            scored.append((len(hit) + (0.5 if f.tier == "resume" else 0), f))
    scored.sort(key=lambda x: -x[0])
    base = [f for f in facts if f.id.startswith(("summary.", "edu."))][:2]          # the identity of the applicant always travels with the question
    out, seen = [], set()
    for f in base + [f for _, f in scored]:
        if f.id not in seen:
            seen.add(f.id); out.append(f)
    return out[:k]


# --- triage: what a model may and may not be asked ---------------------------------------------------------------------
_QWORD = re.compile(r"(why|what|how|which|when|where|who|do|does|did|are|is|have|has|can|will|would|describe|tell|please|explain|list)\b")
_FIELD_NOUN = re.compile(r"cover letter|essay|statement|employer|company|school|universit|degree|major|gpa|city|state|country|zip|location|linkedin|github|website|portfolio|graduat")
_KINDS = [
    ("legal_consent", r"consent|i agree|agree to|acknowledge|certify|attest|i confirm|confirm the above|sms|text messag|communications via|privacy|"
                      r"processing of (my )?personal data|terms (and|&) conditions|signature|e-?sign|passphrase|zero tolerance|ai policy|"
                      r"authori[sz]ed? (us )?to (share|contact|store|retain|disclose)|permission|considered for (other|future|additional)|opt[- ]in|talent (pool|community)|"
                      r"\bshare\b.{0,40}(information|data|resume|application|profile)|(information|data|resume|application|profile).{0,40}\b(shared|share)\b|third[- ]part|our partners|"
                      r"contact (me|you|my)|keep (my|your) (resume|information|data|profile)"),
    ("work_authorization", r"authori[sz]ed? to work|eligible (to|for) (work|employ|begin)|legally (eligible|able|authori)|right to work|sponsor|visa|immigration|"
                           r"citizen|h-?1b|deemed export|part 810|export control|clearance|work permit|work status"),
    ("personal_commitment", r"non-?compet|travel|notice period|start date|when (can|could) you start|availab|expected to (be|work)|"
                            r"salary|compensation|pay expect|commit"),
    ("self_rating_or_language", r"fluen|proficien|native|speak |language skills|how many years|years of (relevant |professional |industry )?(work |experience)|"
                                r"rate your|describe your experience with|how would you describe your experience"),
    ("credential_or_score", r"\bsat\b|\bact\b|standardi[sz]ed test|test score|high school|transcript|references"),
    ("personal_opinion_or_practice", r"your (current )?(workflow|process|approach|philosophy|working style|work style|methodology|routine)|how do you (work|approach|prefer|decide|handle|stay)|"
                                     r"(hot(test)?|unpopular|controversial) (swe )?take|your (opinion|view|thoughts|favorite|favourite)|strengths? and weakness|biggest (weakness|failure)|"
                                     r"what (motivates|drives|inspires) you|where do you see yourself|describe your (ideal|personality)"),
    ("employment_history_fact", r"current(ly)? (a |an )?\w* ?employee|previously (applied|worked|employed)|applied (to|for) (this|another)|referred by|know anyone who works|"
                                r"met at|career fair"),
]


def triage(label: str, ftype: str = "text", options: list[str] | None = None) -> tuple[str, str]:
    """('generate', why) when a model may draft it from facts, else ('escalate', kind). Eligibility and legal wording always escalate."""
    low = (label or "").lower()
    words = re.findall(r"[a-z']+", low)
    if options and (len(words) <= 1 or re.fullmatch(r"(please )?(search|select|choose)( one)?\W*", low.strip())) and not _QWORD.match(low.strip()) and not _FIELD_NOUN.search(low) and "?" not in low and not any(re.match(r"\s*\+\d+", o) for o in options):
        return "escalate", "not_a_real_question"                     # a one-word label ("Search", "Select") over a list of options: the question is unknown
    if not options and (len(words) <= 3 and not _QWORD.match(low.strip()) and not _FIELD_NOUN.search(low) and "?" not in low or re.fullmatch(r"[a-z0-9]{6,}", low.strip()) and re.search(r"\d", low)):
        return "escalate", "not_a_real_question"                     # a bare option label, a fragment, or an opaque field id
    if ftype == "file":
        return "escalate", "credential_or_score" if re.search(r"transcript|reference|portfolio", low) else "file_upload"
    for kind, rx in _KINDS:
        if re.search(rx, low):
            return "escalate", kind
    if ftype in ("select", "radio", "combobox", "checkbox_group") or options:
        return "generate", "choice_from_facts"
    return "generate", "free_text_from_facts"


# --- validation ----------------------------------------------------------------------------------------------------------
_CLAIM = re.compile(r"\b(\d+\+?\s+years?|internships?|full-?time (role|job|position|experience)|professional (software )?experience|"
                    r"led a team|managed a team|promoted|award|published|patent)\b", re.I)


def validate(answer: str, cited: list[Fact], label: str = "", unlisted_skill=None) -> list[str]:
    """Problems with a drafted answer; empty means it may be filled. Numbers, employers-style claims and skills must come from cited trusted facts."""
    problems: list[str] = []
    if not cited:
        return ["no supporting fact was cited"]
    trusted = [f for f in cited if f.tier in TRUSTED]
    corpus = " ".join(f.text for f in trusted) + " " + label
    allowed_nums = {n.replace(",", "") for n in _NUM.findall(corpus)}
    for n in _NUM.findall(answer):
        n = n.replace(",", "").rstrip(".")
        if n and n not in allowed_nums and not (n.isdigit() and int(n) <= 3):
            problems.append(f"number {n} is not in a cited resume/profile fact")
    for m in _CLAIM.finditer(answer):
        if m.group(0).lower() not in corpus.lower():
            problems.append(f"claim '{m.group(0)}' is not supported by a cited fact")
    if unlisted_skill and unlisted_skill(answer):
        problems.append("claims a skill that is not in the verified list")
    if not trusted:
        problems.append("only unverified (github/prose) facts support it")
    return problems


_AFFIRM = re.compile(r"^\s*(yes|true|y)\b", re.I)
_Q_CLAIMS = [("intern", r"\binterns?(hip)?s?\b"), ("open source", r"open[- ]source"), ("professional", r"professional (software |work |engineering )?experience|industry experience"),
             ("full-time", r"full[- ]time (work|job|role|position|experience)"), ("certif", r"certif"), ("publish", r"publish|patent"),
             ("lead", r"\b(led|managed|supervis)"), ("years", r"\d+\+?\s+years?"), ("employer", r"worked (at|for)|employed (at|by)")]


def unsupported_claims(label: str, answer: str, cited: list[Fact]) -> list[str]:
    """An affirmative answer asserts every claim the question makes. A claim term in the question (internship, open source, professional
    experience, certification, ...) must appear in a cited resume/profile fact, otherwise the answer is escalated, not filled."""
    if not _AFFIRM.match(answer or ""):
        return []
    corpus = " ".join(f.text for f in cited if f.tier in TRUSTED).lower()
    out = []
    for name, rx in _Q_CLAIMS:
        if re.search(rx, label or "", re.I) and not re.search(rx, corpus, re.I):
            out.append(f"the question asks about '{name}', which no cited resume/profile fact supports")
    return out


_NAME = re.compile(r"(?<![.!?]\s)(?<!^)\b([A-Z][A-Za-z0-9+#]*[A-Z0-9][A-Za-z0-9+#]*|[A-Z]{3,}|[A-Z][a-z]+[A-Z][A-Za-z]*)\b")
_COMMON = set("I I'm I've I'd My Me Python Java".split()) - {"Python", "Java"}


def unsupported_names(answer: str, cited: list[Fact], label: str = "", job_text: str = "") -> list[str]:
    """Product, project and tool names (CamelCase, acronyms, mixed-case words) the answer states must appear in a cited fact, the question or the posting.
    This stops an answer from naming a real project or tool the cited evidence never mentions."""
    corpus = " ".join([f.text for f in cited] + [label, job_text]).lower()
    out = []
    for m in _NAME.finditer(answer or ""):
        w = m.group(1)
        if w in _COMMON or w.lower() in corpus or w.rstrip("s").lower() in corpus:
            continue
        out.append(f"'{w}' is named but no cited fact, the question or the posting mentions it")
    return sorted(set(out))


_GENERIC = set("experience have you hands work worked working with using use built build years year skills skill tools tool able can any other related similar".split())


def quote_bears_on(quote: str, label: str, options: list[str] | None = None) -> bool:
    """A quoted fact must share at least one distinctive word (5-letter stem) with the question, so a generic quote cannot 'support' anything."""
    stem = lambda w: w[:5]  # noqa: E731
    q = {stem(t) for t in _WORD.findall(f"{label} {' '.join(options or [])}".lower()) if t not in _STOP and t not in _GENERIC and len(t) > 2}
    f = {stem(t) for t in _WORD.findall(quote.lower()) if t not in _STOP and t not in _GENERIC and len(t) > 2}
    return bool(q & f)


# --- ranking claims and multi-part capability claims (P6-2) --------------------------------------------------------------
_RANKING = re.compile(r"\b(strongest|best|favou?rite|most (proficient|comfortable|experienced|skilled|confident|familiar|fluent)|go-?to|"
                      r"top (skill|language|strength)|main (language|stack|strength)|primary (programming )?(language|stack))\b", re.I)


def unsupported_ranking(label: str, cited: list[Fact]) -> list[str]:
    """'Your strongest language' asks the owner to rank their own skills. A resume lists skills without ranking them, so only a fact the
    owner stated themselves (tier 'profile') can answer it; anything else is escalated rather than turned into a claim."""
    if not _RANKING.search(label or "") or any(f.tier == "profile" for f in cited):
        return []
    return ["the question asks for a ranking or superlative (strongest, best, favourite...), which a resume's unranked skill list cannot support"]


_CLAUSE_SPLIT = re.compile(r"[,;]|\band\b|&", re.I)


def _stems(text: str) -> set[str]:
    return {t[:5] for t in _WORD.findall(text.lower()) if t not in _STOP and t not in _GENERIC and len(t) > 2}


def uncovered_clauses(label: str, quotes: list[str]) -> list[str]:
    """A Yes to 'able to A, B and C' asserts all three. Every clause of the question that has a distinctive word must share one with
    some quoted fact; otherwise the Yes is escalated instead of resting on the clause that happens to be supported."""
    clauses = [c.strip() for c in _CLAUSE_SPLIT.split(re.sub(r"\([^)]*\)?", " ", label or "")) if c.strip()]       # (examples, in brackets) are one skill, not extra claims
    sig = [(c, s) for c in clauses if (s := _stems(c))]
    if len(sig) < 2:
        return []
    have = set().union(*(_stems(q) for q in quotes)) if quotes else set()
    return [f"the question also asks about '{c[:60]}', which no quoted fact covers" for c, s in sig if not (s & have)]
