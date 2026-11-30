"""Employment-type filter: the owner applies to entry-level FULL-TIME roles only.

Contract, part-time, temporary, freelance and internship postings are screened out before any resume is tailored.
Evidence, strongest first: the ATS's own structured field (Workable `type`, Recruitee `employment_type_code`, Lever
`commitment`, Ashby `employmentType`, Greenhouse metadata, SmartRecruiters `typeOfEmployment`), then explicit wording in the
title or posting. Unknown is NOT a rejection: a posting that says nothing is left alone."""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor

import httpx

FULL, PART, CONTRACT, TEMP, INTERN = "full-time", "part-time", "contract", "temporary", "internship"
REJECT = {PART, CONTRACT, TEMP, INTERN}
UA = {"User-Agent": "Mozilla/5.0 (compatible; jobai/1.0)"}


def normalize(raw) -> str | None:
    """Map any ATS wording ('FullTime', 'parttime_permanent', 'Contingent Worker', 'Regular') to one of the five kinds."""
    s = re.sub(r"[^a-z]+", " ", str(raw or "").lower()).strip()
    if not s:
        return None
    if re.search(r"\bintern|co op|apprentice|trainee", s):
        return INTERN
    if re.search(r"part ?time|parttime", s):
        return PART
    if re.search(r"contract|freelance|consultant|contingent|per diem|1099", s):
        return CONTRACT
    if re.search(r"temp|seasonal", s):
        return TEMP
    if re.search(r"full ?time|fulltime|permanent|regular|^full$", s):
        return FULL
    return None


# Wording that is explicit about the job itself. Deliberately anchored: "smart contract", "government contracts" and
# "contract negotiation" must not trip it.
_TITLE = re.compile(r"(?<!smart )(?<!smart-)\b(contract(or)?|part[- ]time|temporary|freelance|per[- ]diem)\b", re.I)
_DESC = [re.compile(p, re.I) for p in (
    r"\b(employment|job|position|work)\s+type\s*[:\-–]\s*(contract|part[- ]time|temporary|freelance)",
    r"\bthis (is|position is|role is) (a |an )?(contract|part[- ]time|temporary|fixed[- ]term|freelance)\b",
    r"\b(contract|part[- ]time|temporary|fixed[- ]term|freelance) (position|role|opportunity|basis|employee|engagement|worker)\b",
    r"\b\d+[- ](month|week)s?[- ](contract|engagement|assignment)\b",
    r"\bcontract[- ]to[- ]hire\b", r"\bw-?2 contract\b", r"\b1099\b", r"\bper[- ]diem\b",
    r"\bpart[- ]time (opportunity|job|work|hours)\b",
)]


def from_text(title: str, desc: str = "") -> tuple[str, str] | None:
    """(kind, evidence) when the title or posting plainly says contract/part-time/temporary, else None."""
    m = _TITLE.search(title or "")
    if m:
        return normalize(m.group(1)) or CONTRACT, f"title says '{m.group(0)}'"
    for rx in _DESC:
        m = rx.search(desc or "")
        if m:
            kind = normalize(m.group(0)) or (PART if re.search("part", m.group(0), re.I) else CONTRACT)
            return kind, f"posting says '{m.group(0).strip()[:60]}'"
    return None


# ---- structured lookups ------------------------------------------------------------------------------------------------
def _get(client: httpx.Client, url: str):
    try:
        r = client.get(url)
        return r.json() if r.status_code == 200 else None
    except Exception:  # noqa: BLE001 - a lookup that fails is "unknown", never a rejection
        return None


def from_api(client: httpx.Client, job: dict) -> str | None:
    url, ats = job.get("apply_url") or job.get("url") or "", job.get("ats", "")
    try:
        if ats == "workable":
            m = re.search(r"workable\.com/(?:(?P<co>[^/]+)/)?j/(?P<code>[A-Za-z0-9]{8,})", url)
            if m:
                co = m.group("co")
                if not co:                                         # apply.workable.com/j/CODE redirects to /<account>/j/CODE
                    final = str(client.get(f"https://apply.workable.com/j/{m.group('code')}").url)
                    co = (re.search(r"workable\.com/([^/]+)/j/", final) or [None, None])[1]
                d = _get(client, f"https://apply.workable.com/api/v2/accounts/{co}/jobs/{m.group('code')}") if co else None
                return normalize((d or {}).get("type"))
        elif ats == "recruitee":
            m = re.search(r"https://([^.]+)\.recruitee\.com/o/([^/?#]+)", url)
            if m:
                d = _get(client, f"https://{m.group(1)}.recruitee.com/api/offers/{m.group(2)}")
                return normalize(((d or {}).get("offer") or {}).get("employment_type_code"))
        elif ats == "lever":
            m = re.search(r"lever\.co/([^/]+)/([0-9a-f-]{36})", url)
            if m:
                d = _get(client, f"https://api.lever.co/v0/postings/{m.group(1)}/{m.group(2)}")
                return normalize(((d or {}).get("categories") or {}).get("commitment"))
        elif ats == "ashby":
            m = re.search(r"ashbyhq\.com/([^/]+)/([0-9a-f-]{36})", url)
            if m:
                d = _get(client, f"https://api.ashbyhq.com/posting-api/job-board/{m.group(1)}")
                for j in (d or {}).get("jobs", []):
                    if m.group(2) in (j.get("jobUrl", "") + j.get("id", "")):
                        return normalize(j.get("employmentType"))
        elif ats == "greenhouse":
            m = re.search(r"greenhouse\.io/(?:embed/job_app\?for=)?([^/?&]+)/jobs/(\d+)", url)
            if m:
                d = _get(client, f"https://boards-api.greenhouse.io/v1/boards/{m.group(1)}/jobs/{m.group(2)}")
                for md in (d or {}).get("metadata") or []:
                    if re.search(r"employment type|full time/part time|job type|commitment|worker type", md.get("name") or "", re.I):
                        k = normalize(md.get("value"))
                        if k:
                            return k
        elif ats == "smartrecruiters":
            m = re.search(r"smartrecruiters\.com/([^/]+)/(\d+)", url)
            if m:
                d = _get(client, f"https://api.smartrecruiters.com/v1/companies/{m.group(1)}/postings/{m.group(2)}")
                return normalize(((d or {}).get("typeOfEmployment") or {}).get("label"))
    except Exception:  # noqa: BLE001
        return None
    return None


def judge(job: dict, client: httpx.Client | None = None) -> dict:
    """{"kind": ..., "source": 'api'|'text'|None, "evidence": str}. Stored on the job so each posting is looked up once."""
    if job.get("employment_type"):
        return {"kind": job["employment_type"], "source": job.get("employment_source"), "evidence": job.get("employment_evidence", "")}
    kind = from_api(client, job) if client is not None else None
    if kind:
        return {"kind": kind, "source": "api", "evidence": f"{job.get('ats')} lists the job as {kind}"}
    hit = from_text(job.get("title", ""), job.get("description", "") or "")
    if hit:
        return {"kind": hit[0], "source": "text", "evidence": hit[1]}
    return {"kind": None, "source": None, "evidence": ""}


def reason(verdict: dict) -> str | None:
    if verdict["kind"] in REJECT:
        return f"{verdict['kind']} role ({verdict['evidence']}); entry-level full-time only"
    return None


def screen(store, jobs: list[dict], say=None, workers: int = 8) -> list[dict]:
    """Look up and record the employment type of each job; reject contract/part-time/temporary/internship postings.
    Returns the jobs that may go on. A rejected job becomes Skipped with the reason; nothing else about it is touched."""
    from .store import set_status, update_job
    if not jobs:
        return []
    with httpx.Client(headers=UA, timeout=15, follow_redirects=True) as client, ThreadPoolExecutor(max_workers=workers) as ex:
        verdicts = list(ex.map(lambda j: judge(j, client), jobs))
    keep = []
    for j, v in zip(jobs, verdicts):
        if v["kind"] and not j.get("employment_type"):
            update_job(store, j["id"], employment_type=v["kind"], employment_source=v["source"], employment_evidence=v["evidence"])
        why = reason(v)
        if why:
            set_status(store, j["id"], "Skipped", skip_reasons=[why])
            if say:
                say(store, "Capability agent", j, f"Skipped: {why}.")
        else:
            keep.append(j)
    return keep
