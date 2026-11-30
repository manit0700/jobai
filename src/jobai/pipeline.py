"""The daily apply loop: pick candidates, tailor a resume per job, apply, record."""
from __future__ import annotations

import hashlib
import math
import os
import re
import random
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import apply_url, employment, formdiag as fd, linkedin_check, preflight, reconcile, budget
from . import blobs
from .answers import build_profile, owner_profile, norm_q
from .applier import apply_batch
from .config import Config
from .fit import review
from .llm_assist import make_assist
from .resume import tailor
from .sourcing import ACCOUNT_ATS, AUTO_ATS, MANUAL_ATS, title_relevant
from . import capability, coverletter, decision, dedupe, improve, qa, repost, sponsorship, writing_policy
from . import lifecycle, runlease
from .alerts import alert
from .store import SUBMITTED_STATUSES, now_iso, set_status, update_job

LLM_VERSION = 4          # bump when the answer assistant improves: jobs held for lack of an answer get one more try

# Candidate picking / cap accounting and outcome recording live in their own modules; every name stays importable from pipeline
# (linkedin_run, localq, localsubmit, reprocess, strategist, optimize, cli, tests). Names a test replaces on pipeline (pick_candidates,
# _record, ...) are looked up here at call time, so the replacement still takes effect.
from .pipeline_pick import (  # noqa: F401,E402
    CT, DEFAULT_STRATEGY, age_days, applied_on, applied_today, attempted_today, cap_used_today, pick_candidates, shard, site_key, strategy,
    today_ct, worker_share)
from .pipeline_record import (  # noqa: F401,E402
    _REASON_CODES, ReadyClaim, _record, _unverified, code_of, learn_from_success, mark_ready, say, unmark_ready)


def _safe_record(store, job: dict, res, submitted_mode: bool, cfg) -> None:
    """Record one outcome without letting a storage error end the batch. If the write fails AFTER a submit may have happened, the job is parked as an
    uncertain submission, never left as 'Not applied' (which the next run would apply again: a duplicate)."""
    try:
        _record(store, job, res, submitted_mode, cfg)
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {str(e)[:120]}"
        try:
            store.add_event(job["id"], "record_failed", error=err, outcome=getattr(res, "outcome", None))
            if getattr(res, "outcome", "") in ("submitted", "held", "failed"):
                set_status(store, job["id"], "Held", last_code=fd.SUBMIT_UNCONFIRMED, last_reason="submit clicked, but recording the outcome failed; check Gmail before any retry",
                           hold=fd.hold_card(fd.SUBMIT_UNCONFIRMED, "recording the outcome failed after the attempt"), attempts=job.get("attempts", 0) + 1, attempt_at=now_iso(), submit_claim=None)
                alert(store, "critical", "RECORD_FAILED", "The outcome could not be recorded after an attempt; the job is held as an uncertain submission.", job)
        except Exception:  # noqa: BLE001 - the store itself is down: nothing more can be written; the run log keeps the error
            pass


def after_claim(res, claim):
    """The outcome to record once the engine reports. The claim is taken only right before the Submit click, so when it was acquired, any outcome
    other than submitted or held (e.g. 'failed' from a page that crashed after the click) may hide a real submission: it becomes an uncertain
    submission (held, SUBMIT_UNCONFIRMED, then reconcile.note_uncertain via _record), never a retryable failure. Before the claim nothing was
    clicked, so the outcome stays what the engine said."""
    import dataclasses
    if not getattr(claim, "acquired", False) or getattr(res, "outcome", "") in ("submitted", "held"):
        return res
    return dataclasses.replace(res, outcome="held", code=fd.SUBMIT_UNCONFIRMED,
                               reason=f"submit clicked, but the outcome is unknown: the engine reported {res.outcome}: {res.reason}"[:300])


def _frame_empty(fr) -> list[str]:
    from .formjs import EMPTY_REQUIRED_JS
    try:
        return list(fr.evaluate(EMPTY_REQUIRED_JS))
    except Exception:  # noqa: BLE001 - a sealed or navigating frame has nothing to report
        return []


def make_qa(store, job: dict, prof: dict, resume: dict):
    """The mandatory pre-submission QA checkpoint for one job. Every submit path (generic forms and LinkedIn Easy Apply)
    is given this and refuses to click Submit without a PASS from it."""
    def _qa(page, rows):
        try:                                                  # ask the live page what is still empty, in every frame that holds a form
            empty = sorted({m for fr in page.frames if fr.url != "about:blank" for m in _frame_empty(fr)})
        except Exception:  # noqa: BLE001 - no live evidence is "not available", never a pass or a fail
            empty = None
        res = qa.pre_submission(job, prof, rows, resume, {"body_text": page.inner_text("body")[:6000], "title": page.title(), "url": page.url,
                                                          "empty_required": empty}, store)
        qa.learn(store, job, res, "pre-submission")
        update_job(store, job["id"], qa_check={"verdict": res["verdict"], "score": res["score"], "reasons": res["reasons"][:4]})
        return res
    return _qa


def _route_preflight(store, cfg: Config, job: dict, res: dict) -> bool:
    """Act on a preflight verdict. True = carry on to tailoring and applying. Anything else is parked or deferred, with the reason on the dashboard."""
    preflight.record(store, job, res)
    cls, code = res["class"], res.get("code", "")
    if cls == fd.AUTOMATION_READY:
        say(store, "Form filler", job, f"Preflight: the form for {job['company']} is readable ({res['diag'].get('fields')} fields"
            + (f", reached through '{res['diag']['followed'][0]}'" if res["diag"].get("followed") else "") + "). Going ahead.")
        return True
    if code == fd.POSTING_CLOSED:
        set_status(store, job["id"], "Skipped", skip_reasons=["not legit: the posting is closed or gone"])
        return False
    if cls in (fd.AUTH_REQUIRED, fd.HUMAN_VERIFICATION_REQUIRED):
        fields: dict = {}
        try:                                                # the saved package needs a resume; the expensive council and cover letter are skipped
            r = tailor(job, cfg)
            fields = dict(resume_pdf=r["pdf"], resume_tex=r["tex"], resume_version=r.get("version"), resume_key=blobs.publish(cfg, r["pdf"], f"resumes/{job['id']}/{Path(r['pdf']).name}"),
                          track=r["track"], ats_coverage=r["coverage"])
        except Exception as e:  # noqa: BLE001 - no resume still parks the job; the owner can attach one
            store.add_event(job["id"], "tailor_failed", error=str(e)[:200])
        reason = {fd.AUTH_REQUIRED: "login or account creation required",
                  fd.BOT_PROTECTION: "captcha present (the site served a bot-protection challenge instead of the form; needs a human)"
                  }.get(code, "captcha present (needs a human)")
        set_status(store, job["id"], "Held", last_reason=reason, last_code=code, hold=fd.hold_card(code, reason), diag=res["diag"],
                   attempt_at=now_iso(), last_result="held", **fields)
        (reconcile.note_auth if code == fd.AUTH_REQUIRED else reconcile.note_uncertain)(store, job["id"])
        say(store, "Form filler", job, f"Preflight: {fd.hold_card(code)['title']} at {job['company']}. Saved for you to finish by hand; no resume tailoring or model call was spent on it.")
        return False
    say(store, "Form filler", job, f"Preflight: could not reach a form for {job['company']} ({cls}, {code or 'unclear'}). Not attempted now; it will be looked at again later.")
    return False


def run_apply(store, cfg: Config, limit: int | None = None, submit: bool | None = None, sleep=time.sleep, diverse: bool = False) -> dict:
    """One apply run, with checkpoints in the audit trail: claims left by a run that died are resolved first, the start is logged, and an
    aborted run says so (and alerts) before its exception propagates. The run lease (runlease) comes first: while another execution holds it, this run applies nothing."""
    lease = runlease.Lease(store)
    if not lease.acquire():
        return {"requeued": 0, "attempted": 0, "submitted": 0, "dry_run_ok": 0, "held": 0, "failed": 0, "skipped_reason": lease.refused}
    try:
        try:
            for jid in lifecycle.recover_stale_claims(store):
                store.add_event(jid, "agent", agent="Recovery agent", text="Found an attempt with no recorded outcome; held it as an uncertain submission instead of applying again.")
        except Exception as e:  # noqa: BLE001 - recovery trouble must not stop the day's run; the claim still keeps the job out of the pool
            store.add_event(None, "claim_recovery_failed", error=str(e)[:200])
        store.add_event(None, "apply_run_start", submit=bool(cfg.auto_submit if submit is None else submit), limit=limit)
        try:
            return _run_apply(store, cfg, limit, submit, sleep, diverse, lease=lease)
        except BaseException as e:
            store.add_event(None, "apply_run_aborted", error=f"{type(e).__name__}: {str(e)[:160]}")
            alert(store, "critical", "RUN_ABORTED", f"The apply run ended early ({type(e).__name__}). Attempts in flight are resolved at the next run.")
            raise
    finally:
        lease.release()


def _run_apply(store, cfg: Config, limit: int | None = None, submit: bool | None = None, sleep=time.sleep, diverse: bool = False, lease=None) -> dict:
    t0 = time.time()
    out = {"requeued": 0, "attempted": 0, "submitted": 0, "dry_run_ok": 0, "held": 0, "failed": 0, "skipped_reason": ""}
    if store.get_setting("paused", False):
        out["skipped_reason"] = "paused"; return out
    from . import pilot
    if pilot.active(store) and (why := pilot.check_and_trip(store)):        # a trip condition left by an earlier run (or another path) pauses before anything starts
        out["skipped_reason"] = f"pilot paused: {why}"; return out
    if not budget.can_spend(store):
        out["skipped_reason"] = "budget cap reached"; return out
    from . import evidence_store
    try:
        evidence_store.ensure()                                        # the applicant's verified evidence must be present and match its manifest; in the cloud this fails closed
    except evidence_store.EvidenceError as e:
        alert(store, "critical", "EVIDENCE_UNAVAILABLE", str(e)[:280])
        out["skipped_reason"] = "applicant evidence unavailable"; return out
    submit = cfg.auto_submit if submit is None else submit
    idx, cnt = shard()
    room = pilot.effective_cap(store, cfg.daily_cap) - cap_used_today(store)           # a pilot narrows the cap; with no pilot this is the normal cap
    piloting = pilot.active(store)
    if piloting:
        # One worker only, capped by the pilot's remaining total: parallel workers each reading the same remaining count could together overshoot
        # the total or the zero-uncertain limit before any of them recorded an outcome.
        left = pilot.remaining(store)
        n = min(room, left, limit) if limit else min(room, left)
        if idx > 0:
            n = 0; out["skipped_reason"] = "pilot active: only worker 0 applies"; return out
        if left <= 0:
            out["skipped_reason"] = f"pilot total of {pilot.get(store)['total_limit']} reached"; return out
    else:
        n = worker_share(min(room, limit) if limit else room, idx, cnt)       # each worker takes its share of the cap; the shares add up to exactly the room
    if n <= 0:
        out["skipped_reason"] = f"daily cap {cfg.daily_cap} reached"; return out

    out["requeued"] = requeue_unanswered(store, cfg) if idx == 0 else 0     # one-time housekeeping: worker 0 only
    if idx == 0:
        out["reposts_released"] = repost.release_approved_reposts(store)     # possible reposts the owner approved on the dashboard
    goal = n
    if diverse:                                      # one job per website, with spares for forms that turn out to need an account
        cands = pick_candidates(store, cfg, n * 2, per_site=1)
    else:
        cands = pick_candidates(store, cfg, n)
    prof = owner_profile(store, cfg)
    st = strategy(store, cfg)
    items, meta, claims = [], {}, {}
    cands = employment.screen(store, cands, say)           # contract / part-time / temporary roles are dropped before any page load or resume
    cands = apply_url.upgrade(store, cands, say)           # a company page that really uses Greenhouse is swapped for the verified Greenhouse form
    if os.getenv("JOBAI_LINKEDIN_CHECK", "1") != "0":
        try:                                                # apply-time bar: LinkedIn must not contradict the posting (closed, senior, 3+ years)
            cands = linkedin_check.screen(store, cands, say)
        except Exception as e:  # noqa: BLE001 - an unreachable LinkedIn never blocks applying
            store.add_event(None, "linkedin_check_failed", error=str(e)[:160])
    fresh = []
    for j in cands:                                       # duplicates are dropped BEFORE any page is loaded or any effort is spent
        verdict = dedupe.check(store, j)                  # last guard: never apply to the same position twice
        if verdict and verdict["kind"] == dedupe.DUPLICATE:
            dup = verdict["job"]
            set_status(store, j["id"], "Skipped", skip_reasons=[f"duplicate of {dup['company']} {dup['title']}"])
            say(store, "Duplicate agent", j, f"Skipped: already applied to this position as {dup['title']} at {dup['company']}.")
        elif verdict:                                     # a possible repost: neither applied nor skipped; the owner decides
            from . import unresolved
            held = not unresolved.is_unresolved(j)        # an application on the owner's unresolved list is never moved; it is just not applied to
            if held:
                repost.hold_repost(store, j, verdict)
                out["possible_reposts"] = out.get("possible_reposts", 0) + 1
            say(store, "Duplicate agent", j, f"{'Held for your decision' if held else 'Not applied'}: possibly a repost of {verdict['job'].get('title')} at "
                f"{verdict['job'].get('company')} ({verdict['job'].get('status')}); {verdict['reason']}.")
        else:
            fresh.append(j)
    cands = fresh
    pf: dict[str, dict] = {}
    if preflight.enabled() and cands:                       # read-only form check BEFORE any resume is tailored or any model is called
        try:
            pf = preflight.check_many(cands)
        except Exception as e:  # noqa: BLE001 - preflight is a routing hint: if it cannot run, applying proceeds as before
            store.add_event(None, "preflight_failed", error=str(e)[:200])
    prepared: dict[str, dict] = {}                          # jobs this run moved to Resume Ready (with their attempt record before); any never attempted go back to Not applied
    for j in cands:
        if lease is not None and not lease.renew():          # another execution took the lease (ours expired): prepare nothing more, click nothing
            break
        if not pilot.allows(store, j):                      # last check before an item is built: nothing outside a pilot's platforms reaches apply_batch
            store.add_event(j["id"], "pilot_refused", ats=j.get("ats"), company=j.get("company"), title=j.get("title"),
                            why="the pilot does not allow this platform")
            continue
        if j["id"] in pf and not _route_preflight(store, cfg, j, pf[j["id"]]):
            continue
        try:
            a = j.get("capability") or capability.assess(j)
            update_job(store, j["id"], capability=a)
            say(store, "Capability agent", j, capability.line(a))
            try:
                r = tailor(j, cfg)
            except Exception as e:  # noqa: BLE001 - a bad resume build never stops the batch
                store.add_event(j["id"], "tailor_failed", error=str(e)[:200]); continue
            if not r["ok"]:
                store.add_event(j["id"], "ats_check_failed", problems=r["problems"]); continue
            ed = r["edits"]
            say(store, "Resume tailor", j,
                f"Read the posting for {j['company']} and picked the {ed['track']} track. Led with {', '.join(p['name'] for p in ed['projects'])}; "
                f"moved {', '.join(g['group'] for g in ed['skills'][:2])} to the top of the skills; mirrored {len(ed['mirrored'])} job keywords "
                f"({ed['coverage']}% coverage); left out {', '.join(ed['not_claimed'][:4]) or 'nothing'} because they have not used it.")
            fit = review(j, r, st["min_fit"])                       # the council discusses BEFORE any submission
            say(store, "Fit council", j, fit["transcript"][-1] + "  " + "  ".join(f"{a['role']} {a['score']}" for a in fit["agents"]))
            if fit["verdict"] == "skip":
                set_status(store, j["id"], "Skipped", fit=fit, skip_reasons=["fit council: " + fit["transcript"][-1]],
                           track=r["track"], ats_coverage=r["coverage"], edits=ed)
                store.add_event(j["id"], "fit_skip", company=j["company"], title=j["title"], total=fit["total"], vetoes=fit["vetoes"])
                continue
            key = blobs.publish(cfg, r["pdf"], f"resumes/{j['id']}/{Path(r['pdf']).name}")
            cover_pdf = cover_key = j["cover_withheld"] = None
            try:                                                    # a generated letter is attached only under the owner's writing policy
                cover_pdf, cover_why = coverletter.write_if_allowed(store, cfg, j, ed)
                if cover_pdf:
                    cover_key = blobs.publish(cfg, cover_pdf, f"resumes/{j['id']}/{Path(cover_pdf).name}")
                    say(store, "Cover letter writer", j, f"Wrote a one-page cover letter for {j['company']} from the same real projects as the resume "
                        f"and saved it as {Path(cover_pdf).name}.")
                else:
                    j["cover_withheld"] = cover_why                 # a form that requires one is held with this reason (_record)
                    say(store, "Cover letter writer", j, f"No cover letter attached for {j['company']}: {cover_why}.")
            except Exception as e:  # noqa: BLE001 - no cover letter never blocks an application
                store.add_event(j["id"], "cover_failed", error=str(e)[:200])
            if j["status"] == "Not applied":
                moved = set_status(store, j["id"], "Resume Ready", resume_pdf=r["pdf"], resume_tex=r["tex"], resume_version=r.get("version"), resume_key=key, track=r["track"],
                                   ats_coverage=r["coverage"], ats_missing=r["missing"], edits=ed, fit=fit)
                if moved.get("status") == "Resume Ready":
                    prepared[j["id"]] = {"attempts": j.get("attempts"), "attempt_at": j.get("attempt_at")}
            else:
                update_job(store, j["id"], resume_pdf=r["pdf"], resume_tex=r["tex"], resume_version=r.get("version"), resume_key=key, track=r["track"],
                           ats_coverage=r["coverage"], edits=ed, fit=fit)
            update_job(store, j["id"], cover_pdf=cover_pdf, cover_key=cover_key, cover_withheld=j.get("cover_withheld"))
            shot = str(Path(cfg.data_dir) / "shots" / f"{j['id']}.png")
            items.append({"url": j["apply_url"] or j["url"], "resume": r["pdf"], "cover": cover_pdf, "qa_fn": make_qa(store, j, prof, r), "shot": shot, "id": j["id"],
                          "extra": {"_job_id": j["id"], "_job_title": j["title"], "_company": j["company"], "_location": j.get("location", ""), "_job_description": (j.get("description") or "")[:8000]}, "assist": make_assist(store, cfg, j),
                          "claim_fn": ReadyClaim(store, j["id"], claims.setdefault(j["id"], lifecycle.Claim(store, j["id"], lease=lease)), capability=a)})
            # claim_fn: the READY step (capability + QA result, Ready to Submit), then the claim, right before the click. No code reader: an emailed code is a human step (held)
            meta[j["id"]] = j
        except Exception as e:  # noqa: BLE001 - one job whose preparation fails (council, storage, cover letter, anything) never stops the batch
            store.add_event(j["id"], "prep_failed", error=f"{type(e).__name__}: {str(e)[:160]}", company=j.get("company"))
            continue

    ats_fail: dict[str, int] = {}
    recorded: set[str] = set()
    try:
        for it, res in apply_batch(items, prof, submit=submit, should_stop=lambda: bool(store.get_setting("paused", False)) or (lease is not None and not lease.held)):
            j = meta[it["id"]]
            res = after_claim(res, claims[it["id"]])                       # a claim was taken: anything but submitted/held is an uncertain submission
            if res.outcome == "paused":                                    # Pause landed before the click: nothing was sent, the job stays as it was and is not a failure
                store.add_event(j["id"], "apply_paused", company=j.get("company"), title=j.get("title"))
                out["paused_before_submit"] = out.get("paused_before_submit", 0) + 1
                break
            recorded.add(it["id"])
            _safe_record(store, j, res, submit, cfg)
            claims[it["id"]].release()                                     # the outcome is on record: the claim has done its job
            out["attempted"] += 1
            out[res.outcome if res.outcome in out else "failed"] += 1
            if piloting and pilot.remaining(store) <= 0:                   # the pilot's total is used up (an uncertain outcome counts): no further item starts
                store.add_event(None, "pilot_total_reached", total_limit=pilot.get(store)["total_limit"])
                pilot.check_and_trip(store)
                break
            if diverse and out["submitted"] >= goal:
                break                                                      # reached the number asked for; the spares stay unused
            if res.outcome == "failed":
                ats_fail[j["ats"]] = ats_fail.get(j["ats"], 0) + 1
                if ats_fail[j["ats"]] >= 5:
                    store.add_event(None, "ats_circuit_open", ats=j["ats"]); alert(store, "warning", "ATS_CIRCUIT_OPEN", f"5 failures on {j['ats']} in one run; the rest of the batch was skipped"); break
            if not budget.can_spend(store) or store.get_setting("paused", False) or pilot.check_and_trip(store):
                break
            sleep(random.uniform(st["min_delay"], st["max_delay"]))
    finally:
        out["returned_unattempted"] = _return_unattempted(store, prepared, recorded)
    out["manual_queued"] = queue_manual(store, cfg, st) if idx == 0 else 0
    budget.add_infra_seconds(store, time.time() - t0)
    store.add_event(None, "apply_run", **out)
    try:
        from . import notify
        notify.scan(store, cfg)                                        # tell the owner about anything this run left that needs a person; never raises into the run
    except Exception as e:  # noqa: BLE001
        store.add_event(None, "notify_failed", error=str(e)[:160])
    return out


def _return_unattempted(store, prepared: dict[str, dict], recorded: set[str]) -> int:
    """Jobs this run moved to Resume Ready but never attempted (the loop stopped early: pause, budget, a pilot trip, the circuit breaker, a failed
    preparation) go back to Not applied, so the next run can pick them again. Only a job with no recorded outcome, no claim, no new attempt and no
    possible submission is moved; set_status still applies every transition rule. Never raises: it runs while a run is ending."""
    n = 0
    for jid, before in prepared.items():
        if jid in recorded:
            continue
        try:
            j = store.get_job(jid) or {}
            if (j.get("status") != "Resume Ready" or j.get("submit_claim") or reconcile.submission_may_exist(j)
                    or int(j.get("attempts") or 0) != int(before.get("attempts") or 0) or j.get("attempt_at") != before.get("attempt_at")):
                continue
            if set_status(store, jid, "Not applied").get("status") == "Not applied":
                store.add_event(jid, "resume_ready_returned", company=j.get("company"), title=j.get("title"),
                                why="prepared in this run but never attempted; back in the pool for the next run")
                n += 1
        except Exception as e:  # noqa: BLE001 - a storage error leaves the job at Resume Ready, which is never submitted by itself
            try:
                store.add_event(jid, "resume_ready_return_failed", error=str(e)[:160])
            except Exception:  # noqa: BLE001 - the store itself is down; nothing more can be written
                pass
    return n


def requeue_unanswered(store, cfg: Config) -> int:
    """Jobs held only because no rule could answer a question get ONE more try now that Gemini can help.
    CAPTCHA, login and unconfirmed-submit holds are never retried."""
    if not budget.can_spend(store, extra=0.05):
        return 0
    n = 0
    for j in store.list_jobs("Held"):
        reason = str(j.get("last_reason", ""))
        if reason.startswith("required fields") and int(j.get("llm_retried") or 0) < LLM_VERSION:
            update_job(store, j["id"], llm_retried=LLM_VERSION, attempts=0)
        elif reason.startswith("validation errors") and not j.get("fix_retried"):          # an emailed-code hold is a human step: never re-queued
            update_job(store, j["id"], fix_retried=True, attempts=0)      # validation stopped it: nothing was sent
        elif j.get("last_code") == fd.WRITING_POLICY and not j.get("policy_retried") and writing_policy.category_is_auto(store, "cover_letter"):
            update_job(store, j["id"], policy_retried=True, attempts=0)   # the owner now allows a generated cover letter: one more try
        else:
            continue
        set_status(store, j["id"], "Not applied")
        n += 1
    return n


def queue_manual(store, cfg: Config, st: dict) -> int:
    """Roles on Workday and similar sites need accounts, and manual-only sites (MANUAL_ATS) sit behind bot protection, so the bot never touches them.
    Tailor a resume for the best ones and list them on the dashboard for one-click manual apply."""
    have = sum(1 for j in store.list_jobs("Manual") if (j.get("manual_at") or "")[:10] == today_ct().isoformat())
    room = st["manual_cap"] - have
    if room <= 0:
        return 0
    pool = [j for j in store.list_jobs("Not applied") if (j["ats"] in ACCOUNT_ATS or j["ats"] in MANUAL_ATS) and j["ats"] != "linkedin" and age_days(j) <= 14
            and j.get("attempts", 0) == 0]
    pool.sort(key=lambda j: (j["sponsorship"] != "explicit", age_days(j)))
    n = 0
    for j in employment.screen(store, pool[:room], say):
        try:
            r = tailor({**j, "description": j.get("description") or j["title"]}, cfg)
        except Exception as e:  # noqa: BLE001
            store.add_event(j["id"], "tailor_failed", error=str(e)[:200]); continue
        key = blobs.publish(cfg, r["pdf"], f"resumes/{j['id']}/{Path(r['pdf']).name}")
        fit = review({**j, "description": j.get("description") or j["title"]}, r, st["min_fit"])
        if fit["verdict"] == "skip":
            set_status(store, j["id"], "Skipped", fit=fit, skip_reasons=["fit council: " + fit["transcript"][-1]])
            continue
        set_status(store, j["id"], "Manual", resume_pdf=r["pdf"], resume_tex=r["tex"], resume_version=r.get("version"), resume_key=key, track=r["track"],
                   ats_coverage=r["coverage"], manual_at=now_iso(), fit=fit)
        n += 1
    return n
