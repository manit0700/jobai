"""Which employers really file H-1B petitions? USCIS publishes the employer data hub as free CSV files.
Employers with many approvals are far more likely to sponsor an F-1 student, so those postings go first.
Fetched fresh on each daily run (a few MB); a failure just means no boost, never an error."""
from __future__ import annotations

import csv
import io
import re

import httpx

FILES = [f"https://www.uscis.gov/sites/default/files/document/data/h1b_datahubexport-{y}.csv" for y in (2023, 2022)]
SUFFIX = {"inc", "llc", "corp", "corporation", "ltd", "co", "company", "technologies", "technology", "group", "holdings",
          "the", "usa", "us", "lp", "llp", "plc", "limited", "incorporated", "services", "solutions", "systems", "labs"}


def norm_company(name: str) -> str:
    words = [w for w in re.sub(r"[^a-z0-9 ]+", " ", (name or "").lower()).split() if w not in SUFFIX]
    return " ".join(words)


def parse(raw: bytes) -> dict[str, int]:
    """USCIS files are UTF-16 with columns Employer, Initial Approval, Continuing Approval, ..."""
    for enc in ("utf-16", "utf-8-sig", "latin-1"):
        try:
            text = raw.decode(enc)
            if "Employer" in text[:400]:
                break
        except UnicodeError:
            continue
    else:
        return {}
    rows = csv.reader(io.StringIO(text))
    head = [h.strip().lower() for h in next(rows, [])]
    try:
        e, a, c = head.index("employer"), head.index("initial approval"), head.index("continuing approval")
    except ValueError:
        return {}
    num = lambda s: int(re.sub(r"[^\d]", "", s) or 0)          # noqa: E731 - "1,080" -> 1080
    out: dict[str, int] = {}
    for r in rows:
        if len(r) <= max(e, a, c):
            continue
        k = norm_company(r[e])
        if k:
            out[k] = out.get(k, 0) + num(r[a]) + num(r[c]) // 4         # new hires count fully, renewals a quarter
    return out


def load(client: httpx.Client | None = None) -> dict[str, int]:
    client = client or httpx.Client(timeout=90, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0 (compatible; jobai/1.0)"})
    total: dict[str, int] = {}
    for u in FILES:
        try:
            r = client.get(u)
            if r.status_code == 200:
                for k, v in parse(r.content).items():
                    total[k] = total.get(k, 0) + v
        except httpx.HTTPError:
            continue
    return total


def approvals(sponsors: dict[str, int], company: str) -> int:
    """Approvals for this employer; USCIS lists legal names, so also try 'Name Something' forms."""
    k = norm_company(company)
    if not k or not sponsors:
        return 0
    if k in sponsors:
        return sponsors[k]
    first = k.split()[0]
    if len(k) >= 5:
        return max((v for n, v in sponsors.items() if n.startswith(k + " ")), default=0) if len(first) > 2 else 0
    return 0
