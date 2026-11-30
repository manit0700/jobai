"""Reprocess held applications after an engine fix: preflight, fill, QA verdict. NEVER submits.

Each job is looked at again with the current engine (apply link following, frames, multi-step, answer ladder). Anything that
now fills cleanly is parked as READY_FOR_REVIEW (filled and QA-checked, waiting for the owner's Approve); anything that still
needs a human stays held with the exact reason. Jobs that are already applied or duplicates are skipped untouched."""
from __future__ import annotations

from pathlib import Path

from . import apply_url, blobs, dedupe, formdiag as fd, preflight
from .answers import build_profile, owner_profile
from .applier import apply_batch
from .config import Config
from .llm_assist import make_assist
from .pipeline import _route_preflight, make_qa, say
from .resume import tailor
from .store import SUBMITTED_STATUSES, now_iso, set_status, update_job


def run(store, cfg: Config, ids: list[str]) -> dict:
    out = {"jobs": len(ids), "skipped": [], "recognised": 0, "auth_required": 0, "human_verification": 0, "needs_inspection": 0,
           "needs_answer": 0, "filled_ok": 0, "qa_pass": 0, "qa_not_pass": 0, "submitted": 0, "details": []}
    todo = []
    for i in ids:
        j = store.get_job(i)
        if not j or j.get("status") in SUBMITTED_STATUSES or dedupe.find_duplicate(store, j):
            out["skipped"].append(i); continue
        todo.append({**j, "preflight": None})                       # a fresh look, never a cached verdict
    todo = apply_url.upgrade(store, todo, say)               # verified Greenhouse form instead of a blocked company page
    pf = preflight.check_many(todo)
    prof = owner_profile(store, cfg)
    items, meta = [], {}
    for j in todo:
        res = pf[j["id"]]
        row = {"id": j["id"], "company": j["company"], "title": j["title"], "preflight": res["class"], "code": res.get("code", "")}
        out["details"].append(row)
        if not _route_preflight(store, cfg, j, res):
            key = {fd.AUTH_REQUIRED_PF: "auth_required", fd.HUMAN_VERIFICATION_REQUIRED: "human_verification"}.get(res["class"], "needs_inspection")
            out[key] += 1
            continue
        out["recognised"] += 1
        try:
            r = tailor(j, cfg)
        except Exception as e:  # noqa: BLE001 - one job whose resume will not build must never abort the rest of the batch
            row["note"] = f"resume build failed ({type(e).__name__})"; out.setdefault("resume_errors", 0); out["resume_errors"] += 1
            continue
        if not r["ok"]:
            row["note"] = "resume did not pass the ATS check"; continue
        update_job(store, j["id"], resume_pdf=r["pdf"], resume_tex=r["tex"], resume_version=r.get("version"), resume_key=blobs.publish(cfg, r["pdf"], f"resumes/{j['id']}/{Path(r['pdf']).name}"))
        items.append({"url": j["apply_url"] or j["url"], "resume": r["pdf"], "cover": None, "qa_fn": make_qa(store, j, prof, r), "id": j["id"],
                      "shot": str(Path(cfg.data_dir) / "shots" / f"{j['id']}.png"), "assist": make_assist(store, cfg, j),
                      "extra": {"_job_id": j["id"], "_job_title": j["title"], "_company": j["company"], "_location": j.get("location", ""), "_job_description": (j.get("description") or "")[:8000]}})
        meta[j["id"]] = (j, row)
    for it, res in apply_batch(items, prof, submit=False):           # submit=False: structurally cannot click Submit
        j, row = meta[it["id"]]
        code = res.code
        row.update(outcome=res.outcome, code=code, filled=res.filled, missing=[fd.redact(m)[:120] for m in res.missing])
        if res.outcome == "dry_run_ok":
            out["filled_ok"] += 1
            v = (res.diag or {}).get("qa_verdict")
            row["qa"] = v
            out["qa_pass" if v == "PASS" else "qa_not_pass"] += 1
            code = fd.READY_FOR_REVIEW if v == "PASS" else fd.QA_BLOCKED
        elif code == fd.MISSING_REQUIRED_ANSWER:
            out["needs_answer"] += 1
        else:
            out["needs_inspection"] += 1
        hold = fd.hold_card(code, res.reason, res.missing)
        update_job(store, j["id"], last_reason=res.reason, last_result=res.outcome, last_code=code, hold=hold, diag=res.diag, unanswered=res.unanswered,
                   qa=res.qa[:90], reprocessed_at=now_iso(), screenshot=res.screenshot)
        say(store, "Recovery agent", j, f"Reprocessed {j['company']}: {res.outcome.replace('_', ' ')} [{code}]"
            + (f", QA {row['qa']}" if row.get("qa") else "") + (f", waiting for {len(res.missing)} answer(s)" if res.missing else "") + ". Nothing was submitted.")
    store.add_event(None, "agent", agent="Recovery agent", text=f"Reprocessed {out['jobs']} held applications: {out['recognised']} forms recognised, "
                    f"{out['auth_required'] + out['human_verification']} need a human at the door, {out['needs_answer']} need an answer, "
                    f"{out['qa_pass']} passed QA, 0 submitted.")
    return out
