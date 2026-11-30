"""Outcome learning (module `outcome_learning`; the older `learning` module is the skill-gap agent). Every application leaves a verified, value-free record; recurring failures and outcomes turn into prioritised, testable
hypotheses; nothing changes by itself.

Four kinds of learning, kept apart because they are judged differently:
  operational  form handling, recovery, parsing, confirmation. Judged by deterministic tests (`evaluate_change`), then released by the owner.
  job_search   ranking, relevance, sourcing. Judged by outcome rates with intervals, proposal only.
  resume       wording and choice of verified experience. An association with outcomes, never proof of cause; proposal only.
  outcome      interview and recruiter-response patterns. Descriptive.

What this module never does: write a job, a status, an answer, a threshold, a setting that changes behaviour, or the daily cap; resubmit anything;
infer visa, work-authorisation or immigration facts from outcomes (those dimensions are not analysable here at all); treat silence as rejection or a
rejection as caused by resume wording; propose raising volume to make up for poor conversion; propose solving a CAPTCHA or evading a restriction.
It writes only three settings: the report, the baseline snapshot and the improvement history."""
from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone

from . import budget, confirmation, formdiag as fd, optimize, reconcile, recovery, unresolved
from .store import SUBMITTED_STATUSES, now_iso

REPORT, HISTORY, BASELINE = "learning_report", "improvement_history", "learning_baseline"
MIN_N = optimize.MIN_N                       # applications per group before two groups are compared
MIN_CASES = 10                               # deterministic test cases before a change can be called an improvement
AREAS = ("operational", "job_search", "resume", "outcome")
STAGES = ("discovery", "eligibility", "matching", "resume_generation", "resume_validation", "preparation", "qa", "submission", "confirmation", "outcome")
REVIEW_AREAS = {"eligibility", "profile", "strategy"}          # a change here touches who may apply, a fact about the owner, or how applications are chosen
ANALYSABLE = {"ats", "track", "source", "match", "fit", "age", "resume", "resume_required_cov", "resume_projects", "resume_score"}   # never a visa or authorisation dimension
SENSITIVE_WORDS = re.compile(r"visa|sponsor|authori[sz]|immigra|citizen|opt\b|cpt\b|ead\b|h-?1b|f-?1", re.I)
FORBIDDEN = re.compile(
    r"solv\w* (a |the )?captcha|captcha.?solv|bypass|evad\w+|stealth|circumvent|anti-?detect|"
    r"(raise|increase|lift|remove)\w* (the )?(daily )?(cap|limit|volume)|more applications to compensate|"
    r"auto\w*[- ]?(re-?submit|retry)|re-?submit (an? )?(uncertain|unconfirmed)|retry (the )?submit|"
    r"infer\w* .{0,30}(visa|authori[sz]|immigration|sponsor)", re.I)


# --- one value-free record per application -----------------------------------------------------------------------------------------------------
def submission_state(job: dict) -> str:
    """confirmed: recorded evidence. uncertain: Submit may have been pressed and nothing proves the result. inferred: marked submitted with no evidence.
    none: never reached the employer. An application on the owner's unresolved list is uncertain until they resolve it."""
    if unresolved.is_unresolved(job):
        return "uncertain"
    if job.get("status") in SUBMITTED_STATUSES and confirmation.has_evidence(job):
        return "confirmed"
    if reconcile.submission_may_exist(job):
        return "uncertain"
    if job.get("status") in SUBMITTED_STATUSES:
        return "inferred"
    return "none"


def outcome_record(job: dict) -> dict:
    """What happened to one application, with no answer text, no resume text, no contact data. `outcome_basis` says how we know: an email names it
    ('email'), the owner said it ('owner'), or it is only a status the system holds ('recorded'). Ghosted is silence and is never read as a rejection."""
    conf = job.get("confirmation")
    ver = job.get("resume_version") if isinstance(job.get("resume_version"), dict) else {}
    hold = job.get("hold") if isinstance(job.get("hold"), dict) else {}
    status = job.get("status")
    basis = "none"
    if status in ("Phone Screen", "Interviewing", "OA / Assessment", "Offer", "Rejected"):
        basis = "email" if job.get("last_email") else ("owner" if job.get("mode") == "manual" else "recorded")
    elif status == "Ghosted":
        basis = "silence"
    return {
        "job_id": job.get("id"), "company": job.get("company"), "title": job.get("title"), "ats": str(job.get("ats") or "unknown"),
        "track": str(job.get("track") or "unknown"), "source": str((job.get("provenance") or {}).get("source") or job.get("source") or "unknown"),
        "match": job.get("match"), "fit": (job.get("fit") or {}).get("total") if isinstance(job.get("fit"), dict) else None,
        "resume_bank": (ver.get("bank") or "")[:12] or None, "resume_score": ver.get("score"),
        "resume_required_coverage": ((ver.get("features") or {}).get("required") or {}).get("score"),
        "status": status, "hold_code": hold.get("code"), "submission": submission_state(job),
        "evidence_kind": conf.get("kind") if isinstance(conf, dict) else ("email" if job.get("confirmed_at") else None),
        "applied_at": job.get("applied_at"), "outcome_basis": basis,
        "silence_is_not_rejection": status == "Ghosted",
    }


def outcome_ledger(jobs: list[dict]) -> list[dict]:
    return [outcome_record(j) for j in jobs if j.get("status") not in ("Not applied", "Skipped") or j.get("hold")]


# --- the funnel and the evaluation metrics -----------------------------------------------------------------------------------------------------
def rate(k: int, n: int) -> dict:
    lo, hi = optimize.wilson(k, n)
    return {"k": k, "n": n, "rate": round(k / n, 4) if n else None, "ci": [round(lo, 3), round(hi, 3)], "enough": n >= MIN_N}


def funnel(jobs: list[dict], spent: float | None = None, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    relevant = [j for j in jobs if j.get("status") != "Skipped"]
    prepared = [j for j in relevant if j.get("resume_pdf") or j.get("resume_key")]
    reached = [j for j in jobs if j.get("status") in SUBMITTED_STATUSES or (j.get("status") in ("Held", "Manual") and (j.get("hold") or {}).get("code") not in
                                                                              (None, fd.ELIGIBILITY_REVIEW, fd.POSTING_CLOSED))]
    qa_blocked = [j for j in reached if (j.get("hold") or {}).get("code") in (fd.QA_BLOCKED, fd.VALIDATION_ERRORS)]
    states = Counter(submission_state(j) for j in reached)
    needs_human = [j for j in reached if j.get("status") in ("Held", "Manual")]
    report = optimize.analyse(jobs, now)
    c = report["cohort"]
    sent = states["confirmed"] + states["uncertain"] + states["inferred"]
    return {
        "counts": {"discovered": len(jobs), "relevant": len(relevant), "prepared": len(prepared), "reached_application": len(reached),
                   "qa_blocked": len(qa_blocked), "confirmed": states["confirmed"], "uncertain": states["uncertain"], "inferred": states["inferred"]},
        "rates": {
            "relevant_of_discovered": rate(len(relevant), len(jobs)),
            "preparation_success": rate(len(prepared), len(relevant)),
            "resume_validation_success": {**rate(len(prepared), len(prepared)), "note": "the resume agent stores only resumes that passed its checks, so this equals preparation until failures are recorded"},
            "qa_success": rate(len(reached) - len(qa_blocked), len(reached)),
            "confirmed_submission": rate(states["confirmed"], sent),
            "uncertain_submission": rate(states["uncertain"], sent),
            "human_intervention": rate(len(needs_human), len(reached)),
            "recruiter_response": {"k": c["replies"], "n": c["n"], "rate": c["reply_rate"], "ci": c["reply_ci"], "enough": c["enough"]},
            "interview_conversion": {"k": c["interviews"], "n": c["n"], "rate": c["interview_rate"], "ci": c["interview_ci"], "enough": c["enough"]},
        },
        "cost_per_confirmed_usd": round(spent / states["confirmed"], 3) if spent and states["confirmed"] else None,
        "cohort_note": f"response and interview rates use only confirmed submissions older than {optimize.WAIT_DAYS} days ({c['n']} so far)",
    }


def snapshot_baseline(store, metrics: dict, label: str = "baseline") -> dict:
    """Pin today's funnel as the stable baseline later changes are compared against. Writes only the learning baseline setting."""
    snap = {"label": label, "at": now_iso(), "rates": {k: {"k": v["k"], "n": v["n"]} for k, v in metrics["rates"].items()}}
    store.set_setting(BASELINE, snap)
    return snap


def compare(baseline: dict, current: dict) -> dict:
    """Metric by metric. 'better' or 'worse' only when both samples are big enough AND their 95% intervals do not overlap; otherwise 'not enough data' or 'no clear change'."""
    out = {}
    for name, b in baseline["rates"].items():
        cur = current["rates"].get(name)
        if not cur or not b["n"] or not cur["n"]:
            out[name] = {"verdict": "not enough data"}
            continue
        wb, wc = optimize.wilson(b["k"], b["n"]), optimize.wilson(cur["k"], cur["n"])
        if b["n"] < MIN_N or cur["n"] < MIN_N:
            v = "not enough data"
        elif wc[0] > wb[1]:
            v = "higher"
        elif wc[1] < wb[0]:
            v = "lower"
        else:
            v = "no clear change"
        out[name] = {"verdict": v, "before": round(b["k"] / b["n"], 3), "after": round(cur["k"] / cur["n"], 3), "n_before": b["n"], "n_after": cur["n"]}
    return out


def experiment_ready(n_a: int, n_b: int) -> dict:
    """A controlled comparison between two variants is only meaningful with enough applications in EACH arm, and never justifies sending more."""
    return {"ready": min(n_a, n_b) >= MIN_N, "need_each_arm": MIN_N, "have": [n_a, n_b], "volume_may_not_increase": True}


# --- failure analysis ----------------------------------------------------------------------------------------------------------------------
def failure_stage(job: dict) -> str:
    code = (job.get("hold") or {}).get("code") if isinstance(job.get("hold"), dict) else None
    reason = str(job.get("last_reason") or "").lower()
    if code in (fd.SUBMIT_UNCONFIRMED, fd.EMAIL_CODE_REQUIRED) or reason.startswith(("submit clicked", "captcha challenge after submit")):
        return "confirmation"
    if code in (fd.SUBMIT_NOT_FOUND,):
        return "submission"
    if code in (fd.QA_BLOCKED, fd.VALIDATION_ERRORS):
        return "qa"
    if code in (fd.ELIGIBILITY_REVIEW, fd.POSTING_CLOSED) or job.get("status") == "Skipped":
        return "eligibility"
    if "resume" in reason and code in (None, fd.ENGINE_ERROR):
        return "resume_generation"
    return "preparation"


def failure_case(job: dict) -> dict:
    """One failed or stalled application: where it stopped, why, and whether trying again is safe. Never recommends a retry after Submit."""
    hold = job.get("hold") if isinstance(job.get("hold"), dict) else {}
    cls = recovery.classify(job)
    may_exist = reconcile.submission_may_exist(job)
    human = hold.get("code") in (fd.AUTH_REQUIRED, fd.BOT_PROTECTION, fd.CAPTCHA_PRESENT, fd.EMAIL_CODE_REQUIRED) or cls["class"] in ("needs_user", "impossible")
    if may_exist:
        safety = "never_resubmit"
    elif human:
        safety = "human_required"
    elif cls["retry_safe"]:
        safety = "safe_to_re_prepare"
    else:
        safety = "no_retry_recommended"
    return {"job_id": job.get("id"), "company": job.get("company"), "ats": str(job.get("ats") or "unknown"), "stage": failure_stage(job),
            "code": hold.get("code") or "UNCODED", "reason": str(job.get("last_reason") or "")[:140], "class": cls["class"], "recovery": safety,
            "needs_human": bool(human or may_exist), "why": cls["why"][:140],
            "evidence_preserved": bool(job.get("screenshot") or job.get("diag") or job.get("recovery_log") or job.get("qa")),
            "repro": reproduction_hint(job)}


def reproduction_hint(job: dict) -> str:
    """How to turn this failure into a local test without touching the employer: a saved, sanitised copy of the page plus the engine's own view of it."""
    code = (job.get("hold") or {}).get("code") if isinstance(job.get("hold"), dict) else None
    ats = str(job.get("ats") or "unknown")
    if code in (fd.FORM_UNRECOGNISED, fd.FORM_NEVER_RENDERED, fd.NO_APPLY_ENTRY, fd.SUBMIT_NOT_FOUND, fd.QA_BLOCKED, fd.VALIDATION_ERRORS):
        return f"save the {ats} page (owner opens it, no submit), sanitise it with the fixture capture tool, add it to the golden corpus and a test that fills it on a synthetic profile"
    if code == fd.SUBMIT_UNCONFIRMED:
        return f"replay the {ats} submit against a local fake employer that returns the observed server answer; expect an uncertain hold, never Applied"
    if code == fd.MISSING_REQUIRED_ANSWER:
        return "a unit test on the question wording against the answer resolver with a synthetic profile; the answer itself is the owner's to give"
    return "no automated reproduction: needs a human (CAPTCHA, login or an access restriction)"


def failures(jobs: list[dict]) -> list[dict]:
    return [failure_case(j) for j in jobs if j.get("status") in ("Held", "Manual")]


# --- hypotheses ------------------------------------------------------------------------------------------------------------------------------
EFFORT = {"S": 1, "M": 2, "L": 3}
AREA_WEIGHT = {"operational": 1.0, "job_search": 0.8, "resume": 0.7, "outcome": 0.5}


def _key(*parts) -> str:
    return hashlib.sha1("|".join(map(str, parts)).encode()).hexdigest()[:10]


def _hyp(area, scope, title, n, effort, risk, plan, review=False, evidence=None) -> dict:
    return {"key": _key(area, scope), "area": area, "scope": scope, "title": title, "affected": n, "effort": effort, "risk": risk, "test_plan": plan,
            "needs_review": bool(review or area in ("resume",)), "evidence": evidence or {}, "priority": round(n * AREA_WEIGHT[area] / EFFORT[effort], 2),
            "activation": ("owner review required before activation" if review or area in ("resume",) else
                           "deterministic local tests, then a release only on the owner's approval")}


def hypotheses(cases: list[dict], found_outcomes: list[dict] | None = None) -> list[dict]:
    """Ranked improvement hypotheses from failures and from the outcome analysis. Each names a test that would settle it. Anything that would raise
    volume, solve a CAPTCHA, evade a restriction, resubmit an uncertain application or read visa facts out of outcomes is refused here, not downstream."""
    out = []
    by = defaultdict(list)
    for c in cases:
        by[(c["code"], c["ats"])].append(c)
    for (code, ats), rows in sorted(by.items(), key=lambda kv: -len(kv[1])):
        n = len(rows)
        if code == fd.SUBMIT_UNCONFIRMED or any(r["stage"] == "confirmation" for r in rows):
            out.append(_hyp("operational", f"confirmation:{ats}", f"{ats}: read what the employer's server answers to Submit, advisory only, so these {n} unconfirmed submissions say why",
                            n, "M", "low", "local fake employer returning accepted, refused and ambiguous answers; zero false accepted verdicts; hold text only", evidence={"code": code, "ats": ats}))
        elif code in (fd.FORM_UNRECOGNISED, fd.FORM_NEVER_RENDERED, fd.NO_APPLY_ENTRY, fd.SUBMIT_NOT_FOUND):
            out.append(_hyp("operational", f"form:{ats}:{code}", f"{ats}: capture a real page for the {n} {code} holds and extend the adapter against it",
                            n, "M", "low", "golden corpus fixture plus a fill test on a synthetic profile; the engine must still stop at every restriction", evidence={"code": code, "ats": ats}))
        elif code in (fd.QA_BLOCKED, fd.VALIDATION_ERRORS):
            out.append(_hyp("operational", f"qa:{ats}:{code}", f"{ats}: {n} applications stopped by {code}; find which rule fires and whether the rule or the form is wrong",
                            n, "S", "low", "reproduce each stop from the saved QA reasons; a fix may not weaken a QA rule", evidence={"code": code, "ats": ats}))
        elif code == fd.MISSING_REQUIRED_ANSWER:
            out.append(_hyp("operational", f"answers:{ats}", f"{n} applications wait on required questions with no verified answer; group them by wording so one decision from the owner covers many",
                            n, "M", "medium", "group wordings; the owner decides each; unknown or conflicting work-authorisation questions stay held", review=True, evidence={"code": code}))
        elif code in (fd.CAPTCHA_PRESENT, fd.BOT_PROTECTION, fd.AUTH_REQUIRED):
            out.append(_hyp("operational", f"handoff:{ats}:{code}", f"{ats}: {n} applications need a human ({code}); make the hand-off package and notification faster. The restriction itself is never worked around",
                            n, "S", "low", "hand-off packet contains the saved resume, the answers and the exact page; a test confirms nothing is automated past the restriction", evidence={"code": code}))
    for f in (found_outcomes or []):
        if f.get("kind") in ("observation", "threshold"):
            area = "resume" if str(f.get("dimension", "")).startswith("resume") else "job_search"
            out.append(_hyp(area, f"outcome:{f['dimension']}:{f['id']}", f["text"][:200], sum(g.get("n", 0) for g in f.get("evidence", {}).values() if isinstance(g, dict)),
                            "S", "medium", "an association, not a cause: compare on later applications before changing anything", review=True, evidence={"dimension": f["dimension"]}))
    return sorted((h for h in out if not FORBIDDEN.search(h["title"] + " " + h["test_plan"])), key=lambda h: -h["priority"])


# --- improvement history: what was proposed, tried and rejected -----------------------------------------------------------------------------------
STATUSES = ("proposed", "tested_positive", "tested_negative", "rejected", "adopted")
BLOCKING = ("tested_negative", "rejected")


def history(store) -> dict:
    return store.get_setting(HISTORY, {}) or {}


def record(store, key: str, status: str, note: str = "", evidence_n: int = 0, title: str = "", area: str = "") -> dict:
    if status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    book = dict(history(store))
    row = dict(book.get(key) or {"key": key, "title": title, "area": area, "log": []})
    row["status"] = status
    row["log"] = (row.get("log") or [])[-19:] + [{"status": status, "at": now_iso(), "note": str(note)[:300], "evidence_n": evidence_n}]
    book[key] = row
    store.set_setting(HISTORY, book)
    return row


def already_settled(store, h: dict) -> bool:
    """True when this hypothesis was tried without improvement or rejected, and the evidence has not at least doubled since: it is not proposed again."""
    row = history(store).get(h["key"])
    if not row or row.get("status") not in BLOCKING:
        return False
    last_n = (row.get("log") or [{}])[-1].get("evidence_n") or 0
    return not (h["affected"] >= 2 * max(last_n, 1))


def propose_new(store, hyps: list[dict]) -> list[dict]:
    fresh = [h for h in hyps if not already_settled(store, h)]
    for h in fresh:
        if (history(store).get(h["key"]) or {}).get("status") not in ("proposed", "tested_positive", "adopted"):
            record(store, h["key"], "proposed", "from the learning run", h["affected"], h["title"][:160], h["area"])
    return fresh


# --- evaluating a change against the current implementation -----------------------------------------------------------------------------------
def evaluate_change(baseline: list[dict], candidate: list[dict]) -> dict:
    """Each list holds deterministic test results {"case": str, "passed": bool, "unsafe": bool}. A change is 'improved' only when it passes more cases, regresses none,
    produces no unsafe outcome (a false accepted, a retry after Submit, a skipped safeguard) and was measured on enough cases. Deployment is then RECOMMENDED, never done."""
    b, c = {r["case"]: r for r in baseline}, {r["case"]: r for r in candidate}
    shared = sorted(set(b) & set(c))
    gained = [k for k in shared if c[k]["passed"] and not b[k]["passed"]]
    lost = [k for k in shared if b[k]["passed"] and not c[k]["passed"]]
    unsafe = [k for k in shared if c[k].get("unsafe")]
    if unsafe:
        verdict = "unsafe"
    elif lost:
        verdict = "regressed"
    elif len(shared) < MIN_CASES:
        verdict = "not enough cases"
    elif gained:
        verdict = "improved"
    else:
        verdict = "no change"
    return {"verdict": verdict, "cases": len(shared), "gained": gained, "lost": lost, "unsafe": unsafe, "deployment_recommended": verdict == "improved",
            "note": "a recommendation only; releasing is the owner's decision" if verdict == "improved" else "no deployment recommended"}


# --- one pass -----------------------------------------------------------------------------------------------------------------------------------
def run(store, cfg=None, now: datetime | None = None) -> dict:
    """Analyse what has been collected and store a report and proposals. Works the same whether the system is paused or active: it reads outcomes and never submits."""
    jobs = store.list_jobs()
    now = now or datetime.now(timezone.utc)
    metrics = funnel(jobs, spent=budget.spent(store), now=now)
    cases = failures(jobs)
    outcome_findings = optimize.findings(optimize.analyse(jobs, now))
    fresh = propose_new(store, hypotheses(cases, outcome_findings))
    base = store.get_setting(BASELINE)
    report = {"at": now_iso(), "metrics": metrics, "effectiveness": effectiveness(jobs, now), "vs_baseline": compare(base, metrics) if base else None,
              "failures_by_stage": dict(Counter(c["stage"] for c in cases)), "failures_by_recovery": dict(Counter(c["recovery"] for c in cases)),
              "hypotheses": fresh[:25], "withheld_as_already_settled": len(hypotheses(cases, outcome_findings)) - len(fresh), "failures": cases[:200]}
    store.set_setting(REPORT, report)
    store.add_event(None, "learning_run", failures=len(cases), proposals=len(fresh), confirmed=metrics["counts"]["confirmed"])
    return report


# --- job-search effectiveness: rates by category, resume version, source and ATS -----------------------------------------------------------------------
def _bucket(rows: list[dict]) -> dict:
    """One group's outcome counts with intervals. `unknown` = confirmed submissions old enough that silence means something, with no reply: never counted as rejected."""
    n = len(rows)
    replies = sum(r["status"] in optimize.REPLIED for r in rows)
    interviews = sum(r["status"] in INTERVIEW_SET for r in rows)
    return {"n": n, "replies": replies, "interviews": interviews, "offers": sum(r["status"] == "Offer" for r in rows), "rejections": sum(r["status"] == "Rejected" for r in rows),
            "unknown": sum(r["status"] not in optimize.REPLIED for r in rows), "reply": rate(replies, n), "interview": rate(interviews, n), "enough": n >= MIN_N}


INTERVIEW_SET = {"Phone Screen", "Interviewing", "Offer"}


def effectiveness(jobs: list[dict], now: datetime | None = None) -> dict:
    """The measures the owner asked for, from verified outcomes only. Rates by job category, resume version, source and ATS use confirmed submissions older than the wait period.
    Every group says whether it has enough data, and every comparison is an association: nothing here says a category, resume or source CAUSED a result."""
    now = now or datetime.now(timezone.utc)
    sent = [j for j in jobs if j.get("status") in SUBMITTED_STATUSES]
    confirmed = [j for j in sent if submission_state(j) == "confirmed"]
    cohort = [j for j in confirmed if optimize.verified(j) and optimize.mature(j, now)]
    reached = [j for j in jobs if j.get("status") in SUBMITTED_STATUSES or (j.get("status") in ("Held", "Manual") and (j.get("hold") or {}).get("code") not in (None, fd.ELIGIBILITY_REVIEW, fd.POSTING_CLOSED))]
    stalled = [j for j in reached if j.get("status") in ("Held", "Manual")]
    relevant = [j for j in jobs if j.get("status") != "Skipped"]
    prepared = [j for j in relevant if j.get("resume_pdf") or j.get("resume_key")]

    def by(keyfn):
        g: dict[str, list[dict]] = defaultdict(list)
        for j in cohort:
            g[str(keyfn(j))].append(j)
        return {k: _bucket(v) for k, v in sorted(g.items())}
    rec = {id(j): outcome_record(j) for j in cohort}
    counts = {"discovered": len(jobs), "relevant": len(relevant), "prepared": len(prepared), "reached_application": len(reached), "submitted": len(sent), "confirmed": len(confirmed),
              "recruiter_responses": sum(j["status"] in optimize.REPLIED for j in confirmed), "interviews": sum(j["status"] in INTERVIEW_SET for j in confirmed),
              "offers": sum(j["status"] == "Offer" for j in confirmed), "rejections": sum(j["status"] == "Rejected" for j in confirmed),
              "unknown_outcomes": sum(j["status"] not in optimize.REPLIED and optimize.mature(j, now) for j in confirmed if optimize.verified(j)),
              "too_recent_to_judge": sum(1 for j in confirmed if optimize.verified(j) and not optimize.mature(j, now))}
    return {"counts": counts, "cohort_size": len(cohort),
            "rates": {"confirmed_submission": rate(len(confirmed), len(sent) + sum(1 for j in reached if submission_state(j) == "uncertain")), "recruiter_response": rate(counts["recruiter_responses"], len(cohort)),
                      "interview_conversion": rate(sum(j["status"] in INTERVIEW_SET for j in cohort), len(cohort)), "application_failure": rate(len(stalled), len(reached))},
            "by_category": by(lambda j: j.get("track") or "unknown"), "by_resume_version": by(lambda j: rec[id(j)]["resume_bank"] or "unversioned"),
            "by_source": by(lambda j: rec[id(j)]["source"]), "by_ats": by(lambda j: j.get("ats") or "unknown"),
            "reading_guide": f"Groups under {MIN_N} confirmed, mature applications are marked not enough. Silence after {optimize.WAIT_DAYS} days is 'unknown outcome', never a rejection. A difference between groups is an "
                             "association (company, role, timing and posting also differ), not proof that the resume, category or source caused it."}
