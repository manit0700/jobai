"""Form preflight: a read-only look at each application page BEFORE any resume is tailored or any LLM call is spent.

It loads the page, waits a bounded time for the form, follows the apply link and reports one of
AUTOMATION_READY / AUTH_REQUIRED / HUMAN_VERIFICATION_REQUIRED / UNSUPPORTED_FORM / NEEDS_INSPECTION.
It fills nothing, uploads nothing and never clicks anything but a navigation link. It is a routing hint, never a
platform verdict: a site is not ranked down because of what preflight saw (see improve.site_score)."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from playwright.sync_api import sync_playwright

from . import formdiag as fd
from .ats import adapter_for
from .store import now_iso, update_job

READY_TTL_H = 12                                          # a READY verdict stays valid this long; forms rarely change faster
RECHECK_H = {fd.UNSUPPORTED_FORM: 24, fd.NEEDS_INSPECTION: 4}


def enabled() -> bool:
    return os.getenv("JOBAI_PREFLIGHT", "1") != "0"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(ts):
    try:
        return datetime.fromisoformat(ts) if ts else None
    except ValueError:
        return None


def deferred(job: dict, now: datetime | None = None) -> bool:
    """True while a job's last preflight said 'look again later': it is not attempted this run."""
    d = _parse(job.get("preflight_next_check"))
    return bool(d and d > (now or _now()))


def fresh_ready(job: dict, now: datetime | None = None) -> bool:
    pf = job.get("preflight") or {}
    at = _parse(pf.get("at"))
    return pf.get("class") == fd.AUTOMATION_READY and bool(at) and (now or _now()) - at < timedelta(hours=READY_TTL_H)


def check_page(page, url: str) -> dict:
    """Classify one application URL on an open page. Read-only."""
    from .applier import CLOSED_RX
    adapter = adapter_for(url)
    url = adapter.entry_url(url)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(1200)
        if CLOSED_RX.search(page.inner_text("body")[:2000]) and not page.locator('input[type="file"]').count():
            return {"class": fd.UNSUPPORTED_FORM, "code": fd.POSTING_CLOSED, "diag": {"url": fd.safe_url(url)}, "at": now_iso()}
        snap, path = adapter.extract(page)
    except Exception as e:  # noqa: BLE001 - a page that will not load is "look again", not a verdict on the site
        return {"class": fd.NEEDS_INSPECTION, "code": fd.ENGINE_ERROR, "diag": {"url": fd.safe_url(url), "error": type(e).__name__}, "at": now_iso()}
    r = adapter.detect_restriction(snap)                  # the adapter knows its own walls (Workday/iCIMS accounts, SmartRecruiters' DataDome)
    cls, code = (fd.AUTOMATION_READY, "") if r is None else (r.cls, r.code)
    return {"class": cls, "code": code, "diag": fd.diagnostics(snap, path), "at": now_iso()}


def check_many(jobs: list[dict], headless: bool = True) -> dict[str, dict]:
    """One browser, a fresh context per job. Jobs with a fresh READY verdict are not loaded again."""
    from .applier import new_context
    out: dict[str, dict] = {}
    todo = [j for j in jobs if not fresh_ready(j)]
    for j in jobs:
        if j not in todo:
            out[j["id"]] = j["preflight"]
    if not todo:
        return out
    with sync_playwright() as pw:
        exe = os.getenv("CHROMIUM_PATH") or None
        browser = pw.chromium.launch(headless=headless, **({"executable_path": exe} if exe else {}))
        try:
            for j in todo:
                url = j.get("apply_url") or j["url"]
                ctx = None
                try:
                    ctx, _ = new_context(browser, url)
                    out[j["id"]] = check_page(ctx.new_page(), url)
                except Exception as e:  # noqa: BLE001 - one job's context failing is "look again", never a stop for the rest
                    out[j["id"]] = {"class": fd.NEEDS_INSPECTION, "code": fd.ENGINE_ERROR, "diag": {"url": fd.safe_url(url), "error": type(e).__name__}, "at": now_iso()}
                finally:
                    if ctx is not None:
                        ctx.close()
        finally:
            browser.close()
    return out


def record(store, job: dict, res: dict) -> None:
    """Keep the verdict on the job. UNSUPPORTED / NEEDS_INSPECTION jobs wait before the next look."""
    wait = RECHECK_H.get(res["class"])
    update_job(store, job["id"], preflight=res,
               preflight_next_check=(_now() + timedelta(hours=wait)).isoformat(timespec="seconds") if wait else None)
    store.add_event(job["id"], "preflight", company=job.get("company"), title=job.get("title"), result=res["class"], code=res.get("code", ""),
                    fields=(res.get("diag") or {}).get("fields"), followed=(res.get("diag") or {}).get("followed"))
