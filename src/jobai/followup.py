"""Follow-up agent: drafts polite check-ins for applications that have gone quiet.
It only DRAFTS (stored on the job as followup_draft). Nothing is ever sent; the owner copies
the text from the dashboard and calls mark_sent() afterwards. Deterministic, no network, no LLM.
Facts come only from the bank (bank.yml) and profile.yml. Follow-ups never mention visa or sponsorship."""
from __future__ import annotations

import re
from datetime import datetime, timezone

from . import profile as _profile
from .bank import PROJECTS, TRACK_PROJECTS
from .store import now_iso, update_job

SCHEDULE = {1: 7, 2: 14, 3: 21}                       # stage -> days after applied_at
ADVANCED = {"OA / Assessment", "Phone Screen", "Interviewing", "Offer", "Rejected", "Position Closed", "Ghosted", "Withdrawn"}
RECEIPT = re.compile(r"thank(s| you) for (applying|your (application|interest))|application (received|confirmation)|"
                     r"(we('ve| have)|has been) received|received your|confirm", re.I)
_SIG = _profile.signature()
CONTACT = _SIG["contact_line"] or ""                  # profile.yml signature.contact_line

# project key -> (name used in the message, one verified-fact phrase), from bank.yml messages.followup_project_lines. Every number is in the bank.
PROJECT_LINES = {k: tuple(v) for k, v in ((_profile.current().bank_get("messages.followup_project_lines") or {}).items())}


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _has_reply(job: dict) -> bool:
    """A reply exists when the owner owes one, or the last email was not just an application receipt."""
    if job.get("needs_reply"):
        return True
    last = (job.get("last_email") or "").strip()
    return bool(last) and not RECEIPT.search(last)


def due(job: dict, now: datetime | None = None) -> dict | None:
    """Return {"stage", "days", "due_at"} when a follow-up is due, else None.
    The highest elapsed stage is returned, so a long-quiet job never gets a burst of three messages.
    Never for an application on the owner's unresolved list: it is not known to exist, so nothing is drafted for it."""
    from . import unresolved
    if job.get("status") != "Applied" or _has_reply(job) or unresolved.is_unresolved(job):
        return None
    applied = _parse(job.get("applied_at"))
    if applied is None:
        return None
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    days = (now - applied).days
    sent = int(job.get("followup_sent_stage") or 0)
    stage = max((s for s, d in SCHEDULE.items() if days >= d), default=0)
    if stage == 0 or sent >= stage:
        return None
    return {"stage": stage, "days": days, "due_at": datetime.fromtimestamp(
        applied.timestamp() + SCHEDULE[stage] * 86400, timezone.utc).isoformat(timespec="seconds")}


def pick_projects(job: dict) -> list[str]:
    """Project keys ranked for this job: JD keyword overlap with each bullet's tags, then the track's own order."""
    text = f"{job.get('title', '')} {job.get('description', '')}".lower()
    order = TRACK_PROJECTS.get(job.get("track"), TRACK_PROJECTS.get("SWE", []))

    def score(key: str) -> tuple[int, int]:
        tags = {t for _, tg in (PROJECTS.get(key) or {}).get("bullets", []) for t in tg.split()}
        hits = sum(1 for t in tags if re.search(rf"(?<![\w]){re.escape(t)}(?![\w])", text))
        return (hits, -order.index(key) if key in order else -9)

    return sorted(PROJECT_LINES, key=score, reverse=True)


def _applied_on(job: dict) -> str:
    dt = _parse(job.get("applied_at"))
    return f"{dt:%B} {dt.day}" if dt else "recently"


def _short(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def draft(job: dict, stage: int) -> dict:
    stage = min(3, max(1, int(stage)))
    title, company = _short(job.get("title", "the open"), 80), job.get("company", "your company")
    ranked = pick_projects(job)
    name, fact = PROJECT_LINES[ranked[0]] if ranked else ("", "")
    name2, fact2 = PROJECT_LINES[ranked[1]] if len(ranked) > 1 else (name, fact)
    on = _applied_on(job)
    who, short = _SIG["name"] or "", _SIG["short"] or ""
    sign = "Best,\n" + "\n".join(x for x in (who, CONTACT) if x)
    thanks = f"Thanks, {short}" if short else "Thanks"
    me = _profile.intro("followup")
    me_short = _profile.intro("followup_short")
    built = f"{name}, {fact}" if name else ""
    if stage == 1:
        subject = f"Following up: {title} application"
        body = (f"Hi,\n\nI applied for the {title} role at {company} on {on} and wanted to check in. "
                + (f"I'm {me}, and I've built {built}. " if me and built else f"I've built {built}. " if built else f"I'm {me}. " if me else "")
                + f"Could you share where my application stands, or whether there is anything else you need from me?\n\n{sign}")
        note = (f"Hi, I applied for the {title} role at {company} on {on}. "
                + (f"I'm {me_short} who built {built}. " if me_short and built else f"I built {built}. " if built else "")
                + f"Could you share where the application stands? {thanks}")
    elif stage == 2:
        subject = f"Still very interested: {title} at {company}"
        body = (f"Hi,\n\nI'm following up on my {title} application at {company} from {on}. "
                + (f"One more project that may be relevant: {name2}, {fact2}. " if name2 else "")
                + "I remain very interested in the role and the team. "
                f"Would it be possible to know whether the position is still open and what the next step would be?\n\n{sign}")
        note = (f"Hi, following up on my {title} application at {company} from {on}. "
                + (f"Another relevant project: {name2}, {fact2}. " if name2 else "")
                + f"Is the role still open? {thanks}")
    else:
        subject = f"Closing the loop: {title} application"
        body = (f"Hi,\n\nI know hiring timelines shift, so this is my last note about the {title} role at {company} "
                f"that I applied for on {on}. I remain interested in {company}"
                + (f", and my work on {name} is available on my GitHub if useful. " if name else ". ")
                + "If another team or recruiter is the better contact for early-career engineering roles, "
                f"could you point me to them? Thank you for your time.\n\n{sign}")
        note = (f"Hi, I applied for the {title} role at {company} on {on} and understand timelines shift. I'd still welcome "
                f"the chance to be considered for early-career engineering roles there. Who would be the best person to connect with? {thanks}")
    if len(note) > 300:                                    # LinkedIn connection notes cap at 300 characters
        note = _short(note, 300)
    channel = "email" if (job.get("contact_email") or job.get("recruiter_email")) else "linkedin"
    return {"subject": subject, "body": body, "channel": channel, "note": note}


def _has_open_draft(job: dict, stage: int) -> bool:
    d = job.get("followup_draft") or {}
    return d.get("stage") == stage and int(job.get("followup_sent_stage") or 0) < stage


def run(store, now: datetime | None = None, max_new: int = 15) -> dict:
    now = now or datetime.now(timezone.utc)
    jobs = store.list_jobs("Applied")
    jobs.sort(key=lambda j: (j.get("applied_at") or ""))      # oldest silence first
    made = skipped = 0
    for j in jobs:
        d = due(j, now)
        if not d:
            continue
        if _has_open_draft(j, d["stage"]):
            skipped += 1
            continue
        if made >= max_new:
            break
        dr = draft(j, d["stage"])
        update_job(store, j["id"], followup_draft={"stage": d["stage"], "subject": dr["subject"], "body": dr["body"],
                                                   "note": dr["note"], "channel": dr["channel"], "due_at": d["due_at"],
                                                   "created_at": now_iso()})
        store.add_event(j["id"], "agent", agent="Follow-up agent", company=j.get("company"), title=j.get("title"),
                        text=f"Drafted stage-{d['stage']} follow-up for {j.get('company')} (applied {d['days']} days ago, no reply).")
        made += 1
    return {"drafted": made, "already_drafted": skipped}


def mark_sent(store, job_id: str, stage: int) -> dict:
    return update_job(store, job_id, followup_sent_stage=int(stage), followup_sent_at=now_iso())


def summary(store, now: datetime | None = None) -> dict:
    """due: follow-ups due right now; drafted: drafts waiting to be sent; sent: jobs with at least one follow-up sent."""
    jobs = store.list_jobs()
    return {"due": sum(1 for j in jobs if due(j, now)),
            "drafted": sum(1 for j in jobs if (j.get("followup_draft") or {}).get("stage", 0) > int(j.get("followup_sent_stage") or 0)),
            "sent": sum(1 for j in jobs if int(j.get("followup_sent_stage") or 0) > 0)}
