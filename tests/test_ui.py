"""Browser tests of the JobAI interface against a real running dashboard with seeded synthetic data: every page renders from real endpoints, the status shown is the backend's, Resume and
Pause are confirmed and read back, keyboard and dialog behaviour, light and dark contrast, three screen sizes, reduced motion, and no markup injection from stored text."""
import importlib
import json
import os
import threading
import time
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from jobai import budget

SHOTS = os.environ.get("JOBAI_UI_SHOTS")
PAGES = ["overview", "action", "opportunities", "pipeline", "resume", "learning", "applications", "exclusions", "limits", "mail",
         "accounts", "answers", "recruiters", "notifications", "activity", "settings"]
PENDING = ("/api/analytics/summary", "/api/mail/health", "/api/mail/events")    # contract endpoints (mail_api, analytics_api) not wired into app.py yet
XSS = '<img src=x onerror="window.__x=1">'


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    import uvicorn
    tmp = tmp_path_factory.mktemp("ui")
    keys = ("JOBAI_SQLITE", "DASHBOARD_PASSWORD", "SESSION_SECRET")
    saved = {k: os.environ.get(k) for k in keys}                          # restored at teardown so later test files see a clean environment
    os.environ.update(JOBAI_SQLITE=str(tmp / "ui.sqlite"), DASHBOARD_PASSWORD="pw", SESSION_SECRET="s3cret")
    import jobai.dashboard.app as app_mod
    app_mod = importlib.reload(app_mod)
    st = app_mod.store
    for i in range(3):
        st.put_job({"id": f"a{i}", "company": f"Acme{i}", "title": "Backend Engineer", "status": "Applied", "ats": "greenhouse", "match": 85 + i, "applied_at": "2026-11-10T12:00:00+00:00",
                    "confirmation": {"kind": "page"}, "url": "https://x.example/a", "has_jd": True})
    st.put_job({"id": "i1", "company": "Beta", "title": "SWE", "status": "Phone Screen", "ats": "lever", "match": 90, "applied_at": "2026-11-05T12:00:00+00:00", "confirmation": {"kind": "email"}})
    st.put_job({"id": "n1", "company": "Gamma", "title": "AI Engineer " + XSS, "status": "Not applied", "ats": "ashby", "match": 88, "has_jd": True, "url": "https://x.example/n", "sponsorship": "unknown"})
    st.put_job({"id": "h1", "company": "Delta", "title": "SWE", "status": "Held", "ats": "workday", "unanswered": ["Are you legally eligible to work in the United States?"],
                "description": "Contact: Jane Doe, Senior Technical Recruiter (jane.doe@example.com)", "url": "https://delta.com/careers/1"})
    st.add_event(None, "apply_run", ok=True)
    cfgs = uvicorn.Config(app_mod.app, host="127.0.0.1", port=0, log_level="error")
    srv = uvicorn.Server(cfgs)
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    port = srv.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}", app_mod
    srv.should_exit = True
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        yield b
        b.close()


def _pending_404(m) -> bool:
    """The browser logs a 404 from a contract endpoint this app.py does not serve yet; the page shows it as unavailable (tests/test_ui_wave_e.py)."""
    url = (m.location or {}).get("url", "").split("?")[0]
    return "status of 404" in m.text and url.endswith(PENDING)


def login(ctx, base):
    pg = ctx.new_page()
    errors = []
    pg.on("console", lambda m: errors.append(m.text) if m.type == "error" and not _pending_404(m) else None)
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.goto(base + "/login")
    pg.fill("input[name=password]", "pw")
    pg.click("form button")
    pg.goto(base + "/app")
    pg.wait_for_selector("#main h1, #main .error, #main .status")
    return pg, errors


@pytest.fixture
def page(server, browser):
    base, _ = server
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    pg, errors = login(ctx, base)
    pg.errors = errors
    yield pg
    ctx.close()


def go(pg, key):
    pg.evaluate(f"location.hash='#{key}'")
    pg.wait_for_function("!document.querySelector('#main .loading')")
    pg.wait_for_timeout(120)


def test_the_page_requires_login(server, browser):
    base, _ = server
    ctx = browser.new_context()
    pg = ctx.new_page()
    pg.goto(base + "/app")
    assert "/login" in pg.url
    ctx.close()


@pytest.mark.parametrize("key", PAGES)
def test_every_page_renders_from_real_endpoints_without_errors(page, key):
    go(page, key)
    assert page.locator("#main .error").count() == 0, page.locator("#main").inner_text()[:200]
    assert page.locator("#main h1").count() >= 1 and page.locator("h1").count() == 1
    assert page.title().startswith("JobAI")
    assert not page.errors, page.errors


def test_navigation_lists_every_page_and_marks_the_current_one(page):
    assert page.locator("nav.side a").count() == len(PAGES)
    go(page, "accounts")
    assert page.locator('nav.side a[aria-current="page"]').inner_text().startswith("Accounts")


def test_overview_numbers_match_the_backend_and_say_where_they_come_from(page, server):
    base, _ = server
    go(page, "overview")
    text = page.locator("#main").inner_text()
    api = page.evaluate("fetch('/api/summary').then(r=>r.json())")
    st = page.evaluate("fetch('/api/status').then(r=>r.json())")
    an = page.evaluate("fetch('/api/analytics/summary').then(r=>r.status===200?r.json():null)")
    sub = page.locator(".card", has=page.locator(".cap", has_text="Submitted")).first.inner_text()
    conf = page.locator(".card", has=page.locator(".cap", has_text="Confirmed by receipt")).inner_text()
    if an:                                                                                          # receipt-backed count from the analytics funnel
        assert str(an["funnel"]["submitted"]) in sub and "funnel.submitted" in sub and str(an["funnel"]["confirmed"]) in conf
    else:                                                                                           # everything submitted, labelled as such; no receipt count is made up
        assert str(api["funnel"]["applied"]) in sub and "/api/summary → funnel.applied" in sub and "unavailable" in conf
    assert "Confirmed submissions" not in text
    pend = page.locator(".card", has_text="Pending actions").locator(".big").inner_text()
    assert pend == str(len(st["actions"]))
    assert "Source:" in text and "demo" not in text.lower()


def test_the_status_chip_and_panel_show_the_backend_state_with_reasons_and_verification_time(page):
    chip = page.locator("#chip").inner_text()
    st = page.evaluate("fetch('/api/status').then(r=>r.json())")
    names = {"ACTIVE": "Active", "PAUSED": "Paused", "DEGRADED": "Degraded", "ACTION_REQUIRED": "Action required"}
    assert names[st["status"]] in chip and "verified" in chip
    assert page.locator(".status[data-s]").get_attribute("data-s") == st["status"]
    assert page.locator(".status li").count() == len(st["reasons"]) and "(" in page.locator(".status li").first.inner_text()


def current(server):
    return server[1].store.get_setting("paused", False)


def test_pause_asks_for_confirmation_and_changes_the_backend_then_shows_what_it_read_back(page, server):
    base, m = server
    m.store.set_setting("paused", False)
    page.reload(); page.wait_for_selector("#toggle")
    page.click("#toggle")
    assert page.locator("dialog[open]").count() == 1 and "No new submission will start" in page.locator("#dlg-b").inner_text()
    page.press("body", "Escape")
    assert page.locator("dialog[open]").count() == 0 and current(server) is False                       # cancelled: nothing changed
    page.click("#toggle"); page.click("#dlg-ok")
    page.wait_for_function("document.querySelector('#toast').innerText.includes('Confirmed from the backend')")
    assert current(server) is True and "Paused" in page.locator("#chip").inner_text() and page.locator("#toggle").inner_text() == "Resume automation"
    assert m.store.get_setting("run_state")["mode"] == "PAUSED"


def test_resume_is_confirmed_and_the_ui_never_shows_active_just_because_it_was_clicked(page, server):
    base, m = server
    m.store.set_setting("paused", True)
    page.reload(); page.wait_for_selector("#toggle")
    page.click("#toggle"); page.click("#dlg-ok")
    page.wait_for_function("document.querySelector('#toast').innerText.includes('Confirmed from the backend')")
    s = page.evaluate("fetch('/api/status').then(r=>r.json())")
    assert current(server) is False and s["mode"] == "ACTIVE" and s["status"] in ("ACTIVE", "ACTION_REQUIRED", "DEGRADED") and "Paused" not in page.locator("#chip").inner_text()
    budget.stop_from_gcp_budget_alert(m.store)                                                            # something else pauses it; a click on Resume must not show Active
    page.reload(); page.wait_for_selector("#toggle")
    assert "Paused" in page.locator("#chip").inner_text()
    page.click("#toggle"); page.click("#dlg-ok")
    page.wait_for_function("document.querySelector('#toast').innerText.includes('Not changed')")
    assert "Paused" in page.locator("#chip").inner_text() and "budget stop" in page.locator("#toast").inner_text()
    m.store.set_setting("budget", {"llm": 0.0, "infra": 0.0, "fixed": 0.0, "calls": 0, "stopped": False})
    m.store.set_setting("paused", True)


def test_stored_text_is_shown_as_text_and_never_runs(page):
    go(page, "opportunities")
    assert "AI Engineer" in page.locator("#main").inner_text() and "<img" in page.locator("#main").inner_text()
    assert page.evaluate("window.__x") is None and page.locator("#main img").count() == 0


def test_the_applications_page_shows_the_held_job_with_why_it_is_blocked_from_the_real_readiness_endpoint(page):
    go(page, "applications")
    held = page.locator("#main .card", has=page.locator("h3", has_text="Held")).inner_text()
    rd = page.evaluate("fetch('/api/jobs/h1/readiness').then(r=>r.json())")
    assert "Delta" in held and rd["blocking"] and all(b["code"] in held for b in rd["blocking"])
    assert "UNANSWERED" in held and "1 required question(s) without an answer" in held
    t = page.locator("#main").inner_text()
    assert "Acme0" in t and "Gamma" not in page.locator("#main .card", has=page.locator("h3", has_text="All applications")).inner_text()   # Not applied is not an application


def test_an_exclusion_added_and_removed_from_the_page_is_read_back_from_storage(page, server):
    from jobai import exclusions as excl
    st = server[1].store
    go(page, "exclusions")
    page.select_option("#ex-k", "company"); page.fill("#ex-v", "Omega Example"); page.click("form.card button[type=submit]")
    page.wait_for_function("document.querySelector('#toast').innerText.includes('Read back')")
    assert excl.key("company", "Omega Example") in excl.keys(st, "company")
    page.wait_for_selector('button[aria-label="Remove company Omega Example"]')
    assert "dashboard" in page.locator("tr", has_text="Omega Example").inner_text()                  # who added it
    page.click('button[aria-label="Remove company Omega Example"]'); page.click("#dlg-ok")
    page.wait_for_function("document.querySelector('#toast').innerText.includes('Removed')")
    assert excl.key("company", "Omega Example") not in excl.keys(st, "company")
    assert "Omega Example" in page.locator("#main .card", has=page.locator("h3", has_text="Removed by you")).inner_text()


def test_limits_and_lease_use_real_endpoints_and_say_unavailable_where_one_is_missing(page):
    go(page, "limits")
    t = page.locator("#main").inner_text()
    pl = page.evaluate("fetch('/api/pilot').then(r=>r.json())")
    assert "Room today" in t and str(pl["daily_room"]) in t and "run_state" in t
    missing = page.evaluate("fetch('/api/analytics/summary').then(r=>r.status)") == 404
    assert ("unavailable" in t and "/api/summary → flags" in t) if missing else "/api/analytics/summary → limits" in t


def test_the_pipeline_switches_between_table_and_kanban(page):
    go(page, "pipeline")
    assert page.locator("table.tbl").count() == 1
    page.click("button:has-text('Show kanban')"); page.wait_for_selector(".kanban")
    assert page.locator(".kanban .col").count() >= 2 and "Acme0" in page.locator(".kanban").inner_text()


def test_the_accounts_page_never_asks_for_or_shows_a_password(page):
    go(page, "accounts")
    assert page.locator("input[type=password]").count() == 0
    t = page.locator("#main").inner_text()
    assert "account-credential" in t and "never entered or shown here" in t.replace("Passwords are never entered or shown here", "never entered or shown here")


def test_the_immigration_page_lists_the_waiting_question_and_requires_confirmation_to_approve(page, server):
    go(page, "answers")
    assert "legally eligible to work" in page.locator("#main").inner_text()
    btn = page.locator("button:has-text('Approve')").first
    btn.click()
    assert "exact wording" in page.locator("#dlg-t").inner_text()
    page.click("dialog button[value=cancel]")
    assert server[1].store.get_setting("immigration_policies") in (None, {})


def test_unavailable_and_pending_data_is_labelled_not_invented(page):
    go(page, "resume")
    assert "pending" in page.locator("#main").inner_text()
    go(page, "settings")
    assert "external webhook is off until you approve it" in page.locator("#main").inner_text()       # an unconnected channel is stated, not hidden
    go(page, "notifications")
    t = page.locator("#main").inner_text()
    assert "External webhook" in t and "off" in t and "counts and category names only" in t


# --- keyboard and accessibility -----------------------------------------------------------------------------------------------------------------------
def test_keyboard_reaches_the_skip_link_first_then_navigation_and_focus_is_visible(page):
    page.reload(); page.wait_for_selector("#main")
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.className") == "skip"
    page.keyboard.press("Enter")
    assert page.evaluate("location.hash") in ("#main", "#overview", "")
    page.focus("nav.side a")
    outline = page.evaluate("getComputedStyle(document.activeElement).outlineWidth")
    assert float(outline.replace("px", "")) >= 3


def test_landmarks_names_labels_and_language_are_present(page):
    for key in PAGES:
        go(page, key)
        bad = page.evaluate("""() => {
          const out = [];
          document.querySelectorAll('button').forEach(b => { if (!(b.innerText||'').trim() && !b.getAttribute('aria-label')) out.push('button without name'); });
          document.querySelectorAll('input,select').forEach(i => { if (i.type!=='hidden' && !i.id && !i.getAttribute('aria-label')) out.push('input without label'); else if (i.id && !document.querySelector('label[for="'+i.id+'"]') && !i.getAttribute('aria-label') && !i.closest('label')) out.push('input '+i.id+' without label'); });
          document.querySelectorAll('table').forEach(t => { if (!t.querySelector('th[scope=col]')) out.push('table without headers'); });
          if (!document.querySelector('main') || !document.querySelector('nav[aria-label]') || !document.querySelector('header[role=banner]')) out.push('landmark missing');
          if (document.documentElement.lang !== 'en') out.push('lang');
          return out; }""")
        assert not bad, (key, bad)
    assert page.locator("[aria-live]").count() >= 2 and page.locator("dialog[aria-labelledby]").count() == 1


CONTRAST_JS = """() => {
  const lum = c => { const [r,g,b] = c.match(/\\d+(\\.\\d+)?/g).slice(0,3).map(Number).map(v => { v/=255; return v<=0.03928 ? v/12.92 : Math.pow((v+0.055)/1.055, 2.4); }); return 0.2126*r+0.7152*g+0.0722*b; };
  const ratio = (a,b) => { const [x,y] = [lum(a),lum(b)].sort((p,q)=>q-p); return (x+0.05)/(y+0.05); };
  const pairs = []; const add = (name, fg, bg) => pairs.push([name, ratio(fg,bg)]);
  const s = getComputedStyle(document.body); const root = getComputedStyle(document.documentElement);
  const v = n => root.getPropertyValue(n).trim();
  const probe = (cls) => { const e = document.createElement('span'); e.className = cls; document.body.append(e); const c = getComputedStyle(e); const r = [c.color, c.backgroundColor]; e.remove(); return r; };
  add('body text', s.color, s.backgroundColor);
  const card = document.createElement('div'); card.className='card'; const cap = document.createElement('div'); cap.className='cap'; card.append(cap); document.body.append(card);
  add('muted on surface', getComputedStyle(cap).color, getComputedStyle(card).backgroundColor); card.remove();
  for (const k of ['badge ok','badge warn','badge bad','badge info','badge']) { const [fg,bg] = probe(k); add(k, fg, bg); }
  const b = document.createElement('button'); b.className='btn primary'; document.body.append(b); add('primary button', getComputedStyle(b).color, getComputedStyle(b).backgroundColor); b.remove();
  return pairs; }"""


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_text_and_badge_contrast_meets_wcag_aa_in_light_and_dark(server, browser, scheme):
    ctx = browser.new_context(color_scheme=scheme)
    pg, _ = login(ctx, server[0])
    for name, ratio in pg.evaluate(CONTRAST_JS):
        assert ratio >= 4.5, (scheme, name, round(ratio, 2))
    assert pg.evaluate("getComputedStyle(document.body).backgroundColor") != "rgba(0, 0, 0, 0)"
    ctx.close()


def test_the_theme_toggle_switches_and_remembers(page):
    before = page.evaluate("getComputedStyle(document.body).backgroundColor")
    page.click("#theme")
    after = page.evaluate("getComputedStyle(document.body).backgroundColor")
    assert before != after and page.evaluate("document.documentElement.dataset.theme") in ("dark", "light")
    page.reload(); page.wait_for_selector("#main")
    assert page.evaluate("document.documentElement.dataset.theme") in ("dark", "light")


def test_reduced_motion_removes_transitions(server, browser):
    ctx = browser.new_context(reduced_motion="reduce")
    pg, _ = login(ctx, server[0])
    assert pg.evaluate("getComputedStyle(document.querySelector('.btn')).transitionDuration") in ("0s", "0.000001s", "1e-06s")
    ctx.close()


# --- responsive -------------------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name,w,h", [("mobile", 375, 812), ("tablet", 768, 1024), ("desktop", 1440, 900)])
def test_no_page_scrolls_sideways_at_mobile_tablet_and_desktop_widths(server, browser, name, w, h):
    ctx = browser.new_context(viewport={"width": w, "height": h})
    pg, errors = login(ctx, server[0])
    for key in PAGES:
        go(pg, key)
        over = pg.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        assert over <= 1, (name, key, over)
        if SHOTS and key in ("overview", "action", "pipeline", "accounts", "answers"):
            Path(SHOTS).mkdir(parents=True, exist_ok=True)
            pg.screenshot(path=str(Path(SHOTS) / f"{name}-{key}.png"), full_page=True)
    assert not errors, errors
    ctx.close()


def test_touch_targets_on_mobile_are_at_least_44px(server, browser):
    ctx = browser.new_context(viewport={"width": 375, "height": 812})
    pg, _ = login(ctx, server[0])
    small = pg.evaluate("[...document.querySelectorAll('button, nav.side a')].map(e => e.getBoundingClientRect()).filter(r => r.width > 0 && r.height > 0 && r.height < 43.5).length")
    assert small == 0
    ctx.close()


# --- performance -----------------------------------------------------------------------------------------------------------------------------------
def test_the_page_is_one_small_file_with_no_third_party_requests_and_loads_quickly(server, browser):
    base, _ = server
    ctx = browser.new_context()
    pg = ctx.new_page()
    reqs = []
    pg.on("request", lambda r: reqs.append(r.url))
    pg.goto(base + "/login"); pg.fill("input[name=password]", "pw"); pg.click("form button")
    reqs.clear()
    t0 = time.time()
    pg.goto(base + "/app"); pg.wait_for_selector("#main h1")
    elapsed = time.time() - t0
    html = pg.evaluate("fetch('/app').then(r=>r.text())")
    assert len(html.encode()) < 60_000 and all(u.startswith(base) for u in reqs) and elapsed < 3
    assert not [u for u in reqs if u.endswith((".js", ".css")) and u != base + "/app"]
    ctx.close()


@pytest.mark.skipif(not SHOTS, reason="set JOBAI_UI_SHOTS=<folder> to save screenshots")
def test_save_dark_mode_screenshots(server, browser):
    for name, w, h in (("desktop", 1440, 900), ("mobile", 375, 812)):
        ctx = browser.new_context(viewport={"width": w, "height": h}, color_scheme="dark")
        pg, _ = login(ctx, server[0])
        for key in ("overview", "action", "answers"):
            go(pg, key)
            Path(SHOTS).mkdir(parents=True, exist_ok=True)
            pg.screenshot(path=str(Path(SHOTS) / f"dark-{name}-{key}.png"), full_page=True)
        ctx.close()
