"""Recruiter agent (cloud side): drafts personalised outreach for roles already applied to.
It only DRAFTS. Nothing is sent: cold messages from a bot damage the sender's reputation,
so sending stays with the owner (copy buttons on the dashboard)."""
from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import quote

from . import profile as _profile
from .config import Config
from .store import now_iso, update_job

HOOKS = dict(_profile.current().bank_get("messages.outreach_hooks") or {})     # bank.yml: one true phrase per track ("I've built ...")


def compose(job: dict) -> dict:
    track = job.get("track", "SWE")
    hook = HOOKS.get(track, HOOKS.get("SWE", ""))
    title, company = job["title"], job["company"]
    sig, p = _profile.signature(), _profile.answer_profile()
    short, full = sig["short"] or "", sig["name"] or ""
    thanks = f"Thanks, {short}" if short else "Thanks"
    me, me_short, me_long = _profile.intro("outreach"), _profile.intro("outreach_short"), _profile.intro("outreach_long")
    built = f"I've built {hook}. " if hook else ""
    note = ((f"Hi, I'm {me}. " if me else "Hi. ") + f"I applied for the {title} role at {company}. "
            f"{built}Would love any pointers on the team. {thanks}")
    if len(note) > 295:
        note = ((f"Hi, I'm {me_short}. " if me_short else "Hi. ") + f"I applied for the {title} role at {company}"
                + (f" and have built {hook}. " if hook else ". ") + thanks)[:295]
    intro_line = f"I'm {full}, {me_long}. " if full and me_long else f"I'm {full}. " if full else ""
    links = " | ".join(x for x in (p["linkedin"], p["github"]) if x)
    body = (f"Hi,\n\n{intro_line}I applied for the {title} role at {company} and wanted to introduce myself.\n\n"
            + (f"I've built {hook}, and I'm looking for an entry-level engineering role where I can keep shipping. " if hook else
               "I'm looking for an entry-level engineering role where I can keep shipping. ")
            + "If you're the right person, I'd appreciate 10 minutes to learn what the team looks for. If not, "
            "I'd be grateful if you could point me to the right recruiter.\n\nThank you,\n" + "\n".join(x for x in (full, links) if x))
    q = quote(f"{company} recruiter")
    tag = _profile.intro("outreach_subject")
    school_id = _profile.current().edu("linkedin_school_id")
    alumni = f"https://www.linkedin.com/search/results/people/?keywords={quote(company)}" + (f"&schoolFilter=%5B%22{quote(str(school_id))}%22%5D" if school_id else "")
    return {
        "linkedin_note": note, "email_subject": f"{tag}: {title} application" if tag else f"{title} application",
        "email_body": body,
        "search_recruiter": f"https://www.linkedin.com/search/results/people/?keywords={q}",
        "search_university": f"https://www.linkedin.com/search/results/people/?keywords={quote(company + ' university recruiter')}",
        "search_alumni": alumni,
        "status": "draft", "created_at": now_iso(),
    }


def draft_outreach(store, cfg: Config, per_day: int = 8) -> dict:
    today = datetime.now(timezone.utc).date().isoformat()
    jobs = store.list_jobs()
    made = sum(1 for j in jobs if (j.get("outreach") or {}).get("created_at", "")[:10] == today)
    pool = [j for j in jobs if j["status"] == "Applied" and not j.get("outreach") and j.get("match", 0) >= 60]
    pool.sort(key=lambda j: (j.get("sponsorship") != "explicit", -j.get("match", 0), j.get("applied_at", "")))
    n = 0
    for j in pool[: max(0, per_day - made)]:
        update_job(store, j["id"], outreach=compose(j)); n += 1
    if n:
        store.add_event(None, "outreach_drafted", count=n)
    return {"drafted": n, "already_today": made}
