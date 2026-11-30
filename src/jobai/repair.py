"""Logged data repairs for the production job store. Three repairs only, none of them touches a job's status:

  1. reason codes for legacy Manual jobs that never got one (only where the code is verifiable from the job itself)
  2. Oracle HCM postings mislabeled as ATS "other"
  3. descriptions for recent account-based postings, fetched from the site's own public endpoint with the posting id
     and title verified, then match score and an eligibility PREVIEW recomputed (the preview never changes the status)

plan() reads and writes nothing. dump_backup() writes the pre-image of every job a plan would touch. apply() re-checks each
job against its backup (a job edited since the plan is skipped), writes, and logs one `data_repair` event per change."""
from __future__ import annotations

import json
import time
from datetime import UTC, date, datetime
from pathlib import Path

from . import formdiag as fd
from . import jdfetch
from .filters import check_eligibility, score_match
from .legit import check_legit
from .sourcing import ACCOUNT_ATS, detect_ats, title_relevant
from .store import now_iso, update_job

JD_WINDOW_DAYS = 37                       # the production posting window; this repair never widens it
MIN_JD_CHARS = 200
CODE_SOURCES = ("last_code", "hold.code", "last_reason")


def _age(j: dict, today: date) -> int:
    try:
        return (today - date.fromisoformat((j.get("posted") or "")[:10])).days
    except ValueError:
        return 999


def _has_reason(j: dict) -> bool:
    return bool(j.get("last_code") or (j.get("hold") or {}).get("code") or j.get("last_reason"))


def code_source_report(jobs: list[dict]) -> dict:
    """How the three places a reason can live (last_code, hold.code, last_reason) overlap or disagree on Held and Manual jobs."""
    out = {"jobs": 0, "none": 0, "overlap": {}, "disagree": []}
    for j in jobs:
        if j.get("status") not in ("Held", "Manual"):
            continue
        out["jobs"] += 1
        have = tuple(s for s, v in (("last_code", j.get("last_code")), ("hold.code", (j.get("hold") or {}).get("code")),
                                     ("last_reason", j.get("last_reason"))) if v)
        if not have:
            out["none"] += 1
        key = "+".join(have) or "-"
        out["overlap"][key] = out["overlap"].get(key, 0) + 1
        if j.get("last_code") and (j.get("hold") or {}).get("code") and j["last_code"] != j["hold"]["code"]:
            out["disagree"].append({"id": j["id"], "last_code": j["last_code"], "hold": j["hold"]["code"]})
    return out


def plan(store, client=None, today: date | None = None, jobs: list[dict] | None = None, fetch=jdfetch.fetch) -> dict:
    today = today or datetime.now(UTC).date()
    jobs = jobs if jobs is not None else store.list_jobs()
    by_id = {j["id"]: j for j in jobs}
    changes: list[dict] = []

    # 2. Oracle label (computed first: the code rule below depends on the corrected label)
    label: dict[str, str] = {}
    for j in jobs:
        if "oraclecloud.com" in (j.get("url") or "") and j.get("ats") != "oracle" and detect_ats(j["url"]) == "oracle":
            label[j["id"]] = "oracle"
            changes.append({"kind": "oracle_ats", "id": j["id"], "company": j["company"], "title": j["title"], "set": {"ats": "oracle"},
                            "was": {"ats": j.get("ats")}})

    # 1. reason codes for legacy Manual jobs: only what the job itself proves
    unverified = []
    for j in jobs:
        if j.get("status") != "Manual" or _has_reason(j):
            continue
        ats = label.get(j["id"], j.get("ats"))
        if ats == "linkedin" and j.get("linkedin_managed"):
            detail = "LinkedIn Easy Apply needs the owner's own signed-in session; apply from the owner's Mac or by hand (saved resume attached)."
        elif ats in ACCOUNT_ATS and ats != "linkedin":
            detail = f"Account-based site ({ats}): the engine never creates accounts or logs in; apply by hand with the saved resume."
        else:
            unverified.append({"id": j["id"], "company": j["company"], "title": j["title"], "ats": ats, "url": (j.get("url") or "")[:90]})
            continue
        changes.append({"kind": "reason_code", "id": j["id"], "company": j["company"], "title": j["title"],
                        "set": {"last_code": fd.AUTH_REQUIRED, "hold": fd.hold_card(fd.AUTH_REQUIRED, detail)},
                        "was": {"last_code": None, "hold": None}, "basis": f"ats={ats}" + (", linkedin_managed" if ats == "linkedin" else "")})

    # 3. recovered descriptions (identity-verified), match recomputed, eligibility previewed
    recovered, rejected = [], []
    cl = client or jdfetch.client()
    blocked: set[str] = set()
    for j in sorted(jobs, key=lambda x: _age(x, today)):
        ats = label.get(j["id"], j.get("ats"))
        if j.get("status") != "Not applied" or j.get("has_jd") or ats not in jdfetch.FETCHERS or ats in blocked:
            continue
        if _age(j, today) > JD_WINDOW_DAYS or not title_relevant(j["title"]):
            continue
        try:
            got = fetch(cl, ats, j["url"], j["title"])
        except jdfetch.Blocked as e:
            blocked.add(ats); rejected.append({"id": j["id"], "company": j["company"], "why": f"{ats} stopped: {e}"}); continue
        except Exception as e:  # noqa: BLE001 - a network error leaves the job untouched
            rejected.append({"id": j["id"], "company": j["company"], "why": f"fetch error {type(e).__name__}"}); continue
        if not got:
            rejected.append({"id": j["id"], "company": j["company"], "why": "posting id not found at the public endpoint"}); continue
        text, ev = got
        if not ev["title_match"]:
            rejected.append({"id": j["id"], "company": j["company"], "why": f"title mismatch: stored '{ev['stored_title']}' vs found '{ev['found_title']}'"}); continue
        if len(text) < MIN_JD_CHARS:
            rejected.append({"id": j["id"], "company": j["company"], "why": f"description too short ({len(text)} chars)"}); continue
        e = check_eligibility(j["title"], text, "New Grad", j.get("sponsorship_hint", ""), j.get("company", ""))
        lg = check_legit(j.get("company", ""), j["title"], j["url"], text)
        reasons = list(e.reasons) + ([] if lg.ok else list(lg.reasons))
        pct, mine, missing = score_match(j["title"], text)
        ok = e.ok and lg.ok
        changes.append({"kind": "recovered_description", "id": j["id"], "company": j["company"], "title": j["title"],
                        "set": {"description": text, "has_jd": True, "match": pct, "matched": mine, "missing": missing,
                                "sponsorship": e.sponsorship, "cautions": e.cautions, "jd_source": ev,
                                "eligibility_preview": {"ok": ok, "reasons": reasons[:4], "match_at_least_65": pct >= 65}},
                        "was": {"has_jd": False, "match": j.get("match"), "description": j.get("description", "")}})
        recovered.append({"id": j["id"], "company": j["company"], "title": j["title"][:48], "ats": ats, "match": pct, "eligible": ok,
                          "reasons": reasons[:2], "age_days": _age(j, today)})
    return {"made_at": now_iso(), "changes": changes, "unverified_manual": unverified, "rejected_descriptions": rejected,
            "recovered": recovered, "code_sources": code_source_report(jobs),
            "summary": {k: sum(1 for c in changes if c["kind"] == k) for k in ("reason_code", "oracle_ats", "recovered_description")}}


def dump_backup(store, p: dict, folder: str | Path) -> Path:
    """Pre-image of every job the plan would touch (the full documents), written before any production write."""
    Path(folder).mkdir(parents=True, exist_ok=True)
    ids = sorted({c["id"] for c in p["changes"]})
    path = Path(folder) / f"repair-backup-{time.strftime('%Y%m%dT%H%M%S')}.json"
    path.write_text(json.dumps({"made_at": now_iso(), "jobs": {i: store.get_job(i) for i in ids}}, default=str, indent=1), encoding="utf-8")
    path.chmod(0o600)
    return path


def apply(store, p: dict, backup_path: str | Path, repair_id: str | None = None) -> dict:
    """Write the plan. A job whose document changed since the backup is skipped, never overwritten. Statuses are never touched."""
    repair_id = repair_id or time.strftime("repair-%Y%m%dT%H%M%S")
    pre = json.loads(Path(backup_path).read_text(encoding="utf-8"))["jobs"]
    done, skipped = [], []
    by_job: dict[str, list[dict]] = {}
    for c in p["changes"]:
        by_job.setdefault(c["id"], []).append(c)
    for jid, cs in by_job.items():
        live, before = store.get_job(jid), pre.get(jid)
        if live is None or before is None or live.get("updated_at") != before.get("updated_at") or live.get("status") != before.get("status"):
            skipped.append({"id": jid, "why": "job changed after the backup"}); continue
        fields: dict = {}
        for c in cs:
            fields.update(c["set"])
        log = list(live.get("repairs") or []) + [{"id": repair_id, "at": now_iso(), "kinds": [c["kind"] for c in cs]}]
        update_job(store, jid, repairs=log[-10:], **fields)
        for c in cs:
            store.add_event(jid, "data_repair", repair_id=repair_id, repair=c["kind"], company=c["company"], title=c["title"][:80],
                            fields=sorted(c["set"]), was={k: (str(v)[:80] if v is not None else None) for k, v in c["was"].items()},
                            backup=str(backup_path))
            done.append({"id": jid, "kind": c["kind"]})
    return {"repair_id": repair_id, "written": len(done), "skipped": skipped,
            "by_kind": {k: sum(1 for d in done if d["kind"] == k) for k in ("reason_code", "oracle_ats", "recovered_description")}}
