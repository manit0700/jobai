"""Find hiring boards for the employers most likely to sponsor an F-1 student.

briansjobsearch.com does this with search-engine queries over ~60 applicant-tracking sites, but search engines block
automated queries. This does the same job directly: for the employers with the most H-1B approvals (USCIS data) it
checks whether a public Greenhouse, Lever, Ashby or Workable board exists under the company's name, and keeps the ones
that do. Boards found here are crawled for entry-level roles with every other board. A slice of employers is checked
per day, so coverage grows without hammering any site."""
from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

from . import sponsors

PROBES = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{t}",
    "lever": "https://api.lever.co/v0/postings/{t}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{t}",
    "workable": "https://apply.workable.com/api/v1/widget/accounts/{t}",
}


def slugs(key: str) -> list[str]:
    words = key.split()
    out = ["".join(words)]
    if len(words) > 1:
        out.append("-".join(words))
    return [s for s in dict.fromkeys(out) if 3 <= len(s) <= 40 and re.fullmatch(r"[a-z0-9-]+", s)]


def _nice(key: str) -> str:
    return " ".join(w.capitalize() for w in key.split())


def probe(client: httpx.Client, key: str) -> list[dict]:
    """Boards that exist for this employer. Greenhouse is verified by the board's own company name."""
    found = []
    for t in slugs(key):
        for ats, url in PROBES.items():
            try:
                r = client.get(url.format(t=t))
                if r.status_code != 200:
                    continue
                d = r.json()
                if ats == "greenhouse":
                    if sponsors.norm_company(d.get("name", "")) not in (key, "".join(key.split())):
                        continue
                elif ats == "lever":
                    if not isinstance(d, list) or not d:
                        continue
                elif not d.get("jobs"):
                    continue
                found.append({"name": _nice(key), "ats": ats, "token": t})
            except (httpx.HTTPError, ValueError):
                continue
        if found:
            break
    return found


def discover(store, sponsor_table: dict[str, int], client: httpx.Client | None = None, batch: int = 600, budget_s: int = 240) -> dict:
    if not sponsor_table:
        return {"probed": 0, "found": 0}
    client = client or httpx.Client(timeout=12, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0 (compatible; jobai/1.0)"})
    names = [k for k, v in sorted(sponsor_table.items(), key=lambda kv: (-kv[1], kv[0])) if v >= 3 and len(k) >= 4]
    offset = int(store.get_setting("discover_offset", 0) or 0)
    chunk = names[offset: offset + batch]
    known = {(b["ats"], b["token"]) for b in store.get_setting("discovered_boards", []) or []}
    boards = list(store.get_setting("discovered_boards", []) or [])
    t0, done, new = time.time(), 0, 0
    with ThreadPoolExecutor(max_workers=16) as ex:
        for res in ex.map(lambda k: probe(client, k) if time.time() - t0 < budget_s else None, chunk):
            if res is None:
                break
            done += 1
            for b in res:
                if (b["ats"], b["token"]) not in known and len(boards) < 4000:
                    boards.append(b); known.add((b["ats"], b["token"])); new += 1
    store.set_setting("discovered_boards", boards)
    store.set_setting("discover_offset", offset + done if offset + done < len(names) else 0)
    out = {"probed": done, "found": new, "boards_known": len(boards), "next_offset": offset + done}
    store.add_event(None, "agent", agent="Source scout",
                    text=f"Checked {done} high-sponsor employers for public hiring boards and found {new} new ones ({len(boards)} known in total).")
    return out
