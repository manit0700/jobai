"""One owner-approved LinkedIn Easy Apply submission, run on the owner's Mac while production stays paused.

This is the LinkedIn counterpart of localsubmit.submit_one (which handles ATS forms and refuses LinkedIn items). General automatic submission
(AUTO_SUBMIT) stays off: the only way this module submits is a fresh, unused owner approval (localsubmit.approve) that names exactly this job and,
when given, the SHA-256 of the exact resume PDF the owner reviewed.

Rules, all enforced here or in linkedin_run with approved_run set:
  - The approval names this job, has not expired (localsubmit.APPROVAL_TTL_MIN) and is spent the moment the attempt starts: one attempt, never two.
  - Production (this store) must be paused, so no scheduled run can race this attempt; the run lease is still taken.
  - The job must be a LinkedIn job in Not applied or Resume Ready, with no claim, no earlier uncertain or unresolved submission, no duplicate in the
    store's history, no owner exclusion (company or site; an approval never overrides one), within the LinkedIn daily cap and any active pilot.
  - The resume is the stored tailored PDF; when the approval names a SHA-256, a different file refuses the attempt (the engine also checks the
    uploaded file against it). Nothing is re-tailored.
  - The run is narrowed to this one job (only_id) and the claim right before Submit re-reads the approval and the exclusions.
  - Recording is linkedin_run.record: a dialog-scoped confirmation is Applied; anything else after the click is an uncertain submission (Held, never
    retried)."""
from __future__ import annotations

import hashlib
import uuid
from pathlib import Path

from . import dedupe, linkedin, localq, localsubmit, unresolved
from .store import SUBMITTED_STATUSES, now_iso

ALLOWED_STATUSES = ("Not applied", "Resume Ready")


def file_sha256(path) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def stored_resume(j: dict) -> dict:
    """The tailored resume already on the job, in the shape linkedin_run expects from make_resume. Never builds a new one."""
    pdf = j.get("resume_pdf")
    ok = bool(pdf) and Path(pdf).is_file()
    edits = j.get("edits") or {}
    return {"ok": ok, "pdf": pdf, "tex": j.get("resume_tex"), "track": j.get("track") or edits.get("track"), "coverage": j.get("ats_coverage"),
            "edits": {**edits, "track": edits.get("track") or j.get("track"), "coverage": edits.get("coverage", j.get("ats_coverage"))},
            "version": j.get("resume_version") or {}, "problems": [] if ok else ["the stored resume file is missing"]}


def problems(store, cfg, j: dict | None, approved_sha: str = "") -> list[str]:
    """Every reason this job may not be submitted now (empty = none). Reads only."""
    if j is None:
        return ["no such job"]
    out = []
    if j.get("ats") != "linkedin":
        out.append("not a LinkedIn job")
    if j.get("status") in SUBMITTED_STATUSES or j.get("status") not in ALLOWED_STATUSES:
        out.append(f"status '{j.get('status')}' does not allow applying")
    if j.get("submit_claim"):
        out.append("an earlier attempt still holds a claim on this job")
    if dedupe._uncertain(j) or unresolved.is_unresolved(j):
        out.append("an earlier submission on this job is uncertain or unresolved")
    if int(j.get("li_attempts") or 0) >= 2:
        out.append("two LinkedIn attempts already recorded on this job")
    if hit := localq._exclusion_check(store)(j):
        out.append(hit["why"])
    if dup := dedupe.find_duplicate(store, j):
        out.append(f"duplicate of {dup.get('company')} {dup.get('title')} ({dup.get('status')}, job {dup.get('id')})")
    if why := localsubmit.pilot_problem(store, cfg, j):
        out.append(why)
    res = stored_resume(j)
    if not res["ok"]:
        out.append("the stored resume file is missing")
    elif approved_sha and file_sha256(res["pdf"]) != approved_sha:
        out.append("the resume file is not the one the owner approved (SHA-256 differs)")
    return out


def submit_linkedin_one(store, cfg, job_id: str, headless: bool = False, easy=None, now=None, **easy_kw) -> dict:
    """Submit ONE owner-approved LinkedIn job. Returns what happened; never raises for a refusal."""
    from . import budget
    from .linkedin_run import apply_linkedin
    jid = str(job_id or "").strip()
    out: dict = {"id": jid, "submit": False, "outcome": None, "refused": ""}
    rec = store.get_setting(localsubmit.SETTING, None)
    if why := localsubmit.approval_problem(rec, jid, now=now):
        return localsubmit._refuse(out, why)
    if not store.get_setting("paused", False):
        return localsubmit._refuse(out, "production is not paused: a scheduled run could race this attempt")
    j = store.get_job(jid)
    if bad := problems(store, cfg, j, (rec or {}).get("resume_sha256", "")):
        store.add_event(jid, "local_submit_refused", why="; ".join(bad)[:300], company=(j or {}).get("company"), title=(j or {}).get("title"))
        return localsubmit._refuse(out, "; ".join(bad))
    if not budget.can_spend(store):
        return localsubmit._refuse(out, "budget cap reached")

    run = uuid.uuid4().hex
    rec = dict(rec or {})
    rec.update(run=run, started_at=now_iso())
    store.set_setting(localsubmit.SETTING, rec)              # the approval is used from here on, whatever happens next
    if (store.get_setting(localsubmit.SETTING, None) or {}).get("run") != run:
        return localsubmit._refuse(out, "the owner's approval could not be reserved for this run")
    store.add_event(jid, "local_submit_start", company=j.get("company"), title=j.get("title"), approved_by=rec.get("by"), site="linkedin")
    out["submit"] = True
    try:
        r = apply_linkedin(store, cfg, limit=1, submit=True, easy=easy or linkedin.easy_apply, make_resume=lambda job, c: stored_resume(job),
                           headless=headless, only_id=jid, approved_run=run, **easy_kw)
    except Exception as e:  # noqa: BLE001 - a claim, if taken, stays: the stale-claim recovery turns it into an uncertain submission
        store.add_event(jid, "local_submit_error", error=f"{type(e).__name__}: {str(e)[:160]}")
        out.update(outcome="error", reason=f"engine error: {type(e).__name__}")
        return out
    after = store.get_job(jid) or {}
    outcome = next((k for k in ("submitted", "held", "failed", "skipped", "dry_run_ok") if r.get(k)), None)
    if r.get("excluded"):
        outcome = "excluded"
    elif r.get("not_claimed"):
        outcome = "not_claimed"
    out.update(outcome=outcome or "not_attempted", run=r, status=after.get("status"), reason=r.get("stopped") or after.get("last_reason", ""),
               confirmation=after.get("confirmation"))
    store.add_event(jid, "local_submit_end", outcome=out["outcome"], status=after.get("status"), site="linkedin")
    return out
