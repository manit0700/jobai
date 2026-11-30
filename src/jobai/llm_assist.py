"""Gemini help for application questions the rules cannot answer (essays, experience questions,
free-text and multiple-choice). Guardrails: only verified facts, never legal/eligibility/salary
questions, answers that mention skills the applicant lacks are rejected, and any doubt returns None
(the job is then held, as before). Long text (essays, cover letters, textareas) that passes every check is used only under the
owner's approved writing policy (writing_policy.py); otherwise it is kept as a draft pending approval and the question stays held."""
from __future__ import annotations

import re

from . import evidence, learning, llm, profile_kb
from .answers import Answer, build_profile, norm_q, pick_option
from .config import Config
from .filters import MY_SKILLS, OTHER_SKILLS, _present

# Never let a model answer these. Rules or the owner decide, otherwise the job is held.
FORBIDDEN = re.compile(
    r"\bcitizen|clearance|\bcriminal|\bconvict|\bfelon|\barrest|misdemeanor|\bdisabilit|\bveteran|\bgender\b|\brace\b|"
    r"\bethnic|\breligio|\bpregnan|\bmedical\b|health (condition|status|issue|insurance|history)|\bdrug (test|screen|use)|"
    r"background (check|screen)|\bauthori[sz]ed? to work|work authori[sz]ation|\bsponsor|\bvisa\b|immigration|non-?compete|"
    r"conflict of interest|government official|\bpolitical|\blawsuit|bankrupt|date of birth|\bdob\b|\bage\b|\bssn\b|"
    r"social security|\bpassword|signature|e-?sign|\bsalary|compensation|pay (rate|range|expect)|expected pay|"
    r"hourly rate|years of (experience|work) (with|in|using)|how many years|"
    r"\bfluen|\bproficien\w* in|native speaker|speak (english|german|spanish|french|hindi|gujarati|mandarin)|language skills|"
    r"employment[- ]eligib\w*|eligib\w* (countr|to work|for employment)|right to work|(legally|lawfully) (able|entitled|permitted|eligible)|"
    r"work (permit|visa|status)|permanent resident|green card|"
    r"expected to be available|available (for|to attend) (meetings?|calls?)|time ?zone overlap|overlap (with|in) (working )?hours", re.I)


def _facts_text() -> str:
    """The prose facts block (bank.yml llm_facts, with {skills} filled from MY_SKILLS). Without one, only the profile's own lines are used."""
    from . import profile as _profile
    skills = ", ".join(sorted(MY_SKILLS))
    tmpl = _profile.current().bank_get("llm_facts")
    if tmpl:
        return str(tmpl).replace("{skills}", skills)
    p = _profile.answer_profile()
    head = ". ".join(x for x in (p["full_name"], ", ".join(y for y in (p["degree"], p["school"]) if y),
                                  f"graduating {p['grad_date']}" if p["grad_date"] else "") if x)
    return (head + ".\n" if head else "") + "Skills the applicant really has: " + skills + "."


FACTS = _facts_text()

_KB_CACHE: dict = {}


def _signature_name() -> str:
    from . import profile as _profile
    return _profile.signature()["name"] or "the applicant's name"


def _kb(cfg: Config) -> list:
    """Resume + owner-verified profile + GitHub facts, plus the older prose paragraph (tier 'prose': never a source of numbers)."""
    if "k" not in _KB_CACHE:
        prose = [profile_kb.Fact(f"prose.{i}", ln.strip("- ").strip(), "prose", "llm_assist.FACTS", set())
                 for i, ln in enumerate(FACTS.splitlines()) if len(ln.strip()) > 40]
        _KB_CACHE["k"] = profile_kb.load_facts(build_profile(cfg)) + prose
    return _KB_CACHE["k"]


def _system_text() -> str:
    from . import profile as _profile
    p = _profile.answer_profile()
    who = p["full_name"] or "the applicant"
    if p["willing_to_relocate"] == "Yes":
        pref = "they are open to relocating anywhere, so choose the first reasonable option" + (f", favoring {p['state_name']} if present." if p["state_name"] else ".")
    else:
        pref = "set answer to null; the owner decides."
    return SYSTEM_TEMPLATE.replace("{who}", who).replace("{preference}", pref)


SYSTEM_TEMPLATE = """You fill in a job application for {who}. Answer ONLY from the verified facts, each tagged with an [id]. Rules:
- First person, plain, specific, no buzzwords, no flattery, no 'passionate'. Do not invent facts, numbers, employers, or skills.
- Use the job description only for facts about the role. Say nothing about the company that the posting does not say.
- Essays: 60 to 120 words, concrete, tie one or two of their real projects to the role.
- "Why this company / why this role": answer from what the role does according to the job description and why their real projects fit it. Do not claim knowledge of the company's mission, culture, or products beyond what the posting says; do not refuse these.
- Multiple choice: reply with exactly one of the given options.
- Preference questions where any answer is acceptable (which office, which team, preferred location): {preference}
- Yes/no questions about what they have done or hold: answer Yes only when a cited fact shows it; answer No only when a cited fact rules it out; when the facts are silent, the answer is null. Silence is never a No.
- Never name a technology that is not in their skill list when talking about themselves. When describing the role, speak about its duties and goals rather than listing tools they lack.
- If the question asks for something not in the facts, a number you cannot support, or anything legal, medical, financial or personal, set answer to null.
Reply as JSON: {"answer": string or null, "confidence": number 0 to 1, "sources": [the ids of the facts the answer rests on],
"evidence": [{"id": a cited fact id, "quote": words copied EXACTLY from that fact}], "support": "supported" | "contradicted" | "insufficient"}.
For a Yes/No answer, "supported" means a fact shows it is true, "contradicted" means a fact shows the opposite; "insufficient" means answer null.
Every number, employer, credential and technology you state about them must appear in a fact you cite. Nothing cited means answer null."""
SYSTEM = _system_text()


_FIRST_PERSON = re.compile(r"\b(i|i'm|i've|i'd|my|me|mine)\b", re.I)


def _mentions_unlisted_skill(text: str) -> bool:
    """True when the answer CLAIMS a skill they lack. Naming a technology while describing what the role
    involves is fine; a first-person sentence that mentions one is rejected."""
    gaps = OTHER_SKILLS - MY_SKILLS
    for sentence in re.split(r"(?<=[.!?])\s+|\n", text):
        if _FIRST_PERSON.search(sentence) and any(_present(g, sentence) for g in gaps):
            return True
    return False


_CHOICE = ("select", "radio", "combobox")
_WIDGETS = ("text", "textarea", "select", "radio", "combobox", "number", "email", "tel", "url", "date")
_YESNO = re.compile(r"^\s*(yes|no|true|false)\b", re.I)


def _verify_evidence(r: dict, by_id: dict) -> list[dict] | None:
    """Every quote the model gives must be a substring of the fact it names. Returns the verified quotes, or None when any is invented."""
    out = []
    for e in r.get("evidence") or []:
        f = by_id.get(e.get("id"))
        q = re.sub(r"\s+", " ", str(e.get("quote", ""))).strip().lower()
        if not f or not q or q not in re.sub(r"\s+", " ", f.text).lower():
            return None
        out.append({"id": f.id, "quote": str(e["quote"])[:160]})
    return out


def assist(store, cfg: Config, job: dict, field: dict, why: dict | None = None) -> Answer | None:
    """`why` (optional) receives {"route": ..., "reason": ...} so callers can show why a question was escalated."""
    why = why if why is not None else {}
    label = (field.get("label") or field.get("name") or "").strip()
    ftype, options = field.get("type", "text"), field.get("options") or []
    if not label or FORBIDDEN.search(label) or ftype in ("file", "checkbox"):
        why.update(route="escalate", reason="forbidden_topic" if label and FORBIDDEN.search(label) else "not_a_text_question")
        return None
    if ftype not in _WIDGETS or (ftype in _CHOICE and not options):
        why.update(route="escalate", reason="unsupported_widget" if ftype not in _WIDGETS else "choice_field_without_options")
        return None
    route, kind = profile_kb.triage(label, ftype, options)
    if route == "escalate":
        why.update(route=route, reason=kind)
        return None
    d = evidence.decide(label, options, evidence.load_ledger())                # factual questions are decided from typed evidence, not by a model
    if d.status != evidence.PASS:
        why.update(route="evidence" if d.status == evidence.ANSWER else "escalate", reason=d.reason, category=d.category, evidence=d.evidence)
        if d.status == evidence.ESCALATE or not d.answer:
            return None
        pick = evidence.strict_option(options, d.answer) if options else d.answer
        if not pick:
            why.update(route="escalate", reason=f"the answer '{d.answer}' is not one of the form's options")
            return None
        return Answer(pick, "evidence")
    kb = _kb(cfg)
    key, short = norm_q(label), ftype != "textarea" and not re.search(r"cover letter", label, re.I)
    cached = (store.get_setting("answer_cache", {}) or {}).get(key) if short else None
    cached_facts = [f for f in kb if f.id in set((cached or {}).get("sources", []))]
    if cached and cached.get("hash") == profile_kb.facts_hash(cached_facts) and cached.get("sources") and not profile_kb.unsupported_ranking(label, cached_facts):
        pick = evidence.strict_option(options, cached["value"]) if options else cached["value"]
        if pick:
            why.update(route="reuse", reason="verified answer reused", sources=cached["sources"])
            return Answer(pick, "llm-choice" if options else "llm-text")
    got = profile_kb.retrieve(kb, f"{label} {job.get('title', '')}", k=8)
    facts_block = "\n".join(f"[{f.id}] ({f.tier}) {f.text}" for f in got)
    prompt = (f"Job: {job.get('title', '')} at {job.get('company', '')}.\n"
              f"Job description (may be partial):\n{(job.get('description') or '')[:1800]}\n\n"
              f"Verified facts about the applicant:\n{facts_block}\n\n"
              f"Question: {label}\nField type: {ftype}\n"
              + (f"Options: {options}\n" if options else ""))
    cover = bool(re.search(r"cover letter", label, re.I)) and ftype in ("text", "textarea")
    if cover:
        prompt += ("\nWrite a cover letter of 150 to 200 words in three short paragraphs: why this role fits the applicant's real projects, one concrete "
                   "project result with a number from the facts, and a close. No salutation placeholders; start with 'Dear Hiring Team,' "
                   f"and end with '{_signature_name()}'. Do not mention visa status.")
    r = llm.try_json(store, cfg, prompt, SYSTEM, max_tokens=900 if cover else 700)
    if not r or r.get("answer") in (None, ""):
        why.update(route="escalate", reason="no_supported_answer")
        return None
    try:
        conf = float(r.get("confidence", 0))
    except (TypeError, ValueError):
        conf = 0.0
    ans = str(r["answer"]).strip()
    if conf < 0.6 or len(ans) > 1800 or _mentions_unlisted_skill(ans):
        why.update(route="escalate", reason="low_confidence_or_unlisted_skill")
        return None
    by_id = {f.id: f for f in kb}
    cited = [by_id[i] for i in (r.get("sources") or []) if i in by_id]
    problems = profile_kb.validate(ans, cited, label, _mentions_unlisted_skill) + profile_kb.unsupported_claims(label, ans, cited)
    quotes = _verify_evidence(r, by_id)
    if quotes is None:
        problems.append("a quoted piece of evidence does not appear in the fact it names")
    problems += profile_kb.unsupported_names(ans, cited, label, job.get("description") or "")
    problems += profile_kb.unsupported_ranking(label, cited)
    factual_yn = bool(_YESNO.match(ans)) or (options and evidence.strict_option(options, ans) and _YESNO.match(evidence.strict_option(options, ans) or ""))
    if factual_yn:                                                           # Yes/No about the applicant: evidence required, and silence is never a No
        support = str(r.get("support", "")).lower()
        if support not in ("supported", "contradicted") or not quotes:
            problems.append("a Yes/No answer needs a quoted fact that shows it; no evidence means escalate")
        if quotes and not any(profile_kb.quote_bears_on(q["quote"], label, options) for q in quotes):
            problems.append("the quoted evidence does not bear on what the question asks")
        if quotes and re.match(r"\s*(yes|true)", ans, re.I):
            problems += profile_kb.uncovered_clauses(label, [q["quote"] for q in quotes])
        if support in ("supported", "contradicted") and quotes and _YESNO.match(ans) and re.match(r"\s*(no|false)", ans, re.I) and support != "contradicted":
            problems.append("a No needs a fact that rules the thing out, not just the absence of one")
        if support in ("supported", "contradicted") and quotes and _YESNO.match(ans) and re.match(r"\s*(yes|true)", ans, re.I) and support != "supported":
            problems.append("a Yes needs a fact that shows it")
    if problems:
        why.update(route="escalate", reason="validation_failed", problems=problems[:3])
        return None
    why.update(route="generate", reason=kind, sources=[f.id for f in cited], evidence=quotes or [])
    if options:
        pick = evidence.strict_option(options, ans)                         # only an option that really exists on the form, never a fuzzy match
        if pick and short and not factual_yn:
            _remember(store, key, pick, cited)
        return Answer(pick, "llm-choice") if pick else None
    if ftype == "textarea" or cover or len(ans) > 220:                    # a second agent reviews every long answer
        ans = _review(store, cfg, job, label, ans, prompt, cited) or ans
        if _held_by_policy(store, job, label, ans, cited, why):           # validated, but the owner's writing policy does not let it through
            return None
    elif short and not factual_yn:
        _remember(store, key, ans, cited)                                 # a short factual answer, validated: reusable for the next employer
    return Answer(ans, "llm-text", alts=())


def _held_by_policy(store, job: dict, label: str, text: str, cited: list, why: dict) -> bool:
    """Long generated text is used only under the owner's approved writing policy (writing_policy.py). Otherwise the validated text is
    kept as a draft pending the owner's approval and the field stays unanswered, so the job is held with the reason."""
    from . import answer_drafts, writing_policy
    from .store import now_iso
    category = writing_policy.classify(label)
    d = writing_policy.decide(store, category, text, label)
    why["writing_category"] = category
    if d["use"]:
        why["writing_policy"] = d["reason"]
        return False
    try:
        answer_drafts.record(store, job, label, {"text": text, "sources": [f.id for f in cited]}, now_iso())
    except Exception as e:  # noqa: BLE001 - a draft that cannot be stored still leaves the question held
        store.add_event(job.get("id"), "answer_draft_failed", question=label[:200], error=f"{type(e).__name__}: {str(e)[:120]}")
    why.update(route="hold", reason=f"writing_policy: {d['reason']}")
    return True


def _remember(store, key: str, value: str, cited: list) -> None:
    cache = dict(store.get_setting("answer_cache", {}) or {})
    cache[key] = {"value": value, "sources": [f.id for f in cited], "hash": profile_kb.facts_hash(cited)}
    store.set_setting("answer_cache", cache)


REVIEW_SYSTEM = """You are the REVIEWER agent. Another agent drafted an answer for a job application. Check it against the verified facts:
remove or fix any claim, number, employer, tool or result that is not in the facts; remove buzzwords and flattery; keep it specific, first
person, and within the requested length. If it is already good, return it unchanged. Reply as JSON:
{"ok": true or false, "problems": [short strings], "revised": the final text}"""


def _review(store, cfg: Config, job: dict, label: str, draft: str, _prompt: str, cited: list | None = None) -> str | None:
    """The reviewer sees ONLY the facts the writer cited (trusted tiers), and its revision is validated again: numbers, claims, skills and names."""
    block = "\n".join(f"[{f.id}] {f.text}" for f in (cited or []) if f.tier in profile_kb.TRUSTED + ("github",)) or "(no cited facts)"
    r = llm.try_json(store, cfg, f"Verified facts:\n{block}\n\nQuestion: {label}\nJob: {job.get('title', '')} at {job.get('company', '')}\n\nDRAFT:\n{draft}",
                     REVIEW_SYSTEM, max_tokens=900)
    if not r:
        return None
    revised = str(r.get("revised") or "").strip()
    if revised and (len(revised) > 1800 or _mentions_unlisted_skill(revised) or profile_kb.validate(revised, cited or [], label, _mentions_unlisted_skill)
                    or profile_kb.unsupported_names(revised, cited or [], label, job.get("description") or "")):
        revised = ""                                               # a revision that adds anything the facts do not support is discarded
    store.add_event(job["id"], "agent", agent="Answer assistant", company=job.get("company"),
                    text=(f"Writer drafted {len(draft.split())} words for \u201c{label[:60]}\u201d; reviewer "
                          + ("approved it as is." if r.get("ok") and not r.get("problems") else
                             f"flagged {len(r.get('problems') or [])} issue(s) ({'; '.join((r.get('problems') or [])[:2])[:120]}) and tightened it to {len((revised or draft).split())} words.")))
    return revised or None


def make_assist(store, cfg: Config, job: dict):
    """Closure the form filler calls for a required field the rules left unanswered."""
    def _assist(field: dict):
        from . import answer_drafts, writing_policy
        label = field.get("label") or ""
        if answer_drafts.is_career_goal(label) and not writing_policy.category_is_auto(store, writing_policy.classify(label)):
            # owner 2026-11-22: draft from verified evidence, hold for approval; never a model, never filled. Only an approved writing
            # policy that sets this category to "auto" lets the model write it, and then every check in assist() and the policy still apply.
            from .answers import build_profile
            from .store import now_iso
            try:
                answer_drafts.record(store, job, label, answer_drafts.draft(job, build_profile(cfg)), now_iso())
            except Exception as e:  # noqa: BLE001 - a draft that cannot be made still leaves the question held
                store.add_event(job.get("id"), "answer_draft_failed", question=label[:200], error=f"{type(e).__name__}: {str(e)[:120]}")
            return None
        why: dict = {}
        a = assist(store, cfg, job, field, why)
        if a is None and learning.is_deep(field.get("label") or ""):
            learning.record_gap(store, field.get("label") or "", job.get("company", ""))     # keep it held, but learn from it
        store.add_event(job["id"], "llm_assist", company=job.get("company"), question=(field.get("label") or "")[:120],
                        answered=bool(a), answer=(str(a.value)[:1800] if a else None), route=why.get("route"), reason=why.get("reason"),
                        sources=why.get("sources"), problems=why.get("problems"), category=why.get("category"), evidence=why.get("evidence"),
                        ftype=field.get("type"), options=(field.get("options") or [])[:12], writing_category=why.get("writing_category"))
        return a
    return _assist
