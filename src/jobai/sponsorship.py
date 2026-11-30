"""Sponsorship Intelligence Agent: does this employer/posting realistically work for a student on a US student visa (F-1)?

KEY DISTINCTION. Historical H-1B filings (USCIS data in job["h1b_approvals"]) are EVIDENCE OF WILLINGNESS,
not a guarantee that a specific entry-level role will be sponsored. Policy confirmed in the posting is stronger
than history, so history alone can never push a job past "likely" or a score of 75. A student on F-1 works first on
OPT (12 months, 36 with the STEM extension), so "can they hire on OPT/CPT" matters as much as H-1B, and the
assessment reports `opt_ok` and `h1b` separately. Deterministic: no network, no LLM.

Score weights (0-100):
  no evidence 40 | history >=500 +30, >=100 +22, >=10 +12, 1-9 +5 (history-only cap 75)
  posting/curated "offers sponsorship" 80 (+5 per extra distinct signal, max +10; +5 curated hint; +5/+10 history; cap 100)
  denied 5 | restricted 0. Staffing/body-shop names: likely sponsors, but often contract roles (history-less floor 55).
"""
from __future__ import annotations

import hashlib
import re

from . import profile as _profile
from .filters import BLOCK, DEFENSE, NO_SPONSOR, SPONSORS
from .store import set_status, update_job

VERSION = 1                      # bump when rules change so cached intel is recomputed
HISTORY_CAP = 75                 # history alone never scores above this, nor above "likely"
_WORKING = {"Not applied", "Resume Ready", "Held"}

# Staffing / IT-services firms: they file a lot of H-1Bs, but mostly for contract or client-site roles,
# so a high approval count means less here than at a product company. Substring match on lower-cased name.
STAFFING = ("infosys", "tata consultancy", "wipro", "cognizant", "hcl", "tech mahindra", "ltimindtree", "mphasis",
            "syntel", "igate", "collabera", "randstad", "robert half", "teksystems", "kforce", "insight global",
            "apex systems", "cybercoders", "judge group", "volt information")

# Extra denial phrases on top of filters.NO_SPONSOR ("authorized to work" alone is NOT a denial).
DENY = NO_SPONSOR + [
    r"\b(will|do|does|can|could)\s*(not|n't)\s+sponsor", r"\bcannot sponsor\b",
    r"not (currently )?(eligible|able|willing)[^.]{0,30}sponsor", r"\bno h-?1b\b", r"\bno (work )?visa (support|sponsorship)",
    r"must be (legally )?authorized to work[^.]{0,40}without[^.]{0,30}sponsorship",
    r"not (be )?(considering|accepting)[^.]{0,25}(visa|sponsorship)",
]
# OPT specifically refused (stronger than a bare "no sponsorship", which still allows OPT).
DENY_OPT = [r"\bno (stem )?(opt|cpt)\b", r"\b(opt|cpt|f-?1)\b[^.]{0,25}\bnot (accepted|eligible|considered)",
            r"not (accepting|considering)[^.]{0,15}\b(f-?1|opt|cpt)\b"]
# Positive signals: category -> regexes (OPT/CPT are case-sensitive on purpose: "opt" is a normal word).
OPT_RX = [re.compile(r"\b(?:STEM )?OPT\b"), re.compile(r"\bCPT\b"), re.compile(r"\bF-1\b|\bF1 (?:visa|student)", re.I),
          re.compile(r"international (?:students?|candidates|applicants)[^.]{0,30}(?:welcome|encouraged|eligible|considered)|"
                     r"(?:welcome|encourage)\w*[^.]{0,30}international (?:students?|candidates|applicants)", re.I)]
H1B_RX = [re.compile(r"\bh-?1b\b", re.I)]
SPONSOR_RX = [re.compile(p, re.I) for p in SPONSORS] + [re.compile(r"\bwe sponsor\b", re.I),
              re.compile(r"\b(?:work )?visa (?:support|assistance)\b", re.I)]
AUTH_RX = re.compile(r"authori[sz]ed to work (?:in|for)[^.]{0,40}(?:u\.?s\.?|united states)", re.I)
NEG_CLEARANCE = re.compile(r"\b(no|without|not require[sd]?|doesn'?t require)\b[^.]{0,20}(security )?clearance", re.I)


def _first(patterns, text: str, flags: int = re.I) -> str | None:
    for p in patterns:
        m = (p if hasattr(p, "search") else re.compile(p, flags)).search(text)
        if m:
            return re.sub(r"\s+", " ", m.group(0)).strip()
    return None


def _tier(n: int) -> tuple[str, int]:
    return (("strong", 30) if n >= 500 else ("good", 22) if n >= 100 else ("some", 12) if n >= 10
            else ("weak", 5) if n >= 1 else ("none", 0))


def _fingerprint(job: dict) -> str:
    parts = [job.get(k) for k in ("title", "description", "company", "sponsorship_hint", "sponsorship", "h1b_approvals")]
    return hashlib.sha1(f"{VERSION}|{parts}".encode()).hexdigest()[:12]


def _num(v) -> int:
    try:
        return max(int(v or 0), 0)
    except (TypeError, ValueError):
        return 0


def assess(job: dict) -> dict:
    """Evidence-based sponsorship verdict for one job (see module docstring for the weights)."""
    title, desc = job.get("title") or "", job.get("description") or ""
    text = f"{title}\n{desc}"
    hint, flag = (job.get("sponsorship_hint") or "").lower(), (job.get("sponsorship") or "").lower()
    n, company = _num(job.get("h1b_approvals")), (job.get("company") or "")
    evidence: list[str] = []
    cautions: list[str] = []
    out = {"status": "unknown", "score": 40, "opt_ok": "unknown", "h1b": "unknown", "approvals": n}

    def done(status, score, opt, h1b):
        out.update(status=status, score=max(0, min(100, score)), opt_ok=opt, h1b=h1b, evidence=evidence, cautions=cautions,
                   fp=_fingerprint(job))
        out["summary"] = explain(out)
        return out

    # 1. Restricted: can never qualify (citizenship, clearance, ITAR, defense contractors).
    scrub = NEG_CLEARANCE.sub("", text)
    hit = _first(BLOCK, scrub) if "citizenship" not in hint else None
    if "citizenship" in hint or hit or (company and DEFENSE.search(company)):
        evidence.append('curated list: "U.S. Citizenship is Required"' if "citizenship" in hint else
                        f'posting says "{hit}"' if hit else f"{company} is a defense/government contractor")
        cautions.append("cannot qualify on F-1/OPT/H-1B; do not apply")
        return done("restricted", 0, "no", "no")

    # 2. Denied: explicit refusal beats history and beats any positive phrase.
    deny, deny_opt = _first(DENY, text), _first(DENY_OPT, text)
    if deny or deny_opt or "does not offer" in hint or "no sponsorship" in hint or flag == "denied":
        evidence.append(f'posting says "{deny or deny_opt}"' if deny or deny_opt else
                        'curated list: "Does Not Offer Sponsorship"' if hint else "pipeline marked sponsorship denied")
        if _first(SPONSOR_RX + H1B_RX, text):
            cautions.append("posting also mentions sponsorship or H-1B, but the refusal wins")
        if n:
            cautions.append(f"employer has {n} H-1B approvals, but this posting refuses sponsorship; denial beats history")
        if deny_opt:
            return done("denied", 3, "no", "no")
        cautions.append("a bare 'no sponsorship' still allows OPT but blocks the later H-1B; a stretch for full-time, fine for CPT")
        return done("denied", 5, "unknown" if hint else "likely", "no")

    # 3. Confirmed: the posting (or a curated list) states a policy.
    opt = _first(OPT_RX, text, 0)
    h1b = _first(H1B_RX, text)
    spons = _first(SPONSOR_RX, text)
    curated = "offers sponsorship" in hint
    if spons or opt or h1b or curated or flag == "explicit":
        cats = sum(bool(x) for x in (spons or curated or flag == "explicit", opt, h1b))
        for label, phrase in (("posting says", spons), ("posting mentions", opt), ("posting mentions", h1b)):
            if phrase:
                evidence.append(f'{label} "{phrase}"')
        if curated:
            evidence.append('curated list: "Offers Sponsorship"')
        if not evidence:
            evidence.append("pipeline marked the posting as explicitly sponsoring")
        score = 80 + 5 * min(cats - 1, 2) + (5 if curated and (spons or opt or h1b) else 0) + (10 if n >= 100 else 5 if n >= 10 else 0)
        if opt:
            cautions.append("posting names OPT/CPT/F-1, so hiring a student on a work-authorization path is explicitly in scope")
        return done("confirmed", score, "yes" if opt else "likely", "yes" if (h1b or spons or curated or flag == "explicit") else "unknown")

    # 4. No explicit policy: USCIS history and employer type only (capped).
    tier, pts = _tier(n)
    staffing = any(s in company.lower() for s in STAFFING)
    score, status, h1b_v, opt_v = 40 + pts, "unknown", "unknown", "unknown"
    if n:
        evidence.append(f"USCIS: {n} recent H-1B approvals ({tier} history)")
        cautions.append("history is not a guarantee for an entry-level role; ask the recruiter about OPT and H-1B early")
        if n >= 10:
            status, h1b_v = "likely", "likely"
        if n >= 100:
            opt_v = "likely"
    if staffing:
        evidence.append("staffing/IT-services firm: files many H-1Bs")
        cautions.append("likely sponsors but often contract roles; check the role is a real employee position")
        status, h1b_v = "likely", "likely"
        score = max(score - 5, 55) if not n else score - 5
    if AUTH_RX.search(text):
        cautions.append("'authorized to work in the US' alone is not a denial: F-1 OPT counts as work authorization")
    if not evidence:
        cautions.append("no sponsorship signal in the posting or USCIS data; unknown is not the same as no")
    return done(status, min(score, HISTORY_CAP), opt_v, h1b_v)


def explain(a: dict) -> str:
    """One honest sentence for the dashboard drawer."""
    ev = "; ".join(a.get("evidence") or [])
    st = a.get("status")
    if st == "confirmed":
        sup = [x for x, k in (("OPT", "opt_ok"), ("H-1B", "h1b")) if a.get(k) == "yes"]
        what = " and ".join(sup) if sup else "work-authorization sponsorship"
        return f"Confirmed: posting says it supports {what}. Evidence: {ev}."
    if st == "likely":
        n = a.get("approvals") or 0
        base = f"employer filed {n} H-1B approvals recently" if n else "employer type suggests it files H-1Bs"
        extra = "; staffing firms often fill contract roles" if any("staffing" in e for e in a.get("evidence") or []) else ""
        return f"Likely: {base}, but the posting is silent; history is not a guarantee{extra}."
    if st == "denied":
        return f"Denied: {ev}. Skip unless you want a CPT/OPT-only stint."
    if st == "restricted":
        return f"Restricted: {ev}. An F-1 student can never qualify."
    return "Unknown: no sponsorship evidence in the posting or USCIS history, so it is neither a yes nor a no; ask early."


def rank_key(job: dict) -> tuple:
    """Sort ascending: confirmed first, then likely, unknown, denied, restricted; higher score first."""
    if not _profile.eligibility_needs()["needs_sponsorship"]:          # sponsorship does not matter to this applicant: no reordering
        return (0, 0)
    a = job.get("sponsorship_intel") or assess(job)
    order = {"confirmed": 0, "likely": 1, "unknown": 2, "denied": 3, "restricted": 4}
    return (order.get(a["status"], 2), -int(a.get("score", 0)))


def _rules_out(a: dict, needs: dict) -> bool:
    """Whether this verdict rules the job out for this applicant. "denied" (no sponsorship) only matters to someone who needs sponsorship.
    "restricted" (citizenship, clearance, ITAR, defense) is re-checked by the eligibility filter against the applicant's own profile; here
    it rules a job out unless the profile says the applicant is a U.S. citizen (or permanent resident)."""
    if a["status"] == "denied":
        return needs["needs_sponsorship"]
    return a["status"] == "restricted" and not needs["us_citizen"]


def annotate(store, max_updates: int = 300) -> dict:
    """Attach `sponsorship_intel` to open jobs; auto-skip denied/restricted ones nobody has applied to yet."""
    needs = _profile.eligibility_needs()
    counts = {"checked": 0, "updated": 0, "skipped": 0, "confirmed": 0, "likely": 0, "unknown": 0, "denied": 0, "restricted": 0}
    for job in store.list_jobs(_WORKING):
        counts["checked"] += 1
        old = job.get("sponsorship_intel") or {}
        if old.get("fp") == _fingerprint(job):
            continue
        if counts["updated"] >= max_updates:
            break
        a = assess(job)
        counts["updated"] += 1
        counts[a["status"]] += 1
        if _rules_out(a, needs) and job.get("status") == "Not applied":
            reasons = [f"sponsorship agent ({a['status']}): {e}" for e in a["evidence"]] or [a["summary"]]
            set_status(store, job["id"], "Skipped", skip_reasons=reasons, sponsorship_intel=a)
            counts["skipped"] += 1
        else:
            update_job(store, job["id"], sponsorship_intel=a)
    if counts["updated"]:
        store.add_event(None, "agent", agent="Sponsorship agent",
                        text=(f"Assessed {counts['updated']} job(s): {counts['confirmed']} confirmed, {counts['likely']} likely, "
                              f"{counts['unknown']} unknown, {counts['denied']} denied, {counts['restricted']} restricted; "
                              f"skipped {counts['skipped']}."))
    return counts


def summary(store) -> dict:
    """Dashboard counts across every job that carries intel."""
    out = {"total": 0, "status": {}, "opt_ok": {}, "h1b": {}}
    for job in store.list_jobs():
        a = job.get("sponsorship_intel")
        if not a:
            continue
        out["total"] += 1
        for key, field in (("status", "status"), ("opt_ok", "opt_ok"), ("h1b", "h1b")):
            out[key][a[field]] = out[key].get(a[field], 0) + 1
    return out
