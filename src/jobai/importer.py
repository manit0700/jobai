"""Import the existing jobs.xlsx and applications.xlsx into the tracker (interns skipped)."""
from __future__ import annotations

import openpyxl

from .filters import score_match
from .sourcing import detect_ats
from .store import canonical_url, job_id_for, now_iso

STATUS_MAP = {"Resume Ready": "Resume Ready", "Applied": "Applied", "OA / Assessment": "OA / Assessment",
              "Phone Screen": "Phone Screen", "Interviewing": "Interviewing", "Offer": "Offer",
              "Rejected": "Rejected", "Position Closed": "Position Closed", "Ghosted": "Ghosted", "Withdrawn": "Withdrawn"}


def _link(cell) -> str:
    return (cell.hyperlink.target if cell.hyperlink else None) or (cell.value if isinstance(cell.value, str) and cell.value.startswith("http") else "")


def import_xlsx(store, jobs_path: str, apps_path: str | None = None) -> dict:
    n_jobs = n_apps = skipped = 0
    ws = openpyxl.load_workbook(jobs_path)["Jobs"]
    for row in ws.iter_rows(min_row=2):
        v = [c.value for c in row]
        if not v[3] or str(v[2]).lower().startswith("intern"):
            skipped += 1; continue
        url = _link(row[13])
        if not url:
            continue
        jid = job_id_for(url)
        if store.get_job(jid):
            continue
        pct, mine, missing = score_match(str(v[4]), " ".join(str(x or "") for x in (v[11], v[4])))
        store.put_job({"id": jid, "company": v[3], "title": v[4], "type": "New Grad", "location": v[7] or "",
                       "posted": str(v[8] or ""), "url": canonical_url(url), "apply_url": url, "source": f"imported:{v[14]}",
                       "ats": detect_ats(url), "category": v[5] or "", "description": "", "has_jd": False,
                       "match": int(v[1] or pct), "matched": mine, "missing": missing, "sponsorship": "silent",
                       "cautions": [], "status": "Not applied", "skip_reasons": [], "created_at": now_iso(), "updated_at": now_iso()})
        n_jobs += 1
    if apps_path:
        wa = openpyxl.load_workbook(apps_path)["Applications"]
        for row in wa.iter_rows(min_row=2):
            v = [c.value for c in row]
            if not v[2] or str(v[4]).lower().startswith("intern"):
                continue
            url = _link(row[6])
            if not url:
                continue
            jid = job_id_for(url)
            job = store.get_job(jid) or {"id": jid, "company": v[2], "title": v[3], "type": "New Grad", "location": v[5] or "",
                                          "posted": "", "url": canonical_url(url), "apply_url": url, "source": "imported",
                                          "ats": detect_ats(url), "category": "", "description": "", "has_jd": False,
                                          "match": 0, "matched": [], "missing": [], "sponsorship": "silent", "cautions": [],
                                          "skip_reasons": [], "created_at": now_iso()}
            job["status"] = STATUS_MAP.get(str(v[10]), job.get("status", "Not applied"))
            if v[1]:
                job["applied_at"] = f"{v[1]}T12:00:00+00:00"; job["mode"] = "manual"
            job["updated_at"] = now_iso()
            store.put_job(job); n_apps += 1
    return {"jobs_imported": n_jobs, "applications_imported": n_apps, "interns_skipped": skipped}
