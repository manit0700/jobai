"""Phase 14: a guided hand-off queue for applications where Submit was pressed and no confirmation was ever seen.

For each one it answers: what happened, where to look (a mailbox search and the employer's portal), and how to record what the owner finds. It is
ordered so that applications at the same portal sit together (log in once, check several) and the oldest come first within a portal.

It NEVER submits, retries or approves a retry. The only things the owner can do from it are look, ask the system to search Gmail again, and say what they
found: "it was submitted" (their own attestation, which counts as evidence) or "it was not submitted" (recorded; the job waits for them to apply by hand)."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from urllib.parse import quote

from . import reconcile
from .improve import host_of

STEPS = ["Search your inbox for the company (the link below does it). A receipt, even one that says 'thanks for applying', means it went through.",
         "Open the employer's portal and look for 'already applied', an application status or a submitted date.",
         "Record what you found. If you cannot tell, leave it: nothing is retried, and the Gmail check keeps running."]


def _parse(ts):
    try:
        d = datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def what_happened(job: dict) -> str:
    low = str(job.get("last_reason") or "").lower()
    if low.startswith("captcha challenge after submit"):
        text = "A CAPTCHA appeared after Submit was pressed. The employer may or may not have received the application."
    elif low.startswith("email verification code"):
        text = "After Submit the site asked for an emailed code the agent could not read. The application may be waiting on that code."
    elif low.startswith("submit clicked"):
        text = "Submit was pressed and no confirmation page or email was seen."
    else:
        text = "Submit may have gone through; the outcome was never confirmed."
    if job.get("recovery_state") == reconcile.MANUAL_REVIEW_REQUIRED:
        text += " Gmail was searched for 24 hours and found nothing, so it is waiting for you."
    return text


def portal(job: dict) -> str:
    ats = job.get("ats") or "other"
    return ats if ats != "other" else (host_of(job.get("apply_url") or job.get("url") or "") or "other")


def gmail_search(company: str, email: str) -> tuple[str, str]:
    q = f'"{company}"' if company else ""
    return q, f"https://mail.google.com/mail/?authuser={quote(email)}#search/{quote(q)}"


def pending(store) -> list[dict]:
    return [j for j in store.list_jobs()
            if j.get("recovery_state") and j["recovery_state"] not in reconcile.FINAL and reconcile.submission_may_exist(j) and j.get("status") != "Applied"]


def item(job: dict, email: str, now: datetime) -> dict:
    since = _parse(job.get("recovery_since")) or _parse(job.get("applied_at")) or _parse(job.get("updated_at"))
    q, link = gmail_search(job.get("company") or "", email)
    return {"id": job["id"], "company": job.get("company"), "title": job.get("title"), "portal": portal(job), "state": job.get("recovery_state"),
            "status": job.get("status"), "what_happened": what_happened(job), "since": since.isoformat(timespec="seconds") if since else None,
            "days": max(0, (now - since).days) if since else None, "gmail_checks": int(job.get("recon_rung") or 0), "gmail_query": q, "gmail_link": link,
            "apply_url": job.get("apply_url") or job.get("url")}


def build(store, email: str, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    items = [item(j, email, now) for j in pending(store)]
    groups: dict[str, list[dict]] = defaultdict(list)
    for it in items:
        groups[it["portal"]].append(it)
    ordered = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    out = [{"portal": p, "count": len(v), "items": sorted(v, key=lambda i: (i["since"] or "", i["company"] or ""))} for p, v in ordered]
    checked = [j for j in store.list_jobs() if (j.get("owner_checked") or {}).get("outcome") == "not_submitted"]
    return {"total": len(items), "groups": out, "steps": STEPS, "checked_not_submitted": len(checked),
            "by_state": {s: sum(1 for i in items if i["state"] == s) for s in sorted({i["state"] for i in items})}}
