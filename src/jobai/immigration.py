"""Immigration-aware answering: what an employer question asks, what the applicant's verified facts support, and whether an answer may be given automatically.

Pipeline for one question (every step is deterministic; a language model may only SUGGEST a question type, never an answer, and never lifts a decision above
REQUIRES_USER_CONFIRMATION):
  1. read the exact wording and classify it: what is being asked (citizenship, permanent residency, current authorization, authorization on a start date,
     unrestricted authorization, sponsorship now / in the future / unspecified, CPT, OPT, STEM OPT, EAD, status, relocation) and whether the wording is
     negated or mixes several questions (those are never answered automatically);
  2. look up the verified facts that question depends on (a versioned profile: every fact has a status, a source and supporting documents);
  3. apply the rule for that kind on the relevant date. F-1 status alone never means authorization; OPT, STEM OPT and CPT count only when recorded as approved
     with dates; planned or pending authorization is never claimed; unknown stays unknown;
  4. cite the official guidance the rule rests on (curated knowledge base with URL, retrieval date, page date). Guidance that is stale or missing is never
     silently treated as current;
  5. decide one of three states:
       AUTO_ANSWER_APPROVED       supported by verified facts AND an approved policy for this exact wording whose conditions still hold
       REQUIRES_USER_CONFIRMATION a supported or suggested answer exists but a person must approve it (no policy, ambiguous wording, stale guidance, conflicts)
       CANNOT_DETERMINE           the verified facts do not decide it (unknown, pending, missing, not an immigration question)
This module is not legal advice. Where a DSO or an immigration attorney is the authority, the decision says so."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

from . import profile as _profile
from .store import now_iso

AUTO, CONFIRM, CANNOT = "AUTO_ANSWER_APPROVED", "REQUIRES_USER_CONFIRMATION", "CANNOT_DETERMINE"
STATES = (AUTO, CONFIRM, CANNOT)
PROFILE_KEY = "immigration_profile"
KB_PATH = Path(__file__).parent / "data" / "immigration_kb.json"
KB_MAX_AGE_DAYS = 90                         # official guidance older than this is "recheck due": a decision that rests on it needs a person
DISCLAIMER = ("Curated from official U.S. government pages for the owner's own use. Not legal advice; for questions about CPT, OPT, STEM OPT or sponsorship that "
              "matter, confirm with the school's Designated School Official (DSO) or a qualified immigration attorney.")

# --- the applicant's facts -----------------------------------------------------------------------------------------------------------------------
VERIFIED, UNKNOWN, PENDING, DERIVED, CONTRADICTED = "verified", "unknown", "pending", "derived", "contradicted"
OWNER_2026_11_15 = "owner statement 2026-11-15 (eligibility.py EMPLOYMENT_FACTS)"
OWNER_2026_11_21 = "owner statement 2026-11-21"
OWNER_2026_11_22 = "owner statement 2026-11-22"


def _f(value, status=VERIFIED, source="", docs=(), at=None):
    return {"value": value, "status": status, "source": source, "docs": list(docs), "verified_at": at}


# The applicant's facts come only from profile.yml (work_authorization.immigration_facts). Every key the engine knows is present; one the profile
# does not state is UNKNOWN with no value, so any question that depends on it is held for the owner. Nothing is ever defaulted.
DEFAULT_FACTS = _profile.immigration_facts()
STATUS_OK = {VERIFIED, DERIVED}


def default_profile() -> dict:
    version, history = _profile.immigration_history()
    return {"version": version, "facts": json.loads(json.dumps(DEFAULT_FACTS)), "history": json.loads(json.dumps(history))}


def load_profile(store) -> dict:
    p = store.get_setting(PROFILE_KEY)
    if not p:
        return default_profile()
    merged = default_profile()
    merged.update({k: v for k, v in p.items() if k != "facts"})
    merged["facts"] = {**merged["facts"], **(p.get("facts") or {})}
    return merged


def update_fact(store, key: str, value, status: str, source: str, by: str, docs=(), verified_at: str | None = None) -> dict:
    """Record a fact with its status and source, as a new profile version. Only a person (by != 'system') may mark a fact verified."""
    if status == VERIFIED and by in ("system", "ai", "llm", ""):
        raise ValueError("a fact is verified only by the owner (or a person acting for them), never by the system or a model")
    if key not in DEFAULT_FACTS:
        raise KeyError(f"unknown profile fact {key!r}")
    p = load_profile(store)
    old = p["facts"].get(key)
    p["facts"][key] = _f(value, status, source, docs, verified_at or (now_iso()[:10] if status == VERIFIED else None))
    p["version"] += 1
    p["history"] = (p.get("history") or [])[-49:] + [{"version": p["version"], "at": now_iso(), "by": by, "changes": [f"{key}: {old and old.get('value')!r} -> {value!r} ({status})"],
                                                      "docs": list(docs), "source": source}]
    store.set_setting(PROFILE_KEY, p)
    store.add_event(None, "immigration_fact", key=key, status=status, by=by, version=p["version"])
    return p


def facts_hash(facts: dict, keys) -> str:
    return hashlib.sha1(json.dumps({k: (facts.get(k) or {}).get("value") for k in sorted(keys)}, sort_keys=True, default=str).encode()).hexdigest()[:12]


def _d(v) -> date | None:
    try:
        return datetime.fromisoformat(str(v)).date() if v else None
    except ValueError:
        return None


def conflicts(facts: dict, today: date) -> list[str]:
    """Contradictions inside the profile itself. Any of them sends a dependent question to a person."""
    g = lambda k: (facts.get(k) or {}).get("value")                                  # noqa: E731
    out = [f"fact {k!r} is marked contradicted" for k, v in facts.items() if v.get("status") == CONTRADICTED]
    f1 = str(g("immigration_status")).upper().replace("-", "") == "F1"
    if "United States" in (g("citizenship_countries") or []) and f1:
        out.append("U.S. citizenship and F-1 status cannot both be true")
    if g("permanent_resident") is True and f1:
        out.append("permanent residency and F-1 status cannot both be true")
    if g("opt_status") == "approved" and g("ead_held") is False:
        out.append("OPT is recorded as approved but no EAD is held")
    if g("stem_opt_status") == "approved" and g("opt_status") not in ("approved", "expired"):
        out.append("STEM OPT is recorded as approved without an approved post-completion OPT")
    if g("cpt_status") == "approved" and not f1:
        out.append("CPT is recorded as approved but the status is not F-1")
    for a, b, name in (("cpt_start", "cpt_end", "CPT"), ("opt_ead_start", "opt_ead_end", "OPT"), ("stem_opt_ead_start", "stem_opt_ead_end", "STEM OPT")):
        s, e = _d(g(a)), _d(g(b))
        if s and e and e < s:
            out.append(f"{name} authorization ends before it starts")
    grad = _d((g("expected_graduation") or "") + "-01") if g("expected_graduation") else None
    if grad and grad + timedelta(days=31) < today and g("opt_status") == "none" and f1:
        out.append("the expected graduation date has passed but no OPT or other status change is recorded: the profile may be stale")
    return out


# --- authorization on a date -------------------------------------------------------------------------------------------------------------------
def authorized_on(facts: dict, on: date, today: date) -> dict:
    """{'state': yes|no|unknown|employer_specific|not_yet_approved, 'reasons': [...], 'keys': [...]} for employment authorization on a date. Never says 'yes' from F-1
    status, from a pending or planned application, or from an approval without dates."""
    g = lambda k: (facts.get(k) or {}).get("value")                                  # noqa: E731
    ok = lambda k: (facts.get(k) or {}).get("status") in STATUS_OK                   # noqa: E731
    keys = ["immigration_status", "cpt_status", "opt_status", "stem_opt_status", "ead_held"]
    reasons, unknown = [], False
    for label, status_k, s_k, e_k in (("OPT", "opt_status", "opt_ead_start", "opt_ead_end"), ("STEM OPT", "stem_opt_status", "stem_opt_ead_start", "stem_opt_ead_end")):
        st = g(status_k)
        if st == "approved":
            keys += [s_k, e_k]
            s, e = _d(g(s_k)), _d(g(e_k))
            if not (s and e) or not (ok(s_k) and ok(e_k)):
                unknown = True
                reasons.append(f"{label} is recorded as approved but its EAD dates are not verified")
            elif s <= on <= e:
                return {"state": "yes", "reasons": [f"{label} EAD valid {s} to {e} covers {on}"], "keys": keys}
            else:
                reasons.append(f"{label} EAD ({s} to {e}) does not cover {on}")
        elif st == "pending":
            reasons.append(f"{label} is pending: not authorization until approved and the EAD start date arrives")
        elif st in (None, UNKNOWN) or not ok(status_k):
            unknown = True
            reasons.append(f"{label} status is not verified")
    cpt = g("cpt_status")
    if cpt == "approved":
        keys += ["cpt_start", "cpt_end"]
        s, e = _d(g("cpt_start")), _d(g("cpt_end"))
        if not (s and e):
            unknown = True
            reasons.append("CPT is recorded as approved but its dates are not verified")
        elif s <= on <= e:
            return {"state": "employer_specific", "reasons": [f"CPT {s} to {e} covers {on}, but CPT is authorized for a specific employer: a person must confirm it is THIS employer"], "keys": keys}
        else:
            reasons.append(f"CPT ({s} to {e}) does not cover {on}")
    elif cpt in (None, UNKNOWN) or not ok("cpt_status"):
        unknown = True
        reasons.append("CPT status is not verified")
    if g("ead_held") in (None,) or not ok("ead_held"):
        unknown = True
        reasons.append("whether an EAD is held is not verified")
    if unknown:
        return {"state": "unknown", "reasons": reasons, "keys": keys}
    if on > today:
        return {"state": "not_yet_approved", "reasons": reasons + [f"no approved authorization is on record for {on}; planned or pending authorization is not claimed"], "keys": keys}
    return {"state": "no", "reasons": reasons + ["F-1 status alone does not authorize this employment; no approved CPT, OPT or STEM OPT covers today"], "keys": keys}


# --- official guidance (curated knowledge base) --------------------------------------------------------------------------------------------------
def load_kb(path: Path | None = None) -> dict:
    p = path or KB_PATH
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {"version": None, "entries": [], "disclaimer": DISCLAIMER}


def kb_entry(kb: dict, eid: str) -> dict | None:
    return next((e for e in kb.get("entries", []) if e.get("id") == eid), None)


def kb_status(kb: dict, today: date, max_age_days: int = KB_MAX_AGE_DAYS) -> dict:
    """Which entries are current and which need a recheck. An entry is stale when it was retrieved more than `max_age_days` ago, is marked needs_recheck, or has
    no source URL or retrieval date."""
    rows = []
    for e in kb.get("entries", []):
        got = _d(e.get("retrieved_on"))
        age = (today - got).days if got else None
        stale = age is None or age > max_age_days or e.get("needs_recheck") or not e.get("source_url")
        rows.append({"id": e["id"], "url": e.get("source_url"), "retrieved_on": e.get("retrieved_on"), "page_date": e.get("page_date"), "age_days": age, "stale": bool(stale)})
    return {"entries": rows, "stale": [r["id"] for r in rows if r["stale"]], "recheck_due": any(r["stale"] for r in rows), "max_age_days": max_age_days}


def guidance_for(kb: dict, ids, today: date) -> tuple[list[dict], list[str]]:
    """(citations, problems). A missing or stale entry is a problem: the decision then needs a person."""
    cites, problems = [], []
    st = {r["id"]: r for r in kb_status(kb, today)["entries"]}
    for i in ids:
        e = kb_entry(kb, i)
        if not e:
            problems.append(f"official guidance {i!r} is not in the knowledge base")
            continue
        cites.append({"id": i, "url": e.get("source_url"), "retrieved_on": e.get("retrieved_on"), "page_date": e.get("page_date"), "current": not st[i]["stale"]})
        if st[i]["stale"]:
            problems.append(f"official guidance {i!r} was last retrieved {st[i]['age_days']} days ago (limit {KB_MAX_AGE_DAYS}): recheck due, so it is not treated as current")
    return cites, problems


# --- reading the question ------------------------------------------------------------------------------------------------------------------------
TOPICS = {
    "f1": r"\bf-?1\b|student (visa|status)", "cpt": r"\bcpt\b|curricular practical", "opt": r"\bopt\b|optional practical", "stem_opt": r"stem[- ]?opt|stem extension",
    "h1b": r"\bh-?1b\b|\btn\b visa|\be-?3\b|\bo-?1\b", "employment_authorization": r"(?<!un)authori[sz](ed|ation)|eligibility to work|proof of (eligibility|authori[sz]ation|identity and employment)|\bi-?9\b|work permit|\bead\b|\bi-?766\b|right to work|eligible to (work|be employed)|lawful(ly)? (work|employ)|lawfully employable|legal(ly)? (able|permitted|right)",
    "citizenship": r"citizen(ship)?|national of", "permanent_residency": r"permanent resid|green card|\blpr\b", "visa_sponsorship": r"sponsor|\bvisa\b",
    "start_date": r"start date|date of hire|time of hire|upon hire|first day|begin(ning)? (work|employment)|when you (start|join)",
    "relocation": r"relocat", "status": r"(immigration|visa|work) status|status in the (u\.?s\.?|united states)",
}
NOW = re.compile(r"\b(now|currently|at this time|today|presently|at the time of (application|applying))\b", re.I)
FUTURE = re.compile(r"\bfuture\b|\bat any (point|time)\b|\blater\b|\bin the future\b|\beventual\w*|\bbeyond\b|\blong[- ]term\b|\bh-?1b\b|\bcontinu\w*", re.I)
AT_START = re.compile(r"(at|by|upon|before|on)\s+(the\s+)?(time of\s+)?(hire|hiring|joining|your (start|joining)|the start|start date|employment start|date of hire|first day)|"
                      r"as of (your|the) (start|first|joining)|when you (start|join)|after graduat\w*|once you (start|join|graduate)", re.I)
NEGATED = re.compile(r"\b(do not|don'?t|does not|will not|won'?t|shall not|not|never|cannot|can'?t|unable to)\b.{0,30}\b(require|need|want|seek|sponsor|authori[sz]\w*|work|hold|have)\b|"
                     r"\bno (visa )?sponsorship\b|\bno sponsorship (is )?(required|needed)\b|\bwithout (the )?need\b", re.I)
WITHOUT_SPONSOR = re.compile(r"authori[sz]ed.{0,80}without.{0,30}sponsor|work.{0,60}without.{0,40}sponsor|no sponsorship (is )?(required|needed)", re.I)
UNRESTRICTED = re.compile(r"unrestricted|without (any )?restriction|for any employer|any employer|no (work )?restrictions?|indefinite(ly)?|permanent(ly)? authori[sz]", re.I)
NOT_AUTH_Q = re.compile(r"(able|allowed|willing|available|comfortable) to (work|travel|commute)\b.{0,30}(on-?site|office|remote|hybrid|nights|weekends|overtime|shifts?|\d+ ?%|full|part|hours)", re.I)


EXAMPLES = re.compile(r"\(\s*(e\.?\s?g\.?|i\.?\s?e\.?|for (example|instance)|such as)[^)]*\)")
IF_REQUIRED = re.compile(r",?\s*\b(if|when|where) (it is |it's |this is |that is )?(required|needed|necessary)\b|,?\s*\bif (the |this )?(role|position|job) (requires|required|needs) (it|that)\b|"
                         r",?\s*\bshould (it|the (role|position|job)) (be required|require it)\b|,?\s*\bas (required|needed)\b")


def topics(text: str) -> list[str]:
    t = (text or "").lower()
    return [k for k, rx in TOPICS.items() if re.search(rx, t, re.I)]


def classify_question(text: str, ai_hint: str | None = None) -> dict:
    """{'kind', 'topics', 'negated', 'compound', 'tense', 'from_ai'}. `kind` None means this module does not recognise an immigration question. An AI hint is used
    ONLY when the deterministic reading finds nothing, and then the decision can never be automatic."""
    t = " ".join((text or "").lower().split())
    tp = topics(t)
    t = EXAMPLES.sub(" ", t)                                  # '(e.g. you are a citizen, you have a visa)' illustrates the question; it is not a second question
    res = {"kind": None, "topics": tp, "negated": False, "compound": False, "tense": "none", "from_ai": False}
    if not tp or NOT_AUTH_Q.search(t) and "authori" not in t and "sponsor" not in t:
        if ai_hint in KINDS and tp:
            res.update(kind=ai_hint, from_ai=True)
        return res
    families = {"sponsor": bool(re.search(r"sponsor", t)) or (bool(re.search(r"\b(require|need|obtain|apply for)\b.{0,25}\bvisa\b", t)) and not re.search(r"\bvisa status\b", t)),
                "authorization": bool(re.search(TOPICS["employment_authorization"], t)), "citizen": bool(re.search(TOPICS["citizenship"], t)),
                "pr": bool(re.search(TOPICS["permanent_residency"], t)), "program": bool(re.search(TOPICS["cpt"] + "|" + TOPICS["opt"] + "|" + TOPICS["stem_opt"], t))}
    tense = "both" if (NOW.search(t) and FUTURE.search(t)) else "future" if FUTURE.search(t) else "now" if NOW.search(t) else "none"
    res["tense"] = tense
    res["negated"] = bool(NEGATED.search(t)) and not WITHOUT_SPONSOR.search(t) and not re.search(r"\bnot (a|an)\b.{0,15}(citizen|resident)", t)
    kind = None
    if re.search(r"\b(on|off)[- ]campus\b", t) and (families["authorization"] or families["program"] or re.search(r"\bwork", t)):
        kind = "campus_scope"                              # on-campus and off-campus employment have different rules; the wording decides, so a person does
    elif WITHOUT_SPONSOR.search(t):
        kind = "authorization_without_sponsorship"
    elif families["sponsor"] and not families["program"]:
        kind = {"both": "sponsorship_now_or_future", "future": "sponsorship_future", "now": "sponsorship_now"}.get(tense, "sponsorship_unspecified")
        if re.search(r"\bwill you\b.{0,25}(require|need) work authori[sz]ation( of any kind)?", t) and tense == "none":
            kind = "sponsorship_future"                       # 'will you require work authorization of any kind' asks about later need
        if tense == "none" and re.search(r"\bwill you\b.{0,25}\b(require|need)\b.{0,40}\bsponsor\w*\b.{0,15}\bto (obtain|maintain|keep|retain|extend)\b", t):
            kind = "sponsorship_future"                       # 'will you require employer sponsorship to obtain or maintain work authorization' asks about the need going forward (owner 2026-11-22)
    elif families["pr"] or (families["citizen"] and re.search(r"citizen(ship)? (or|and|/)|(or|and) citizen", t)):
        kind = "citizen_or_lpr" if families["citizen"] and families["pr"] else "permanent_resident" if families["pr"] else "us_citizen"
    elif families["citizen"] and re.search(r"\bu\.?s\.?\b|united states|american", t) and not re.search(r"countr(y|ies) of|which country|nationality", t):
        kind = "us_citizen"
    elif families["program"] or re.search(r"\bead\b|\bi-?766\b|employment authori[sz]ation (document|card)", t):
        if re.search(r"\b(have you|did you|are you in the process|already)\b.{0,40}\b(appl(y|ied|ying)|request(ed)?|fil(e|ed)|submit(ted)?)\b", t):
            kind = "applied_cpt_opt"
        elif re.search(r"\beligib\w*\b", t) and not re.search(r"eligible to work|authori[sz]ed", t):
            kind = "stem_opt_eligibility" if re.search(TOPICS["stem_opt"], t) else "cpt_opt_eligibility"
        elif re.search(r"\bead\b|\bi-?766\b|employment authori[sz]ation (document|card)", t) and not families["program"]:
            kind = "ead_held"
        elif re.search(TOPICS["stem_opt"], t):
            kind = "stem_opt_status"
        elif re.search(r"\bcpt\b|curricular", t) and not re.search(r"\bopt\b|optional", t):
            kind = "cpt_status"
        elif re.search(r"\bopt\b|optional", t) and not re.search(r"\bcpt\b|curricular", t):
            kind = "opt_status"
        else:
            kind = "cpt_opt_status"
    elif re.search(r"\b(visa|immigration) status\b|current status|type of visa|which visa|status in the (u\.?s\.?|united states)", t) or (TOPICS["h1b"] and re.search(TOPICS["h1b"], t) and not families["sponsor"]):
        kind = "holds_status"
    elif families["authorization"]:
        if UNRESTRICTED.search(t):
            kind = "unrestricted_authorization"
        elif AT_START.search(t):
            kind = "authorization_at_start"
        else:
            kind = "current_authorization"
    if kind is None and re.search(r"countr\w*.{0,60}(seeking|plan(ning)?|intend\w*|wish\w*) to work|employment[- ]eligible countr", t):
        kind = "country_seeking"
    if kind is None and re.search(r"relocat", t) and "authori" not in t:
        t = IF_REQUIRED.sub(" ", t)                            # 'willing to relocate if required' is the willingness question; the condition is the employer's, not a need of theirs
        needs = re.search(r"\b(requir\w*|need\w*|assist\w*|help\w*|packag\w*|costs?|expenses?|reimburs\w*|stipend|allowance|bonus|housing|moving|logistic\w*|covered|provid\w*|offer\w*|paid|pay)\b", t)
        willing = re.search(r"\b(willing|able|open|comfortable|prepared|ready|happy|agreeable)\s+(to\s+)?(relocate|relocation)\b|\b(would|can|could|will) you\b.{0,20}\brelocate\b", t)
        kind = "relocation" if (willing and not needs) else "relocation_needs"      # willingness is approved; needing relocation, help with it, its cost or the job's logistics is a different question
    # several different immigration questions in one wording
    program_kind = kind in ("cpt_status", "opt_status", "stem_opt_status", "cpt_opt_status", "cpt_opt_eligibility", "stem_opt_eligibility", "applied_cpt_opt", "ead_held")
    sponsors_authorization = bool(re.search(r"sponsor\w*\s+(for|of|to (obtain|get|secure|maintain|keep|retain|extend)(\s+(or|and)\s+(obtain|get|secure|maintain|keep|retain|extend))?)"
                                            r"\s+(\w+\s+)?(employment|work)\s+(authori[sz]ation|visa|permit)", t)
                                  or re.search(r"\bsponsorship\s+to be (eligible|authori[sz]ed|permitted) to work\b", t))     # one question, not two
    mixes_relocation = bool(re.search(r"relocat", t)) and kind != "relocation"
    comps = [mixes_relocation and (families["sponsor"] or families["authorization"]), families["sponsor"], families["authorization"] and kind != "authorization_without_sponsorship" and not program_kind and not sponsors_authorization, families["program"], families["pr"] or families["citizen"]]
    res["compound"] = sum(bool(c) for c in comps) >= 2 and kind not in ("authorization_without_sponsorship", "citizen_or_lpr", "cpt_opt_status", "applied_cpt_opt")
    if kind in ("current_authorization", "authorization_at_start") and NOW.search(t) and AT_START.search(t):
        res["compound"] = True                     # 'currently authorized AND will remain so at the time of hire' asks two things
    if kind is None and ai_hint in KINDS:
        res.update(kind=ai_hint, from_ai=True)
        return res
    res["kind"] = kind
    return res


# --- rules: supported answer for each kind ------------------------------------------------------------------------------------------------------
KINDS = ("us_citizen", "permanent_resident", "citizen_or_lpr", "current_authorization", "authorization_at_start", "unrestricted_authorization", "authorization_without_sponsorship",
         "sponsorship_now", "sponsorship_future", "sponsorship_now_or_future", "sponsorship_unspecified", "cpt_status", "opt_status", "stem_opt_status", "cpt_opt_status",
         "cpt_opt_eligibility", "stem_opt_eligibility", "applied_cpt_opt", "ead_held", "holds_status", "country_seeking", "relocation", "relocation_needs", "campus_scope")
GUIDE = {"us_citizen": ["citizenship_and_lpr_terms"], "permanent_resident": ["citizenship_and_lpr_terms", "f1_status_and_employment"],
         "citizen_or_lpr": ["citizenship_and_lpr_terms", "f1_status_and_employment"],
         "current_authorization": ["f1_status_and_employment", "employment_authorization_document"], "authorization_at_start": ["f1_status_and_employment", "post_completion_opt", "employment_authorization_document"],
         "unrestricted_authorization": ["f1_status_and_employment"], "authorization_without_sponsorship": ["f1_status_and_employment", "employer_sponsorship_vs_work_authorization"],
         "sponsorship_now": ["employer_sponsorship_vs_work_authorization"], "sponsorship_future": ["employer_sponsorship_vs_work_authorization", "h1b_basics"],
         "sponsorship_now_or_future": ["employer_sponsorship_vs_work_authorization", "h1b_basics"], "sponsorship_unspecified": ["employer_sponsorship_vs_work_authorization"],
         "cpt_status": ["cpt", "sevis_and_dso_role"], "opt_status": ["post_completion_opt", "employment_authorization_document"], "stem_opt_status": ["stem_opt"],
         "cpt_opt_status": ["cpt", "post_completion_opt"], "cpt_opt_eligibility": ["cpt", "post_completion_opt"], "stem_opt_eligibility": ["stem_opt"],
         "applied_cpt_opt": ["cpt", "post_completion_opt"], "ead_held": ["employment_authorization_document"], "holds_status": ["f1_status_and_employment"],
         "country_seeking": [], "relocation": [], "relocation_needs": [], "campus_scope": ["f1_status_and_employment"]}
YN = lambda b: "Yes" if b else "No"                                                      # noqa: E731


def rule(kind: str, facts: dict, today: date, start: date | None, text: str) -> dict:
    """{'answer', 'rule', 'keys', 'reasons', 'needs': 'confirm'|'unknown'|None}. `answer` None with needs set when the facts do not support one."""
    g = lambda k: (facts.get(k) or {}).get("value")                                  # noqa: E731
    ok = lambda k: (facts.get(k) or {}).get("status") in STATUS_OK                   # noqa: E731
    unknown = lambda why, keys: {"answer": None, "rule": kind.upper() + "_UNKNOWN", "keys": keys, "reasons": [why], "needs": "unknown"}   # noqa: E731
    confirm = lambda why, keys, rid: {"answer": None, "rule": rid, "keys": keys, "reasons": why if isinstance(why, list) else [why], "needs": "confirm"}   # noqa: E731
    done = lambda ans, rid, keys, why: {"answer": ans, "rule": rid, "keys": keys, "reasons": why if isinstance(why, list) else [why], "needs": None}   # noqa: E731
    if kind == "us_citizen":
        if not ok("citizenship_countries"):
            return unknown("citizenship is not verified", ["citizenship_countries"])
        return done(YN("United States" in g("citizenship_countries")), "CITIZENSHIP_FROM_VERIFIED_FACT", ["citizenship_countries"], f"verified citizenship: {', '.join(g('citizenship_countries'))}")
    if kind in ("permanent_resident", "citizen_or_lpr"):
        if kind == "citizen_or_lpr" and ok("citizenship_countries") and "United States" in g("citizenship_countries"):
            return done("Yes", "CITIZEN_OR_LPR", ["citizenship_countries"], "verified U.S. citizenship")
        if not ok("permanent_resident"):
            return unknown("permanent residency is not verified", ["permanent_resident", "immigration_status"])
        if g("permanent_resident") is True:
            return done("Yes", "LPR_FROM_VERIFIED_FACT", ["permanent_resident"], "verified permanent residency")
        if kind == "citizen_or_lpr" and not ok("citizenship_countries"):
            return unknown("citizenship is not verified", ["citizenship_countries"])
        return done("No", "NOT_LPR_FROM_F1" if facts["permanent_resident"]["status"] == DERIVED else "LPR_FROM_VERIFIED_FACT", ["permanent_resident", "immigration_status", "citizenship_countries"],
                    "verified F-1 nonimmigrant status; no permanent residency recorded")
    if kind in ("current_authorization", "authorization_at_start", "authorization_without_sponsorship", "unrestricted_authorization"):
        if kind == "unrestricted_authorization":
            if not ok("immigration_status"):
                return unknown("immigration status is not verified", ["immigration_status"])
            if str(g("immigration_status")).upper().replace("-", "") == "F1":
                return done("No", "F1_NEVER_UNRESTRICTED", ["immigration_status"], "F-1 status never provides unrestricted employment authorization; any CPT or OPT is limited")
            return unknown("unrestricted authorization depends on a status this module does not interpret", ["immigration_status"])
        on = today if kind != "authorization_at_start" else start
        if on is None:
            return unknown("the start date is not known, so authorization on that date cannot be assessed", ["expected_graduation"])
        a = authorized_on(facts, on, today)
        if kind == "authorization_without_sponsorship":
            if a["state"] == "no":
                return done("No", "NO_AUTHORIZATION_TODAY", a["keys"], a["reasons"])
            if a["state"] == "yes" and ok("sponsorship_needed_now") and g("sponsorship_needed_now") is False:
                return done("Yes", "AUTHORIZED_NO_SPONSORSHIP_NOW", a["keys"] + ["sponsorship_needed_now"], a["reasons"])
            return confirm(a["reasons"] + ["whether this wording means now or in the future decides the answer"], a["keys"] + ["sponsorship_needed_now", "sponsorship_needed_future"], "AUTHORIZATION_WITHOUT_SPONSORSHIP_NEEDS_PERSON")
        if a["state"] == "yes":
            return done("Yes", "APPROVED_EAD_COVERS_DATE", a["keys"], a["reasons"])
        if a["state"] == "no":
            return done("No", "NO_APPROVED_AUTHORIZATION_ON_DATE", a["keys"], a["reasons"])
        if a["state"] == "employer_specific":
            return confirm(a["reasons"], a["keys"], "CPT_EMPLOYER_SPECIFIC")
        if a["state"] == "not_yet_approved":
            return confirm(a["reasons"], a["keys"], "FUTURE_AUTHORIZATION_NOT_SUPPORTED")
        return unknown("; ".join(a["reasons"]), a["keys"])
    if kind in ("sponsorship_now", "sponsorship_future", "sponsorship_now_or_future"):
        need = {"sponsorship_now": ["sponsorship_needed_now"], "sponsorship_future": ["sponsorship_needed_future"], "sponsorship_now_or_future": ["sponsorship_needed_now", "sponsorship_needed_future"]}[kind]
        miss = [k for k in need if not ok(k)]
        if miss:
            return unknown(f"{', '.join(miss)} not verified (sponsorship needs are never inferred from F-1 status alone)", need)
        vals = [bool(g(k)) for k in need]
        return done(YN(any(vals)), kind.upper() + "_FROM_VERIFIED_FACT", need, "; ".join(f"{k} = {g(k)} ({facts[k]['source']})" for k in need))
    if kind == "sponsorship_unspecified":
        return confirm("the wording does not say whether it means now or in the future, so the answer is not chosen automatically", ["sponsorship_needed_now", "sponsorship_needed_future"], "AMBIGUOUS_SPONSORSHIP_WORDING")
    if kind in ("cpt_status", "opt_status", "stem_opt_status", "cpt_opt_status"):
        which = {"cpt_status": [("CPT", "cpt_status", "cpt_start", "cpt_end")], "opt_status": [("OPT", "opt_status", "opt_ead_start", "opt_ead_end")],
                 "stem_opt_status": [("STEM OPT", "stem_opt_status", "stem_opt_ead_start", "stem_opt_ead_end")],
                 "cpt_opt_status": [("CPT", "cpt_status", "cpt_start", "cpt_end"), ("OPT", "opt_status", "opt_ead_start", "opt_ead_end")]}[kind]
        keys, reasons = [], []
        for label, sk, s_k, e_k in which:
            keys += [sk, s_k, e_k]
            if not ok(sk):
                return unknown(f"{label} status is not verified", keys)
            st = g(sk)
            if st == "approved":
                s, e = _d(g(s_k)), _d(g(e_k))
                if not (s and e and ok(s_k) and ok(e_k)):
                    return unknown(f"{label} is recorded as approved but its dates are not verified", keys)
                if s <= today <= e:
                    return done("Yes", f"{label.replace(' ', '_')}_APPROVED_AND_CURRENT", keys, f"{label} approved {s} to {e}")
                reasons.append(f"{label} approval ({s} to {e}) does not cover today")
            else:
                reasons.append(f"{label} status is {st!r}: not approved")
        return done("No", "NOT_CURRENTLY_ON_" + "_OR_".join(w[0].replace(" ", "_") for w in which), keys, reasons)
    if kind == "applied_cpt_opt":
        if not ok("cpt_opt_applications_filed"):
            return unknown("whether any CPT or OPT application was filed is not verified", ["cpt_opt_applications_filed"])
        return done(YN(g("cpt_opt_applications_filed") != "none"), "APPLICATIONS_FILED_FROM_VERIFIED_FACT", ["cpt_opt_applications_filed"], f"verified: {g('cpt_opt_applications_filed')}")
    if kind == "cpt_opt_eligibility":
        if not ok("opt_eligible_to_apply"):
            return unknown("eligibility to apply is not verified", ["opt_eligible_to_apply"])
        return done(YN(bool(g("opt_eligible_to_apply"))), "ELIGIBLE_TO_APPLY_NOT_APPROVED", ["opt_eligible_to_apply", "opt_status"], "the owner can apply; nothing is approved. 'Eligible' is never read as 'authorized'")
    if kind == "stem_opt_eligibility":
        if not ok("stem_opt_eligible"):
            return unknown("STEM OPT eligibility is not verified (it depends on the degree, an approved OPT period and an E-Verify employer)", ["stem_opt_eligible"])
        return done(YN(bool(g("stem_opt_eligible"))), "STEM_ELIGIBILITY_FROM_VERIFIED_FACT", ["stem_opt_eligible"], "verified eligibility")
    if kind == "ead_held":
        if not ok("ead_held"):
            return unknown("whether an EAD is held is not verified", ["ead_held"])
        return done(YN(bool(g("ead_held"))), "EAD_FROM_VERIFIED_FACT", ["ead_held"], f"verified: EAD held = {g('ead_held')}")
    if kind == "holds_status":
        if not ok("immigration_status"):
            return unknown("immigration status is not verified", ["immigration_status"])
        named = re.search(r"\b(h-?1b|tn|e-?3|o-?1|f-?1|green card|l-?1|j-?1)\b", text.lower())
        if named:
            want = named.group(1).replace("-", "").upper()
            return done(YN(str(g("immigration_status")).replace("-", "").upper() == want), "STATUS_COMPARED_TO_VERIFIED_FACT", ["immigration_status"], f"verified status: {g('immigration_status')}")
        return done(str(g("immigration_status")), "STATUS_TEXT_FROM_VERIFIED_FACT", ["immigration_status"], "verified status")
    if kind == "campus_scope":
        return confirm("the wording separates on-campus from off-campus employment; F-1 status treats them differently, so which one is meant decides the answer", ["immigration_status"], "CAMPUS_SCOPE_NEEDS_PERSON")
    if kind == "relocation_needs":
        return unknown("whether relocation is required for this job, or what help or cost comes with it, depends on the job and the employer's terms; no verified fact decides it (the approved answer covers willingness only)", [])
    if kind == "relocation":
        if not ok("willing_to_relocate"):
            return unknown("willingness to relocate is not verified (an owner-provided literal with no verification date)", ["willing_to_relocate"])
        return done(YN(bool(g("willing_to_relocate"))), "RELOCATION_FROM_VERIFIED_FACT", ["willing_to_relocate"], "verified preference")
    return unknown("this wording is not one of the immigration questions with a rule", [])


# --- the decision -------------------------------------------------------------------------------------------------------------------------------
def norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9' ]+", " ", (text or "").lower())).strip()[:160]


def options_hash(options) -> str:
    return hashlib.sha1("|".join(sorted(norm(o) for o in (options or []))).encode()).hexdigest()[:10] if options else ""


def policy_conditions(keys, facts: dict, cites: list[dict]) -> dict:
    return {"facts_hash": facts_hash(facts, keys), "keys": sorted(set(keys)), "guidance": {c["id"]: c.get("page_date") or c.get("retrieved_on") for c in cites}}


def find_policy(policies: dict | None, wording: str, options=None) -> dict | None:
    """A policy covers ONE exact wording. A different wording, even of the same legal question, is a different question. Options: a policy approved against a specific option
    list covers only that list; one approved without options covers the wording wherever it appears, and still needs its answer to match a real option."""
    n, oh = norm(wording), options_hash(options)
    for p in (policies or {}).values():
        if p.get("status") == "active" and p.get("wording_norm") == n and ((p.get("options_hash") or "") in ("", oh)):
            return p                                    # a policy approved without an option list covers that exact wording on any form; one approved with options covers only that list
    return None


def _pick(options, answer: str) -> str | None:
    from .answers import pick_option
    return pick_option(list(options), answer) if options else answer


RELEVANT_CONFLICT_KINDS = set(KINDS) - {"relocation", "relocation_needs", "country_seeking"}


def decide(profile: dict, text: str, options=None, *, start_date: date | None = None, today: date | None = None, kb: dict | None = None,
           policies: dict | None = None, ai_hint: str | None = None, context: dict | None = None) -> dict:
    """The full decision for one question. Never raises for a wording it does not understand; that is CANNOT_DETERMINE. `ai_hint` (a question type suggested by a
    model) is consulted only when the deterministic reading finds nothing, and then the best possible state is REQUIRES_USER_CONFIRMATION."""
    today = today or date.today()
    kb = kb if kb is not None else load_kb()
    facts = profile["facts"]
    c = classify_question(text, ai_hint)
    d = {"wording": text, "wording_norm": norm(text), "options": list(options or []), "kind": c["kind"], "classification": {k: c[k] for k in ("topics", "negated", "compound", "tense", "from_ai")},
         "state": CANNOT, "answer": None, "proposed_answer": None, "supported": False, "rule": None, "facts_used": [], "guidance": [], "reasons": [], "human_required": True,
         "policy_id": None, "profile_version": profile.get("version"), "decided_at": now_iso(), "disclaimer": DISCLAIMER, "start_date": str(start_date) if start_date else None}
    if c["kind"] is None:
        d["reasons"].append("not an immigration question this engine has a rule for")
        return d
    if c["negated"] or c["compound"]:
        d.update(state=CONFIRM, rule="NEGATED_OR_COMPOUND_WORDING")
        d["reasons"].append("the wording is " + ("negated" if c["negated"] else "a combination of several questions") + ": its meaning is never decided automatically")
        return d
    r = rule(c["kind"], facts, today, start_date, text)
    d["rule"], d["reasons"] = r["rule"], list(r["reasons"])
    d["facts_used"] = [{"key": k, "value": (facts.get(k) or {}).get("value"), "status": (facts.get(k) or {}).get("status"), "source": (facts.get(k) or {}).get("source"),
                        "docs": (facts.get(k) or {}).get("docs", [])} for k in dict.fromkeys(r["keys"]) if k in facts]
    cites, problems = guidance_for(kb, GUIDE.get(c["kind"], []), today)
    d["guidance"] = cites
    conf = conflicts(facts, today) if c["kind"] in RELEVANT_CONFLICT_KINDS else []
    pol = find_policy(policies, text, options)
    if conf and r["needs"] in ("unknown", "confirm"):
        d["state"] = CONFIRM
        d["reasons"] += [f"profile conflict: {x}" for x in conf]
        return d                                   # a profile that contradicts itself is a person's decision, whether or not a fact is also unknown
    if r["needs"] == "unknown":
        d["state"] = CANNOT
        if pol:
            d["proposed_answer"] = pol["answer"]
            d["reasons"].append("the owner approved an answer for this exact wording earlier, but the verified facts no longer decide it")
        return d
    if r["needs"] == "confirm":
        d["state"] = CONFIRM
        d["proposed_answer"] = pol["answer"] if pol else None
        from . import immigration_owner
        if (hold := immigration_owner.hold_rule(c["kind"])):
            d["owner_preference"] = hold["preferred_answer"]
        if pol:
            d["reasons"].append("the owner answered this exact wording before; the facts do not support applying it automatically, so it is offered for confirmation")
        return d
    ans = r["answer"]
    d["supported"], d["proposed_answer"] = True, ans
    picked = _pick(options, ans) if options else ans
    if options and not picked:
        d.update(state=CANNOT, supported=False)
        d["reasons"].append(f"none of the answer options expresses {ans!r}")
        return d
    d["answer"] = picked
    owner = None
    if not pol:                                     # no approval for this exact wording: has the owner approved a standing answer for this CLASS of question?
        from . import immigration_owner
        owner = immigration_owner.evaluate(c["kind"], text, facts, today, context)
        if owner and owner["applies"]:
            pol = {"id": "owner_rule:" + owner["rule"]["id"], "answer": owner["answer"], "conditions": policy_conditions(r["keys"], facts, cites)}
    blockers = []
    if c["from_ai"]:
        blockers.append("the question type came from a language model, not from the deterministic reading")
    blockers += problems
    blockers += [f"profile conflict: {x}" for x in conf]
    if not pol:
        blockers.append(f"the owner's standing rule {owner['rule']['id']} does not apply here: {owner['why_not']}" if owner else "no approved policy for this exact wording")
    else:
        d["policy_id"] = pol["id"]
        if norm(str(pol["answer"])) != norm(str(ans)) and norm(str(pol["answer"])) != norm(str(picked)):
            blockers.append(f"the approved policy says {pol['answer']!r} but the verified facts support {ans!r}: update the fact or revoke the policy")
        now_cond = policy_conditions(r["keys"], facts, cites)
        if pol["conditions"].get("facts_hash") != now_cond["facts_hash"]:
            blockers.append("the facts this policy relied on have changed since it was approved")
        if pol["conditions"].get("guidance") != now_cond["guidance"]:
            blockers.append("the official guidance this policy relied on has changed or was rechecked since it was approved")
    from . import immigration_owner
    hold = immigration_owner.hold_rule(c["kind"])
    if hold:                                        # the owner said: record my preference, but never answer this class automatically
        d["owner_preference"] = hold["preferred_answer"]
        blockers.append(f"the owner's rule {hold['id']} keeps this class of question for review (their preference: {hold['preferred_answer']!r}): {hold['why']}")
    if blockers:
        d["state"] = CONFIRM
        d["reasons"] += blockers
        d["answer"] = None if (conf or c["from_ai"]) else d["answer"]
        return d
    d.update(state=AUTO, human_required=False)
    d["reasons"].append(f"supported by verified facts and {'standing owner rule' if str(pol['id']).startswith('owner_rule:') else 'approved policy'} {pol['id']}")
    return d


def audit_record(d: dict) -> dict:
    """The audit trail entry for one decision: the question, the proposed answer, the applicant facts used, the official guidance, the rule and whether a person was needed."""
    return {"question": d["wording"][:300], "kind": d["kind"], "state": d["state"], "proposed_answer": d["proposed_answer"], "answer_used": d["answer"] if d["state"] == AUTO else None,
            "facts_used": [{"key": f["key"], "value": f["value"], "status": f["status"], "source": f["source"]} for f in d["facts_used"]],
            "guidance": [{"id": g["id"], "url": g["url"], "retrieved_on": g["retrieved_on"], "page_date": g["page_date"], "current": g["current"]} for g in d["guidance"]],
            "rule": d["rule"], "human_approval_required": d["human_required"], "policy_id": d["policy_id"], "reasons": d["reasons"][:8], "profile_version": d["profile_version"],
            "at": d["decided_at"], **({"owner_preference": d["owner_preference"]} if d.get("owner_preference") is not None else {})}


def explain(d: dict) -> str:
    """A plain explanation of a decision for the dashboard. Deterministic text built from the rule and facts; no model is asked to reach a conclusion."""
    head = {AUTO: "Answered automatically", CONFIRM: "Needs your confirmation", CANNOT: "Cannot be determined from verified facts"}[d["state"]]
    bits = [f"{head}: {d['kind'] or 'unrecognised question'}."]
    if d["proposed_answer"] is not None:
        bits.append(f"Supported answer: {d['proposed_answer']}.")
    bits += d["reasons"][:3]
    if d["guidance"]:
        bits.append("Guidance: " + "; ".join(f"{g['id']} ({g['url']}, retrieved {g['retrieved_on']})" for g in d["guidance"][:3]) + ".")
    bits.append(DISCLAIMER)
    return " ".join(bits)
