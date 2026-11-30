"""Duplicate Prevention Agent: never apply twice to the same position.

The same role shows up on a job board, on Greenhouse and on the company's own site, under different URLs and ids.
Pure and deterministic (no network, no LLM). Two postings are the same position when they share a requisition id,
or the same canonical URL, or the same company + near-identical title + compatible location.

A possible repost is the in-between case: the same company and a near-identical title (location ignored) under a DIFFERENT requisition id,
within REPOST_DAYS of an application that was sent, may have been sent, or is on the owner's unresolved list. It is neither applied to nor
skipped on a guess: the candidate is held (formdiag.POSSIBLE_REPOST) until the owner decides (repost.py).
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, unquote, urlsplit

from .store import SUBMITTED_STATUSES, set_status

# Statuses where an application was sent or is in progress; a new posting matching one of these is a duplicate.
SENT_STATUSES = ("Applied", "Phone Screen", "Interviewing", "OA / Assessment", "Offer", "Rejected", "Position Closed", "Ghosted",
                 "Withdrawn", "Held", "Resume Ready", "Ready to Submit")
_ANCHORS = set(SUBMITTED_STATUSES) | {"Withdrawn", "Held", "Ready to Submit"}   # jobs that always win a duplicate fight
_CANDIDATES = ("Not applied", "Resume Ready")
PREFIX = "duplicate of"
DUPLICATE, POSSIBLE_REPOST = "duplicate", "possible_repost"       # check() verdicts
REPOST_DAYS = 60
TITLE_SIM = 0.85

# --- requisition ids -----------------------------------------------------------------------------------------------
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_GENERIC_KEYS = ("req", "reqid", "req_id", "requisition", "requisitionid", "requisition_id", "jobreqid",
                 "jobid", "job_id", "jid", "job_req_id")


def _parts(url: str):
    url = (url or "").strip()
    if not url:
        return None
    if "//" not in url:
        url = "https://" + url
    p = urlsplit(url)
    return p.netloc.lower().removeprefix("www."), unquote(p.path), {k.lower(): v for k, v in parse_qsl(p.query)}


def req_id(url: str) -> str | None:
    """Namespaced requisition id found in a URL (e.g. "greenhouse:1000000002"), else None."""
    got = _parts(url)
    if not got:
        return None
    host, path, q = got
    pl = path.lower()
    if q.get("gh_jid", "").isdigit():
        return f"greenhouse:{q['gh_jid']}"            # company-site embed of a Greenhouse job
    if re.fullmatch(_UUID, q.get("ashby_jid", "").lower()):
        return f"ashby:{q['ashby_jid'].lower()}"
    if "greenhouse.io" in host:
        m = re.search(r"/jobs/(\d+)", pl)
        if m:
            return f"greenhouse:{m.group(1)}"
        if q.get("token", "").isdigit():
            return f"greenhouse:{q['token']}"
    if "lever.co" in host:
        m = re.search(rf"/({_UUID})", pl)
        if m:
            return f"lever:{m.group(1)}"
    if "ashbyhq.com" in host:
        m = re.search(rf"/({_UUID})", pl)
        if m:
            return f"ashby:{m.group(1)}"
    if "myworkdayjobs" in host or "myworkdaysite" in host:
        m = re.search(r"(?:^|[_/])((?:jr|r|req)-?\d{3,})(?=[-_/]|$)", pl)
        if m:
            return f"workday:{host.split('.')[0]}:{m.group(1)}"
    if "icims.com" in host or "jibeapply.com" in host:
        m = re.search(r"/jobs/(\d+)", pl)
        if m:
            return f"icims:{host.split('.')[0]}:{m.group(1)}"
    if "smartrecruiters.com" in host:
        m = re.search(r"/(\d{6,})", pl)
        if m:
            return f"smartrecruiters:{m.group(1)}"
    if "workable.com" in host:
        m = re.search(r"/j/([a-z0-9]+)", pl)
        if m:
            return f"workable:{m.group(1)}"
    if "amazon.jobs" in host:
        m = re.search(r"/jobs/(\d+)", pl)
        if m:
            return f"amazon:{m.group(1)}"
    for k in _GENERIC_KEYS:
        if q.get(k, "").strip():
            return f"generic:{host}:{q[k].strip().lower()}"
    return None


_TRACKING = re.compile(r"^(utm_.*|mc_.*|pk_.*|hsa_.*|gclid|fbclid|msclkid|ref|refid|referrer|referral|source|src|gh_src|"
                       r"lever-source|lever-origin|trk|trkid|tracking.*|campaign|cid|_ga|_gl|igshid|sid|rx_.*|iis|iisn|"
                       r"jr_id|vero_id|codes|so|sr)$")


def url_key(url: str) -> str | None:
    """host + path (+ non-tracking query params, sorted) lowercased; None when the URL has no identifying path."""
    got = _parts(url)
    if not got:
        return None
    host, path, _ = got
    path = re.sub(r"/apply/?$", "", path.lower().rstrip("/"))
    q = sorted(f"{k}={v.strip().lower()}" for k, v in parse_qsl(urlsplit(url if "//" in url else "//" + url).query)
               if not _TRACKING.match(k.lower()) and v.strip())
    if not path and not q:
        return None
    return host + path + ("?" + "&".join(q) if q else "")


# --- names ---------------------------------------------------------------------------------------------------------
_CO_SUFFIX = {"inc", "incorporated", "llc", "ltd", "limited", "corp", "corporation", "co", "company", "technologies",
              "technology", "labs", "lab", "plc", "gmbh", "holdings", "group"}


def norm_company(name: str) -> str:
    toks = re.sub(r"[^a-z0-9 ]+", " ", (name or "").lower().replace("&", " and ")).split()
    if toks and toks[0] == "the":
        toks = toks[1:]
    while len(toks) > 1 and toks[-1] in _CO_SUFFIX:
        toks.pop()
    return "".join(toks)


_STATES = {
    "alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar", "california": "ca", "colorado": "co",
    "connecticut": "ct", "delaware": "de", "florida": "fl", "georgia": "ga", "hawaii": "hi", "idaho": "id",
    "illinois": "il", "indiana": "in", "iowa": "ia", "kansas": "ks", "kentucky": "ky", "louisiana": "la", "maine": "me",
    "maryland": "md", "massachusetts": "ma", "michigan": "mi", "minnesota": "mn", "mississippi": "ms", "missouri": "mo",
    "montana": "mt", "nebraska": "ne", "nevada": "nv", "new hampshire": "nh", "new jersey": "nj", "new mexico": "nm",
    "new york": "ny", "north carolina": "nc", "north dakota": "nd", "ohio": "oh", "oklahoma": "ok", "oregon": "or",
    "pennsylvania": "pa", "rhode island": "ri", "south carolina": "sc", "south dakota": "sd", "tennessee": "tn",
    "texas": "tx", "utah": "ut", "vermont": "vt", "virginia": "va", "washington": "wa", "west virginia": "wv",
    "wisconsin": "wi", "wyoming": "wy", "district of columbia": "dc",
}
_ABBR = set(_STATES.values())
_COUNTRY = {"united states", "usa", "us", "u.s.", "u.s.a.", "united states of america", "america"}
_CITY = re.compile(r"\b(san francisco|new york|nyc|seattle|austin|boston|chicago|los angeles|denver|atlanta|dallas|houston|"
                   r"san jose|san diego|palo alto|mountain view|sunnyvale|redwood city|san mateo|raleigh|portland|"
                   r"pittsburgh|washington dc|miami|phoenix|philadelphia|minneapolis|salt lake city|santa clara|"
                   r"cupertino|menlo park|bellevue|redmond|brooklyn|cambridge|durham|nashville|boulder|irvine)\b")
_PLACE = re.compile(r"\b(remote|hybrid|on-?site|anywhere|united states|usa|eligible|nationwide)\b|\bus\b")
_NOISE = re.compile(r"\b(new (college )?grad(uate)?s?|university (grad(uate)?s?|hire)|early career|entry[- ]level|"
                    r"class of 20\d\d|20\d\d|remote( eligible)?|hybrid|on-?site)\b")
_LEVEL_END = {"2": "ii", "3": "iii", "4": "iv", "l2": "ii", "l3": "iii"}
# A level written right after the role word, anywhere in the title ("Software Engineer 1 - Backend" = "Software Engineer I, Backend").
# Level I is the entry level and is dropped (as the trailing "I" always was); II, III and IV stay distinct.
_LEVEL_TOK = {"i": "", "1": "", "l1": "", "ii": "ii", "2": "ii", "l2": "ii", "iii": "iii", "3": "iii", "l3": "iii", "iv": "iv", "4": "iv", "l4": "iv"}
_ROLE = {"engineer", "developer", "analyst", "scientist", "programmer", "architect", "specialist", "administrator", "technician",
         "consultant", "designer", "associate", "researcher", "tester", "sdet", "swe", "sde"}


def _levels(toks: list[str]) -> list[str]:
    out: list[str] = []
    k = 0
    while k < len(toks):
        w = toks[k]
        if out and out[-1] in _ROLE and w == "level" and k + 1 < len(toks) and toks[k + 1] in _LEVEL_TOK:
            w, k = toks[k + 1], k + 1                    # "Engineer Level 1 - Backend": the number is the level
        if out and out[-1] in _ROLE and w in _LEVEL_TOK:
            if _LEVEL_TOK[w]:
                out.append(_LEVEL_TOK[w])
        else:
            out.append(w)
        k += 1
    return out


def _is_place(part: str) -> bool:
    return bool(_PLACE.search(part) or _CITY.search(part) or part in _ABBR or part in _STATES)


def norm_title(title: str) -> str:
    """Comparable job title. Drops location tails/parentheses and the entry-level suffix; keeps II/III/Senior."""
    t = (title or "").lower().replace("&", " and ")
    t = re.sub(r"[\(\[\{][^\)\]\}]*[\)\]\}]", " ", t)
    kept: list[str] = []
    for i, part in enumerate(p.strip() for p in re.split(r"\s+[-–—|@]\s+|\s*\|\s*|,\s*", t)):
        if not part:
            continue
        if i and (part in _ABBR or part in _STATES) and len(kept) > 1:
            kept.pop()                                   # "Plano, TX": the unknown city before a state goes too
            continue
        if i and _is_place(part):
            continue
        kept.append(part)
    t = _NOISE.sub(" ", " ".join(kept))
    t = re.sub(r"[^a-z0-9+# ]+", " ", t)
    toks = _levels([{"sr": "senior", "jr": "junior"}.get(w, w) for w in t.split()])
    if len(toks) > 2 and toks[-2] == "level":            # "Engineer Level 1" -> "Engineer 1"
        toks.pop(-2)
    if len(toks) > 1:
        if toks[-1] in ("i", "1", "l1"):
            toks.pop()                                   # entry-level suffix only
        else:
            toks[-1] = _LEVEL_END.get(toks[-1], toks[-1])
    return " ".join(toks)


def _loc_segments(location) -> list[tuple[str, str]]:
    if isinstance(location, (list, tuple)):
        location = ";".join(map(str, location))
    segs = []
    for raw in re.split(r"[;|/\n]+|\s+or\s+", (location or "").lower()):
        bits = [b.strip(" .") for b in raw.split(",") if b.strip(" .")]
        bits = [b for b in bits if b not in _COUNTRY]
        if not bits:
            continue
        city, state = bits[0], ""
        if len(bits) > 1:
            state = _STATES.get(bits[1], bits[1])
        elif city in _STATES or city in _ABBR:
            city, state = "", _STATES.get(city, city)
        segs.append((re.sub(r"[^a-z0-9 ]", "", city).strip(), state))
    return segs


def _norm_loc(location, title: str = "") -> str:
    if re.search(r"\bremote\b|anywhere", str(location or "").lower()):
        return "remote"
    segs = sorted(set(_loc_segments(location)))
    if not segs and re.search(r"\bremote\b", (title or "").lower()):
        return "remote"
    return ";".join(f"{c},{s}" for c, s in segs)


def _loc_compatible(a: str, b: str) -> bool:
    if not a or not b or a == "remote" or b == "remote":
        return True
    for ca, sa in (x.split(",") for x in a.split(";")):
        for cb, sb in (x.split(",") for x in b.split(";")):
            if ca and cb:
                if ca == cb and (not sa or not sb or sa == sb):
                    return True
            elif not sa or not sb or sa == sb:           # state-only location matches any city in that state
                return True
    return False


# --- fingerprints and comparison -------------------------------------------------------------------------------------
def _urls(job: dict) -> list[str]:
    return [u for u in (job.get("apply_url"), job.get("url")) if u]


def fingerprint(job: dict) -> dict:
    urls = _urls(job)
    reqs = [r for r in map(req_id, urls) if r]
    keys = [k for k in map(url_key, urls) if k]
    return {"company": norm_company(job.get("company", "")), "title": norm_title(job.get("title", "")),
            "req": reqs[0] if reqs else None, "url_key": keys[0] if keys else None,
            "loc": _norm_loc(job.get("location"), job.get("title", ""))}


def _entry(job: dict) -> tuple:
    urls = _urls(job)
    return (job, fingerprint(job), {r for r in map(req_id, urls) if r}, {k for k in map(url_key, urls) if k})


def _jaccard(a: str, b: str) -> float:
    x, y = set(a.split()), set(b.split())
    return len(x & y) / len(x | y) if x and y else 0.0


def _compare(ea: tuple, eb: tuple) -> tuple[bool, str]:
    (a, fa, ra, ka), (b, fb, rb, kb) = ea, eb
    if a.get("id") and a.get("id") == b.get("id"):
        return True, "same job id"
    if ra & rb:
        return True, f"same requisition id {sorted(ra & rb)[0]}"
    if ka & kb:
        return True, f"same posting url {sorted(ka & kb)[0]}"
    if not fa["company"] or fa["company"] != fb["company"]:
        return False, "different company"
    sim = _jaccard(fa["title"], fb["title"])
    if sim < TITLE_SIM:
        return False, "different title"
    if not _loc_compatible(fa["loc"], fb["loc"]):
        return False, "same title, different location"
    return True, f"same company and title ({sim:.2f}), compatible location"


def same_position(a: dict, b: dict) -> tuple[bool, str]:
    """(is_duplicate, reason). Different company is never a duplicate unless they share a requisition id/URL."""
    return _compare(_entry(a), _entry(b))


# --- possible reposts ------------------------------------------------------------------------------------------------
def _parse(ts) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _strong_anchor(j: dict) -> bool:
    """An application that was sent, may have been sent (Submit pressed, outcome unknown), or is on the owner's unresolved list."""
    from . import unresolved
    return j.get("status") in SUBMITTED_STATUSES or _uncertain(j) or unresolved.is_unresolved(j)


def _anchor_time(j: dict) -> datetime | None:
    """When the application was sent or Submit was pressed. None when nothing records it (then the existing rules apply)."""
    for k in ("applied_at", "recovery_since", "attempt_at"):
        if d := _parse(j.get(k)):
            return d
    return None


def _relation(e: tuple, other: tuple, now: datetime) -> tuple[str, str] | None:
    """("hard"|"soft"|"repost", reason) or None. hard = same id, requisition id or posting URL; soft = the title + compatible location rule;
    repost = same company and title (location ignored) under a different requisition id, within REPOST_DAYS of a strong anchor."""
    ok, why = _compare(e, other)
    if ok and not why.startswith("same company and title"):
        return "hard", why
    (_, fa, ra, _), (b, fb, rb, _) = e, other
    sim = _jaccard(fa["title"], fb["title"]) if fa["company"] and fa["company"] == fb["company"] else 0.0
    when = _anchor_time(b)
    if sim >= TITLE_SIM and ra and rb and not (ra & rb) and _strong_anchor(b) and when and now - when <= timedelta(days=REPOST_DAYS):
        days = max(0, (now - when).days)
        return "repost", (f"same company and title ({sim:.2f}) under a different requisition id ({sorted(ra)[0]} vs {sorted(rb)[0]}), "
                          f"{'compatible' if ok else 'different'} location, {days} day(s) after that application")
    return ("soft", why) if ok else None


def repost_cleared(job: dict) -> set[str]:
    """Anchors the owner approved applying alongside (approve_repost). A hard match (same requisition id or URL) still blocks."""
    rec = (job or {}).get("repost_cleared")
    return {str(a) for a in (rec.get("anchors") or []) if a} if isinstance(rec, dict) else set()


def classify_in_index(index: dict, job: dict, now: datetime | None = None) -> dict | None:
    """{"kind": DUPLICATE | POSSIBLE_REPOST, "job": the indexed job, "reason": why} or None. A duplicate wins over a possible repost."""
    now = now or datetime.now(timezone.utc)
    e = _entry(job)
    cleared = repost_cleared(job)
    pools = [index["req"].get(r, []) for r in sorted(e[2])] + [index["key"].get(k, []) for k in sorted(e[3])] \
        + [index["co"].get(e[1]["company"], [])]
    seen: set[int] = set()
    soft = repost = None
    for pool in pools:
        for other in pool:
            if id(other) in seen or (job.get("id") and other[0].get("id") == job.get("id")):
                continue
            seen.add(id(other))
            rel = _relation(e, other, now)
            if rel is None:
                continue
            kind, why = rel
            if kind == "hard":
                return {"kind": DUPLICATE, "job": other[0], "reason": why}
            if other[0].get("id") and str(other[0]["id"]) in cleared:
                continue                                 # the owner approved applying alongside this application
            if kind == "repost":
                repost = repost or {"kind": POSSIBLE_REPOST, "job": other[0], "reason": why}
            else:
                soft = soft or {"kind": DUPLICATE, "job": other[0], "reason": why}
    return soft or repost


def check(store, job: dict, statuses=None, now: datetime | None = None) -> dict | None:
    """The apply-time verdict for one candidate: DUPLICATE (skip), POSSIBLE_REPOST (hold for the owner) or None (apply)."""
    return classify_in_index(build_index(anchors_for(store.list_jobs(), set(statuses or SENT_STATUSES))), job, now)


# --- index ---------------------------------------------------------------------------------------------------------
def build_index(jobs: list[dict]) -> dict:
    idx: dict = {"req": {}, "key": {}, "co": {}, "n": 0}
    for j in jobs:
        add_to_index(idx, j)
    return idx


def add_to_index(index: dict, job: dict) -> None:
    e = _entry(job)
    for r in e[2]:
        index["req"].setdefault(r, []).append(e)
    for k in e[3]:
        index["key"].setdefault(k, []).append(e)
    if e[1]["company"]:
        index["co"].setdefault(e[1]["company"], []).append(e)
    index["n"] += 1


def match_in_index(index: dict, job: dict) -> tuple[dict, str] | None:
    """(existing job, reason) for the first indexed job that is the same position (never the job itself)."""
    e = _entry(job)
    pools = [index["req"].get(r, []) for r in sorted(e[2])] + [index["key"].get(k, []) for k in sorted(e[3])] \
        + [index["co"].get(e[1]["company"], [])]
    for pool in pools:
        for other in pool:
            if job.get("id") and other[0].get("id") == job.get("id"):
                continue
            ok, why = _compare(e, other)
            if ok:
                return other[0], why
    return None


def find_in_index(index: dict, job: dict) -> dict | None:
    m = match_in_index(index, job)
    return m[0] if m else None


def _uncertain(j: dict) -> bool:
    """Submit was pressed and the outcome is unknown: the application may exist at the employer even though the job is not 'Applied'."""
    from . import reconcile                       # imported here: reconcile imports this module
    return reconcile.submission_may_exist(j)


def anchors_for(jobs: list[dict], statuses) -> list[dict]:
    """The jobs a new posting must not duplicate: the sent ones, plus any application that may already exist because Submit was pressed on it,
    plus every application on the owner's unresolved list (2026-11-23) until they resolve it, whatever its status or stored reason now says."""
    from . import unresolved
    return [j for j in jobs if j.get("status") in statuses or _uncertain(j) or unresolved.is_unresolved(j)]


def find_duplicate(store, job: dict, statuses=None) -> dict | None:
    """An already-sent (or in-progress) job with a different id that is the same position as `job`, else None. An application that may exist
    (Submit pressed, no confirmation) counts as sent, so a re-listed role is never applied to a second time."""
    idx = build_index(anchors_for(store.list_jobs(), set(statuses or SENT_STATUSES)))
    if not repost_cleared(job):
        return find_in_index(idx, job)
    got = classify_in_index(idx, job)                    # the owner approved a possible repost: only that rule is lifted
    return got["job"] if got and got["kind"] == DUPLICATE else None


# --- agent actions -------------------------------------------------------------------------------------------------
def _order(j: dict) -> tuple:
    return (0 if j.get("status") == "Resume Ready" else 1, j.get("posted") or "9999-99-99",
            j.get("created_at") or "", j.get("id") or "")


def mark_duplicates(store, max_updates: int = 200) -> dict:
    """Skip every unsent job that copies an already-sent job (or an earlier unsent one). Applied jobs are never touched."""
    jobs = [j for j in store.list_jobs() if j.get("id")]
    anchors = build_index(anchors_for(jobs, _ANCHORS))
    kept = build_index([])
    cands = sorted((j for j in jobs if j.get("status") in _CANDIDATES), key=_order)
    out = {"checked": 0, "duplicates": 0, "possible_reposts": 0, "examples": []}
    for j in cands:
        out["checked"] += 1
        c = classify_in_index(anchors, j)
        if c and c["kind"] == POSSIBLE_REPOST:           # never skipped on a guess: the apply run holds it for the owner when it is picked
            out["possible_reposts"] += 1
            add_to_index(kept, j)
            continue
        m = (c["job"], c["reason"]) if c else match_in_index(kept, j)
        if not m:
            add_to_index(kept, j)
            continue
        if out["duplicates"] >= max_updates:
            continue
        other, why = m
        set_status(store, j["id"], "Skipped", skip_reasons=[f"{PREFIX} {other.get('company')} {other.get('title')} ({why})"])
        store.add_event(j["id"], "agent", agent="Duplicate agent", company=j.get("company"), title=j.get("title"),
                        text=f"Skipped: this is the same position as {other.get('company')} {other.get('title')} "
                             f"({other.get('status')}); {why}.")
        out["duplicates"] += 1
        if len(out["examples"]) < 10:
            out["examples"].append({"id": j["id"], "company": j.get("company"), "title": j.get("title"),
                                    "duplicate_of": other.get("id"), "reason": why})
    return out


def stats(store) -> dict:
    jobs = store.list_jobs()
    dups = [j for j in jobs if any(str(r).startswith(PREFIX) for r in (j.get("skip_reasons") or [])[:1])]
    return {"duplicates_skipped": len(dups), "jobs_total": len(jobs),
            "recent": [{"company": j.get("company"), "title": j.get("title"), "reason": j["skip_reasons"][0]}
                       for j in sorted(dups, key=lambda x: x.get("updated_at", ""), reverse=True)[:5]]}
