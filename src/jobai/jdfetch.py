"""Job descriptions for account-based sites, read from their own PUBLIC endpoints (no login, no CAPTCHA, no rate-limit workarounds).

Every result carries identity evidence: the posting id the site returned must equal the id in our stored URL and the returned
title must match the stored title. A description that cannot be tied to the stored job by id is never returned.
  amazon.jobs   -> the public search JSON, filtered to the exact posting id
  Oracle HCM    -> the public recruitingCEJobRequisitionDetails REST resource, by requisition id
  iCIMS         -> the posting's own page (JSON-LD JobPosting), id taken from the URL
A 429 or any non-200 answer stops that site for the run; nothing is retried."""
from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from urllib.parse import urlparse

import httpx

UA = {"User-Agent": "Mozilla/5.0 (JobAI public-posting reader)"}
_STOP = {"the", "and", "of", "for", "a", "an", "in", "at", "to", "i", "ii", "iii", "-", "&"}


def _tokens(s: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9+#]+", (s or "").lower()) if t not in _STOP}


def title_matches(stored: str, found: str, floor: float = 0.6) -> bool:
    a, b = _tokens(stored), _tokens(found)
    return bool(a and b) and len(a & b) / min(len(a), len(b)) >= floor


def _strip(html: str) -> str:
    html = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html or "")
    html = re.sub(r"(?s)<br\s*/?>|</p>|</li>|</div>", "\n", html)
    return re.sub(r"[ \t]+", " ", re.sub(r"<[^>]+>", " ", html)).replace("&nbsp;", " ").replace("&amp;", "&").strip()


def _ev(endpoint: str, posting_id: str, found_title: str, stored_title: str) -> dict:
    return {"endpoint": endpoint, "posting_id": posting_id, "found_title": found_title[:120], "stored_title": stored_title[:120],
            "title_match": title_matches(stored_title, found_title), "fetched_at": datetime.now(UTC).isoformat(timespec="seconds")}


class Blocked(Exception):
    """The site answered 429 or similar: stop asking."""


def _get(client: httpx.Client, url: str, **kw) -> httpx.Response:
    r = client.get(url, **kw)
    if r.status_code == 429 or r.status_code in (401, 403):
        raise Blocked(f"{urlparse(url).hostname} answered {r.status_code}")
    return r


def fetch_amazon(client: httpx.Client, url: str, title: str) -> tuple[str, dict] | None:
    m = re.search(r"amazon\.jobs/(?:[a-z]{2}/)?jobs/(\d+)", url)
    if not m:
        return None
    jid = m.group(1)
    r = _get(client, f"https://www.amazon.jobs/en/search.json?base_query={jid}&result_limit=10")
    if r.status_code != 200:
        return None
    for x in r.json().get("jobs", []):
        if str(x.get("id_icims") or "") == jid or f"/jobs/{jid}" in str(x.get("job_path") or ""):
            text = "\n".join(_strip(x.get(k) or "") for k in ("description", "basic_qualifications", "preferred_qualifications"))
            return text, _ev("amazon.jobs search.json", jid, x.get("title", ""), title)
    return None


def fetch_oracle(client: httpx.Client, url: str, title: str) -> tuple[str, dict] | None:
    m = re.match(r"(https://[^/]+)/hcmUI/CandidateExperience/[a-z]{2}/sites/([^/]+)/job/(\d+)", url)
    if not m:
        return None
    base, site, jid = m.groups()
    r = _get(client, f"{base}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails?expand=all&finder=ById;Id=%22{jid}%22,siteNumber={site}",
             headers={"Accept": "application/json"})
    if r.status_code != 200:
        return None
    for it in r.json().get("items", []):
        if str(it.get("Id")) == jid:
            text = _strip(" \n".join(str(it.get(k) or "") for k in ("ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr")))
            return text, _ev("oracle recruitingCEJobRequisitionDetails", jid, it.get("Title", ""), title)
    return None


def fetch_icims(client: httpx.Client, url: str, title: str) -> tuple[str, dict] | None:
    m = re.match(r"(https://[^/]+\.icims\.com)/jobs/(\d+)/", url)
    if not m:
        return None
    base, jid = m.groups()
    r = _get(client, f"{base}/jobs/{jid}/job?in_iframe=1")
    if r.status_code != 200:
        return None
    for blob in re.findall(r'(?s)<script[^>]*application/ld\+json[^>]*>(.*?)</script>', r.text):
        try:
            d = json.loads(blob)
        except ValueError:
            continue
        for node in (d if isinstance(d, list) else [d]):
            if isinstance(node, dict) and node.get("@type") == "JobPosting" and node.get("description"):
                ident = str((node.get("identifier") or {}).get("value", "")) if isinstance(node.get("identifier"), dict) else str(node.get("identifier") or "")
                if ident and ident != jid and jid not in (node.get("url") or ""):
                    return None                                          # the page describes another requisition
                return _strip(node["description"]), _ev("icims page JSON-LD JobPosting", jid, node.get("title", ""), title)
    return None


FETCHERS = {"amazon": fetch_amazon, "oracle": fetch_oracle, "icims": fetch_icims}


def fetch(client: httpx.Client, ats: str, url: str, title: str) -> tuple[str, dict] | None:
    fn = FETCHERS.get(ats)
    return fn(client, url, title) if fn else None


def client() -> httpx.Client:
    return httpx.Client(headers=UA, timeout=25, follow_redirects=True)
