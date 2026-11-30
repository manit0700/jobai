"""Glue for the LinkedIn commands (run on the owner's Mac against Firestore; cloud cannot hold a LinkedIn session):
  linkedin-source  -> public guest search -> sourcing.ingest -> store
  linkedin-apply N -> tailor a resume per job -> linkedin.easy_apply -> record outcomes

LinkedIn jobs are marked `linkedin_managed` with attempts=1 on purpose: the cloud pipeline's manual queue only takes
jobs with attempts == 0, so cloud workers never touch them. Dry runs leave a job at 'Resume Ready' (not 'Ready to
Submit'), because the cloud picks up 'Ready to Submit' jobs of any site when auto-submit is on."""
from __future__ import annotations

import os
import random
import time
from pathlib import Path

from . import blobs, decision, dedupe, exclusions, lifecycle, linkedin, runlease
from . import formdiag as fd
from .answers import build_profile, owner_profile
from .config import Config
from .filters import check_eligibility, score_match
from .linkedin_guard import EXTERNAL_APPLY
from .llm_assist import make_assist
from .pipeline import ReadyClaim, age_days, learn_from_success, make_qa, say, strategy
from .pipeline_record import READY_STATUS
from .resume import tailor
from .sourcing import detect_ats, ingest, is_us, title_relevant
from .store import SUBMITTED_STATUSES, now_iso, set_status, update_job

QUERIES = ["software engineer", "backend engineer", "full stack engineer", "machine learning engineer", "AI engineer",
           "data engineer", "python developer"]
AGENT = "LinkedIn"


def enrich_descriptions(store, cfg: Config, limit: int = 60, fetch=linkedin.fetch_description, sleep=time.sleep) -> dict:
    """Fetch each new LinkedIn job's description (public guest endpoint), then re-run eligibility and match scoring."""
    out = {"fetched": 0, "skipped": 0, "blocked": ""}
    todo = [j for j in store.list_jobs("Not applied") if j.get("ats") == "linkedin" and not j.get("has_jd")][:limit]
    client = linkedin._client()
    for j in todo:
        try:
            desc = fetch(j.get("linkedin_id") or j["url"].rstrip("/").rsplit("/", 1)[-1], client)
        except linkedin.LinkedInBlocked as e:
            out["blocked"] = str(e); break
        if desc:
            e = check_eligibility(j["title"], desc, "New Grad", j.get("sponsorship_hint", ""), j.get("company", ""), j.get("location", ""))
            pct, mine, missing = score_match(j["title"], desc)
            fields = {"description": desc, "has_jd": True, "match": pct, "matched": mine, "missing": missing,
                      "sponsorship": e.sponsorship, "cautions": e.cautions}
            if decision.settle(store, j["id"], e, **fields) != "eligible":
                out["skipped"] += 1
            out["fetched"] += 1
        sleep(random.uniform(2.0, 5.0))
    return out


def source_linkedin(store, cfg: Config, queries=QUERIES, pages: int = 3, location: str = "United States",
                    search=linkedin.search_guest, fetch=linkedin.fetch_description, enrich_limit: int = 60,
                    sleep=time.sleep) -> dict:
    posts, seen, blocked = [], set(), ""
    for q in queries:
        try:
            found = search(q, location=location, pages=pages)
        except linkedin.LinkedInBlocked as e:
            found, blocked = e.partial, str(e)
        for p in found:
            if p["url"] not in seen and title_relevant(p["title"]) and is_us([p["location"]] if p["location"] else []):
                seen.add(p["url"])
                posts.append({**p, "attempts": 1, "linkedin_managed": True})
        if blocked:
            break
        sleep(random.uniform(4.0, 9.0))
    stats = ingest(store, cfg, posts)
    stats["queries"] = len(queries)
    stats["blocked"] = blocked
    if not blocked:
        stats["enrich"] = enrich_descriptions(store, cfg, enrich_limit, fetch, sleep)
    return stats


def pick_candidates(store, cfg: Config, n: int, only_id: str | None = None) -> list[dict]:
    """The best LinkedIn jobs to apply to now. only_id narrows the pool to that one job (an owner-approved single submission), every rule still applied."""
    st = strategy(store, cfg)
    taken: dict[str, int] = {}
    for j in store.list_jobs(SUBMITTED_STATUSES):
        if (j.get("applied_at") or "")[:10] >= time.strftime("%Y-%m-%d", time.localtime(time.time() - cfg.company_cooldown_days * 86400)):
            taken[j["company"]] = taken.get(j["company"], 0) + 1
    pool = [j for j in store.list_jobs(("Not applied", "Resume Ready")) if j.get("ats") == "linkedin" and j.get("has_jd")
            and j.get("match", 0) >= st["min_match"] and age_days(j) <= st["max_age_days"] and j.get("li_attempts", 0) < 2
            and not j.get("submit_claim")]                         # an attempt began and was never resolved: not picked again until recovery has judged it
    if only_id is not None:
        pool = [j for j in pool if j["id"] == only_id]
    pool.sort(key=lambda j: (j["sponsorship"] != "explicit", age_days(j), -j.get("match", 0)))
    excluded = exclusions.matcher(store)
    pool = [j for j in pool if not excluded(j)]                    # the owner's excluded companies and sites, any case or spacing
    out = []
    for j in pool:
        if len(out) >= n:
            break
        if taken.get(j["company"], 0) >= st["company_limit"]:
            continue
        dup = dedupe.find_duplicate(store, j)                    # never apply to the same position twice, whichever site it was found on
        if dup:
            set_status(store, j["id"], "Skipped", skip_reasons=[f"{dedupe.PREFIX} {dup.get('company')} {dup.get('title')}"])
            say(store, "Duplicate agent", j, f"Skipped: already applied to this position as {dup.get('title')} at {dup.get('company')}.")
            continue
        taken[j["company"]] = taken.get(j["company"], 0) + 1
        out.append(j)
    return out


def pilot_refusal(store, cfg: Config) -> str:
    """Why a LinkedIn run may not submit right now because of the pilot (empty string = it may). While a pilot is active LinkedIn submits only if the
    pilot allows the "linkedin" platform (it is Greenhouse-only by default), only while no trip condition holds, and only with room left today and in
    the pilot's total."""
    from . import pilot
    from .pipeline import cap_used_today
    if not pilot.active(store):
        return ""
    if not pilot.allows(store, {"ats": "linkedin"}):
        return "a pilot is active and it does not allow LinkedIn"
    if why := pilot.check_and_trip(store):
        return f"the pilot paused: {why}"
    if pilot.daily_room(store, cfg.daily_cap, cap_used_today(store)) <= 0:
        return "the pilot's daily cap or total is reached"
    return ""


def linkedin_used_today(store) -> int:
    """LinkedIn applications that use up today's LINKEDIN_DAILY_CAP, read from the store (Central-time day, like the run's daily cap): every one
    recorded as submitted today, and every one whose Submit was pressed today with an unknown outcome (it may exist at the employer). The engine's
    local state file counts too; this one survives that file being lost or the run moving to another machine."""
    from . import reconcile
    from .pipeline_pick import applied_on, today_ct
    d, n = today_ct(), 0
    for j in store.list_jobs():
        if j.get("ats") != "linkedin":
            continue
        if j.get("status") in SUBMITTED_STATUSES:
            n += applied_on(j, d)
        elif reconcile.submission_may_exist(j) and j.get("attempt_at"):
            n += applied_on({"applied_at": j["attempt_at"]}, d)
    return n


UNCERTAIN_PREFIX = "submit clicked, but the outcome is unknown: "


def record(store, cfg: Config, job: dict, res, submit: bool) -> None:
    import dataclasses
    if res.outcome == "submitted" and not getattr(res, "confirmation", None):        # no recorded confirmation: an uncertain submission, never trusted as Applied
        res = dataclasses.replace(res, outcome="held", maybe_submitted=True, reason="Submit clicked, but no verifiable confirmation was recorded; check LinkedIn manually")
    uncertain = res.outcome != "submitted" and getattr(res, "maybe_submitted", False)
    if uncertain and not res.reason.lower().startswith("submit clicked"):
        # the shared recovery code reads the reason: "submit clicked" marks it as a submission that may exist (counted in the caps and the pilot,
        # checked against Gmail, never re-queued by recovery.run). Without it, "checkpoint after Submit" looked like a retryable technical hold.
        res = dataclasses.replace(res, reason=UNCERTAIN_PREFIX + res.reason)
    jid, attempts = job["id"], job.get("li_attempts", 0) + 1
    shot_key = blobs.publish(cfg, res.screenshot, f"shots/{jid}.png") if res.screenshot else None
    common = {"last_result": res.outcome, "last_reason": res.reason, "unanswered": res.unanswered, "screenshot": res.screenshot,
              "shot_key": shot_key, "li_attempts": attempts, "qa": res.qa[:90]}
    code, missing = getattr(res, "code", "") or "", list(getattr(res, "missing", None) or [])
    handoff = res.outcome == "skipped" and code == EXTERNAL_APPLY
    if res.outcome != "submitted":                           # every result that did not send: its hold code, the questions it waits on, its card
        common.update(last_code=code, missing=missing,
                      hold=None if res.outcome == "dry_run_ok" or handoff else fd.hold_card(code, res.reason, missing))
    if uncertain:
        common.update(last_result="held", last_code=fd.SUBMIT_UNCONFIRMED, hold=fd.hold_card(fd.SUBMIT_UNCONFIRMED, res.reason, missing), attempt_at=now_iso())
    at_ready = (store.get_job(jid) or {}).get("status") == READY_STATUS
    by: dict[str, int] = {}
    for q in res.qa:
        by[q["source"]] = by.get(q["source"], 0) + 1
    say(store, AGENT, job, f"{res.outcome.replace('_', ' ')}: filled {res.filled} fields ({by.get('llm-text', 0) + by.get('llm-choice', 0)} "
        f"by Gemini, {by.get('memory', 0)} from memory). {res.reason}" + (f" Could not answer: {'; '.join(res.unanswered[:3])}." if res.unanswered else ""))
    if res.outcome == "submitted":
        if learn_from_success(store, job, res.qa):
            say(store, "Answer assistant", job, "Learned reusable answers from this accepted LinkedIn application.")
        set_status(store, jid, "Applied", applied_at=now_iso(), mode="auto", confirmation=res.confirmation, **common)
    elif res.outcome == "dry_run_ok":
        _stay_off_ready(store, jid, at_ready, common)       # stays 'Resume Ready': see module docstring
    elif handoff:
        _hand_off(store, job, res, common)
    elif res.outcome == "skipped":
        set_status(store, jid, "Skipped", skip_reasons=[res.reason], **common)
    elif uncertain:                                          # Submit may have been pressed: Held as an uncertain submission, never retried
        set_status(store, jid, "Held", **common)
        try:
            from . import reconcile
            reconcile.note_uncertain(store, jid)
        except Exception as e:  # noqa: BLE001 - the Held status already blocks a retry; the Gmail ladder can start later
            store.add_event(jid, "reconcile_failed", error=str(e)[:160])
    elif res.outcome == "held":
        set_status(store, jid, "Held", **common)
    elif attempts >= 2:                                      # failed twice
        set_status(store, jid, "Held", **common)
    else:
        _stay_off_ready(store, jid, at_ready, common)
    store.add_event(jid, "apply", outcome=res.outcome, reason=res.reason, company=job["company"], title=job["title"],
                    filled=res.filled, submit=submit, site="linkedin")


def _stay_off_ready(store, jid: str, at_ready: bool, fields: dict) -> None:
    """Record an outcome that sent nothing. A LinkedIn job is never left in Ready to Submit: the cloud apply run picks Ready to Submit jobs of any
    site once auto-submit is on, so a job the READY step moved there goes back to Resume Ready."""
    if at_ready:
        set_status(store, jid, "Resume Ready", **fields)
    elif fields:
        update_job(store, jid, **fields)


def _hand_off(store, job: dict, res, common: dict) -> None:
    """An external 'Apply' (no Easy Apply): nothing was filled on LinkedIn. With a readable employer URL the job becomes an ordinary ATS job
    (status Not applied, ats from the URL, apply_url = that URL, attempts 0, no longer linkedin_managed), so the ATS run picks it through every guard
    it applies to any job: capability, the owner's exclusions (company and the employer's host), the pilot's platforms, the employment screen and
    the duplicate check before any page load. A URL that is missing, not http(s), or back on LinkedIn keeps it Skipped with the reason."""
    jid, url = job["id"], str(getattr(res, "external_url", "") or "").strip()
    ats = detect_ats(url) if url else ""
    why = ("the employer's apply URL could not be read" if not url.lower().startswith(("https://", "http://"))
           else "the external Apply link points back to LinkedIn" if ats == "linkedin" else "")
    if not why:
        out = set_status(store, jid, "Not applied", ats=ats, apply_url=url, external_apply_url=url, linkedin_managed=False, attempts=0,
                         handed_off={"from": "linkedin", "ats": ats, "at": now_iso()}, **common)
        if out.get("status") == "Not applied" and out.get("ats") == ats:
            say(store, AGENT, job, f"External Apply: handed to the ATS engine ({ats}) at {fd.safe_url(url)}. Its usual checks run before any attempt.")
            store.add_event(jid, "linkedin_handoff", ats=ats, url=fd.safe_url(url), company=job.get("company"), title=job.get("title"))
            return
        why = "the status move to Not applied was refused"
    set_status(store, jid, "Skipped", skip_reasons=[f"{res.reason} (not handed to the ATS engine: {why})"],
               **({**common, "external_apply_url": url} if url else common))
    store.add_event(jid, "linkedin_handoff_refused", why=why, company=job.get("company"), title=job.get("title"))


def _claim_for(store, j: dict, lease, approved_run: str | None):
    """READY, then the claim right before Submit. An owner-approved run's claim reads the approval (not the paused setting) and refuses once it is
    revoked, expired, used by another run or for another job; both claims re-read the owner's exclusions."""
    if approved_run:
        from .localsubmit import ApprovedClaim
        return _LinkedInReady(store, j["id"], ApprovedClaim(store, j["id"], approved_run, lease=lease), capability=j.get("capability"), pause_gate=False)
    return _LinkedInReady(store, j["id"], lifecycle.Claim(store, j["id"], lease=lease), capability=j.get("capability"))


class _LinkedInReady(ReadyClaim):
    """pipeline.ReadyClaim around the LinkedIn lifecycle.Claim: the READY step, then the claim, right before Submit. It also says when the READY
    step itself refused (the inner claim was then never asked, so its `refused` is empty): `refused` is "ready" then, so the run does not count it
    as an attempt."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.called = False

    @property
    def lease(self):
        return getattr(self.claim, "lease", None)

    @property
    def refused(self) -> str:
        inner = getattr(self.claim, "refused", "")
        return inner or ("ready" if self.called and not self.acquired else "")

    def __call__(self) -> bool:
        self.called = True
        return super().__call__()


def _undo_crash_ready(store) -> None:
    """A run that died between the READY step and its claim left a LinkedIn job in Ready to Submit with no claim. Nothing was clicked (no claim, no
    click), so it goes back to Resume Ready before the cloud's Ready to Submit picker could take it."""
    for j in store.list_jobs(READY_STATUS):
        if j.get("ats") == "linkedin" and not j.get("submit_claim"):
            set_status(store, j["id"], "Resume Ready")
            store.add_event(j["id"], "linkedin_ready_undone", why="READY step left without a claim by a run that ended")


def apply_linkedin(store, cfg: Config, limit: int | None = None, submit: bool | None = None, easy=linkedin.easy_apply,
                   make_resume=tailor, headless: bool | None = None, only_id: str | None = None, approved_run: str | None = None, **easy_kw) -> dict:
    """One LinkedIn apply run. It takes the same run lease as run_apply (runlease: same holder id and TTL): while another run holds it, this run
    applies nothing (run_lease_refused event + RUN_LEASE_HELD alert); the lease is renewed before each job's preparation and before each claim, and
    released when the run ends, however it ends.

    Gates on the way to a Submit click: paused (start, before each job's preparation, and inside the claim), the owner's exclusions (pick, prep,
    and inside the claim right before the click), LINKEDIN_DAILY_CAP (engine state file and the store), the pilot (platform, trips, daily room and
    total), the run lease (before each preparation and inside the claim), and AUTO_SUBMIT (off = dry run: the engine never presses Submit).

    only_id + approved_run are passed only by localsubmit_linkedin.submit_linkedin_one (one owner-approved job while production is paused): the run
    is narrowed to that job, and the claim before the click reads the owner's approval (localsubmit.ApprovedClaim) instead of the paused setting."""
    out = {"attempted": 0, "submitted": 0, "dry_run_ok": 0, "held": 0, "skipped": 0, "failed": 0, "excluded": 0, "not_claimed": 0, "stopped": ""}
    if approved_run and (not only_id or not submit or limit != 1):
        raise ValueError("an approved LinkedIn run is exactly one named job with submit=True and limit=1")
    if store.get_setting("paused", False) and not approved_run:
        out["stopped"] = "paused"; return out
    lease = runlease.Lease(store)
    if not lease.acquire():
        out["stopped"] = out["skipped_reason"] = lease.refused
        return out
    try:
        return _apply_linkedin(store, cfg, out, lease, limit, submit, easy, make_resume, headless, only_id=only_id, approved_run=approved_run, **easy_kw)
    finally:
        lease.release()


def _apply_linkedin(store, cfg: Config, out: dict, lease, limit, submit, easy, make_resume, headless, only_id=None, approved_run=None, **easy_kw) -> dict:
    submit = cfg.auto_submit if submit is None else submit
    try:
        lifecycle.recover_stale_claims(store)                      # an earlier run that died after Submit becomes an uncertain submission, never a retry
        _undo_crash_ready(store)
    except Exception as e:  # noqa: BLE001
        store.add_event(None, "claim_recovery_failed", error=str(e)[:200])
    cap = max(0, int(os.getenv("LINKEDIN_DAILY_CAP", "25")))
    room = cap
    if submit:
        if why := pilot_refusal(store, cfg):
            out["stopped"] = why
            store.add_event(None, "linkedin_refused", reason=why)
            return out
        used = linkedin_used_today(store)
        room = cap - used
        if room <= 0:                                              # counted from the store, so a lost engine state file cannot reset the day
            out["stopped"] = f"LinkedIn daily cap of {cap} reached ({used} today)"
            store.add_event(None, "linkedin_refused", reason=out["stopped"])
            return out
        from . import pilot
        if pilot.active(store):                                    # the owner allowed LinkedIn in the pilot: its daily room and total still apply
            from .pipeline import cap_used_today
            cap = min(cap, pilot.daily_room(store, cfg.daily_cap, cap_used_today(store)))
    headless = os.getenv("LINKEDIN_HEADLESS", "false").lower() == "true" if headless is None else headless
    prof = owner_profile(store, cfg)
    items, meta, claims = [], {}, {}
    for j in pick_candidates(store, cfg, min(limit or cap, cap, room), **({"only_id": only_id} if only_id else {})):
        if store.get_setting("paused", False) and not approved_run:  # Pause landed mid-run: prepare nothing more, open nothing
            out["stopped"] = "paused"
            break
        cur = store.get_job(j["id"]) or j
        if not exclusions.drop_excluded(store, [cur]):             # excluded since the pick: skipped for this run, its record otherwise untouched
            out["excluded"] += 1
            continue
        if not lease.renew():                                      # another run took the lease (ours expired) or the owner cleared it: prepare nothing more
            out["stopped"] = "this run no longer holds the run lease"
            store.add_event(None, "linkedin_stopped", reason=out["stopped"])
            break
        try:
            r = make_resume(j, cfg)
        except Exception as e:  # noqa: BLE001 - a bad resume build never stops the batch
            store.add_event(j["id"], "tailor_failed", error=str(e)[:200]); continue
        if not r["ok"]:
            store.add_event(j["id"], "ats_check_failed", problems=r["problems"]); continue
        say(store, "Resume tailor", j, f"Tailored a resume for {j['company']} on the {r['edits']['track']} track ({r['edits']['coverage']}% keyword coverage).")
        key = blobs.publish(cfg, r["pdf"], f"resumes/{j['id']}/{Path(r['pdf']).name}")
        fields = dict(resume_pdf=r["pdf"], resume_tex=r["tex"], resume_version=r.get("version"), resume_key=key, track=r["track"], ats_coverage=r["coverage"], edits=r["edits"])
        if j["status"] == "Not applied":
            set_status(store, j["id"], "Resume Ready", **fields)
        else:
            update_job(store, j["id"], **fields)
        items.append({"url": j["url"], "resume": r["pdf"], "shot": str(Path(cfg.data_dir) / "shots" / f"{j['id']}.png"), "id": j["id"],
                      "extra": {"_job_id": j["id"], "_job_title": j["title"], "_company": j["company"], "_location": j.get("location", ""),   # the immigration owner rules need to know the job is in the U.S.
                                "_job_description": (j.get("description") or "")[:8000]}, "assist": make_assist(store, cfg, j),
                      "qa_fn": make_qa(store, j, prof, r), "resume_sha256": (r.get("version") or {}).get("pdf_sha256"),
                      "claim_fn": claims.setdefault(j["id"], _claim_for(store, j, lease, approved_run))})   # READY, then the claim (which renews the lease)
        meta[j["id"]] = j
    if not items or not lease.held or out["stopped"]:              # lease lost or paused while preparing: nothing prepared is opened or clicked
        return out
    import dataclasses

    handled: set[str] = set()

    def handle(it, res) -> None:
        """Called by the engine as each job finishes, before the next one is opened: its outcome is on record at once, so a crash later in the
        batch cannot erase it. Raising _PilotStop ends the batch (the engine stops when its callback raises). Each job is handled once."""
        if it["id"] in handled:
            return
        handled.add(it["id"])
        j, claim = meta[it["id"]], claims[it["id"]]
        if claim.refused and not claim.acquired:                   # the last gate said no: nothing was clicked, and it is not an attempt
            _not_claimed(store, out, j, claim.refused)
            return
        if claim.acquired and not (res.outcome == "submitted" and getattr(res, "confirmation", None)) and not getattr(res, "maybe_submitted", False):
            # the claim is taken only right before Submit, so Submit may have been pressed (e.g. the page crashed after the click and the engine
            # reported 'failed'): an uncertain submission, never a retry
            res = dataclasses.replace(res, outcome="held", maybe_submitted=True,
                                      reason=f"{UNCERTAIN_PREFIX}the claim was taken for Submit and the engine reported {res.outcome}: {res.reason}")
        if res.outcome == "stopped":
            out["stopped"] = res.reason
            say(store, AGENT, j, f"Stopped the whole LinkedIn run: {res.reason}")
            store.add_event(None, "linkedin_stopped", reason=res.reason)
            if getattr(res, "maybe_submitted", False):
                record(store, cfg, j, res, submit)
                claim.release()
            else:
                _stay_off_ready(store, j["id"], (store.get_job(j["id"]) or {}).get("status") == READY_STATUS, {})
            return
        record(store, cfg, j, res, submit)
        claim.release()                                            # the outcome is on record: the claim has done its job
        out["attempted"] += 1
        out[res.outcome if res.outcome in out else "failed"] += 1
        if submit and (why := pilot_refusal(store, cfg)):           # a pilot trip (an uncertain outcome, its total) ends the LinkedIn run too
            out["stopped"] = why
            store.add_event(None, "linkedin_stopped", reason=why)
            raise _PilotStop(why)

    try:
        returned = easy(items, prof, submit=submit, daily_cap=cap, headless=headless, on_result=handle, **easy_kw)   # outcomes arrive through handle
        for it, res in returned or []:                             # an engine stand-in that ignores on_result: handle() skips anything already handled
            if it["id"] not in handled:
                handle(it, res)
    except _PilotStop:
        pass
    store.add_event(None, "linkedin_run", **{k: v for k, v in out.items()}, submit=submit)
    return out


class _PilotStop(Exception):
    """Raised inside the engine callback when the pilot refuses further submissions: the engine ends the batch, _apply_linkedin catches it."""


def _not_claimed(store, out: dict, job: dict, why: str) -> None:
    """The claim refused right before Submit. Excluded: noted on the job for this run (status untouched, like the Ready to Submit check). Paused or
    lease lost: the run stops. Another attempt holds the job: left to that attempt, whose record is not overwritten."""
    if why == "excluded":
        exclusions.drop_excluded(store, [store.get_job(job["id"]) or job])
        out["excluded"] += 1
    else:
        out["not_claimed"] += 1
        if why in ("paused", "lease") and not out["stopped"]:
            out["stopped"] = "paused" if why == "paused" else "this run no longer holds the run lease"
    cur = store.get_job(job["id"]) or {}
    if cur.get("status") == READY_STATUS and not cur.get("submit_claim"):     # ReadyClaim undoes its own step; this is the backstop
        set_status(store, job["id"], "Resume Ready")
    say(store, AGENT, job, f"Not submitted: the last check before Submit refused ({why}). Nothing was clicked.")
    store.add_event(job["id"], "linkedin_not_submitted", why=why, company=job.get("company"), title=job.get("title"))


def queue_for_manual(store, cfg: Config, n: int = 25) -> dict:
    """No LinkedIn sign-in needed: tailor a resume per eligible LinkedIn job, let the fit council vote, and put
    the keepers on the dashboard's Manual tab. The owner clicks Apply in their own browser, where LinkedIn already
    knows them (Easy Apply then takes seconds)."""
    from . import blobs
    from .fit import review
    from .pipeline import say
    from .resume import tailor
    from .store import now_iso, set_status
    st = strategy(store, cfg)
    out = {"candidates": 0, "queued": 0, "skipped_by_council": 0, "failed": 0}
    for j in pick_candidates(store, cfg, n):
        out["candidates"] += 1
        try:
            r = tailor(j, cfg)
        except Exception as e:  # noqa: BLE001
            store.add_event(j["id"], "tailor_failed", error=str(e)[:200]); out["failed"] += 1; continue
        if not r["ok"]:
            out["failed"] += 1; continue
        ed = r["edits"]
        say(store, "Resume tailor", j, f"LinkedIn posting at {j['company']}: picked the {ed['track']} track, led with "
            f"{', '.join(p['name'] for p in ed['projects'])}, mirrored {len(ed['mirrored'])} keywords ({ed['coverage']}% coverage).")
        fit = review(j, r, st["min_fit"])
        say(store, "Fit council", j, fit["transcript"][-1])
        if fit["verdict"] == "skip":
            set_status(store, j["id"], "Skipped", fit=fit, edits=ed, skip_reasons=["fit council: " + fit["transcript"][-1]],
                       linkedin_managed=True)
            out["skipped_by_council"] += 1
            continue
        key = blobs.publish(cfg, r["pdf"], f"resumes/{j['id']}/{Path(r['pdf']).name}")
        set_status(store, j["id"], "Manual", resume_pdf=r["pdf"], resume_tex=r["tex"], resume_version=r.get("version"), resume_key=key, track=r["track"],
                   ats_coverage=r["coverage"], edits=ed, fit=fit, manual_at=now_iso(), linkedin_managed=True)
        out["queued"] += 1
    store.add_event(None, "linkedin_queue", **out)
    return out
