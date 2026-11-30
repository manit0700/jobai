"""Phase 5, discovery: every job carries a stable identity, where it came from, when it was last seen, and the state of the sources that
produced it. Nothing here invents data: a description is recorded as coming from the listing, from a fetch, or as absent, and a
posting that has vanished from its own job board is flagged (never silently applied to).

Job fields added: `identity_key` (requisition id, else normalised URL), `provenance` (source, board, discovery and last-seen times,
how often seen, other sources that listed it, where the description came from) and, once a board stops listing it, `listing_gone_at`.
Source health lives in the `source_health` setting."""
from __future__ import annotations

from collections import Counter

import httpx

from . import alerts, dedupe
from .store import APPLY_ELIGIBLE, canonical_url, now_iso, update_job

GONE_AFTER_RUNS = 2          # a board must omit a posting in this many successful crawls in a row before it is called gone
EMPTY_ALERT_FLOOR = 20       # a source that returned this many postings last time and none now is reported


def identity_key(url: str) -> str:
    """Stable across tracking parameters, /apply suffixes and company-site embeds of the same requisition."""
    return dedupe.req_id(url) or dedupe.url_key(url) or canonical_url(url)


def has_text(text) -> bool:
    return bool(str(text or "").strip())


def stamp(p: dict, description: str, desc_source: str, now: str | None = None) -> dict:
    """Provenance for a posting being stored for the first time. `desc_source` is 'listing', 'fetched' or 'none'."""
    now = now or now_iso()
    return {"source": p.get("source") or "unknown", "board": p.get("board") or "", "listing_url": p.get("url", ""),
            "discovered_at": now, "first_seen_at": now, "last_seen_at": now, "seen_count": 1, "seen_on": [], "unseen_runs": 0,
            "description_source": desc_source if has_text(description) else "none",
            "description_fetched_at": now if has_text(description) else None}


def note_seen(store, job: dict, source: str, now: str | None = None) -> bool:
    """A posting already stored showed up again (same source or another one). Writes at most once a day per job; returns whether it wrote."""
    now = now or now_iso()
    prov = dict(job.get("provenance") or {})
    others = list(prov.get("seen_on") or [])
    new_source = bool(source) and source != prov.get("source") and source not in others
    if (prov.get("last_seen_at") or "")[:10] == now[:10] and not new_source:
        return False
    if (prov.get("last_seen_at") or "")[:10] != now[:10]:
        prov["seen_count"] = int(prov.get("seen_count") or 1) + 1
    prov["last_seen_at"] = now
    if new_source:
        others.append(source)
        prov["seen_on"] = others[:10]
    prov.setdefault("source", job.get("source") or "unknown")
    update_job(store, job["id"], provenance=prov, identity_key=job.get("identity_key") or identity_key(job.get("url", "")))
    return True


# --- freshness: has the posting left its own board? ------------------------------------------------------------------------
def mark_unseen(store, crawled: dict, board_of, now: str | None = None) -> dict:
    """`crawled` maps (ats, token) -> identity keys the board listed in a crawl that SUCCEEDED and returned at least one posting (a failed or
    empty crawl proves nothing). A job still waiting to be applied to whose board omits it GONE_AFTER_RUNS times in a row is flagged
    `listing_gone_at`; one that reappears is cleared. Status is never touched here."""
    now, out = now or now_iso(), {"gone": 0, "back": 0, "checked": 0}
    if not crawled:
        return out
    for j in store.list_jobs():
        if j.get("status") not in APPLY_ELIGIBLE:
            continue
        board = board_of(j.get("apply_url") or j.get("url") or "")
        if board not in crawled:
            continue
        out["checked"] += 1
        prov = dict(j.get("provenance") or {})
        if (j.get("identity_key") or identity_key(j.get("url", ""))) in crawled[board]:
            if prov.get("unseen_runs") or j.get("listing_gone_at"):
                prov["unseen_runs"] = 0
                update_job(store, j["id"], provenance=prov, listing_gone_at=None)
                out["back"] += 1
            continue
        prov["unseen_runs"] = int(prov.get("unseen_runs") or 0) + 1
        fields: dict = {"provenance": prov}
        if prov["unseen_runs"] >= GONE_AFTER_RUNS and not j.get("listing_gone_at"):
            fields["listing_gone_at"] = now
            store.add_event(j["id"], "listing_gone", why=f"no longer listed on its {board[0]} board after {prov['unseen_runs']} crawls",
                            company=j.get("company"), title=j.get("title"))
            out["gone"] += 1
        update_job(store, j["id"], **fields)
    return out


def listing_gone(job: dict) -> bool:
    return bool(job.get("listing_gone_at"))


# --- source health ---------------------------------------------------------------------------------------------------------------
def record_source(store, name: str, ok: bool, count: int = 0, error: str = "", boards_ok: int = 0, boards_failed: int = 0,
                  now: str | None = None) -> dict:
    now = now or now_iso()
    health = store.get_setting("source_health", {}) or {}
    e = dict(health.get(name) or {})
    previous = int(e.get("last_count") or 0)
    e.update(last_run=now, last_count=count if ok else previous, boards_ok=boards_ok, boards_failed=boards_failed)
    if ok:
        e.update(last_ok_at=now, consecutive_failures=0, last_error="")
        if count == 0 and previous >= EMPTY_ALERT_FLOOR:
            alerts.alert(store, "warning", "SOURCE_EMPTY", f"{name} returned no postings (last run: {previous}); it may have changed format")
    else:
        e["consecutive_failures"] = int(e.get("consecutive_failures") or 0) + 1
        e["last_error"] = str(error)[:200]
        if e["consecutive_failures"] in (1, 3):
            alerts.alert(store, "warning", "SOURCE_FAILED", f"{name} failed ({e['consecutive_failures']} run(s) in a row): {error}"[:300])
    health[name] = e
    store.set_setting("source_health", health)
    return e


def run_source(store, name: str, fetch) -> list:
    """Run one posting source and record its health. A source that is down yields no postings and a recorded failure, never an exception."""
    try:
        got = fetch()
    except (httpx.HTTPError, ValueError, KeyError) as e:
        record_source(store, name, False, error=f"{type(e).__name__}: {e}")
        return []
    record_source(store, name, True, len(got))
    return got


GONE = ("404", "410")                              # the board no longer exists: the employer left that ATS, which is not the source failing
DEGRADED_SHARE = 0.5                               # more than this share of the boards that SHOULD answer not answering = the source is failing
DEGRADED_MIN = 5                                   # ...but only judged on at least this many, so one bad board is not a verdict


def board_verdict(h: dict) -> tuple[bool, str]:
    """(source ok?, why) for one ATS's boards this run. `h` = {'ok', 'failed', 'kept', optional 'why': {http status: count}}.
    A board that 404s is gone, not failing. Mostly-unanswered boards make the source failing even when a few answered, which the old rule hid."""
    why = h.get("why") or {}
    gone = sum(n for code, n in why.items() if code in GONE)
    refused = {c: n for c, n in why.items() if c != "200" and c not in GONE}
    silent = max(0, h["failed"] - gone - sum(refused.values()))            # no answer at all: a timeout or a connection error
    should = h["ok"] + h["failed"] - gone
    blocked = h["failed"] - gone
    detail = ", ".join(f"{c} x{n}" for c, n in sorted(refused.items(), key=lambda kv: -kv[1])) + (f", no answer x{silent}" if silent else "")
    note = f"{blocked} of {should} boards did not answer" + (f" ({detail.strip(', ')})" if detail.strip(", ") else "") + (f"; {gone} no longer exist" if gone else "")
    if should >= DEGRADED_MIN and blocked / should > DEGRADED_SHARE:
        return False, note
    if h["ok"] == 0 and h["failed"] > gone:
        return False, note
    return True, note


def record_boards(store, per_ats: dict) -> None:
    """`per_ats` maps an ATS name to {'ok', 'failed', 'kept', optional 'why'} board counts for this run."""
    for ats, h in per_ats.items():
        ok, note = board_verdict(h)
        record_source(store, f"{ats} boards", ok, h["kept"], error=note, boards_ok=h["ok"], boards_failed=h["failed"])


# --- completeness -----------------------------------------------------------------------------------------------------------------
def gaps(job: dict) -> list[str]:
    """What a stored job is missing. Empty means it has identity, provenance and a processing state, and its description claim is honest."""
    out = []
    if not job.get("identity_key"):
        out.append("identity")
    prov = job.get("provenance") or {}
    if not prov.get("source"):
        out.append("provenance")
    if not job.get("status"):
        out.append("processing_state")
    if job.get("has_jd") and not has_text(job.get("description")):
        out.append("hollow_description")                  # claims a job description it does not have
    return out


def audit(store) -> dict:
    """Read-only census of the stored jobs: gaps, sources, freshness, source health."""
    jobs = store.list_jobs()
    c: Counter = Counter()
    for j in jobs:
        for g in gaps(j):
            c[g] += 1
    return {"jobs": len(jobs), "gaps": dict(c), "clean": sum(1 for j in jobs if not gaps(j)),
            "by_source": dict(Counter((j.get("provenance") or {}).get("source") or j.get("source") or "unknown" for j in jobs)),
            "legacy": sum(1 for j in jobs if (j.get("provenance") or {}).get("legacy")),
            "listing_gone": sum(1 for j in jobs if listing_gone(j)), "source_health": store.get_setting("source_health", {}) or {}}


def fill_legacy(store, max_n: int = 400) -> int:
    """Give jobs stored before Phase 5 an identity and an honest provenance. Only what is known is recorded: the original source and creation
    time, flagged `legacy`; the description source is 'unknown' when a description exists. A job claiming a description it does not have is
    corrected to has_jd False so it is fetched again rather than applied to blind. Statuses are not touched."""
    n = 0
    for j in store.list_jobs():
        if n >= max_n:
            break
        g = gaps(j)
        if not g or "processing_state" in g and len(g) == 1:
            continue
        fields: dict = {}
        if "identity" in g:
            fields["identity_key"] = identity_key(j.get("url", ""))
        if "provenance" in g:
            fields["provenance"] = {**{"source": j.get("source") or "unknown", "board": "", "listing_url": j.get("url", ""),
                                    "discovered_at": j.get("created_at"), "first_seen_at": j.get("created_at"), "last_seen_at": None,
                                    "seen_count": 1, "seen_on": [], "unseen_runs": 0, "legacy": True,
                                    "description_source": "unknown" if has_text(j.get("description")) else "none",
                                    "description_fetched_at": None}, **{k: v for k, v in (j.get("provenance") or {}).items() if v not in (None, "")}}
        if "hollow_description" in g:
            fields["has_jd"] = False
        if fields:
            update_job(store, j["id"], **fields)
            n += 1
    return n
