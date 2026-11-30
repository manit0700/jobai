"""Find the real, applicant-facing application form behind a company-hosted career page.

Many employers host their own job pages but take applications through Greenhouse (the link carries `gh_jid=<id>`). The company page
may block automated visits while Greenhouse's own form is open to any applicant. Before switching, the posting is VERIFIED:
the Greenhouse board must list that exact job id, as a published posting, for a company whose name matches. A similar title on a
different board is never substituted. Greenhouse's submission API needs employer credentials and is never used: the engine
fills the same public form a person would."""
from __future__ import annotations

import re
from urllib.parse import urlparse

import httpx

UA = {"User-Agent": "Mozilla/5.0 (compatible; jobai/1.0)"}
_SUFFIX = re.compile(r"\b(inc|llc|ltd|corp|corporation|co|company|technologies|technology|labs|group|holdings|plc|gmbh)\b\.?", re.I)


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", _SUFFIX.sub("", (s or "").lower()))


def gh_job_id(url: str) -> str | None:
    if not url or "greenhouse.io" in url:
        return None
    m = re.search(r"[?&]gh_jid=(\d+)", url)
    return m.group(1) if m else None


def slug_candidates(job: dict) -> list[str]:
    """Likely Greenhouse board tokens: the company name and the site's own domain name, a few ways."""
    out: list[str] = []
    name = _SUFFIX.sub("", job.get("company", "") or "").strip().lower()
    host = (urlparse(job.get("apply_url") or job.get("url") or "").hostname or "").lower()
    labels = [x for x in host.split(".") if x not in ("www", "careers", "jobs", "com", "org", "net", "io", "co", "ai", "us")]
    for c in (re.sub(r"[^a-z0-9]", "", name), re.sub(r"[^a-z0-9]+", "-", name).strip("-"), *labels, *(re.sub(r"[^a-z0-9]", "", x) for x in labels)):
        if c and c not in out:
            out.append(c)
    return out[:6]


def verify(client: httpx.Client, slug: str, job_id: str, company: str) -> dict | None:
    """The board must list this exact job id and a company name that matches ours. Returns the posting, else None."""
    try:
        r = client.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{job_id}")
        if r.status_code != 200:
            return None
        d = r.json()
    except Exception:  # noqa: BLE001 - an unreachable API is "cannot verify", never a guess
        return None
    if str(d.get("id")) != str(job_id):
        return None
    cn, co = _norm(d.get("company_name", "")), _norm(company)
    if not cn or not co or not (cn in co or co in cn):
        return None
    return d


def resolve(job: dict, client: httpx.Client) -> dict | None:
    """{'apply_url', 'ats', 'board', 'job_id', 'title'} for a verified Greenhouse form, else None."""
    jid = gh_job_id(job.get("apply_url") or job.get("url") or "")
    if not jid:
        return None
    for slug in slug_candidates(job):
        d = verify(client, slug, jid, job.get("company", ""))
        if d:
            return {"apply_url": f"https://job-boards.greenhouse.io/embed/job_app?for={slug}&token={jid}", "ats": "greenhouse",
                    "board": slug, "job_id": jid, "title": d.get("title", "")[:100]}
    return None


def upgrade(store, jobs: list[dict], say=None) -> list[dict]:
    """Switch each job that has a verified Greenhouse form to it (once). Jobs without one are left exactly as they were."""
    from .store import update_job
    todo = [j for j in jobs if gh_job_id(j.get("apply_url") or j.get("url") or "") and not j.get("apply_resolved")]
    if not todo:
        return jobs
    with httpx.Client(headers=UA, timeout=15, follow_redirects=True) as c:
        for j in todo:
            res = resolve(j, c)
            if res:
                update_job(store, j["id"], apply_url=res["apply_url"], ats=res["ats"], apply_resolved=res)
                j.update(apply_url=res["apply_url"], ats=res["ats"], apply_resolved=res)
                if say:
                    say(store, "Form filler", j, f"{j['company']} hosts its own careers page, but the job is verified on Greenhouse board '{res['board']}' "
                        f"(job {res['job_id']}). Using Greenhouse's own application form.")
            else:
                update_job(store, j["id"], apply_resolved={"checked": True, "found": False})
                j["apply_resolved"] = {"checked": True, "found": False}
    return jobs
