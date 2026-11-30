"""Choosing what to apply to: the run strategy, today's cap accounting (Central time), worker shards, and candidate ordering.

Split out of pipeline.py without behaviour changes; pipeline re-exports every name, and run_apply calls them through pipeline's namespace.
"""
from __future__ import annotations

import hashlib
import os
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import capability, decision, formdiag as fd, improve, preflight, reconcile, sponsorship
from .config import Config
from .pipeline_record import say
from .sourcing import ACCOUNT_ATS, MANUAL_ATS, title_relevant
from .store import SUBMITTED_STATUSES, set_status

CT = ZoneInfo("America/Chicago")
DEFAULT_STRATEGY = {"min_fit": 65, "min_match": None, "max_age_days": None, "company_limit": 2, "manual_cap": 20, "min_delay": 12, "max_delay": 35}


def strategy(store, cfg: Config) -> dict:
    s = {**DEFAULT_STRATEGY, **store.get_setting("strategy", {})}
    s["min_match"] = s["min_match"] if s["min_match"] is not None else cfg.min_match
    s["max_age_days"] = s["max_age_days"] if s["max_age_days"] is not None else cfg.max_age_days
    return s


def today_ct() -> date:
    return datetime.now(CT).date()


def applied_on(job: dict, day: date) -> bool:
    ts = job.get("applied_at")
    return bool(ts) and datetime.fromisoformat(ts).astimezone(CT).date() == day


def applied_today(store) -> int:
    d = today_ct()
    return sum(1 for j in store.list_jobs(SUBMITTED_STATUSES) if applied_on(j, d))


def attempted_today(store) -> int:
    """Applications whose Submit was pressed today but whose outcome is unknown (a CAPTCHA after Submit, no confirmation seen). They may exist at the
    employer, so they use up the day's cap exactly as a confirmed one does; counting only confirmed ones let the cap be exceeded."""
    d = today_ct()
    return sum(1 for j in store.list_jobs() if j.get("status") not in SUBMITTED_STATUSES and reconcile.submission_may_exist(j)
               and applied_on({"applied_at": j.get("attempt_at")}, d))


def cap_used_today(store) -> int:
    return applied_today(store) + attempted_today(store)


def worker_share(room: int, idx: int, cnt: int) -> int:
    """How many applications worker `idx` of `cnt` may attempt out of `room`. The shares add up to exactly `room`: rounding each one up let three workers
    attempt 3 applications when room was 1, so the daily cap could be exceeded by up to cnt-1 on every run."""
    base, extra = divmod(max(0, room), max(1, cnt))
    return base + (1 if idx < extra else 0)


def age_days(job: dict) -> int:
    try:
        return (date.today() - date.fromisoformat(job["posted"])).days
    except (KeyError, ValueError):
        return 999


def shard() -> tuple[int, int]:
    """Cloud Run runs several copies of the job in parallel; each takes a disjoint slice of the jobs."""
    return int(os.getenv("CLOUD_RUN_TASK_INDEX", "0")), max(1, int(os.getenv("CLOUD_RUN_TASK_COUNT", "1")))


def site_key(j: dict) -> str:
    """The website a job is applied on: the ATS for shared platforms, the company's own host otherwise."""
    return j["ats"] if j["ats"] != "other" else improve.host_of(j.get("apply_url") or j["url"])


def pick_candidates(store, cfg: Config, n: int, per_site: int | None = None) -> list[dict]:
    idx, cnt = shard()
    st = strategy(store, cfg)
    jobs = store.list_jobs()
    cutoff = datetime.now(timezone.utc) - timedelta(days=cfg.company_cooldown_days)
    per_company: dict[str, int] = {}
    for j in jobs:
        if j.get("status") in SUBMITTED_STATUSES and j.get("applied_at") \
                and datetime.fromisoformat(j["applied_at"]) >= cutoff:
            per_company[j["company"]] = per_company.get(j["company"], 0) + 1
        elif j.get("status") not in SUBMITTED_STATUSES and reconcile.submission_may_exist(j) and j.get("attempt_at") \
                and datetime.fromisoformat(j["attempt_at"]) >= cutoff:
            per_company[j["company"]] = per_company.get(j["company"], 0) + 1       # Submit was pressed: it may exist, so it counts against the company limit

    from . import pilot
    piloting = pilot.active(store)
    # Dry-run results are submitted for real once auto-submit is on (or when the owner approved them).
    mine = lambda j: cnt == 1 or int(hashlib.md5((j.get("company") or "").lower().encode()).hexdigest()[:8], 16) % cnt == idx   # noqa: E731 - one company stays in one worker
    if piloting:
        mine = lambda j: idx == 0                                                       # noqa: E731 - a pilot runs on worker 0 alone, so it sees every job
    jobs = [j for j in jobs if not j.get("submit_claim") and not j.get("listing_gone_at")]   # an attempt began and was never resolved: never picked again until recovery has judged it; a posting its own board no longer lists is not applied to
    ready = [j for j in jobs if j["status"] == "Ready to Submit" and (j.get("approved") or cfg.auto_submit) and mine(j)
             and not j.get("linkedin_managed") and j.get("ats") not in ACCOUNT_ATS and j.get("ats") not in MANUAL_ATS]   # never a LinkedIn-run, account-site or manual-only job
    ready = [j for j in ready if pilot.allows(store, j)]                                # a pilot's platform list covers dry-run results too
    from . import exclusions
    ready = exclusions.drop_excluded(store, ready)        # an exclusion added after a job reached Ready to Submit applies too; the job keeps its record
    excluded = exclusions.matcher(store)
    pool = [j for j in jobs if mine(j) and j["status"] == "Not applied" and j["ats"] not in ACCOUNT_ATS and j["ats"] not in MANUAL_ATS and j.get("has_jd")
            and j["match"] >= st["min_match"] and age_days(j) <= st["max_age_days"] and j.get("attempts", 0) < 2]
    pool = [j for j in pool if pilot.allows(store, j)]                                  # while a pilot is active only its platforms are tried
    pool = [j for j in pool if title_relevant(j["title"]) and not excluded(j)     # software roles only; excluded companies and sites (any case or spacing)
            and not preflight.deferred(j)]                                                 # a form preflight could not reach waits before the next look
    keep = []
    for j in pool:                                       # the Capability agent: anything they cannot do is skipped now, with the reasons
        a = capability.assess(j)
        if a["verdict"] == "cannot":
            if len(keep) < 10_000:
                set_status(store, j["id"], "Skipped", skip_reasons=a["cannot"], capability=a)
                say(store, "Capability agent", j, capability.line(a))
        elif a.get("review") and not j.get("review_cleared"):    # could go either way: wait for the owner, never apply on a guess
            reason = ("needs clarification: " + "; ".join(a["review"]))[:300]
            set_status(store, j["id"], "Held", last_code=decision.REVIEW_CODE, last_reason=reason, hold=fd.hold_card(decision.REVIEW_CODE, reason), capability=a)
            say(store, "Capability agent", j, "Held for review: " + "; ".join(a["review"])[:200])
        else:
            j["capability"] = a; keep.append(j)
    pool = keep
    site = {a: improve.site_score(store, a) for a in {j["ats"] for j in pool}}
    # Freshness tiers: posted in the last 24 hours, then the last 7 days, then older. Inside a tier the first job of every website
    # comes before any second job of the same website, so one run spreads across different sites.
    tier = lambda j: 0 if age_days(j) <= 1 else 1 if age_days(j) <= 7 else 2          # noqa: E731
    pool.sort(key=lambda j: (tier(j), sponsorship.rank_key(j), -round(site[j["ats"]] * 4),
                             -(min(int(j.get("h1b_approvals") or 0), 300) // 50), -j["match"]))
    seen_site: dict[tuple, int] = {}
    rank: dict[str, int] = {}
    for j in pool:
        k = (tier(j), site_key(j))
        rank[j["id"]] = seen_site.get(k, 0)
        seen_site[k] = rank[j["id"]] + 1
    pool.sort(key=lambda j: (tier(j), rank[j["id"]]))                 # stable: earlier ordering still applies within equal ranks
    if per_site:                                       # one-per-website runs: real application platforms first, company career pages last
        pool.sort(key=lambda j: j["ats"] == "other")
    out, taken = [], dict(per_company)
    for j in ready:
        if piloting:                                    # while a pilot is active a dry-run result also counts against its company's limit
            if taken.get(j["company"], 0) >= st["company_limit"]:
                continue
            taken[j["company"]] = taken.get(j["company"], 0) + 1
        out.append(j)
    sites: dict[str, int] = {}
    for j in pool:
        if len(out) >= n:
            break
        if per_site and sites.get(site_key(j), 0) >= per_site:
            continue                                                   # one application per website
        if taken.get(j["company"], 0) >= st["company_limit"]:
            continue
        taken[j["company"]] = taken.get(j["company"], 0) + 1
        sites[site_key(j)] = sites.get(site_key(j), 0) + 1
        out.append(j)
    return out[:n]
