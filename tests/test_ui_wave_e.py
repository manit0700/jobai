"""Browser tests of the owner panels in app.html (Applications & Approvals, Exclusions, Limits & Run Lease, Gmail & Replies) against a stubbed backend.

The page is served on a fake origin by Playwright routing, with fake JSON for each endpoint, so every panel can be checked against the API contracts
(including the E2/E3 endpoints that are not wired into app.py yet): what it shows, what it sends, that a missing endpoint (404) or a failing one is
shown as "unavailable" with no number filled in, and that stored text from every new field is shown as text and never runs. Fictional data only."""
import copy
import json
import re
from pathlib import Path
from urllib.parse import urlparse

import pytest
from playwright.sync_api import sync_playwright

BASE = "http://jobai.test"
APP = (Path(__file__).resolve().parents[1] / "src" / "jobai" / "dashboard" / "app.html").read_text(encoding="utf-8")
XSS = '<img src=x onerror="window.__x=1">'
NEW = ["applications", "exclusions", "limits", "mail"]
PENDING = ("/api/analytics/summary", "/api/mail/health", "/api/mail/events")      # E2/E3 contract endpoints
T = "2026-11-25T14:30:00+00:00"

LEASE = {"holder": "exec-" + XSS, "tasks": ["0", "1"], "renewed_at": "2026-11-26T10:00:00+00:00", "expires_at": "2026-11-26T11:30:00+00:00", "expired": False}
RUN_STATE = {"mode": "ACTIVE", "paused": False, "since": None, "by": None, "in_flight": 1, "budget_stopped": False, "drift": False, "lease": LEASE}


def backend() -> dict:
    """Default fake responses, path -> JSON body (a (status, body) tuple sets the status; None means 404)."""
    jobs = [
        {"id": "r1", "company": "Acme Example " + XSS, "title": "Backend Engineer", "status": "Ready to Submit", "ats": "greenhouse", "approved": False, "hold": None},
        {"id": "h1", "company": "Beta Example", "title": "Platform Engineer", "status": "Held", "ats": "lever", "approved": False,
         "hold": {"code": "POSSIBLE_REPOST", "title": "Possible repost " + XSS}},
        {"id": "a1", "company": "Delta Example", "title": "SWE", "status": "Applied", "ats": "ashby", "applied_at": T, "approved": True},
        {"id": "n1", "company": "Not Shown Example", "title": "SWE", "status": "Not applied", "ats": "ashby"},
    ]
    return {
        "/api/status": {"status": "ACTIVE", "mode": "ACTIVE", "reasons": [{"text": "running normally", "source": "all checks"}], "actions": [], "degraded": [],
                        "run_state": copy.deepcopy(RUN_STATE), "verified_at": "2026-11-26T10:00:00+00:00", "daily_cap": 5, "scheduled": [], "scheduled_source": "docs"},
        "/api/summary": {"funnel": {"applied": 1, "interviews": 0}, "flags": {"daily_cap": 5, "applied_today": 2, "auto_submit": False, "paused": False},
                         "budget": {"spent": 1, "cap": 10}, "events": [], "status_counts": {"Applied": 1}},
        "/api/control": {"sources": {"by_status": {}}, "alerts": {"by_severity": {}}},
        "/api/jobs": jobs,
        "/api/jobs/r1/readiness": {"job_id": "r1", "status": "Ready to Submit", "hold": None, "release": None,
                                   "blocking": [{"code": "PAUSED", "detail": "the apply run is paused " + XSS}]},
        "/api/jobs/h1/readiness": {"job_id": "h1", "status": "Held", "hold": {"code": "POSSIBLE_REPOST", "why": "same title as an earlier application " + XSS, "next_action": "Approve if it is a new role"},
                                   "release": {"code": "POSSIBLE_REPOST", "plain": "Approve lifts the possible-repost rule for this job.", "approve_releases": False,
                                               "release_to": None, "why_not": "an earlier attempt may have been submitted " + XSS},
                                   "blocking": [{"code": "POSSIBLE_REPOST", "detail": "possibly the same position as an earlier application"},
                                                {"code": "UNANSWERED", "detail": "1 required question(s) without an answer"}]},
        "/api/jobs/u1/readiness": {"job_id": "u1", "status": "Applied", "hold": None, "release": None,
                                   "blocking": [{"code": "SUBMISSION_MAY_EXIST", "detail": "Submit was pressed and the outcome is not confirmed"}]},
        "/api/handoff-queue": {"total": 1, "groups": [{"portal": "workday", "count": 1, "items": [
            {"id": "u1", "company": "Gamma Example " + XSS, "title": "Data Engineer", "portal": "workday", "state": "SUBMISSION_UNCONFIRMED",
             "what_happened": "Submit pressed; no confirmation page " + XSS, "since": T, "days": 1}]}]},
        "/api/analytics/summary": {"funnel": {"discovered": 4, "submitted": 7, "confirmed": 3, "unconfirmed": 4}, "by_ats": {}, "generated_at": T, "errors": [],
                                   "limits": {"daily_cap": 5, "used_today": 2, "total_limit": 10, "used_total": 4, "pilot": None},
                                   "states": {"counts": {"Discovered": 0, "Held (owner decision)": 1, "Form prepared": 1, "Submission uncertain": 1,
                                                         "Applied (unconfirmed)": 1}, "blocking": 2, "total": 4}},
        "/api/exclusions": {"companies": ["Omicron Example " + XSS], "hosts": ["jobs.example.com"], "max_per_kind": 500,
                            "entries": {"company": [{"value": "Omicron Example " + XSS, "by": "dashboard " + XSS, "at": T, "source": "owner"}],
                                        "host": [{"value": "jobs.example.com", "by": "Learning agent", "at": "2026-11-24T09:00:00+00:00", "source": "learning"}]},
                            "removed": {"company": [{"value": "Sigma Example", "by": "dashboard", "at": "2026-11-23T09:00:00+00:00"}], "host": []}},
        "/api/pilot": {"settings": {"active": True, "allowed_ats": ["greenhouse"], "daily_cap": 3, "total_limit": 10}, "used": 4, "remaining": 6,
                       "used_today": 1, "daily_room": 2, "trip_reason": None, "report": {}},
        "/api/mail/health": {"connected": False, "code": "GMAIL_TOKEN_EXPIRED", "reason": "the saved sign-in expired " + XSS, "source": "local token file",
                             "checked_at": "2026-11-26T09:00:00+00:00", "last_sync_at": "2026-11-25T08:00:00+00:00", "action": "Run jobai gmail-auth " + XSS},
        "/api/mail/events": {"items": [{"job_id": "a1", "company": "Delta Example " + XSS, "kind": "interview", "received_at": T, "matched": True, "message_hash": "9f1c"},
                                       {"job_id": None, "company": "Unknown Example", "kind": "other", "received_at": T, "matched": False, "message_hash": "77aa"}]},
        "/api/notifications": {"summary": {"open": 2, "critical": 0, "by_category": {},
                                           "channels": {"inbox": True, "log": True, "webhook": {"enabled": False, "approved": False, "destination_set": False, "active": False}}},
                               "items": [{"id": "m1", "category": "employer_reply", "kind": "offer", "company": "Delta Example " + XSS, "job_id": "a1", "received_at": T,
                                          "title": "Delta Example: an offer " + XSS, "detail": "Read it in Gmail and reply yourself " + XSS, "severity": "warning", "created_at": T},
                                         {"id": "o1", "category": "source_failing", "title": "A posting source is failing", "detail": "x", "severity": "warning", "created_at": T}],
                               "config": {}},
    }


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        yield b
        b.close()


def open_app(browser, overrides=None, viewport=(1280, 900), **ctx_kw):
    """A page on the fake origin. Returns (page, posts, requests, console_errors)."""
    data = backend()
    data.update(overrides or {})
    posts, reqs, errors = [], [], []
    ctx = browser.new_context(viewport={"width": viewport[0], "height": viewport[1]}, **ctx_kw)
    pg = ctx.new_page()

    def handle(route):
        req = route.request
        path = urlparse(req.url).path
        reqs.append(req.url)
        if path == "/app":
            return route.fulfill(status=200, content_type="text/html", body=APP)
        if req.method == "POST":
            body = json.loads(req.post_data or "{}")
            posts.append((path, body))
            if m := re.fullmatch(r"/api/jobs/([^/]+)/approve", path):
                return route.fulfill(status=200, content_type="application/json", body=json.dumps(
                    {"ok": True, "status": "Held", "lifecycle": "HELD", "hold": "POSSIBLE_REPOST",
                     "release": {"released": False, "code": "POSSIBLE_REPOST", "to": None, "why_not": "an earlier attempt may have been submitted", "status": "Held"}}
                    if m.group(1) == "h1" else {"ok": True, "status": "Ready to Submit", "lifecycle": "READY", "hold": None, "release": None}))
            if path == "/api/exclusions":
                op = "add" if "add" in body else "remove"
                spec = body[op]
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"changed": True, "action": op, **spec, **data["/api/exclusions"]}))
            if path == "/api/notifications/ack":
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"acknowledged": 1}))
            return route.fulfill(status=404, content_type="application/json", body='{"detail":"Not Found"}')
        v = data.get(path)
        if v is None:
            return route.fulfill(status=404, content_type="application/json", body='{"detail":"Not Found"}')
        status, body = v if isinstance(v, tuple) else (200, v)
        return route.fulfill(status=status, content_type="application/json", body=json.dumps(body))

    pg.route("**/*", handle)
    missing = {p for p, v in data.items() if v is None or (isinstance(v, tuple) and v[0] >= 400)}

    def on_console(m):
        if m.type != "error":
            return
        url = urlparse((m.location or {}).get("url", "")).path
        if "Failed to load resource" in m.text and url in missing:
            return                                         # the 404/500 this test asked for; the page must show it as unavailable instead
        errors.append(m.text)

    pg.on("console", on_console)
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.goto(BASE + "/app")
    pg.wait_for_selector("#main h1, #main .error")
    return pg, posts, reqs, errors


def go(pg, key):
    pg.evaluate(f"location.hash='#{key}'")
    pg.wait_for_function(f"document.querySelector('#main h1') && !document.querySelector('#main .loading') && document.title.includes({json.dumps(dict(applications='Applications', exclusions='Exclusions', limits='Limits', mail='Gmail', overview='Overview').get(key, ''))})")
    pg.wait_for_timeout(80)


def main_text(pg):
    return pg.locator("#main").inner_text()


def card(pg, heading):
    return pg.locator("#main .card", has=pg.locator("h3", has_text=heading))


def close(pg):
    pg.context.close()


# --- every new page ---------------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("key", NEW)
def test_each_owner_page_is_in_the_navigation_and_renders_without_errors(browser, key):
    pg, _, reqs, errors = open_app(browser)
    go(pg, key)
    assert pg.locator(f'nav.side a[href="#{key}"][aria-current="page"]').count() == 1
    assert pg.locator("h1").count() == 1 and pg.locator("#main .error").count() == 0 and pg.locator("#main .unavail").count() == 0, main_text(pg)[:300]
    assert all(u.startswith(BASE) for u in reqs) and not errors, errors
    close(pg)


# --- overview: submitted vs confirmed by receipt -----------------------------------------------------------------------------------------------------
def test_overview_labels_submitted_and_shows_the_receipt_backed_count_from_analytics(browser):
    pg, _, _, _ = open_app(browser)
    go(pg, "overview")
    sub = pg.locator("#main .card", has=pg.locator(".cap", has_text="Submitted")).first.inner_text()
    conf = pg.locator("#main .card", has=pg.locator(".cap", has_text="Confirmed by receipt")).inner_text()
    assert "Submitted\n7\n" in sub and "Confirmed by receipt\n3\n" in conf and "/api/analytics/summary → funnel.submitted" in sub and "3" in conf and "funnel.confirmed" in conf
    assert "Confirmed submissions" not in main_text(pg)
    close(pg)


def test_overview_without_analytics_labels_the_summary_count_submitted_and_the_receipt_count_unavailable(browser):
    pg, _, _, errors = open_app(browser, {"/api/analytics/summary": None})
    go(pg, "overview")
    sub = pg.locator("#main .card", has=pg.locator(".cap", has_text="Submitted")).first.inner_text()
    conf = pg.locator("#main .card", has=pg.locator(".cap", has_text="Confirmed by receipt")).inner_text()
    assert "Submitted\n1\n" in sub and "/api/summary → funnel.applied" in sub and "unavailable" in conf and not re.search(r"\d", conf) and not errors
    close(pg)


def test_a_null_analytics_section_shows_its_error_and_no_number(browser):
    an = backend()["/api/analytics/summary"]
    an.update(states=None, limits={"daily_cap": None, "used_today": 2, "total_limit": None, "used_total": 4, "pilot": None},
              errors=[{"section": "states", "source": "state_model.derive", "error": "ValueError: bad record"},
                      {"section": "limits.daily_cap", "source": "config.daily_cap", "error": "no daily cap configured"}])
    pg, _, _, _ = open_app(browser, {"/api/analytics/summary": an})
    go(pg, "applications")
    cs = card(pg, "Canonical state").inner_text()
    assert "unavailable: states: ValueError: bad record" in cs and "Blocking" not in cs
    go(pg, "limits")
    lim = card(pg, "Application limits").inner_text()
    assert "2 / unavailable" in lim and "limits.daily_cap: no daily cap configured" in lim and "4 / no total limit" in lim
    close(pg)
    an["limits"] = None
    an["errors"] = [{"section": "limits", "source": "store.list_jobs", "error": "OSError: disk"}]
    pg, _, _, _ = open_app(browser, {"/api/analytics/summary": an})
    go(pg, "limits")
    lim = card(pg, "Application limits").inner_text()
    assert "unavailable: limits: OSError: disk" in lim and "/api/summary → flags" in lim and "Total / total limit" not in lim
    close(pg)


# --- applications, readiness and approval -----------------------------------------------------------------------------------------------------------
def test_applications_show_canonical_state_counts_queues_and_why_blocked_in_plain_words(browser):
    pg, _, _, errors = open_app(browser)
    go(pg, "applications")
    cs = card(pg, "Canonical state").inner_text()
    assert "Held (owner decision)" in cs and "Submission uncertain" in cs and "Discovered" not in cs and "Blocking: 2 of 4" in cs
    ready = card(pg, "Ready to submit").inner_text()
    assert "Acme Example" in ready and "the apply run is paused" in ready and "waiting for you" in ready
    assert card(pg, "Ready to submit").locator("button", has_text="Approve").count() == 1
    held = card(pg, "Held").first.inner_text()
    assert "possibly the same position as an earlier application" in held and "1 required question(s) without an answer" in held
    assert "Approve will not release it: an earlier attempt may have been submitted" in held and "Next: Approve if it is a new role" in held
    unc = card(pg, "Uncertain submissions")
    assert "Gamma Example" in unc.inner_text() and "SUBMISSION_MAY_EXIST" in unc.inner_text() and "never retries" in unc.inner_text()
    assert unc.locator("button").count() == 0                                # an uncertain submission has no Approve or retry control
    al = card(pg, "All applications").inner_text()
    assert "Delta Example" in al and "Not Shown Example" not in al and "canonical state of each application is not in /api/jobs" in al
    assert not errors, errors
    close(pg)


def test_a_per_job_canonical_state_is_shown_when_the_jobs_endpoint_provides_it(browser):
    jobs = backend()["/api/jobs"]
    jobs[2]["state"] = {"state": "Applied (unconfirmed)", "reasons": ["no receipt"]}
    pg, _, _, _ = open_app(browser, {"/api/jobs": jobs})
    go(pg, "applications")
    al = card(pg, "All applications")
    assert "Canonical state" in al.locator("thead").inner_text() and "Applied (unconfirmed)" in al.inner_text()
    close(pg)


def test_approve_asks_first_sends_nothing_on_cancel_and_shows_why_not_after_confirm(browser):
    pg, posts, _, _ = open_app(browser)
    go(pg, "applications")
    btn = card(pg, "Held").first.locator("button", has_text="Approve")
    btn.click()
    assert "Approve lifts the possible-repost rule" in pg.locator("#dlg-b").inner_text() and "Nothing is submitted now" in pg.locator("#dlg-b").inner_text()
    pg.click("dialog button[value=cancel]")
    assert posts == []
    card(pg, "Held").first.locator("button", has_text="Approve").click()
    pg.click("#dlg-ok")
    pg.wait_for_function("document.querySelector('#toast').innerText.includes('not released')")
    assert posts == [("/api/jobs/h1/approve", {})]
    assert "an earlier attempt may have been submitted" in pg.locator("#toast").inner_text()
    close(pg)


def test_approving_a_ready_job_reports_the_status_read_back(browser):
    pg, posts, _, _ = open_app(browser)
    go(pg, "applications")
    card(pg, "Ready to submit").locator("button", has_text="Approve").click()
    pg.click("#dlg-ok")
    pg.wait_for_function("document.querySelector('#toast').innerText.includes('read back')")
    assert posts == [("/api/jobs/r1/approve", {})] and "Ready to Submit" in pg.locator("#toast").inner_text()
    close(pg)


# --- exclusions -------------------------------------------------------------------------------------------------------------------------------------
def test_exclusions_list_who_added_each_and_when_and_removal_is_confirmed(browser):
    pg, posts, _, _ = open_app(browser)
    go(pg, "exclusions")
    ex = card(pg, "Excluded").inner_text()
    assert "jobs.example.com" in ex and "Learning agent" in ex and "2026-11-24 09:00" in ex and "Omicron Example" in ex
    assert "Sigma Example" in card(pg, "Removed by you").inner_text()
    pg.click('button[aria-label="Remove host jobs.example.com"]')
    assert "will not add it back" in pg.locator("#dlg-b").inner_text()
    pg.click("dialog button[value=cancel]")
    assert posts == []
    pg.click('button[aria-label="Remove host jobs.example.com"]'); pg.click("#dlg-ok")
    pg.wait_for_function("document.querySelector('#toast').innerText.includes('Read back')")
    assert posts == [("/api/exclusions", {"remove": {"kind": "host", "value": "jobs.example.com"}})]
    close(pg)


def test_adding_an_exclusion_sends_one_add_and_an_empty_value_sends_nothing(browser):
    pg, posts, _, _ = open_app(browser)
    go(pg, "exclusions")
    pg.click("form.card button[type=submit]")
    assert posts == [] and "Type a company name" in pg.locator("#toast").inner_text()
    pg.select_option("#ex-k", "company")
    pg.fill("#ex-v", "  Omega Example  ")
    pg.press("#ex-v", "Enter")                                                 # keyboard submit
    pg.wait_for_function("document.querySelector('#toast').innerText.includes('Added')")
    assert posts == [("/api/exclusions", {"add": {"kind": "company", "value": "Omega Example"}})]
    close(pg)


# --- limits, pilot, run state and lease --------------------------------------------------------------------------------------------------------------
def test_limits_pilot_and_lease_come_from_the_backend(browser):
    pg, _, _, _ = open_app(browser)
    go(pg, "limits")
    lim = card(pg, "Application limits").inner_text()
    assert "2 / 5" in lim and "4 / 10" in lim and "/api/analytics/summary → limits" in lim
    pil = card(pg, "Pilot").inner_text()
    assert "pilot running" in pil and "greenhouse" in pil and "Remaining\n6" in pil and "Room today\n2" in pil and "used today: 1" in pil
    run = card(pg, "Run status").inner_text()
    assert "ACTIVE" in run and "Attempts in flight: 1" in run and "/api/status → run_state" in run      # /api/summary has no run_state here: falls back
    lease = card(pg, "Run lease").inner_text()
    assert "exec-<img" in lease and "held" in lease and "0, 1" in lease and "2026-11-26 11:30" in lease and "command line" in lease
    close(pg)


def test_run_state_is_read_from_the_summary_when_it_carries_it_and_an_expired_or_absent_lease_is_said_plainly(browser):
    s = backend()["/api/summary"]
    s["run_state"] = {**RUN_STATE, "mode": "PAUSED", "paused": True, "by": "dashboard", "lease": {**LEASE, "holder": "local-1", "expired": True}}
    pg, _, _, _ = open_app(browser, {"/api/summary": s})
    go(pg, "limits")
    run, lease = card(pg, "Run status").inner_text(), card(pg, "Run lease").inner_text()
    assert "PAUSED" in run and "paused by dashboard" in run and "/api/summary → run_state" in run
    assert "local-1" in lease and "expired" in lease and "next run takes it over" in lease
    close(pg)
    s["run_state"] = {**RUN_STATE, "lease": None}
    pg, _, _, _ = open_app(browser, {"/api/summary": s})
    go(pg, "limits")
    assert "No apply run holds the lease." in card(pg, "Run lease").inner_text()
    close(pg)


def test_no_pilot_says_so_instead_of_a_number(browser):
    pg, _, _, _ = open_app(browser, {"/api/pilot": {"settings": {"active": False, "allowed_ats": ["greenhouse"]}, "used": 0, "remaining": None,
                                                    "used_today": 2, "daily_room": 3, "trip_reason": None}})
    go(pg, "limits")
    pil = card(pg, "Pilot").inner_text()
    assert "no pilot running" in pil and "no pilot total" in pil
    close(pg)


# --- Gmail health and employer replies ---------------------------------------------------------------------------------------------------------------
def test_gmail_health_interview_and_offer_notifications_and_mail_events(browser):
    pg, posts, _, _ = open_app(browser)
    go(pg, "mail")
    gm = card(pg, "Gmail connection").inner_text()
    assert "not connected" in gm and "GMAIL_TOKEN_EXPIRED" in gm and "the saved sign-in expired" in gm and "Run jobai gmail-auth" in gm and "local token file" in gm
    rep = card(pg, "Interviews and offers")
    assert "Delta Example: an offer" in rep.inner_text() and "A posting source is failing" not in rep.inner_text()      # employer_reply items only
    ev = card(pg, "Recent mail matched").inner_text()
    assert "interview" in ev and "Unknown Example" in ev and "never shown or stored" in ev
    rep.locator("button", has_text="Acknowledge").click()
    pg.wait_for_function("document.querySelector('#toast').innerText.includes('Acknowledged')")
    assert posts == [("/api/notifications/ack", {"id": "m1"})]
    close(pg)


# --- degradation ------------------------------------------------------------------------------------------------------------------------------------
def test_missing_endpoints_are_shown_as_unavailable_and_no_numbers_are_invented(browser):
    gone = {p: None for p in PENDING}
    gone["/api/pilot"] = None
    pg, _, _, errors = open_app(browser, gone)
    go(pg, "applications")
    cs = card(pg, "Canonical state").inner_text()
    assert "unavailable" in cs and "does not have that endpoint yet" in cs and not re.search(r"\d", cs.split("Source:")[0])
    assert pg.locator("#main .error").count() == 0 and "Acme Example" in main_text(pg)             # the rest of the page still works
    go(pg, "limits")
    lim = card(pg, "Application limits").inner_text()
    assert "unavailable" in lim and "Total / total limit" not in lim and "/api/analytics/summary → limits" not in lim.split("unavailable")[-1]
    assert "/api/summary → flags" in lim and "2 / 5" in lim                                          # the real numbers it has, labelled with their source
    pil = card(pg, "Pilot").inner_text()
    assert "unavailable" in pil and not re.search(r"\d", pil)
    go(pg, "mail")
    gm, ev = card(pg, "Gmail connection").inner_text(), card(pg, "Recent mail matched").inner_text()
    assert "unavailable" in gm and "connected" not in gm.replace("Gmail connection", "") and "unavailable" in ev
    assert "Delta Example: an offer" in card(pg, "Interviews and offers").inner_text()            # /api/notifications still answers
    assert pg.locator("#main .error").count() == 0 and not errors, errors
    close(pg)


def test_a_failing_endpoint_and_a_missing_readiness_are_unavailable_too(browser):
    pg, _, _, _ = open_app(browser, {"/api/mail/health": (500, {"detail": "Internal Server Error"}), "/api/jobs/h1/readiness": None,
                                     "/api/exclusions": None, "/api/handoff-queue": (503, {"detail": "down"})})
    go(pg, "mail")
    assert "unavailable: Internal Server Error" in card(pg, "Gmail connection").inner_text()
    go(pg, "applications")
    held = card(pg, "Held").first.inner_text()
    assert "Readiness is unavailable" in held and "Beta Example" in held
    unc = card(pg, "Uncertain submissions").inner_text()
    assert "unavailable: down" in unc and not re.search(r"\d", unc.split("Submit was pressed")[0])
    go(pg, "exclusions")
    assert pg.locator("h1").inner_text() == "Exclusions" and "unavailable" in main_text(pg) and pg.locator("#main button").count() == 0
    close(pg)


def test_the_jobs_list_failing_is_unavailable_not_an_empty_queue(browser):
    pg, _, _, _ = open_app(browser, {"/api/jobs": (500, {"detail": "store unreadable"})})
    go(pg, "applications")
    t = main_text(pg)
    assert "unavailable: store unreadable" in t and "Nothing is ready to submit" not in t and "Nothing is held" not in t
    close(pg)


# --- safety -----------------------------------------------------------------------------------------------------------------------------------------
def test_stored_text_in_every_new_field_is_shown_as_text_and_never_runs(browser):
    pg, _, _, errors = open_app(browser)
    for key in NEW:
        go(pg, key)
        assert "<img" in main_text(pg), key
        assert pg.evaluate("window.__x") is None and pg.locator("#main img").count() == 0, key
    for k in ("applications", "exclusions"):                               # attribute values built from stored text stay attributes
        go(pg, k)
        assert pg.evaluate("[...document.querySelectorAll('#main [aria-label]')].every(e => !e.querySelector('img'))")
    assert pg.evaluate("window.__x") is None and not errors, errors
    close(pg)


def test_the_page_holds_no_secret_and_the_owner_panels_need_no_extra_file(browser):
    assert not re.search(r"(?i)(api[_-]?key|secret|password|bearer)\s*[:=]\s*['\"][^'\"]{6,}", APP)
    assert "<script src" not in APP and "<link" not in APP and len(APP.encode()) < 60_000
    pg, _, reqs, _ = open_app(browser)
    for key in NEW:
        go(pg, key)
    assert all(u.startswith(BASE) for u in reqs)
    assert not [u for u in reqs if urlparse(u).path.endswith((".js", ".css"))]
    close(pg)


# --- accessibility and layout -----------------------------------------------------------------------------------------------------------------------
A11Y = """() => {
  const out = [];
  document.querySelectorAll('#main button').forEach(b => { if (!(b.innerText||'').trim() && !b.getAttribute('aria-label')) out.push('button without name'); });
  document.querySelectorAll('#main input,#main select').forEach(i => { if (!(i.id && document.querySelector('label[for="'+i.id+'"]')) && !i.getAttribute('aria-label')) out.push('unlabelled '+i.tagName); });
  document.querySelectorAll('#main table').forEach(t => { if (!t.querySelector('th[scope=col]')) out.push('table without headers'); });
  document.querySelectorAll('#main h1 ~ * h2, #main h3').forEach(x => { if (!x.innerText.trim()) out.push('empty heading'); });
  return out; }"""


@pytest.mark.parametrize("key", NEW)
def test_owner_pages_have_labels_headers_and_named_buttons(browser, key):
    pg, _, _, _ = open_app(browser)
    go(pg, key)
    assert not pg.evaluate(A11Y), (key, pg.evaluate(A11Y))
    close(pg)


def test_approve_is_reachable_and_usable_from_the_keyboard(browser):
    pg, posts, _, _ = open_app(browser)
    go(pg, "applications")
    pg.locator('button[aria-label^="Approve Beta Example"]').focus()
    pg.keyboard.press("Enter")
    assert pg.locator("dialog[open]").count() == 1
    pg.keyboard.press("Escape")
    assert pg.locator("dialog[open]").count() == 0 and posts == []
    close(pg)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_unavailable_note_meets_contrast_in_light_and_dark(browser, scheme):
    pg, _, _, _ = open_app(browser, {p: None for p in PENDING}, color_scheme=scheme)
    go(pg, "mail")
    ratio = pg.evaluate("""() => { const e = document.querySelector('#main .unavail'); const lum = c => { const [r,g,b] = c.match(/\\d+(\\.\\d+)?/g).slice(0,3).map(Number).map(v => { v/=255; return v<=0.03928 ? v/12.92 : Math.pow((v+0.055)/1.055, 2.4); }); return 0.2126*r+0.7152*g+0.0722*b; };
      const bg = getComputedStyle(e.closest('.card')).backgroundColor, fg = getComputedStyle(e).color; const [x,y] = [lum(fg),lum(bg)].sort((p,q)=>q-p); return (x+0.05)/(y+0.05); }""")
    assert ratio >= 4.5, (scheme, ratio)
    close(pg)


@pytest.mark.parametrize("w,h", [(375, 812), (768, 1024)])
def test_owner_pages_do_not_scroll_sideways_on_small_screens(browser, w, h):
    pg, _, _, _ = open_app(browser, viewport=(w, h))
    for key in NEW:
        go(pg, key)
        assert pg.evaluate("document.documentElement.scrollWidth - window.innerWidth") <= 1, (w, key)
    close(pg)


def test_reduced_motion_holds_on_owner_pages(browser):
    pg, _, _, _ = open_app(browser, reduced_motion="reduce")
    go(pg, "applications")
    assert pg.evaluate("getComputedStyle(document.querySelector('#main .btn')).transitionDuration") in ("0s", "0.000001s", "1e-06s")
    close(pg)
