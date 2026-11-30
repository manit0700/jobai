"""One owner-approved submission, run on the owner's Mac while production stays paused.

Why this exists: local-prepare never submits (by design), and the cloud apply run refuses to start while production is paused. When the owner
reviews a clean local-prepare and approves submitting that ONE application, this module submits it with the same engine, the same mandatory
QA checkpoint, the same confirmation check and the same record-keeping as the cloud run (pipeline._safe_record), and nothing else.

Rules, all enforced here:
  - The owner's approval is recorded first (approve), names exactly one job, expires after APPROVAL_TTL_MIN and is used at most once.
  - Production must be paused, so the cloud scheduler cannot race this attempt.
  - The job must be READY in the local queue (no duplicate, no uncertain or unresolved earlier submission, no bot check, eligible), its status
    must allow applying, and its last local-prepare must be a clean dry run with a QA PASS.
  - The claim before the click (ApprovedClaim) re-reads the approval: revoking it (revoke) stops the attempt before Submit is pressed.
  - Everything after the click is recorded by the cloud's own _safe_record: no confirmation means an uncertain submission (Held, never retried).
  - No email-code reader is attached. Headless, a form that asks for an emailed code is held for the owner, not retried. In a visible window
    (headless=False) the engine waits at the code prompt for the owner to type the code and press the button (OwnerCode); the code is
    never read, typed or stored by the engine."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import applier, lifecycle, localq, runlease
from .store import APPLY_ELIGIBLE, SUBMITTED_STATUSES, now_iso

SETTING = "owner_submit_approval"
APPROVAL_TTL_MIN = 120
OWNER_CODE_TIMEOUT_S = 600
SUBMITTABLE = APPLY_ELIGIBLE | {"Manual"}                  # Manual = the local queue (e.g. the owner checked an earlier attempt and found it not submitted)


class OwnerCode:
    """Marks the visible-window mode for the engine: at an emailed-code prompt it waits for the owner instead of reading Gmail.
    Calling it returns no code, so a path that does not know the mode can never type anything."""
    owner_types = True

    def __init__(self, timeout_s: float = OWNER_CODE_TIMEOUT_S):
        self.timeout_s = timeout_s

    def __call__(self, since=None):
        return None

    def on_prompt(self) -> None:
        """Alert the owner on this Mac that the code step is waiting (a system notification; nothing is typed or sent anywhere)."""
        import subprocess
        import sys
        if sys.platform == "darwin":
            subprocess.run(["osascript", "-e", 'display notification "Type the emailed code in the Google Chrome for Testing window" '
                            'with title "JobAI: code needed" sound name "Glass"'], timeout=5, check=False, capture_output=True)


def _parse(ts) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def approve(store, job_id: str, by: str, now: datetime | None = None, resume_sha256: str = "") -> dict:
    """Record the owner's approval to submit ONE job. Replaces any earlier approval; never submits anything itself. resume_sha256, when given,
    pins the exact resume file the owner reviewed (localsubmit_linkedin refuses any other file)."""
    if not job_id or not by:
        raise ValueError("job_id and who approved it are required")
    j = store.get_job(str(job_id))
    if j is not None and (hit := localq._exclusion_check(store)(j)):     # owner decision 2026-11-28: an excluded job cannot be approved
        raise ValueError(f"cannot approve: {hit['why']}")
    now = now or datetime.now(timezone.utc)
    rec = {"job_id": str(job_id), "by": str(by)[:300], "approved_at": now.isoformat(timespec="seconds"),
           "expires_at": (now + timedelta(minutes=APPROVAL_TTL_MIN)).isoformat(timespec="seconds"), "run": None}
    if resume_sha256:
        rec["resume_sha256"] = str(resume_sha256).strip().lower()
    store.set_setting(SETTING, rec)
    store.add_event(job_id, "submit_approved", by=rec["by"], expires_at=rec["expires_at"], resume_sha256=rec.get("resume_sha256", ""))
    return rec


def revoke(store) -> None:
    rec = store.get_setting(SETTING, None)
    store.set_setting(SETTING, None)
    if rec:
        store.add_event(rec.get("job_id"), "submit_approval_revoked")


def approval_problem(rec, job_id: str, run: str | None = None, now: datetime | None = None) -> str:
    """Why this approval does not allow submitting job_id (empty string = it does). With run=None the approval must be unused;
    with a run token it must belong to that run."""
    now = now or datetime.now(timezone.utc)
    if not isinstance(rec, dict) or not rec.get("job_id"):
        return "no owner approval to submit is recorded"
    if rec["job_id"] != str(job_id):
        return "the owner's approval is for a different job"
    exp = _parse(rec.get("expires_at"))
    if exp is None or now >= exp:
        return "the owner's approval has expired"
    if run is None and rec.get("run"):
        return "the owner's approval was already used"
    if run is not None and rec.get("run") != run:
        return "the owner's approval belongs to another run"
    return ""


class ApprovedClaim(lifecycle.Claim):
    """The claim before the click, for an owner-approved local submit. Production is paused on purpose, so instead of the paused setting this gate
    reads the owner's approval: it must still name this job and this run, before the claim is written and again after it is read back."""

    def __init__(self, store, job_id: str, run: str, lease=None):
        super().__init__(store, job_id, lease=lease)
        self.run = run

    def _not_approved(self, why: str) -> bool:
        self.refused = "approval"
        self.store.add_event(self.job_id, "submit_claim", ok=False, why=why)
        return False

    def __call__(self) -> bool:
        if why := approval_problem(self.store.get_setting(SETTING, None), self.job_id, self.run):
            return self._not_approved(why)
        if self._lease_lost():
            return False
        mine = self._take(by="owner-approved local submit")         # atomic claim, then read back
        if mine is None:
            return False
        if mine and (why := approval_problem(self.store.get_setting(SETTING, None), self.job_id, self.run)):
            self.release()                                   # revoked between the first check and the claim: stand down
            return self._not_approved(why)
        self.store.add_event(self.job_id, "submit_claim", ok=mine, token=self.token[:8], mode="owner-approved local submit")
        return mine


def default_engine(items: list[dict], profile: dict, submit: bool, headless: bool = True):
    plain = [it for it in items if it.get("site") != "linkedin"]
    if len(plain) != len(items):
        raise ValueError("owner-approved local submit covers ATS forms only, not LinkedIn")
    return list(applier.apply_batch(plain, profile, submit=submit, headless=headless))


def pilot_problem(store, cfg, job: dict) -> str:
    """Why an active pilot does not allow this owner-approved submit (empty string = it does): the job's platform must be on the pilot's list,
    no trip condition may hold (an uncertain submission, a duplicate, missing evidence, the total reached), and there must be room under the
    pilot's daily cap and in its remaining total. With no pilot active this adds nothing. Reads only; production is already paused here."""
    from . import pilot
    from .pipeline import cap_used_today
    if not pilot.active(store):
        return ""
    if not pilot.allows(store, job):
        return f"a pilot is active and it does not allow the platform '{job.get('ats') or 'unknown'}'"
    if why := pilot.trip_reason(store):
        return f"the pilot's limits stop this: {why}"
    if pilot.remaining(store) <= 0:
        return "the pilot's total is reached"
    if pilot.effective_cap(store, cfg.daily_cap) - cap_used_today(store) <= 0:
        return "the pilot's daily cap is reached"
    return ""


def _refuse(out: dict, why: str) -> dict:
    out["refused"] = why
    return out


def submit_one(store, cfg, job_id: str, headless: bool = True, apply_fn=None, make_resume=None, now: datetime | None = None) -> dict:
    """Submit ONE owner-approved job with the existing engine. Returns what happened; never raises for a refusal."""
    from . import budget, evidence_store
    from .answers import owner_profile
    jid = str(job_id or "").strip()
    out: dict = {"id": jid, "submit": False, "outcome": None, "refused": ""}
    if why := approval_problem(store.get_setting(SETTING, None), jid, now=now):
        return _refuse(out, why)
    if not store.get_setting("paused", False):
        return _refuse(out, "production is not paused: the cloud scheduler could race this attempt")
    j = store.get_job(jid)
    if j is None:
        return _refuse(out, "no such job")
    if j.get("status") in SUBMITTED_STATUSES or j.get("status") not in SUBMITTABLE:
        return _refuse(out, f"status '{j.get('status')}' does not allow applying")
    if j.get("submit_claim"):
        return _refuse(out, "an earlier attempt still holds a claim on this job")
    if j.get("ats") == "linkedin" or "linkedin.com" in str(j.get("url") or ""):
        return _refuse(out, "a LinkedIn job: use localsubmit_linkedin (jobai local-submit routes it), never the ATS engine")
    if hit := localq._exclusion_check(store)(j):              # owner decision 2026-11-28: an approval never overrides an exclusion
        store.add_event(jid, "local_submit_refused", why=hit["why"], company=j.get("company"), title=j.get("title"))
        return _refuse(out, hit["why"])
    if why := pilot_problem(store, cfg, j):
        store.add_event(jid, "local_submit_refused", why=why, company=j.get("company"), title=j.get("title"))
        return _refuse(out, why)
    row = next((r for r in localq.build(store, cfg) if r["id"] == jid), None)
    if row and row.get("blocker") == "POSSIBLE_REPOST":       # the owner's repost approval (repost-approve) is a separate, explicit decision
        store.add_event(jid, "local_submit_refused", why="possible repost", company=j.get("company"), title=j.get("title"))
        return _refuse(out, f"possible repost, not approved: {row['next_action']}")
    if row is None or row["readiness"] != localq.READY:
        return _refuse(out, "not READY in the local queue" + (f": {row['readiness']} {row.get('blocker') or ''}".rstrip() if row else ""))
    lp = j.get("local_prep") or {}
    if lp.get("outcome") != "dry_run_ok" or lp.get("qa_verdict") != "PASS":
        return _refuse(out, "the last local-prepare was not a clean dry run with a QA PASS")
    if not budget.can_spend(store):
        return _refuse(out, "budget cap reached")
    try:
        evidence_store.ensure()
    except evidence_store.EvidenceError as e:
        return _refuse(out, f"applicant evidence unavailable: {str(e)[:120]}")

    prof = owner_profile(store, cfg)
    pdf = localq._resolve_resume(cfg, j)
    resume = {"ok": True, "coverage": j.get("ats_coverage"), "edits": j.get("edits") or {}, "pdf": pdf, "tex": j.get("resume_tex"),
              "version": j.get("resume_version") or {}, "problems": []}
    if not pdf:
        try:
            from .resume import tailor
            r = (make_resume or tailor)(j, cfg)
        except Exception as e:  # noqa: BLE001
            return _refuse(out, f"no resume file and tailoring failed: {type(e).__name__}")
        if not r.get("ok"):
            return _refuse(out, "tailored resume failed its ATS check")
        pdf = r["pdf"]
        resume = {"ok": True, "coverage": r.get("coverage"), "edits": r.get("edits") or {}, "pdf": pdf, "tex": r.get("tex"),
                  "version": r.get("version") or {}, "problems": []}

    lease = runlease.Lease(store)                            # a cloud apply run still finishing (PAUSING) holds it: never overlap with one
    if not lease.acquire():
        store.add_event(jid, "local_submit_refused", why=lease.refused, company=j.get("company"), title=j.get("title"))
        return _refuse(out, lease.refused)
    try:
        return _attempt(store, cfg, jid, j, prof, pdf, resume, headless, apply_fn, out, lease)
    finally:
        lease.release()


def _attempt(store, cfg, jid: str, j: dict, prof: dict, pdf, resume: dict, headless: bool, apply_fn, out: dict, lease) -> dict:
    """The part of submit_one that runs under the run lease: reserve the approval, then one attempt through the engine and _safe_record."""
    from .llm_assist import make_assist
    from .pipeline import ReadyClaim, _safe_record, make_qa
    run = uuid.uuid4().hex
    rec = dict(store.get_setting(SETTING, None) or {})
    rec.update(run=run, started_at=now_iso())
    store.set_setting(SETTING, rec)                          # the approval is used from here on, whatever happens next
    if (store.get_setting(SETTING, None) or {}).get("run") != run:
        return _refuse(out, "the owner's approval could not be reserved for this run")
    claim = ReadyClaim(store, jid, ApprovedClaim(store, jid, run, lease=lease), capability=j.get("capability"), pause_gate=False)   # READY, then the approved claim
    item = {"url": localq._url(j), "resume": pdf, "shot": str(Path(cfg.data_dir) / "shots" / f"{jid}.png"), "id": jid, "site": "ats",
            "extra": {"_job_id": jid, "_job_title": j.get("title", ""), "_company": j.get("company", ""), "_location": j.get("location", ""),
                      "_job_description": (j.get("description") or "")[:8000]},
            "assist": make_assist(store, cfg, j), "qa_fn": make_qa(store, j, prof, resume), "claim_fn": claim}
    if not headless:
        item["code_fn"] = OwnerCode()
    store.add_event(jid, "local_submit_start", company=j.get("company"), title=j.get("title"), approved_by=rec.get("by"))
    out["submit"] = True
    try:
        results = list((apply_fn or default_engine)([item], prof, submit=True, headless=headless))
    except Exception as e:  # noqa: BLE001 - the claim (if taken) stays: the stale-claim recovery turns it into an uncertain submission
        store.add_event(jid, "local_submit_error", error=f"{type(e).__name__}: {str(e)[:160]}")
        out["outcome"] = "error"
        out["reason"] = f"engine error: {type(e).__name__}"
        return out
    for _it, res in results:
        if claim.acquired and res.outcome not in ("submitted", "held"):
            # the claim is taken only right before Submit: an engine that then reports 'failed' (a crash past the click) may have sent it, so it is
            # an uncertain submission (Held, SUBMIT_UNCONFIRMED, checked against Gmail), never left for a retry
            import dataclasses
            from . import formdiag as fd
            res = dataclasses.replace(res, outcome="held", code=fd.SUBMIT_UNCONFIRMED,
                                      reason=f"submit clicked, but the outcome is unknown: the engine reported {res.outcome}: {res.reason}")
        _safe_record(store, store.get_job(jid) or j, res, True, cfg)
        claim.release()
        out.update(outcome=res.outcome, reason=str(getattr(res, "reason", "") or "")[:200], filled=int(getattr(res, "filled", 0) or 0),
                   screenshot=getattr(res, "screenshot", "") or "", confirmation=bool(getattr(res, "confirmation", None)))
    after = store.get_job(jid) or {}
    out["status"] = after.get("status")
    store.add_event(jid, "local_submit", outcome=out["outcome"], status=out["status"], company=j.get("company"), title=j.get("title"))
    return out
