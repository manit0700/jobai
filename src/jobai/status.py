"""One honest answer to 'what is JobAI doing right now?', computed from stored backend state only (never from a button click):

  PAUSED           no new submission starts (the owner paused it, or the budget stop is in force). Discovery, sync, reconcile and learning continue.
  DEGRADED         automation is on, but something that matters is broken or silent: a critical alert, failing sources, an expired or unreadable Gmail token
                   (gmail_auth_status), or no recorded activity for over 26 hours (the schedules may not be running).
  ACTION_REQUIRED  automation is on and healthy, and the owner has things to decide: uncertain submissions, immigration questions, CAPTCHA or login hand-offs, account problems.
  ACTIVE           on, healthy, nothing waiting for the owner.
`actions` is always reported, even when paused, so waiting work is never hidden. Every reason names its data source.
`mail` is mail_health.health(): whether Gmail tracking works, the code, and the owner's next step (a missing applicant email shows there, as GMAIL_NO_APPLICANT_EMAIL)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from . import controlcenter as cc, runstate

SILENCE_HOURS = 26                                    # the daily schedule runs every 24 hours; a day plus a margin without any recorded activity means it did not run
ACTIVITY_KINDS_EXCLUDED = {"run_pause", "run_resume", "run_resume_refused"}


# The documented schedules (deploy/deploy.sh, America/Chicago). They are not read from Google Cloud on each request, and the page says so.
SCHEDULE = [
    {"job": "reconcile", "when": "every 15 minutes", "does": "checks Gmail for receipts of uncertain submissions and advances the recovery ladder", "needs_active": False},
    {"job": "sync", "when": "every 3 hours", "does": "reads recruiter replies and updates application status", "needs_active": False},
    {"job": "daily", "when": "08:00 Central", "does": "finds jobs, screens eligibility, runs learning and the audit (applies nothing)", "needs_active": False},
    {"job": "apply", "when": "08:30 and 13:00 Central", "does": "prepares resumes and submits authorized applications within the daily cap", "needs_active": True},
]


def _parse(ts):
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def health(store, cfg=None, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    cfg = cfg or cc.load_config()
    rs = runstate.get(store)
    jobs = store.list_jobs()
    ev = cc.evidence_block(jobs)
    a, s = cc.alerts_block(store), cc.sources_block(store, now)
    im, ac, rc = cc.immigration_block(store, now), cc.accounts_block(store), cc.recruiters_block(store)
    reasons, actions = [], []
    degraded = []
    crit = a["by_severity"].get("critical", 0)
    if crit:
        degraded.append({"text": f"{crit} critical alert(s)", "source": "alerts (events collection)"})
    failing = s["by_status"].get("failing", 0)
    if failing:
        degraded.append({"text": f"{failing} posting source(s) failing", "source": "source_health setting"})
    evs = store.list_events(400)
    expired = any(e["kind"] == "gmail_token_expired" and (_parse(e["ts"]) or now) > now - timedelta(hours=48) for e in evs)
    if expired:
        degraded.append({"text": "the Gmail authorization expired: confirmations and verification codes cannot be read", "source": "gmail_token_expired event"})
    from . import mail_health
    mail = mail_health.health(store, cfg)                 # stored state only: no token is loaded here
    if mail["code"] in mail_health.GMAIL_ERROR_CODES and not (expired and mail["code"] == mail_health.GMAIL_TOKEN_EXPIRED_OR_REVOKED):
        degraded.append({"text": f"Gmail is unavailable ({mail['code']}): confirmations and verification codes cannot be read; {mail['action']}",
                         "source": "gmail_auth_status setting"})
    work = [e for e in evs if e["kind"] not in ACTIVITY_KINDS_EXCLUDED]
    last = max((_parse(e["ts"]) for e in work if _parse(e["ts"])), default=None)
    if last is None:
        degraded.append({"text": "no activity has ever been recorded", "source": "events collection"})
    elif now - last > timedelta(hours=SILENCE_HOURS):
        degraded.append({"text": f"no scheduled activity recorded for {int((now - last).total_seconds() // 3600)} hours: the schedules may not be running", "source": "events collection"})
    if ev["uncertain"]:
        actions.append({"text": f"{ev['uncertain']} uncertain submission(s): check before anything is retried", "page": "action", "source": "jobs: evidence"})
    if ev["waiting"]:
        actions.append({"text": f"{ev['waiting']} application(s) stopped at a CAPTCHA or login and wait for you", "page": "action", "source": "jobs: recovery state"})
    if im.get("review_queue"):
        actions.append({"text": f"{im['review_queue']} immigration question(s) need your confirmation", "page": "answers", "source": "immigration review queue"})
    if (im.get("audit_flags") or {}).get("HIGH"):
        actions.append({"text": f"{im['audit_flags']['HIGH']} past application(s) may hold an unsupported immigration answer", "page": "answers", "source": "immigration audit"})
    if ac.get("needs_action"):
        actions.append({"text": f"{len(ac['needs_action'])} employer account(s) need you", "page": "accounts", "source": "account registry"})
    if rc.get("drafts_waiting"):
        actions.append({"text": f"{rc['drafts_waiting']} recruiter draft(s) wait for your approval", "page": "recruiters", "source": "recruiter outreach"})
    if ev["unverified"]:
        actions.append({"text": f"{ev['unverified']} Applied job(s) have no recorded evidence", "page": "pipeline", "source": "jobs: evidence"})
    if rs["budget_stopped"]:
        status, reasons = "PAUSED", [{"text": "the budget stop is in force; Resume will not lift it", "source": "budget setting"}]
    elif rs["paused"]:
        status, reasons = "PAUSED", [{"text": "paused" + (f" by {rs['by']}" if rs.get("by") else "") + (f" since {rs['since']}" if rs.get("since") else ""), "source": "paused setting and run_state"}]
        if rs["in_flight"]:
            reasons.append({"text": f"{rs['in_flight']} attempt(s) still finishing; they are never interrupted", "source": "submit claims"})
    elif degraded:
        status, reasons = "DEGRADED", degraded
    elif actions:
        status, reasons = "ACTION_REQUIRED", [{"text": "automation is running and waiting on you", "source": "actions below"}]
    else:
        status, reasons = "ACTIVE", [{"text": "running normally", "source": "all checks above"}]
    return {"status": status, "mode": rs["mode"], "reasons": reasons, "degraded": degraded, "actions": actions, "run_state": {k: rs.get(k) for k in ("mode", "paused", "since", "by", "in_flight", "budget_stopped", "drift", "lease")},
            "work": runstate.allowed_work(store), "last_activity_at": last.isoformat(timespec="seconds") if last else None, "verified_at": now.isoformat(timespec="seconds"),
            "daily_cap": cfg.daily_cap, "auto_submit": cfg.auto_submit, "mail": mail,
            "scheduled": [{**x, "runs_now": (not x["needs_active"]) or status in ("ACTIVE", "ACTION_REQUIRED", "DEGRADED")} for x in SCHEDULE], "scheduled_source": "documented schedules in deploy/deploy.sh; not read live from Cloud Scheduler",
            "note": "Computed from stored state at verified_at. A click on Resume or Pause changes this only after the change is read back."}
