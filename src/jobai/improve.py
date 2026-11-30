"""The agent gets better after every single application.

Each result updates what the system believes about the site it applied on, the company's host, the questions
it could not answer and, later, which resume tracks and sources actually get replies. The next batch is ordered
and filtered by those beliefs, and every lesson is written to the Learning agent's journal on the dashboard."""
from __future__ import annotations

import re
from urllib.parse import urlparse

from . import formdiag
from .answers import norm_q

MIN_SAMPLE = 20            # attempts before a whole platform is ranked up or down: a handful of failures says little about a site type
HOST_AUTH_LIMIT = 3        # login walls seen on one company site before the other roles there are skipped

KNOWN_ATS_HOSTS = ("greenhouse.io", "lever.co", "ashbyhq.com", "smartrecruiters.com", "workable.com", "applytojob.com", "rippling.com",
                   "jobvite.com", "pinpointhq.com", "paylocity.com", "bamboohr.com", "breezy.hr", "recruitee.com", "teamtailor.com")


def host_of(url: str) -> str:
    h = (urlparse(url or "").hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def _bump(d: dict, key: str, field: str) -> None:
    e = d.setdefault(key, {"n": 0, "ok": 0, "held": 0, "failed": 0, "closed": 0, "engine": 0})
    e.setdefault("engine", 0)
    e["n"] += 1
    e[field] += 1


def outcome_field(outcome: str, reason: str, code: str = "") -> str:
    if reason.startswith("posting closed"):
        return "closed"
    if code in formdiag.ENGINE_SIDE:
        return "engine"            # our own recognition gap or crash: never counted against the website
    return {"submitted": "ok", "held": "held", "failed": "failed"}.get(outcome, "held")


def site_score(store, ats: str) -> float:
    """Smoothed success rate for a site type: 0.5 with no data, drifting toward what really happened only once
    there are MIN_SAMPLE attempts that say something about the site (not about the engine or a closed posting)."""
    e = (store.get_setting("site_stats", {}) or {}).get(ats)
    if not e:
        return 0.5
    n = e["n"] - e["closed"] - e.get("engine", 0)
    if n < MIN_SAMPLE:
        return 0.5
    return (e["ok"] + 1) / (n + 2)


def blocked_hosts(store) -> set[str]:
    return set(store.get_setting("blocked_hosts", []) or [])


def blocked_companies(store) -> set[str]:
    return set(store.get_setting("blocked_companies", []) or [])


def record_application(store, job: dict, res) -> str:
    """Learn from one finished attempt. Returns the lesson (also written to the Learning agent's journal). An exclusion the owner removed is
    never added back here (exclusions.learned_add)."""
    from . import exclusions
    ats, host = job.get("ats", "other"), host_of(job.get("apply_url") or job.get("url", ""))
    field = outcome_field(res.outcome, res.reason or "", getattr(res, "code", "") or "")
    stats = dict(store.get_setting("site_stats", {}) or {})
    _bump(stats, ats, field)
    store.set_setting("site_stats", stats)
    src = dict(store.get_setting("source_stats", {}) or {})
    _bump(src, job.get("source", "?"), field)
    store.set_setting("source_stats", src)

    notes: list[str] = []
    reason = (res.reason or "").lower()
    own_site = ats == "other" and host and not host.endswith(KNOWN_ATS_HOSTS)
    if own_site and getattr(res, "code", "") == formdiag.AUTH_REQUIRED:      # an unreadable form is OUR gap and never blocks a site
        walls = dict(store.get_setting("host_auth_walls", {}) or {})
        walls[host] = walls.get(host, 0) + 1
        store.set_setting("host_auth_walls", walls)
        if walls[host] >= HOST_AUTH_LIMIT and exclusions.learned_add(store, "host", host, limit=400):     # never one the owner removed
            notes.append(f"{host} forced a login {walls[host]} times, so I will skip its other roles")
    if reason.startswith("required fields") and job.get("company"):
        ch = dict(store.get_setting("company_holds", {}) or {})
        ch[job["company"]] = ch.get(job["company"], 0) + 1
        store.set_setting("company_holds", ch)
        if ch[job["company"]] >= 2 and exclusions.learned_add(store, "company", job["company"], limit=500):     # never one the owner removed
            notes.append(f"{job['company']} keeps asking for something I cannot supply, so I will stop trying its other roles")
    if res.unanswered:
        gaps = dict(store.get_setting("field_gaps", {}) or {})
        for label in res.unanswered[:6]:
            k = norm_q(re.sub(r"\s*\(could not set\)$", "", label))
            if not k:
                continue
            e = gaps.setdefault(k, {"label": label[:160], "count": 0, "companies": []})
            e["count"] += 1
            if job.get("company") and job["company"] not in e["companies"] and len(e["companies"]) < 5:
                e["companies"].append(job["company"])
        store.set_setting("field_gaps", dict(sorted(gaps.items(), key=lambda kv: -kv[1]["count"])[:150]))
        notes.append(f"logged {len(res.unanswered)} unanswerable field(s) so the most common ones surface for a rule")
    s = stats[ats]
    judged = s["n"] - s["closed"] - s.get("engine", 0)
    rank = ("higher" if site_score(store, ats) > .5 else "lower" if site_score(store, ats) < .5 else "the same")
    verdict = (f"so I now rank them {rank}" if judged >= MIN_SAMPLE
               else f"too few attempts to judge the platform yet ({judged} of {MIN_SAMPLE} needed), so its rank is unchanged")
    code = getattr(res, "code", "")
    lesson = (f"{job.get('company', '')} on {ats}: {res.outcome.replace('_', ' ')}" + (f" [{code}]" if code else "")
              + f". {ats} sites have taken {s['ok']} of {s['n']} attempts, {verdict}"
              + (f". Also: {'; '.join(notes)}" if notes else "") + ".")
    store.add_event(job.get("id"), "agent", agent="Learning agent", company=job.get("company"), title=job.get("title"), text=lesson[:500])
    return lesson


def record_response(store, job: dict, new_status: str) -> None:
    """A real reply (interview, test, rejection) teaches which resume track and site type get answers."""
    if new_status not in ("OA / Assessment", "Phone Screen", "Interviewing", "Offer", "Rejected"):
        return
    pos = new_status != "Rejected"
    rs = dict(store.get_setting("response_stats", {}) or {})
    for key in (f"track:{job.get('track', '?')}", f"ats:{job.get('ats', '?')}", f"source:{job.get('source', '?')}"):
        e = rs.setdefault(key, {"replies": 0, "positive": 0})
        e["replies"] += 1
        e["positive"] += int(pos)
    store.set_setting("response_stats", rs)
    store.add_event(job.get("id"), "agent", agent="Learning agent", company=job.get("company"), title=job.get("title"),
                    text=f"{job.get('company', '')} answered ({new_status}). Counted for the {job.get('track', '?')} track and {job.get('ats', '?')} sites.")


def summary(store) -> dict:
    return {"sites": store.get_setting("site_stats", {}) or {}, "blocked_hosts": len(blocked_hosts(store)),
            "field_gaps": len(store.get_setting("field_gaps", {}) or {}), "responses": store.get_setting("response_stats", {}) or {}}
