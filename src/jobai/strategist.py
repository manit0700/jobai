"""Daily self-adjustment toward the goal (10 interviews by the deadline). Deterministic,
bounded rules; every decision is logged with its reason and shown on the dashboard."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from . import analytics, budget, confirmation, optimize
from .config import Config
from .pipeline import DEFAULT_STRATEGY, age_days, strategy, today_ct
from .sourcing import ACCOUNT_ATS
from .store import set_status

RESPONDED = {"OA / Assessment", "Phone Screen", "Interviewing", "Offer", "Rejected"}


def funnel(store, cfg: Config) -> dict:
    """The /api/summary funnel. Outcome numbers (applied, responded, oa, interviews, offers, rejected) come from `analytics.funnel_counts`, the
    state_model view, so an uncertain submission or a record on the owner's unresolved list never counts as applied or as an outcome, and they
    match /api/analytics/summary: applied = submitted, interviews = interview - oa (phone screens, interviews, offers), responded = interview +
    rejected, offers = offer. held / manual / ready stay raw status counts: the queues the Held and Ready tabs list (and app.py's `queues`)."""
    jobs = store.list_jobs()
    by = lambda s: sum(1 for j in jobs if j["status"] in s)          # noqa: E731
    a = analytics.funnel_counts(jobs, bool(getattr(cfg, "auto_submit", False)))
    applied = a["submitted"]
    interviews = a["interview"] - a["oa"]
    responded = a["interview"] + a["rejected"]
    today = today_ct()
    total_days = max(1, (cfg.deadline - cfg.start_date).days)
    elapsed = min(total_days, max(0, (today - cfg.start_date).days))
    sprint = bool(getattr(cfg, "sprint_set", True))
    return {
        "applied": applied, "responded": responded, "oa": a["oa"],
        "interviews": interviews, "offers": a["offer"], "rejected": a["rejected"],
        "held": by({"Held"}), "manual": by({"Manual"}), "ready": by({"Ready to Submit"}),
        "days_left": max(0, (cfg.deadline - today).days) if sprint else None, "elapsed": elapsed if sprint else None, "total_days": total_days if sprint else None,
        "interviews_pace": round(cfg.target_interviews * elapsed / total_days, 1) if sprint else None, "sprint_set": sprint,   # no sprint configured: no window, no pace
        "response_rate": round(100 * responded / applied, 1) if applied else None,
        "interview_rate": round(100 * interviews / applied, 2) if applied else None,
    }


def _supply(key: str, now, to, why: str) -> dict:
    return {"id": optimize._pid("supply", key, to), "kind": "threshold", "dimension": key,
            "text": f"{why}. Suggested: change {key} from {now} to {to}. Not applied; the thresholds stay as they are until you change them.",
            "evidence": {"from": now, "to": to}}


def decide(store, cfg: Config) -> dict:
    """Report what the funnel looks like and what could be adjusted. It changes NO threshold: a suggestion is stored for the owner
    (`optimize.proposals`) and the strategy in force is left exactly as it is (Phase 11)."""
    st = strategy(store, cfg)
    why: list[str] = []
    props: list[dict] = []
    cutoff = datetime.now(timezone.utc) - timedelta(days=21)
    stale = [j for j in store.list_jobs("Applied") if j.get("applied_at") and datetime.fromisoformat(j["applied_at"]) < cutoff
             and confirmation.has_evidence(j)]
    for j in stale:
        set_status(store, j["id"], "Ghosted")
    if stale:
        why.append(f"marked {len(stale)} applications Ghosted (no reply in 21 days)")
    f = funnel(store, cfg)
    jobs = store.list_jobs("Not applied")
    supply = [j for j in jobs if j["ats"] not in ACCOUNT_ATS and j.get("has_jd")]
    fit = [j for j in supply if j["match"] >= st["min_match"] and age_days(j) <= st["max_age_days"]]

    if len(fit) < cfg.daily_cap:                      # not enough eligible jobs for tomorrow: SUGGEST widening the net
        if st["max_age_days"] < 45:
            props.append(_supply("max_age_days", st["max_age_days"], min(45, st["max_age_days"] + 7), f"only {len(fit)} jobs fit"))
        elif st["min_match"] > 45:
            props.append(_supply("min_match", st["min_match"], max(45, st["min_match"] - 5), f"only {len(fit)} jobs fit"))
        elif st["min_fit"] > 55:
            props.append(_supply("min_fit", st["min_fit"], max(55, st["min_fit"] - 5), f"only {len(fit)} jobs fit (vetoes would still apply)"))
        else:
            why.append(f"only {len(fit)} jobs fit and filters are at their floor; waiting for new postings")
    elif len(fit) > cfg.daily_cap * 8 and st["min_match"] < 80:
        props.append(_supply("min_match", st["min_match"], st["min_match"] + 5, f"{len(fit)} jobs fit (a large backlog)"))
    why += [p["text"] for p in props]
    optimize.set_proposals(store, "supply", props)

    if f["applied"] >= 60 and f["response_rate"] is not None and f["response_rate"] < 1.0:
        why.append(f"response rate {f['response_rate']}% after {f['applied']} applications: conversion is the problem, "
                   "not volume. Review the resume wording and target roles before applying more.")
    if f["interviews_pace"] is not None and f["interviews"] < f["interviews_pace"] - 1:
        why.append(f"interviews {f['interviews']} are behind pace {f['interviews_pace']}: recruiter outreach is the "
                   "highest-yield lever; send the drafted notes.")
    b = budget.summary(store)
    if b["spent"] > 0.8 * b["cap"]:
        why.append(f"budget {b['spent']:.0f}/{b['cap']:.0f} used; approaching the stop line")
    if not why:
        why.append("on track; no changes")

    store.add_event(None, "strategist", funnel=f, strategy={k: st[k] for k in DEFAULT_STRATEGY}, why=why,
                    eligible_now=len(fit), supply=len(supply))
    return {"funnel": f, "why": why, "strategy": st, "eligible_now": len(fit), "proposals": props}
