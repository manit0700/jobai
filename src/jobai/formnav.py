"""Getting to the application form: read every frame, wait a bounded time for delayed rendering, follow the apply link,
step through multi-step forms. Read-only apart from clicking navigation links; shared by the applier and by preflight."""
from __future__ import annotations

import re
import time

from playwright.sync_api import Page

from . import formdiag as fd
from .formjs import CAPTCHA_VISIBLE_JS, ENTRY_JS, EXTRACT_JS, SNAP_JS

NOISE_FRAME = re.compile(r"recaptcha|doubleclick|demdex|bugherd|talentwidgets|captcha|googletagmanager|facebook|youtube|hotjar|intercom|"
                         r"drift\.com|zendesk|crisp\.chat|linkedin\.com|analytics|adservice", re.I)
def snapshot(page: Page) -> dict:
    """What the page shows right now, across the main document and every accessible iframe. Read-only."""
    frames, frame_urls = [], []
    for fr in page.frames:
        u = fr.url or ""
        if u == "about:blank" or u.startswith(("chrome-error:", "chrome:")):
            continue                                       # (about:srcdoc is a real embedded form, so it is kept)
        frame_urls.append(u)
        if fr is not page.main_frame and NOISE_FRAME.search(u):
            continue                                       # trackers, chat widgets and captcha widgets are not the application
        try:
            s = fr.evaluate(SNAP_JS)
        except Exception:  # noqa: BLE001 - a frame that is mid-navigation or cross-origin sealed: skip it
            continue
        s["_frame"], s["url"] = fr, u
        frames.append(s)
    best = max(frames, key=lambda s: (s["files"] * 3 + s["fields"], s["_frame"] is page.main_frame), default=None)
    try:
        captcha = bool(page.evaluate(CAPTCHA_VISIBLE_JS))
    except Exception:  # noqa: BLE001
        captcha = False
    return {"url": page.url, "frame_urls": frame_urls, "frame": (best or {}).get("_frame") or page.main_frame,
            "fields": (best or {}).get("fields", 0), "files": (best or {}).get("files", 0),
            "password": any(s["password"] for s in frames), "forms": sum(s["forms"] for s in frames), "captcha": captcha,
            "challenge_script": any(s.get("challenge_script") for s in frames),
            "text": " ".join(s["text"] for s in frames)[:4000]}


def wait_for_form(page: Page, timeout_ms: int = 6000, step_ms: int = 500) -> dict:
    """Poll until a form, a login wall or a challenge shows up, or the bounded wait ends. Never waits forever."""
    deadline = time.time() + timeout_ms / 1000
    snap = snapshot(page)
    while time.time() < deadline and fd.classify_snapshot(snap) not in (fd.AUTOMATION_READY, fd.AUTH_REQUIRED_PF, fd.HUMAN_VERIFICATION_REQUIRED):
        page.wait_for_timeout(step_ms)
        snap = snapshot(page)
    return snap


def find_apply_entry(page: Page) -> dict | None:
    """The apply link on the page, else in an embedded frame (iCIMS draws the whole posting, its apply button included, inside
    icims_content_iframe). A frame entry carries `_frame` so the click happens where the link is."""
    try:
        found = page.evaluate(ENTRY_JS, [fd.APPLY_ENTRY.pattern, fd.NOT_ENTRY.pattern])
    except Exception:  # noqa: BLE001
        found = None
    if found:
        return found
    for fr in page.frames:
        if fr is page.main_frame or NOISE_FRAME.search(fr.url or "") or not (fr.url or "").startswith("http"):
            continue
        try:
            found = fr.evaluate(ENTRY_JS, [fd.APPLY_ENTRY.pattern, fd.NOT_ENTRY.pattern])
        except Exception:  # noqa: BLE001 - a cross-origin or navigating frame
            continue
        if found:
            return {**found, "_frame": fr}
    return None


def _follow_entry(page: Page, entry: dict) -> bool:
    """Go where the apply link goes, on THIS page (a popup is folded back in so the rest of the engine keeps one page)."""
    href = entry.get("href") or ""
    try:
        if href.startswith("http"):
            page.goto(href, wait_until="domcontentloaded", timeout=45000)
        else:
            before = len(page.context.pages)
            (entry.get("_frame") or page).locator("[data-jobai-entry]").first.click(timeout=5000)
            page.wait_for_timeout(1200)
            if len(page.context.pages) > before:
                popup = page.context.pages[-1]
                try:
                    popup.wait_for_load_state("domcontentloaded", timeout=15000)
                    target = popup.url
                finally:
                    popup.close()
                if target and not target.startswith("about:"):
                    page.goto(target, wait_until="domcontentloaded", timeout=45000)
        return True
    except Exception:  # noqa: BLE001 - an apply link that cannot be followed is diagnosed, not fatal
        return False


def open_application(page: Page, max_hops: int = 3) -> tuple[dict, list[str]]:
    """Reach the application form: wait for delayed rendering, then follow the apply link (up to max_hops times,
    never the same URL twice). Stops at a login wall or a challenge; those are reported, never bypassed."""
    path: list[str] = []
    seen = {page.url}
    snap = wait_for_form(page, 3000)
    for _ in range(max_hops):
        cls = fd.classify_snapshot(snap)
        weak = cls == fd.AUTOMATION_READY and snap["fields"] < 3 and not snap["password"]      # one hidden input is not a form
        if cls in (fd.AUTH_REQUIRED_PF, fd.HUMAN_VERIFICATION_REQUIRED) or (cls == fd.AUTOMATION_READY and not weak):
            break
        entry = find_apply_entry(page)
        if weak and not entry:
            break                                           # nothing else to follow: take the page as it is
        if not entry or (entry.get("href") and entry["href"] in seen):
            snap["entry"] = bool(entry)
            break
        path.append(entry["text"])
        seen.add(entry.get("href") or "")
        if not _follow_entry(page, entry):
            snap["entry"] = True
            break
        snap = wait_for_form(page, 8000)
    snap["entry_followed"] = bool(path)
    return snap, path


def next_button(scope):
    """A 'Next / Continue' control, only when no real submit control is on the step."""
    try:
        labels = scope.evaluate("""() => [...document.querySelectorAll('button, [role="button"], input[type="submit"], input[type="button"]')]
            .filter(e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0 && !e.disabled; })
            .map(e => (e.innerText || e.value || e.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim())""")
    except Exception:  # noqa: BLE001
        return None
    if any(fd.FINAL_BUTTON.search(t) and not fd.NEXT_BUTTON.match(t) for t in labels):
        return None
    for t in labels:
        if fd.NEXT_BUTTON.match(t):
            return scope.get_by_role("button", name=re.compile(rf"^\s*{re.escape(t)}\s*$", re.I)).first
    return None


def _signature(scope) -> str:
    try:
        return "|".join(f"{f['type']}:{f['label']}" for f in scope.evaluate(EXTRACT_JS))
    except Exception:  # noqa: BLE001
        return ""
