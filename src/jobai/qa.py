"""Application QA agent: the independent inspector that signs off on an application before it is submitted and
checks the outcome afterwards. Pure and deterministic (no network, no LLM, no store reads except dedupe/learn).

It never relaxes a rule to get an application through: a model-written visa answer, a skill the resume cannot
back up, or a forbidden topic answered by a model is a BLOCK, whatever else looks fine.

Verdicts (precedence): BLOCK > REVIEW > FIX > PASS.
  BLOCK  never submit: closed job, duplicate, model-written or wrong visa answer, forbidden topic answered by a
         model, resume claims a skill they do not have.
  REVIEW a human should look: employer not found on the page, visa answer from an unknown source.
  FIX    re-run / repair first: ATS bar missed, required field empty, no resume uploaded, answer differs from the
         profile, placeholder text in an essay.
"""
from __future__ import annotations

import re
from typing import Any

from . import eligibility, formdiag
from .answers import norm_q

# Points removed from the 100-point score when a check fails (BLOCK-class 60 so one block always scores <= 40).
WEIGHTS = {
    "resume_claims": 60, "resume_integrity": 60, "ats": 20, "job_active": 60, "right_employer": 30, "required_complete": 25,
    "resume_uploaded": 30, "answers_consistent": 25, "visa_answers": 60, "forbidden_by_model": 60,
    "duplicate": 60, "no_placeholder_text": 20,
}
MIN_COVERAGE = 85
_RANK = {"": 0, "FIX": 1, "REVIEW": 2, "BLOCK": 3}
STATS_KEY, RECENT_KEY, MAX_RECENT, MAX_FAIL_KEYS = "qa_stats", "qa_recent", 30, 40

AMBIGUOUS = {"go", "lambda", "spring"}              # real words: only trusted inside a skill list, not free text
CORP = {"inc", "llc", "ltd", "corp", "corporation", "co", "company", "plc", "gmbh", "lp", "llp", "the"}

VISA_Q = re.compile(r"sponsor|\bvisa\b|work authori[sz]ation|authori[sz]ed to work|eligible to work|(legally|currently) (authori[sz]ed|permitted)|"
                    r"right to work|\bcitizen|clearance|\bu\.?s\.? person|export control|\bitar\b|immigration|work permit|employment authori[sz]ation", re.I)
OWNER_CONFIRMED_KEY = "owner_confirmed_wordings"   # list of normalised question wordings the owner explicitly confirmed, kept inside qa_memory (no "__": Firestore reserves it; norm_q never yields "_")
OWNER_CONFIRMED = {"opt-eligible", "not-applied-cpt-opt", "future-authorization", "sponsorship-now", "citizenship-country"}
VISA_SOURCES = {"sponsorship": "requires_sponsorship", "auth-without-sponsorship": "~requires_sponsorship",
                "work-authorization": "authorized_to_work_us", "us-person": "us_person", "clearance": "clearance",
                "citizenship": "us_citizen", "visa-status": "citizenship_text"}
PLACEHOLDER = re.compile(r"^\s*(n/?a|na|tbd|none|null|undefined|todo|xxx+)\s*$|lorem|\[|\{\{|\}\}|\bundefined\b|\bnull\b|\btbd\b|\bn/a\b|"
                         r"\byour (name|company)\b|\binsert\b", re.I)
THIRD_PARTY = re.compile(r"referr|employee|supervisor|manager|recruiter|reference|emergency|relative|friend|colleague|spouse|parent|guardian|beneficiar|name of (the|your|a)\\b", re.I)   # 'the full name of the referring employee' is not THEIR name
FIELD_SOURCES = {"first-name": "first_name", "preferred-name": "first_name", "last-name": "last_name", "full-name": "full_name",
                 "email": "email", "phone": "phone", "school": "school", "grad-date": "grad_date", "gpa": "gpa"}
FIELD_KEYWORDS = [(r"first name|given name", "first_name"), (r"last name|surname|family name", "last_name"),
                  (r"full name|legal name|your name", "full_name"), (r"e-?mail", "email"), (r"phone|mobile|telephone", "phone"),
                  (r"\bgpa\b|grade point", "gpa"), (r"graduat", "grad_date"), (r"school|university|college|institution", "school")]


def _res(name: str, ok: bool, level: str, detail: str) -> dict:
    sev = "info" if ok else ("warn" if level == "REVIEW" else "fail")
    return {"name": name, "ok": ok, "severity": sev, "detail": detail, "level": "" if ok else level}


def _norm(s: Any) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", str(s or "").lower())).strip()


def _filled(qa: list[dict]) -> list[dict]:
    return [r for r in qa if r.get("status") == "filled" and r.get("source") != "none"]


# ---- resume ----------------------------------------------------------------------------------------------
def _skill_norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.lower().strip())


def _allowed_skills() -> set[str]:
    """Skills they may claim: MY_SKILLS, the verified-evidence skills (SKILL_SINCE) and everything in the owner's
    master resume bank."""
    from .filters import MY_SKILLS
    ok = {_skill_norm(s) for s in MY_SKILLS}
    try:
        from .answers import SKILL_ALIAS, SKILL_SINCE
        ok |= set(SKILL_SINCE) | set(SKILL_ALIAS) | set(SKILL_ALIAS.values())
    except ImportError:
        pass
    try:
        from . import bank
        for _group, items in bank.SKILL_GROUPS:
            for it in items:
                ok |= {_skill_norm(it), _skill_norm(re.sub(r"\s*\(.*?\)", "", it))}
                ok |= {_skill_norm(x) for x in re.findall(r"\((.*?)\)", it)}
        for k, v in bank.ALIASES.items():
            ok |= {_skill_norm(k), *(_skill_norm(x) for x in v)}
    except ImportError:
        pass
    return ok


def check_resume_claims(resume: dict) -> dict:
    from .filters import OTHER_SKILLS, _present
    allowed = _allowed_skills()
    gaps = {s for s in OTHER_SKILLS if s not in allowed}
    edits = (resume or {}).get("edits") or {}
    items: list[str] = []
    for g in edits.get("skills") or []:
        items += [str(x) for x in (g.get("items") or [])] if isinstance(g, dict) else [str(g)]
    prose = [str((resume or {}).get("text") or ""), str(edits.get("summary") or "")]
    for p in edits.get("projects") or []:
        prose += [str(b) for b in (p.get("bullets") or [])] if isinstance(p, dict) else []
    bad = sorted({s for it in items if _skill_norm(it) not in allowed for s in gaps if _present(s, it)}
                 | {s for t in prose for s in gaps - AMBIGUOUS if _present(s, t)})
    if bad:
        return _res("resume_claims", False, "BLOCK", f"resume claims skill(s) the applicant cannot back up: {', '.join(bad)}")
    return _res("resume_claims", True, "", f"{len(items)} listed skills are supported")


def check_resume_integrity(job: dict, resume: dict, qa: list[dict]) -> dict:
    """The finished PDF, not just its source: every word is approved, it names the applicant, it was tailored to THIS job and posting, it is the file
    that was built, and (when the form recorded it) the file the form uploaded. A failure blocks the application."""
    if not (resume or {}).get("pdf"):
        return {**_res("resume_integrity", True, "", "no PDF in the result to verify; the claim check still applies"), "severity": "warn"}
    from . import resume_gate
    from .config import load_config
    uploaded = next((r for r in qa if r.get("source") == "resume" and r.get("status") == "filled" and r.get("file_sha256")), None)
    try:
        bad = resume_gate.failed(resume_gate.verify(job, resume, load_config(), uploaded))
    except Exception as e:  # noqa: BLE001 - a resume that cannot be verified is not sent
        return _res("resume_integrity", False, "FIX", f"the resume could not be verified ({type(e).__name__}: {str(e)[:80]})")
    if bad:
        return _res("resume_integrity", False, "BLOCK", "resume failed verification: " + "; ".join(c["detail"] for c in bad)[:300])
    return _res("resume_integrity", True, "", "resume claims, applicant, job, file, upload and readability verified")


def check_ats(resume: dict) -> dict:
    cov, ok = (resume or {}).get("coverage"), bool((resume or {}).get("ok"))
    if not resume:
        return _res("ats", False, "FIX", "no tailored resume result to check")
    if not ok or (cov is not None and cov < MIN_COVERAGE):
        why = "; ".join((resume.get("problems") or [])[:2]) or f"keyword coverage {cov}% is below {MIN_COVERAGE}%"
        return _res("ats", False, "FIX", f"resume fails the ATS bar: {why}")
    if cov is None:
        return {**_res("ats", True, "", "resume ok, coverage not reported"), "severity": "warn"}
    return _res("ats", True, "", f"ATS keyword coverage {cov}%")


# ---- page ------------------------------------------------------------------------------------------------
def check_job_active(page: dict) -> dict:
    from .legit import is_closed
    if page.get("closed") or is_closed(page.get("body_text") or ""):
        return _res("job_active", False, "BLOCK", "the posting is closed or gone")
    return _res("job_active", True, "", "posting is still open")


def check_right_employer(job: dict, page: dict) -> dict:
    body = (page.get("body_text") or "")[:20000]
    toks = [t for t in _norm(job.get("company")).split() if t not in CORP]
    if not toks or not body.strip():
        return _res("right_employer", True, "", "no page text or company to compare")
    hay = f" {_norm(page.get('title'))} {_norm(body)} "
    phrase = " ".join(toks)
    compact = "".join(toks)
    url_hay = re.sub(r"[^a-z0-9]", "", f"{page.get('url', '')} {page.get('title', '')}".lower())
    if f" {phrase} " in hay or all(f" {t} " in hay for t in toks) or compact in url_hay:
        return _res("right_employer", True, "", f"{job.get('company')} appears on the page")
    return _res("right_employer", False, "REVIEW", f"the page never mentions {job.get('company')}; it may be a different employer")


# ---- form answers ----------------------------------------------------------------------------------------
def check_required_complete(qa: list[dict]) -> dict:
    miss = [r.get("question") or "(unlabeled)" for r in qa if r.get("required") and r.get("status") != "filled"
            and not (r.get("type") == "checkbox" and r.get("status") == "skipped")
            and not (r.get("status") == "skipped" and formdiag.COND_Q.match(r.get("question") or ""))]
    if miss:
        return _res("required_complete", False, "FIX", f"{len(miss)} required field(s) not filled: " + "; ".join(m[:60] for m in miss[:5]))
    return _res("required_complete", True, "", "all required fields filled")


def check_live_required(page: dict) -> dict:
    """The page itself says which required controls are still empty. The engine can only report the questions it saw; the live
    page covers the ones it did not (custom widgets, buttons, anything drawn in an unexpected way)."""
    miss = page.get("empty_required")
    if miss is None:
        return _res("live_required", True, "", "live page check not available")
    if miss:
        return _res("live_required", False, "FIX", f"{len(miss)} required field(s) still empty on the live page: " + "; ".join(str(m)[:60] for m in miss[:5]))
    return _res("live_required", True, "", "no required field is empty on the live page")


def check_resume_uploaded(qa: list[dict]) -> dict:
    if any(r.get("source") == "resume" and r.get("status") == "filled" for r in qa):
        return _res("resume_uploaded", True, "", "tailored resume uploaded")
    return _res("resume_uploaded", False, "FIX", "no resume upload was recorded as filled")


def _same(field: str, ans: str, profile: dict) -> bool:
    want = str(profile.get(field, "")).strip()
    if not want:
        return True                                       # nothing to compare against
    a = ans.strip()
    if field == "phone":
        d, w = re.sub(r"\D", "", a)[-10:], re.sub(r"\D", "", str(profile.get("phone_digits") or want))[-10:]
        return d == w
    if field == "email":
        return a.lower() == want.lower()
    if field == "gpa":
        m = re.search(r"\d+(?:\.\d+)?", a[:15])
        return m is None or abs(float(m.group()) - float(want)) < 0.005
    if field == "grad_date":
        year = str(profile.get("grad_year") or want[-4:])
        month_ok = re.search(r"may|\b0?5\b", a, re.I) or not re.search(r"jan|feb|mar|apr|jun|jul|aug|sep|oct|nov|dec", a, re.I)
        return (year in a or not re.search(r"\d{4}", a)) and bool(month_ok)
    if field == "school":                                 # any school in the profile's education list counts: a form with several
        aw = set(_norm(a).split()) - {"of", "the", "at"}    # education entries (LinkedIn) lists the secondary schools too
        if not aw:
            return False
        for name in [want, *_profile_schools(profile)]:
            sw = set(_norm(name).split()) - {"of", "the", "at"}
            if sw and len(sw & aw) / len(aw) >= 0.5:
                return True
            initials = "".join(w[0] for w in _norm(name).split() if w not in {"of", "the", "at", "and"})
            if len(initials) >= 3 and aw == {initials}:   # the school's initials ("Example State University" -> "esu")
                return True
        return False
    allowed = {_norm(want)} | ({_norm(profile["legal_name"])} if field == "full_name" and profile.get("legal_name") else set())
    return _norm(a) in allowed


def _profile_schools(profile: dict) -> list[str]:
    """Every school named in the applicant's education list (profile.yml), with its short name and aliases. A profile dict may carry its own
    list under "schools"; otherwise the loaded profile.yml is read. Unreadable or missing: no extra schools (the primary school still counts)."""
    if isinstance(profile.get("schools"), (list, tuple)):
        return [str(s) for s in profile["schools"] if s]
    try:
        from . import profile as _p
        out = []
        for e in _p.current().data.get("education") or []:
            if isinstance(e, dict):
                out += [e.get("school"), e.get("school_short"), *(e.get("school_aliases") or [])]
        return [str(s) for s in dict.fromkeys(out) if s]
    except Exception:  # noqa: BLE001
        return []


def check_answers_consistent(profile: dict, qa: list[dict]) -> dict:
    bad = []
    for r in _filled(qa):
        field = FIELD_SOURCES.get(r.get("source", ""))
        q = (r.get("question") or "").lower()
        ans = str(r.get("answer", ""))
        if field is None and r.get("source") not in VISA_SOURCES and r.get("type") != "file" and not _polarity(ans) \
                and "high school" not in q:
            field = None if THIRD_PARTY.search(q) else next((f for rx, f in FIELD_KEYWORDS if re.search(rx, q)), None)
            if (field == "email" and "@" not in ans) or (field == "phone" and len(re.sub(r"\D", "", ans)) < 7):
                field = None                                  # "phone type", "email preferences": not the value itself
        if field and field in profile and not _same(field, ans, profile):
            bad.append(f"{field}: form has {str(r.get('answer'))[:40]!r}, profile has {str(profile[field])[:40]!r}")
    if bad:
        return _res("answers_consistent", False, "FIX", "answer differs from profile: " + "; ".join(bad[:4]))
    return _res("answers_consistent", True, "", "identity answers match the profile")


def _visa_kind(text: str) -> str | None:
    t = text.lower()
    if re.search(r"authori[sz]ed.{0,80}without.{0,30}sponsor|work.{0,50}without.{0,40}sponsor", t):
        return "auth-without-sponsorship"
    if re.search(r"sponsor|\bvisa\b", t):
        return "sponsorship"
    if re.search(r"authori[sz]ed to work|eligible to work|authori[sz]ation|(legally|currently) permitted|right to work|work permit", t):
        return "work-authorization"
    if re.search(r"\bu\.?s\.? person|export control|\bitar\b", t):
        return "us-person"
    if "clearance" in t:
        return "clearance"
    if "citizen" in t:
        return "citizenship"
    return None


def _polarity(ans: str) -> str | None:
    a = ans.strip().lower()
    if re.match(r"(yes|true|checked)\b", a):
        return "yes"
    if re.match(r"(no|false|left unchecked)\b", a):
        return "no"
    return None


def _expected(source_or_kind: str, profile: dict) -> str | None:
    key = VISA_SOURCES.get(source_or_kind)
    if not key or key == "citizenship_text":
        return None
    inv = key.startswith("~")
    val = str(profile.get(key.lstrip("~"), "No")).strip().lower()
    val = ("no" if val.startswith("y") else "yes") if inv else ("yes" if val.startswith("y") else "no")
    return val


def check_visa_answers(profile: dict, qa: list[dict]) -> dict:
    block, review = [], []
    enforce = (profile.get("_immigration") or {}).get("mode") == "enforce"
    for r in _filled(qa):
        q = r.get("question") or ""
        k = eligibility.classify(q)
        a = r.get("auth")
        if a is not None and enforce:
            if a.get("state") != "AUTO_ANSWER_APPROVED" or r.get("source") != "immigration-engine":
                block.append(f"immigration question {q[:50]!r} was answered without the engine's approval ({a.get('state')})")
            continue                                          # approved by the engine: verified facts plus an approved policy for this exact wording
        if enforce and r.get("source") != "immigration-engine" and __import__("jobai.immigration", fromlist=["x"]).classify_question(q)["kind"] is not None:
            block.append(f"immigration question {q[:50]!r} was answered outside the engine")
            continue
        if k in ("ead", "cpt-opt") and _polarity(str(r.get("answer", ""))) == "yes":          # never claim CPT, OPT or an approved EAD
            block.append(f"answer {str(r.get('answer'))[:20]!r} to {q[:50]!r} claims CPT/OPT/EAD authorization the owner does not have")
            continue
        if r.get("source") == "memory" and norm_q(q) in set((profile.get("_memory") or {}).get(OWNER_CONFIRMED_KEY) or []):
            continue                                          # the owner explicitly confirmed this exact wording (e.g. 'legally eligible to work in the country where this role is located' = Yes)
        if r.get("source") in OWNER_CONFIRMED:
            continue                                          # answered from the owner's own confirmed statements about CPT/OPT timing (eligibility.py)
        if k == "country-seeking" and r.get("source") == "memory":
            continue                                          # where they intend to work is a stated preference, confirmed by the owner; the authorization question is checked separately
        if not VISA_Q.search(q) and r.get("source") not in VISA_SOURCES:
            continue
        src, ans, tag = r.get("source", ""), str(r.get("answer", "")), q[:50]
        if src.startswith("llm") or src == "memory-unverified":
            block.append(f"visa/eligibility question {tag!r} was answered by a model ({src})")
        elif src in VISA_SOURCES or src == "memory":
            kind = src if src in VISA_SOURCES else _visa_kind(q)
            want, got = _expected(kind or "", profile), _polarity(ans)
            if want and got and want != got:
                block.append(f"answer {ans[:20]!r} to {tag!r} contradicts the profile (should be {want})")
            elif src == "visa-status" and profile.get("us_citizen", "No") == "No" and re.search(r"\bu\.?s\.? citizen\b(?!.*non)|green card|permanent resident", ans, re.I) \
                    and not re.search(r"non-?u|not a", ans, re.I):
                block.append(f"citizenship answer {ans[:30]!r} contradicts the profile")
            elif src == "memory" and not (want and got):
                review.append(f"remembered answer to {tag!r} cannot be verified against the profile")
        else:
            review.append(f"visa/eligibility question {tag!r} answered by unknown source {src!r}")
    if block:
        return _res("visa_answers", False, "BLOCK", "; ".join(block[:3]))
    if review:
        return _res("visa_answers", False, "REVIEW", "; ".join(review[:3]))
    return _res("visa_answers", True, "", "eligibility answers come from rules and match the profile")


def check_forbidden_by_model(qa: list[dict]) -> dict:
    from .llm_assist import FORBIDDEN
    hits = [r.get("question", "")[:60] for r in qa if str(r.get("source", "")).startswith("llm") and r.get("status") == "filled"
            and FORBIDDEN.search(r.get("question") or "")]
    if hits:
        return _res("forbidden_by_model", False, "BLOCK", "a model answered a forbidden topic: " + "; ".join(hits[:3]))
    return _res("forbidden_by_model", True, "", "no model answers on forbidden topics")


def check_duplicate(job: dict, store: Any) -> dict:
    if store is None:
        return _res("duplicate", True, "", "no store given, duplicate check skipped")
    try:
        from jobai import dedupe
    except ImportError:
        return _res("duplicate", True, "", "dedupe module not available, check skipped")
    from .store import SUBMITTED_STATUSES
    try:
        dup = dedupe.find_duplicate(store, job)
    except Exception as e:  # noqa: BLE001 - a broken dedupe must not crash the QA run
        return _res("duplicate", True, "", f"dedupe errored ({type(e).__name__}), check skipped")
    if dup and dup.get("id") != job.get("id") and dup.get("status") in SUBMITTED_STATUSES:
        return _res("duplicate", False, "BLOCK", f"already applied: {dup.get('company')} {dup.get('title')} ({dup.get('status')})")
    return _res("duplicate", True, "", "no earlier application found")


def check_no_placeholder_text(qa: list[dict]) -> dict:
    bad = [r.get("question", "")[:50] for r in _filled(qa) if r.get("type") != "file"
           and (r.get("type") == "textarea" or r.get("source") == "llm-text" or len(str(r.get("answer", ""))) > 80)
           and PLACEHOLDER.search(str(r.get("answer", "")))]
    if bad:
        return _res("no_placeholder_text", False, "FIX", "placeholder text in answer to: " + "; ".join(bad[:3]))
    return _res("no_placeholder_text", True, "", "no placeholder text in long answers")


# ---- public API ------------------------------------------------------------------------------------------
def pre_submission(job: dict, profile: dict, qa_rows: list[dict], resume: dict, page: dict, store: Any = None) -> dict:
    job, profile, qa, page = job or {}, profile or {}, qa_rows or [], page or {}
    checks = [check_resume_claims(resume), check_resume_integrity(job, resume, qa), check_ats(resume), check_job_active(page), check_right_employer(job, page),
              check_required_complete(qa), check_live_required(page), check_resume_uploaded(qa), check_answers_consistent(profile, qa),
              check_visa_answers(profile, qa), check_forbidden_by_model(qa), check_duplicate(job, store),
              check_no_placeholder_text(qa)]
    failed = [c for c in checks if not c["ok"]]
    top = max((c["level"] for c in failed), key=_RANK.get, default="")
    score = max(0, min(100, 100 - sum(WEIGHTS.get(c["name"], 10) for c in failed)))
    return {"verdict": top or "PASS", "score": score, "checks": checks, "reasons": [c["detail"] for c in failed]}


def post_submission(job: dict, outcome: dict) -> dict:
    o = outcome or {}
    page, aid, mail = bool(o.get("confirmation_page")), o.get("application_id"), bool(o.get("confirmation_email"))
    ev = ([f"confirmation page shown for {(job or {}).get('company', 'the job')}"] if page else []) \
        + ([f"application id {aid}"] if aid else []) + (["confirmation email received"] if mail else [])
    if page and (aid or mail):
        verified = "confirmed"
    elif page or aid or mail:
        verified = "likely"
    elif re.search(r"submit(ted)? (button )?clicked|clicked submit", str(o.get("reason", "")), re.I):
        verified, ev = "unconfirmed", ["submit was clicked but no confirmation page, id or email was seen"]
    else:
        verified, ev = "failed", [f"no sign the application went through: {str(o.get('reason') or 'no reason given')[:120]}"]
    return {"verified": verified, "evidence": ev}


def _one_line(result: dict, outcome: str) -> str:
    ok = {c["name"] for c in result.get("checks", []) if c.get("ok")}
    if result.get("verdict") == "PASS":
        body = "resume claims supported, required fields complete." if {"resume_claims", "required_complete"} <= ok else "all checks passed."
    else:
        body = "; ".join(result.get("reasons", [])[:2])[:240] or "see checks."
    return f"{result.get('verdict', '?')} (score {result.get('score', 0)}): {body}" + (f" Outcome: {outcome}." if outcome else "")


def learn(store: Any, job: dict, result: dict, outcome: str) -> None:
    from .store import now_iso
    stats = store.get_setting(STATS_KEY, {}) or {}
    verdicts, fails = dict(stats.get("verdicts", {})), dict(stats.get("failures", {}))
    verdicts[result.get("verdict", "?")] = verdicts.get(result.get("verdict", "?"), 0) + 1
    for c in result.get("checks", []):
        if not c.get("ok"):
            if c["name"] in fails or len(fails) < MAX_FAIL_KEYS:
                fails[c["name"]] = fails.get(c["name"], 0) + 1
    store.set_setting(STATS_KEY, {"checked": int(stats.get("checked", 0)) + 1, "verdicts": verdicts, "failures": fails})
    recent = list(store.get_setting(RECENT_KEY, []) or [])
    recent.append({"ts": now_iso(), "company": (job or {}).get("company"), "verdict": result.get("verdict"),
                   "reasons": [str(r)[:140] for r in result.get("reasons", [])[:3]]})
    store.set_setting(RECENT_KEY, recent[-MAX_RECENT:])
    store.add_event((job or {}).get("id"), "agent", agent="QA agent", company=(job or {}).get("company"),
                    title=(job or {}).get("title"), text=_one_line(result, outcome)[:500])


def summary(store: Any) -> dict:
    stats = store.get_setting(STATS_KEY, {}) or {}
    v = stats.get("verdicts", {})
    top = sorted(stats.get("failures", {}).items(), key=lambda kv: (-kv[1], kv[0]))[:5]
    return {"checked": int(stats.get("checked", 0)), **{k: int(v.get(k, 0)) for k in ("PASS", "FIX", "REVIEW", "BLOCK")},
            "top_failures": top, "recent": list(store.get_setting(RECENT_KEY, []) or [])}
