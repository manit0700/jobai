"""Applicant truth check: is the verified evidence actually available, and do the places that hold facts about the applicant agree with each other? Read-only; it changes nothing.

Facts live in several places (the education ledger and resume facts under `ref/`, the profile literals in answers.py, the eligibility facts, and the versioned immigration profile). Two failure
modes matter: the evidence files are not present where the code runs (the evidence layer then sees nothing and escalates or errors), and two sources disagree."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from . import evidence_store

REF = Path(__file__).resolve().parents[2] / "ref"
REQUIRED = ("profile_ledger.json", "resume_facts.json")


def ledger_status(ref: Path | None = None) -> dict:
    ref = ref or evidence_store.ref_dir()
    missing = [n for n in REQUIRED if not (ref / n).is_file()]
    ledger = {}
    try:
        ledger = json.loads((ref / "profile_ledger.json").read_text(encoding="utf-8")) if (ref / "profile_ledger.json").is_file() else {}
    except (OSError, ValueError):
        missing.append("profile_ledger.json (unreadable)")
    return {"ref_dir": str(ref), "available": not missing and bool(ledger), "missing": missing, "has_education": bool((ledger.get("education") or {}).get("in_progress")), "keys": sorted(ledger)[:20]}


def check(cfg=None, store=None, ref: Path | None = None, today: date | None = None) -> dict:
    """{'available', 'conflicts': [...], 'unknown': [...], 'notes': [...]}. A conflict is two sources stating different values for one fact."""
    from . import answers, eligibility, immigration
    today = today or date.today()
    ls = ledger_status(ref)
    p = answers.build_profile(cfg) if cfg is not None else {}
    prof = immigration.load_profile(store) if store is not None else immigration.default_profile()
    f = prof["facts"]
    conflicts, unknown = [], [k for k, v in f.items() if v["status"] == immigration.UNKNOWN]
    if p:
        if str(p.get("authorized_to_work_us")).lower() == "no":
            a = immigration.authorized_on(f, today, today)
            if a["state"] == "yes":
                conflicts.append("the answer profile says not authorized to work, but the immigration profile records approved authorization covering today")
        if p.get("requires_sponsorship") == "Yes" and f["sponsorship_needed_future"]["value"] is False:
            conflicts.append("the answer profile says sponsorship is required, the immigration profile says it is not")
        if p.get("requires_sponsorship") == "No" and f["sponsorship_needed_future"]["value"] is True:
            conflicts.append("the answer profile says sponsorship is not required, the immigration profile says it is")
        if p.get("us_citizen") == "Yes" and "United States" not in (f["citizenship_countries"]["value"] or []):
            conflicts.append("the answer profile says U.S. citizen, the immigration profile does not")
        if str(p.get("citizenship_country", "")).lower() != str((f["citizenship_countries"]["value"] or [""])[0]).lower():
            conflicts.append("citizenship country differs between the answer profile and the immigration profile")
        gy = str(p.get("grad_year", ""))
        eg = str(f["expected_graduation"]["value"] or "")
        if gy and eg and not eg.startswith(gy):
            conflicts.append(f"graduation year differs: answer profile {gy}, immigration profile {eg}")
    if str(eligibility.EMPLOYMENT_FACTS["citizenship"]).lower() != str((f["citizenship_countries"]["value"] or [""])[0]).lower():
        conflicts.append("citizenship differs between eligibility.py and the immigration profile")
    conflicts += [f"immigration profile: {c}" for c in immigration.conflicts(f, today)]
    notes = [] if ls["available"] else ["the applicant evidence files are not available where this code runs: the evidence layer will see an empty ledger and escalate every factual question"]
    return {"available": ls["available"], "ledger": ls, "conflicts": conflicts, "unknown": unknown, "notes": notes, "profile_version": prof["version"]}
