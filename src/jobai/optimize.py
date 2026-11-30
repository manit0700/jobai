"""Phase 11: optimization from verified outcomes, with the owner in control.

What this module does: it reads the applications that have recorded evidence of being submitted, waits until each one is old enough for a
silence to mean something, and reports which track, platform, source, resume version, match band, fit band and posting age actually get replies,
with a confidence interval and an honest "not enough data" until a group is big enough to compare.

What it never does: change a threshold, a skill, a bank claim, an answer or the strategy setting. Everything it finds is a PROPOSAL stored for the
owner, and `resolve` only records their decision. Changing a threshold is a deliberate edit they make themselves. Facts about them are never learned
from outcomes: a reply rate says nothing about what they have done."""
from __future__ import annotations

import hashlib
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from math import sqrt

from . import bank, confirmation
from .store import SUBMITTED_STATUSES, now_iso

MIN_N = 30                         # verified, mature applications in a group before it is compared with another
WAIT_DAYS = 21                     # silence only counts as "no reply" after this long
REPLIED = {"OA / Assessment", "Phone Screen", "Interviewing", "Offer", "Rejected"}
INTERVIEWED = {"OA / Assessment", "Phone Screen", "Interviewing", "Offer"}
THRESHOLD_DIMS = {"match", "fit", "age"}               # dimensions that bear on a threshold the owner has set
SETTING = "optimization_proposals"
ORIGINS = ("outcomes", "supply")


# --- statistics ----------------------------------------------------------------------------------------------------------------------
def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% interval for a rate k/n. Wide when n is small, which is the point."""
    if n <= 0:
        return (0.0, 1.0)
    p, d = k / n, 1 + z * z / n
    c, m = p + z * z / (2 * n), z * sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (max(0.0, (c - m) / d), min(1.0, (c + m) / d))


def _parse(ts):
    try:
        d = datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


# --- which applications count --------------------------------------------------------------------------------------------------------
def verified(job: dict) -> bool:
    """Submitted, with recorded evidence, and a date. Anything else could be a submission that never happened and teaches nothing."""
    return job.get("status") in SUBMITTED_STATUSES and confirmation.has_evidence(job) and _parse(job.get("applied_at")) is not None


def mature(job: dict, now: datetime) -> bool:
    return now - _parse(job["applied_at"]) >= timedelta(days=WAIT_DAYS)


def _band(v, cuts: list[tuple[float, str]], top: str) -> str:
    if not isinstance(v, (int, float)):
        return "unknown"
    for limit, label in cuts:
        if v < limit:
            return label
    return top


def dimensions(job: dict) -> dict[str, str]:
    posted, applied = _parse(job.get("posted")), _parse(job.get("applied_at"))
    age = (applied - posted).days if posted and applied else None
    v = job.get("resume_version")
    ver = v if isinstance(v, dict) else {}
    req = ((ver.get("features") or {}).get("required") or {}).get("score")
    return {
        # what the resume looked like against the posting (Resume Agent phase 8); "unknown" for resumes built before these were recorded
        "resume_required_cov": _band(req, [(0.5, "under 50%"), (0.8, "50-79%"), (1.0, "80-99%")], "100%"),
        "resume_projects": "unknown" if "default_projects" not in ver else ("track default" if ver["default_projects"] else "posting-driven"),
        "resume_score": _band(ver.get("score"), [(60, "under 60"), (75, "60-74"), (90, "75-89")], "90+"),
        "track": str(job.get("track") or "unknown"), "ats": str(job.get("ats") or "unknown"),
        "source": str((job.get("provenance") or {}).get("source") or job.get("source") or "unknown"),
        "resume": f"bank {v['bank'][:6]}" if isinstance(v, dict) and v.get("bank") else "unversioned",
        "match": _band(job.get("match"), [(70, "under 70"), (80, "70-79"), (90, "80-89")], "90+"),
        "fit": _band((job.get("fit") or {}).get("total") if isinstance(job.get("fit"), dict) else None,
                     [(65, "under 65"), (75, "65-74"), (85, "75-84")], "85+"),
        "age": _band(age, [(3, "0-2 days"), (8, "3-7 days"), (22, "8-21 days")], "22+ days"),
    }


# --- the report ----------------------------------------------------------------------------------------------------------------------
def _group(n: int, replies: int, interviews: int) -> dict:
    return {"n": n, "replies": replies, "interviews": interviews, "enough": n >= MIN_N,
            "reply_rate": round(replies / n, 3) if n else None, "reply_ci": [round(x, 3) for x in wilson(replies, n)],
            "interview_rate": round(interviews / n, 3) if n else None, "interview_ci": [round(x, 3) for x in wilson(interviews, n)]}


def analyse(jobs: list[dict], now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    sent = [j for j in jobs if j.get("status") in SUBMITTED_STATUSES]
    ver = [j for j in sent if verified(j)]
    cohort = [j for j in ver if mature(j, now)]
    tally: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(lambda: [0, 0, 0]))
    for j in cohort:
        for dim, label in dimensions(j).items():
            t = tally[dim][label]
            t[0] += 1
            t[1] += j["status"] in REPLIED
            t[2] += j["status"] in INTERVIEWED
    groups = {dim: {label: _group(*t) for label, t in sorted(by.items())} for dim, by in sorted(tally.items())}
    total = _group(len(cohort), sum(j["status"] in REPLIED for j in cohort), sum(j["status"] in INTERVIEWED for j in cohort))
    return {"submitted": len(sent), "verified": len(ver), "unverified": len(sent) - len(ver), "too_recent": len(ver) - len(cohort),
            "cohort": total, "groups": groups, "min_n": MIN_N, "wait_days": WAIT_DAYS}


def _pct(g: dict) -> str:
    lo, hi = g["reply_ci"]
    return f"{g['reply_rate']:.0%} ({g['replies']} of {g['n']}; plausible range {lo:.0%} to {hi:.0%})"


def _pid(origin: str, *parts) -> str:
    return hashlib.sha1("|".join([origin, *map(str, parts)]).encode()).hexdigest()[:10]


def findings(report: dict) -> list[dict]:
    """Proposals from the report. A difference is proposed only when both groups are big enough AND their intervals do not overlap."""
    out = []
    if report["cohort"]["n"] < MIN_N:
        out.append({"id": _pid("outcomes", "too-few"), "kind": "info", "dimension": "all", "origin": "outcomes",
                    "text": f"Only {report['cohort']['n']} verified applications are old enough to judge (need {MIN_N}, after {WAIT_DAYS} days). "
                            "No conclusion about what works is possible yet, so nothing is suggested.", "evidence": {"cohort": report["cohort"]}})
        return out
    for dim, by in report["groups"].items():
        ok = {k: g for k, g in by.items() if g["enough"] and k not in ("unknown", "unversioned")}
        if len(ok) < 2:
            continue
        best, worst = max(ok, key=lambda k: ok[k]["reply_rate"]), min(ok, key=lambda k: ok[k]["reply_rate"])
        a, b = ok[best], ok[worst]
        kind = "threshold" if dim in THRESHOLD_DIMS else "observation"
        if a["reply_ci"][0] > b["reply_ci"][1]:
            text = (f"By {dim}, '{best}' gets replies at {_pct(a)} against '{worst}' at {_pct(b)}. The ranges do not overlap, so the difference is "
                    + ("supported" if kind == "observation" else "supported; this bears on a threshold you set") + ". Any change is yours to make."
                    + (" Resume wording is one of many things that differ between these applications (company, role, timing, the posting itself), so this is an "
                       "association, not proof that the resume caused it." if dim.startswith("resume") else ""))
            out.append({"id": _pid("outcomes", dim, best, worst), "kind": kind, "dimension": dim, "origin": "outcomes", "text": text,
                        "evidence": {best: a, worst: b}})
        elif kind == "threshold":
            out.append({"id": _pid("outcomes", dim, "flat"), "kind": "info", "dimension": dim, "origin": "outcomes",
                        "text": f"By {dim}, replies range from {_pct(b)} for '{worst}' to {_pct(a)} for '{best}'. That gap could be chance, "
                                "so moving the threshold is not supported by the data.", "evidence": {best: a, worst: b}})
    return out


# --- proposals: stored for the owner, never applied -----------------------------------------------------------------------------------------
def proposals(store) -> list[dict]:
    return sorted((store.get_setting(SETTING, {}) or {}).values(), key=lambda p: (p.get("status") != "proposed", p.get("created_at") or ""))


def set_proposals(store, origin: str, found: list[dict]) -> int:
    """Replace the open proposals of one origin with a fresh list. Ones the owner has already resolved are kept as they are."""
    assert origin in ORIGINS
    book = dict(store.get_setting(SETTING, {}) or {})
    keep = {k: v for k, v in book.items() if v.get("origin") != origin or v.get("status") in ("accepted", "rejected")}
    for p in found:
        old = book.get(p["id"])
        if old and old.get("status") in ("accepted", "rejected"):
            continue
        keep[p["id"]] = {**p, "origin": origin, "status": "proposed", "applied": False, "created_at": (old or {}).get("created_at") or now_iso()}
    store.set_setting(SETTING, keep)
    return sum(1 for p in keep.values() if p.get("origin") == origin and p.get("status") == "proposed")


def resolve(store, pid: str, decision: str, note: str = "") -> dict:
    """Record the owner's decision on a proposal. This does not change any threshold or setting: it only remembers what they said."""
    if decision not in ("accepted", "rejected"):
        raise ValueError("decision must be 'accepted' or 'rejected'")
    book = dict(store.get_setting(SETTING, {}) or {})
    if pid not in book:
        raise KeyError(pid)
    book[pid] = {**book[pid], "status": decision, "decided_at": now_iso(), "note": str(note)[:300], "applied": False}
    store.set_setting(SETTING, book)
    store.add_event(None, "optimization_decision", proposal=pid, decision=decision, dimension=book[pid].get("dimension"))
    return book[pid]


def thresholds(store, cfg) -> dict:
    """The thresholds in force, next to the configured defaults, so a drift from them is visible. Read-only."""
    from .pipeline import DEFAULT_STRATEGY, strategy
    cur, default = strategy(store, cfg), {**DEFAULT_STRATEGY, "min_match": cfg.min_match, "max_age_days": cfg.max_age_days}
    rows = [{"name": k, "now": cur[k], "default": default[k], "changed": cur[k] != default[k]} for k in ("min_fit", "min_match", "max_age_days")]
    return {"items": rows, "drifted": [r["name"] for r in rows if r["changed"]]}


def run(store, cfg=None, now: datetime | None = None) -> dict:
    """Analyse, store the proposals, change nothing else. Safe to run any time."""
    report = analyse(store.list_jobs(), now)
    found = findings(report)
    open_n = set_proposals(store, "outcomes", found)
    store.add_event(None, "optimize", verified=report["verified"], cohort=report["cohort"]["n"], proposals=open_n)
    return {**report, "proposals": proposals(store), "bank": bank.fingerprint()}
