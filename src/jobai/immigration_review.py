"""Approvals, corrections, the review queue and the audit of past applications for immigration questions.

Policies are per EXACT wording (and its answer options). A correction on one wording never changes another, even when both ask the same legal question. Nothing here
changes a submitted application, contacts an employer, or marks a fact verified without a person: it records, lists and flags.

Settings written: `immigration_policies` (the approved wordings), `auth_engine_mode` ('shadow' records decisions beside the existing answers; 'enforce' holds anything
that is not AUTO_ANSWER_APPROVED) and the immigration profile (see immigration.update_fact). Events are the append-only audit trail."""
from __future__ import annotations

from collections import Counter
from datetime import date

from . import immigration as I
from .store import SUBMITTED_STATUSES, now_iso

POLICIES, MODE = "immigration_policies", "auth_engine_mode"
PENDING_STATUSES = ("Not applied", "Resume Ready", "Ready to Submit", "Held", "Manual")
HUMANS = ("owner", "dashboard", "cli")                    # who may approve; never 'system', 'ai' or a model


def mode(store) -> str:
    return "shadow" if store.get_setting(MODE) == "shadow" else "enforce"      # enforce is the default: the older rules answered Yes to wordings the owner's facts do not support


def set_mode(store, value: str, by: str) -> str:
    if value not in ("shadow", "enforce"):
        raise ValueError("mode must be 'shadow' or 'enforce'")
    if by not in HUMANS:
        raise PermissionError("only the owner can change the answer-engine mode")
    store.set_setting(MODE, value)
    store.add_event(None, "auth_engine_mode", mode=value, by=by)
    return value


def policies(store) -> dict:
    return store.get_setting(POLICIES, {}) or {}


def _pid(wording: str, options) -> str:
    import hashlib
    return "p" + hashlib.sha1(f"{I.norm(wording)}|{I.options_hash(options)}".encode()).hexdigest()[:10]


def approve(store, wording: str, answer: str, *, by: str, options=None, note: str = "", source: str = "owner_approval", today: date | None = None, kb: dict | None = None) -> dict:
    """Approve ONE answer for ONE exact wording. The conditions it relies on (the verified facts and the official guidance) are recorded, so a later change to either makes
    the policy stop applying until the owner confirms it again. A policy that disagrees with the verified facts is stored but flagged and never applies automatically."""
    if by not in HUMANS:
        raise PermissionError("an answer policy is approved by the owner, never by the system or a model")
    today = today or date.today()
    prof = I.load_profile(store)
    d = I.decide(prof, wording, options, today=today, kb=kb, policies={})
    keys = [f["key"] for f in d["facts_used"]]
    supported = d["supported"]
    cites = d["guidance"]
    conflicts_with_facts = bool(supported and I.norm(str(d["proposed_answer"])) != I.norm(str(answer)) and not (options and d["answer"] and I.norm(d["answer"]) == I.norm(str(answer))))
    pol = {"id": _pid(wording, options), "wording": wording[:300], "wording_norm": I.norm(wording), "options_hash": I.options_hash(options), "kind": d["kind"], "answer": answer,
           "conditions": I.policy_conditions(keys, prof["facts"], cites), "approved_by": by, "approved_at": now_iso(), "status": "active", "source": source, "note": note[:300],
           "supported_when_approved": supported, "conflicts_with_facts": conflicts_with_facts, "profile_version": prof["version"]}
    book = dict(policies(store))
    book[pol["id"]] = pol
    store.set_setting(POLICIES, book)
    store.add_event(None, "immigration_policy_approved", policy=pol["id"], question_kind=d["kind"], by=by, wording=wording[:200], conflicts_with_facts=conflicts_with_facts, source=source)
    return pol


def revoke(store, pid: str, by: str, note: str = "") -> dict:
    if by not in HUMANS:
        raise PermissionError("only the owner can revoke an answer policy")
    book = dict(policies(store))
    if pid not in book:
        raise KeyError(pid)
    book[pid] = {**book[pid], "status": "revoked", "revoked_at": now_iso(), "revoked_by": by, "note": note[:300]}
    store.set_setting(POLICIES, book)
    store.add_event(None, "immigration_policy_revoked", policy=pid, by=by)
    return book[pid]


def _labels(job: dict) -> list[str]:
    out = [str(x) for x in (job.get("unanswered") or [])]
    out += [str(r.get("question")) for r in (job.get("qa") or []) if r.get("question")]
    return [x for x in dict.fromkeys(out) if x.strip()]


def pending_affected(store, wording: str) -> dict:
    """Jobs not yet submitted that carry this exact wording, and jobs that carry a DIFFERENT wording of the same kind. Both are for the owner to look at; neither is changed.
    Submitted applications that carry the wording are listed separately, read-only."""
    n, kind = I.norm(wording), I.classify_question(wording)["kind"]
    exact, same_kind, submitted = [], [], []
    for j in store.list_jobs():
        for lab in _labels(j):
            ln = I.norm(lab)
            row = {"job_id": j.get("id"), "company": j.get("company"), "title": j.get("title"), "status": j.get("status"), "wording": lab[:200]}
            if ln == n:
                (submitted if j.get("status") in SUBMITTED_STATUSES else exact).append(row)
            elif kind and I.classify_question(lab)["kind"] == kind:
                (submitted if j.get("status") in SUBMITTED_STATUSES else same_kind).append({**row, "note": "same legal question, different wording: not covered by the correction"})
    return {"exact_wording_pending": exact, "same_kind_different_wording_pending": same_kind, "submitted_for_owner_review": submitted,
            "note": "nothing was changed; submitted applications are never modified by a correction"}


def record_correction(store, wording: str, corrected_answer: str, *, by: str, options=None, fact_updates=(), note: str = "", today: date | None = None) -> dict:
    """The owner corrects an answer. The corrected answer becomes a policy for that exact wording (with the conditions it relies on). If the correction really means a fact was
    wrong, the owner says so with `fact_updates` [(key, value, status, source, docs)], each recorded as a new profile version. Returns the jobs it may affect, unchanged."""
    if by not in HUMANS:
        raise PermissionError("a correction is recorded for the owner, by the owner")
    for key, value, status, source, *rest in fact_updates:
        I.update_fact(store, key, value, status, source, by, docs=(rest[0] if rest else ()))
    pol = approve(store, wording, corrected_answer, by=by, options=options, note=note, source="correction", today=today)
    store.add_event(None, "immigration_correction", policy=pol["id"], wording=wording[:200], answer=corrected_answer, by=by, facts_changed=[u[0] for u in fact_updates])
    return {"policy": pol, "affected": pending_affected(store, wording)}


def log_decision(store, job_id: str | None, d: dict) -> dict:
    """Write the audit entry for one decision to the append-only trail and return it."""
    rec = I.audit_record(d)
    store.add_event(job_id, "immigration_decision", **{("question_kind" if k == "kind" else k): v for k, v in rec.items() if k != "at"})
    return rec


def review_queue(store, today: date | None = None, kb: dict | None = None) -> list[dict]:
    """Unsubmitted applications with an immigration question that is not AUTO_ANSWER_APPROVED, with the decision and the reasons. This is what the dashboard shows."""
    today = today or date.today()
    prof, pol = I.load_profile(store), policies(store)
    out = []
    for j in store.list_jobs():
        if j.get("status") not in PENDING_STATUSES:
            continue
        for lab in _labels(j):
            if I.classify_question(lab)["kind"] is None:
                continue
            d = I.decide(prof, lab, None, today=today, kb=kb, policies=pol)
            if d["state"] != I.AUTO:
                out.append({"job_id": j.get("id"), "company": j.get("company"), "title": j.get("title"), "wording": lab[:200], "state": d["state"], "kind": d["kind"],
                            "proposed_answer": d["proposed_answer"], "reasons": d["reasons"][:3], "explanation": I.explain(d)})
    return sorted(out, key=lambda r: (r["state"] != I.CONFIRM, r["company"] or ""))


def audit_submitted(store, today: date | None = None, kb: dict | None = None) -> list[dict]:
    """Read-only review of every submitted application's recorded immigration answers against what the engine supports today. Nothing is changed and no employer is contacted.
    Severity: HIGH the answer contradicts the verified facts, or claims an authorization the facts do not support; MEDIUM the wording was negated, combined or ambiguous and was
    answered anyway, or the same legal question was answered differently across applications; LOW the answer matches the facts but no exact-wording approval is on record."""
    today = today or date.today()
    prof, pol = I.load_profile(store), policies(store)
    flags, by_kind = [], {}
    for j in store.list_jobs():
        if j.get("status") not in SUBMITTED_STATUSES:
            continue
        start = None
        for r in (j.get("qa") or []):
            q, ans = str(r.get("question") or ""), r.get("answer")
            c = I.classify_question(q)
            if c["kind"] is None or ans in (None, "", "left unchecked"):
                continue
            d = I.decide(prof, q, None, start_date=start, today=today, kb=kb, policies=pol)
            row = {"job_id": j.get("id"), "company": j.get("company"), "title": j.get("title"), "status": j.get("status"), "applied_at": j.get("applied_at"), "wording": q[:200],
                   "recorded_answer": str(ans)[:60], "answer_source": r.get("source"), "kind": d["kind"], "engine_state": d["state"], "engine_supported_answer": d["proposed_answer"]}
            by_kind.setdefault(d["kind"], []).append((I.norm(str(ans)), row))
            sev, why = None, None
            yes = I.norm(str(ans)) in ("yes", "true", "checked")
            if c["negated"] or c["compound"]:
                sev, why = "MEDIUM", "the wording is negated or mixes several questions; it was answered without a person reading its meaning"
            elif d["supported"] and I.norm(str(d["proposed_answer"])) != I.norm(str(ans)):
                sev, why = "HIGH", f"the recorded answer {ans!r} differs from what the verified facts support ({d['proposed_answer']!r})"
            elif not d["supported"] and d["state"] != I.CANNOT and yes and d["kind"] in ("current_authorization", "authorization_at_start", "authorization_without_sponsorship", "cpt_status", "opt_status",
                                                                                    "stem_opt_status", "ead_held", "unrestricted_authorization"):
                sev, why = "HIGH", "a Yes to an authorization question that the verified facts do not support"
            elif d["kind"] == "sponsorship_unspecified":
                sev, why = "MEDIUM", "an ambiguous sponsorship wording (no time frame) was answered automatically"
            elif d["state"] == I.CANNOT and yes and d["kind"] in ("current_authorization", "authorization_at_start", "cpt_status", "opt_status", "stem_opt_status", "ead_held"):
                sev, why = "HIGH", "a Yes to an authorization question whose supporting facts are unknown"
            elif d["state"] != I.AUTO and d["supported"]:
                sev, why = "LOW", "the answer matches the verified facts but no exact-wording approval is on record"
            if sev:
                flags.append({**row, "severity": sev, "why": why, "owner_review": True})
    for kind, rows in by_kind.items():
        answers = {a for a, _ in rows}
        if len(answers) > 1 and kind in ("current_authorization", "authorization_at_start", "authorization_without_sponsorship", "sponsorship_now", "sponsorship_future", "sponsorship_now_or_future", "relocation"):
            for _, row in rows:
                flags.append({**row, "severity": "MEDIUM", "why": f"the same kind of question ({kind}) was answered differently across applications ({sorted(answers)})", "owner_review": True})
    order = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
    seen, out = set(), []
    for f in sorted(flags, key=lambda f: (order[f["severity"]], f["company"] or "")):
        k = (f["job_id"], f["wording"], f["why"])
        if k not in seen:
            seen.add(k)
            out.append(f)
    return out


def screen_posting(job: dict, today: date | None = None) -> dict:
    """Advisory only: what a posting's own wording says about work authorization or sponsorship, set against the verified facts. It never skips or approves a job; discovery's own
    eligibility rules (sponsorship.py, decision.py) do that. 'no sponsorship now or in the future' conflicts with a verified future need."""
    import re
    text = " ".join(str(job.get(k) or "") for k in ("title", "description", "sponsorship_hint"))
    t = text.lower()
    notes = []
    if re.search(r"(will not|do(es)? not|unable to|cannot|can'?t|no) .{0,25}sponsor|sponsorship (is )?not (available|offered|provided)|without (the need for )?(visa )?sponsorship", t):
        notes.append("the posting says it does not sponsor: this conflicts with a verified future sponsorship need")
    if re.search(r"must be (legally )?authori[sz]ed.{0,40}(without|no).{0,15}sponsor|authori[sz]ed to work.{0,30}(now|currently|at the time of (hire|application))", t):
        notes.append("the posting requires authorization now or at hire; F-1 alone is not authorization")
    if re.search(r"\b(opt|stem[- ]?opt|cpt)\b.{0,30}(accepted|welcome|eligible|ok)|(accepted|welcome).{0,20}\b(opt|stem[- ]?opt|cpt)\b", t):
        notes.append("the posting mentions OPT, STEM OPT or CPT as acceptable")
    if re.search(r"\bu\.?s\.? (citizens?|persons?) only\b|citizenship (is )?required|security clearance", t):
        notes.append("the posting requires U.S. citizenship or a clearance")
    return {"job_id": job.get("id"), "notes": notes, "advisory_only": True}


def summary(store, today: date | None = None) -> dict:
    """Counts for the dashboard and the learning report."""
    today = today or date.today()
    q = review_queue(store, today)
    a = audit_submitted(store, today)
    kb = I.load_kb()
    return {"mode": mode(store), "profile_version": I.load_profile(store)["version"], "policies_active": sum(1 for p in policies(store).values() if p.get("status") == "active"),
            "review_queue": len(q), "review_by_state": dict(Counter(r["state"] for r in q)), "audit_flags": dict(Counter(f["severity"] for f in a)),
            "guidance": I.kb_status(kb, today), "unknown_facts": [k for k, v in I.load_profile(store)["facts"].items() if v["status"] == I.UNKNOWN]}
