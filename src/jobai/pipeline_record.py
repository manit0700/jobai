"""Recording one apply outcome: the agent journal line, answers learned from an accepted application, and the job's new status.

Split out of pipeline.py; pipeline re-exports every name. Also the READY step a real submission takes right before its claim (ReadyClaim). _safe_record stays in pipeline and calls _record through
pipeline's namespace, so a test or caller that replaces pipeline._record still intercepts it.
"""
from __future__ import annotations

import re
import uuid

from . import blobs, coverletter, formdiag as fd, improve, qa, reconcile
from .answers import norm_q
from .config import Config
from .store import now_iso, set_status, update_job


def say(store, agent: str, job: dict | None, text: str) -> None:
    """One line in an agent's journal, written the way a person would narrate the work."""
    store.add_event((job or {}).get("id"), "agent", agent=agent, company=(job or {}).get("company"),
                    title=(job or {}).get("title"), text=text[:500])


def learn_from_success(store, job: dict, qa: list[dict]) -> int:
    """Short factual answers the model gave on an accepted application are safe to reuse next time,
    which saves Gemini calls. Essays and anything naming the company are never reused."""
    mem = dict(store.get_setting("qa_memory", {}))
    company = (job.get("company") or "").lower()
    n = 0
    for q in qa:
        if q["source"] not in ("llm-choice", "llm-text") or q["status"] != "filled":
            continue
        ans = q["answer"]
        from . import evidence, profile_kb                 # never learn a consent, a factual claim about the applicant, or any Yes/No: they are decided from evidence each time
        if profile_kb.triage(q["question"])[0] == "escalate" or evidence.decide(q["question"], []).status != evidence.PASS or re.match(r"\s*(yes|no|true|false)\b", str(ans), re.I):
            continue
        if len(ans) > 80 or (company and (company in q["question"].lower() or company in ans.lower())):
            continue
        key = norm_q(q["question"])
        if key and key not in mem and len(mem) < 400:
            mem[key] = ans; n += 1
    if n:
        store.set_setting("qa_memory", mem)
    return n


_REASON_CODES = (("login or account", fd.AUTH_REQUIRED), ("captcha", fd.CAPTCHA_PRESENT), ("required fields", fd.MISSING_REQUIRED_ANSWER),
                 ("form not recognised", fd.FORM_UNRECOGNISED), ("qa ", fd.QA_BLOCKED), ("posting closed", fd.POSTING_CLOSED),
                 ("submit clicked", fd.SUBMIT_UNCONFIRMED), ("email verification", fd.EMAIL_CODE_REQUIRED), ("validation errors", fd.VALIDATION_ERRORS),
                 ("no submit button", fd.SUBMIT_NOT_FOUND))


def code_of(res) -> str:
    """The structured hold code for a result; older result paths that only carry a reason are mapped by prefix."""
    if getattr(res, "code", ""):
        return res.code
    low = (res.reason or "").lower()
    return next((c for prefix, c in _REASON_CODES if low.startswith(prefix)), "")


def _unverified(res):
    """A 'submitted' result with no recorded confirmation is not trusted: it becomes an uncertain submission (held, checked against Gmail, never retried)."""
    import dataclasses
    if getattr(res, "outcome", "") == "submitted" and not getattr(res, "confirmation", None):
        return dataclasses.replace(res, outcome="held", code=fd.SUBMIT_UNCONFIRMED,
                                   reason="submit clicked, but no verifiable confirmation was recorded; check Gmail before any retry")
    return res


READY_STATUS = "Ready to Submit"


def mark_ready(store, job_id: str, capability: dict | None = None) -> tuple[str, str] | None:
    """The READY step of a real submission: persist the capability verdict and the readiness/QA result, and move the job to Ready to Submit through
    set_status (so refusal() and the lifecycle graph judge the move). Returns (status before, token) when this call made the move, None when it was
    refused: a claim is already there, the stored QA verdict is not PASS, or set_status said no (an uncertain submission, a graph block)."""
    job = store.get_job(job_id) or {}
    qa_check = job.get("qa_check") if isinstance(job.get("qa_check"), dict) else {}
    if not job or job.get("submit_claim") or qa_check.get("verdict") not in (None, "PASS"):
        return None
    token = uuid.uuid4().hex[:12]
    check = {"token": token, "at": now_iso(), "submit": True, "from": job.get("status"), "qa_verdict": qa_check.get("verdict"), "qa_score": qa_check.get("score")}
    cap = capability or job.get("capability")
    out = set_status(store, job_id, READY_STATUS, ready_check=check, **({"capability": cap} if cap else {}))
    return (check["from"], token) if (out.get("ready_check") or {}).get("token") == token and out.get("status") == READY_STATUS else None


def unmark_ready(store, job_id: str, before: str, token: str, why: str) -> bool:
    """Undo a READY step whose claim was refused before any click (pause, lost lease, another attempt claimed first): nothing was sent, so the job
    goes back to the status it had. Only this step's own move is undone, and never while a claim is on the job (that attempt's outcome decides)."""
    job = store.get_job(job_id) or {}
    rc = job.get("ready_check") or {}
    if job.get("status") != READY_STATUS or rc.get("token") != token or job.get("submit_claim"):
        return False
    rc = {**rc, "undone": str(why)[:120], "undone_at": now_iso()}
    if before == READY_STATUS:
        update_job(store, job_id, ready_check=rc)
        return True
    return set_status(store, job_id, before, ready_check=rc).get("status") == before


class ReadyClaim:
    """The claim_fn the apply run hands the form filler: the READY step, then the attempt claim (lifecycle.Claim), in that order, right before the
    Submit click. So every real submission is recorded READY -> SUBMITTED. The READY write happens only while the run holds its lease and is not
    paused, so no other worker can pick the job in between; the claim's own checks (pause, lease, compare-and-set) are unchanged and still decide.
    No READY step, no claim, no click. `refused` and `release` are the claim's. `pause_gate=False` is for a claim that is not gated on the paused
    setting (localsubmit.ApprovedClaim: the owner-approved submit runs while production is paused and reads the owner's approval instead)."""

    def __init__(self, store, job_id: str, claim, capability: dict | None = None, pause_gate: bool = True):
        self.store, self.job_id, self.claim, self.capability, self.pause_gate = store, job_id, claim, capability, pause_gate

    @property
    def refused(self) -> str:
        return getattr(self.claim, "refused", "")

    @property
    def acquired(self) -> bool:
        return bool(getattr(self.claim, "acquired", False))

    def release(self) -> None:
        self.claim.release()

    def __call__(self) -> bool:
        lease = getattr(self.claim, "lease", None)
        if (self.pause_gate and self.store.get_setting("paused", False)) or (lease is not None and not lease.renew()):
            return self.claim()                       # the claim refuses (paused / lease) and says so; nothing is written first
        marked = mark_ready(self.store, self.job_id, self.capability)
        if marked is None:
            self.store.add_event(self.job_id, "submit_claim", ok=False, why="the READY step was refused, so no claim was taken and nothing is submitted")
            return False
        try:
            ok = self.claim()
        except BaseException:
            unmark_ready(self.store, self.job_id, *marked, why="the claim raised")
            raise
        if not ok:
            unmark_ready(self.store, self.job_id, *marked, why=f"the claim was refused ({self.refused or 'not confirmed'}); nothing was sent")
        return ok


def _record(store, job: dict, res, submitted_mode: bool, cfg: Config | None = None) -> None:
    jid = job["id"]
    res = _unverified(res)
    res = coverletter.policy_hold(job, res, code_of(res))         # a required cover letter the writing policy withheld: WRITING_POLICY, not a question
    code = code_of(res)
    shot_key = blobs.publish(cfg, res.screenshot, f"shots/{jid}.png") if cfg else None
    common = {"last_result": res.outcome, "last_reason": res.reason, "unanswered": res.unanswered,
              "screenshot": res.screenshot, "shot_key": shot_key, "attempts": job.get("attempts", 0) + 1,
              "qa": res.qa[:90], "attempt_at": now_iso(), "last_code": code, "diag": getattr(res, "diag", {}) or {},
              "hold": fd.hold_card(code, res.reason, getattr(res, "missing", None)) if res.outcome in ("held", "failed") else None}
    by = {}
    for q in res.qa:
        by[q["source"]] = by.get(q["source"], 0) + 1
    say(store, "Form filler", job,
        f"{res.outcome.replace('_', ' ')}: filled {res.filled} fields ({by.get('llm-text', 0) + by.get('llm-choice', 0)} written by Gemini, "
        f"{by.get('memory', 0)} from memory, the rest by rules). {res.reason}" + (f" Could not answer: {'; '.join(res.unanswered[:3])}." if res.unanswered else ""))
    if res.outcome == "submitted":
        learned = learn_from_success(store, job, res.qa)
        if learned:
            say(store, "Answer assistant", job, f"Learned {learned} reusable answer(s) from this accepted application so the next form needs no model call.")
    if res.outcome == "submitted":
        post = qa.post_submission(job, {"confirmation_page": "confirmation" in (res.reason or ""), "application_id": None,
                                        "confirmation_email": False, "reason": res.reason or ""})
        set_status(store, jid, "Applied", applied_at=now_iso(), mode="auto", qa_post=post, confirmation=res.confirmation, **common)
    elif res.outcome == "dry_run_ok":
        d = common["diag"]                            # a dry run ends at READY, with its readiness/QA result kept like a real attempt's
        set_status(store, jid, READY_STATUS, ready_check={"at": now_iso(), "submit": False, "from": job.get("status"), "qa_verdict": d.get("qa_verdict"),
                                                          "qa_score": d.get("qa_score")}, **common)
    elif res.outcome == "held" and res.reason.startswith("posting closed"):
        set_status(store, jid, "Skipped", skip_reasons=["not legit: the posting is closed or gone"], **common)
    elif res.outcome == "held":
        set_status(store, jid, "Held", **common)            # includes "submit clicked, unconfirmed": never retried
        if code == fd.AUTH_REQUIRED:
            reconcile.note_auth(store, jid)                 # login wall -> saved application for the owner (never retried, never a password)
        else:
            reconcile.note_uncertain(store, jid)            # CAPTCHA -> owner handoff; unconfirmed -> Gmail checks at 0/15m/1h/24h
    else:                                  # failed: retry once next run, then hold
        if common["attempts"] >= 2:
            set_status(store, jid, "Held", **common)
        else:
            update_job(store, jid, **common)
    store.add_event(jid, "apply", outcome=res.outcome, reason=res.reason, company=job["company"],
                    title=job["title"], filled=res.filled, submit=submitted_mode, code=code)
    try:
        improve.record_application(store, job, res)             # the agent learns from every single attempt
    except Exception as e:  # noqa: BLE001 - learning never blocks the run
        store.add_event(jid, "learn_failed", error=str(e)[:200])
