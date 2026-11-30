"""Verify a posting on LinkedIn's PUBLIC guest pages before applying to it (no login, no account, a few polite lookups).

Used at APPLY time, when the bar is high: discovery stays wide, but a job is applied to only if LinkedIn does not contradict it.
  * the posting is gone ("No longer accepting applications")                -> skip
  * LinkedIn labels the seniority Mid-Senior / Director / Executive         -> skip
  * the description asks for 3+ years of experience                          -> skip (entry-level roles only)
  * not found on LinkedIn, or LinkedIn cannot be reached                     -> carry on (many postings are not listed there)
A job the owner has explicitly approved is only dropped when LinkedIn says it is closed; their approval is respected otherwise.
Results are cached on the job for a week so a posting is never looked up twice."""
from __future__ import annotations

import html
import re
import time
from datetime import datetime, timedelta, timezone

import httpx

from .apply_url import _norm

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36",
      "Accept-Language": "en-US,en;q=0.9"}
SEARCH = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
POSTING = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{id}"
SENIOR = re.compile(r"mid-?senior|director|executive|vice president|\bvp\b", re.I)
CLOSED = re.compile(r"no longer accepting applications|this job is no longer available|job (has )?expired", re.I)
MAX_YEARS = 3
CACHE_DAYS = 7
MAX_LOOKUPS = 30


def _text(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def _title_tokens(t: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9+#]+", (t or "").lower()) if len(w) > 1 and w not in ("and", "the", "for", "of")}


def parse_cards(markup: str) -> list[dict]:
    out = []
    for card in re.findall(r"<li>.*?</li>", markup or "", re.S):
        title = re.search(r"base-search-card__title[^>]*>\s*([^<]+)", card)
        co = re.search(r"base-search-card__subtitle[^>]*>\s*(?:<a[^>]*>)?\s*([^<]+)", card)
        loc = re.search(r"job-search-card__location[^>]*>\s*([^<]+)", card)
        href = re.search(r'href="(https://[^"?]*linkedin\.com/jobs/view/[^"?]*?(\d{6,}))', card)
        when = re.search(r'datetime="([^"]+)"', card)
        if title and co and href:
            out.append({"title": html.unescape(title.group(1)).strip(), "company": html.unescape(co.group(1)).strip(),
                        "location": html.unescape(loc.group(1)).strip() if loc else "", "url": href.group(1), "id": href.group(2),
                        "listed": when.group(1) if when else ""})
    return out


def match_card(job: dict, cards: list[dict]) -> dict | None:
    """The card whose company matches and whose title overlaps ours. Never a lookalike at another company."""
    co = _norm(job.get("company", ""))
    want = _title_tokens(job.get("title", ""))
    best, score = None, 0.0
    for c in cards:
        cc = _norm(c["company"])
        if not co or not cc or not (co in cc or cc in co):
            continue
        have = _title_tokens(c["title"])
        s = len(want & have) / max(1, len(want))
        if s > score:
            best, score = c, s
    return best if best and score >= 0.6 else None


def parse_posting(markup: str) -> dict:
    t = _text(markup)
    sen = re.search(r"Seniority level\s*([A-Za-z \-/]+?)\s*(?:Employment type|Job function|Industries|$)", t)
    emp = re.search(r"Employment type\s*([A-Za-z \-]+?)\s*(?:Job function|Industries|$)", t)
    apps = re.search(r"(Over \d+|\d+) applicants", t)
    yrs = [int(m.group(1)) for m in re.finditer(r"(\d{1,2})\+?\s*(?:-\s*\d+\s*)?years?\s+(?:of\s+)?(?:[\w/+#.-]+\s+){0,5}?experience", t, re.I)]
    return {"seniority": sen.group(1).strip() if sen else "", "employment": emp.group(1).strip() if emp else "",
            "applicants": apps.group(1) if apps else "", "years_required": max(yrs) if yrs else None, "closed": bool(CLOSED.search(t))}


def lookup(client: httpx.Client, job: dict) -> dict:
    """{'found': bool, ...} for one job. Network or parse problems are 'unknown', never a rejection."""
    res = {"found": False, "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    try:
        r = client.get(SEARCH, params={"keywords": f"{job.get('title', '')} {job.get('company', '')}".strip(), "location": "United States", "start": 0})
        if r.status_code != 200:
            return {**res, "error": f"search {r.status_code}"}
        card = match_card(job, parse_cards(r.text))
        if not card:
            return res
        p = client.get(POSTING.format(id=card["id"]))
        info = parse_posting(p.text) if p.status_code == 200 else {}
        return {**res, "found": True, "id": card["id"], "url": card["url"], "location": card["location"], "listed": card["listed"], **info}
    except Exception as e:  # noqa: BLE001
        return {**res, "error": type(e).__name__}


def verdict(res: dict, approved: bool = False, override: bool = False) -> tuple[str, str] | None:
    """('skip', reason) to drop the job, ('confirm', reason) to hold an owner-approved job for their word, or None to carry on."""
    if not res.get("found"):
        return None
    if res.get("closed"):
        return "skip", "LinkedIn says the posting is no longer accepting applications"
    why = None
    if SENIOR.search(res.get("seniority", "")):
        why = f"LinkedIn lists the seniority as '{res['seniority']}'; entry-level roles only"
    elif res.get("years_required") is not None and res["years_required"] >= MAX_YEARS:
        why = f"LinkedIn's description asks for {res['years_required']}+ years of experience; entry-level roles only"
    if not why or override:
        return None
    return ("confirm" if approved else "skip"), why                  # an approved job is held for their word, never silently sent or silently dropped


def fresh(job: dict, now: datetime | None = None) -> bool:
    lk = job.get("linkedin") or {}
    try:
        at = datetime.fromisoformat(lk.get("checked_at", ""))
    except ValueError:
        return False
    return (now or datetime.now(timezone.utc)) - at < timedelta(days=CACHE_DAYS) and "error" not in lk


def screen(store, jobs: list[dict], say=None, client: httpx.Client | None = None, sleep=time.sleep) -> list[dict]:
    """Check each job on LinkedIn (cached, capped, polite) and drop the ones LinkedIn contradicts. Returns the jobs that may go on."""
    from .store import set_status, update_job
    own = client is None
    client = client or httpx.Client(headers=UA, timeout=20, follow_redirects=True)
    keep, looked = [], 0
    try:
        for j in jobs:
            if not fresh(j) and looked < MAX_LOOKUPS:
                if looked:
                    sleep(1.5)
                j["linkedin"] = lookup(client, j); looked += 1
                update_job(store, j["id"], linkedin=j["linkedin"])
            res = j.get("linkedin") or {}
            approved = bool(j.get("approved")) or j.get("status") == "Ready to Submit"
            v = verdict(res, approved=approved, override=bool(j.get("linkedin_override")))
            if v and v[0] == "skip":
                set_status(store, j["id"], "Skipped", skip_reasons=[v[1]])
                if say:
                    say(store, "Capability agent", j, f"Skipped after checking LinkedIn: {v[1]}.")
                continue
            if v and v[0] == "confirm":
                from . import formdiag as fd
                set_status(store, j["id"], "Held", last_code=fd.LINKEDIN_CONFLICT, last_reason="LinkedIn disagrees: " + v[1], hold=fd.hold_card(fd.LINKEDIN_CONFLICT, v[1]))
                if say:
                    say(store, "Capability agent", j, f"Held for your confirmation after checking LinkedIn: {v[1]}.")
                continue
            if res.get("found") and say:
                say(store, "Capability agent", j, f"LinkedIn check: listed in {res.get('location') or 'the US'}"
                    + (f", {res['applicants']} applicants" if res.get("applicants") else "") + (f", seniority {res['seniority']}" if res.get("seniority") else "")
                    + (f", asks for {res['years_required']} years" if res.get("years_required") else "") + ". Going ahead.")
            keep.append(j)
    finally:
        if own:
            client.close()
    return keep
