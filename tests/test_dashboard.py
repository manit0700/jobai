import importlib
import os

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "d.sqlite"))
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "s3cret")
    monkeypatch.setenv("JOBAI_BUDGET_LIMIT_USD", "200")                    # budget caps now come from config; a fresh install has none
    import jobai.dashboard.app as app_mod
    app_mod = importlib.reload(app_mod)
    app_mod.store.put_job({"id": "a", "company": "Acme", "title": "SWE <script>alert(1)</script>", "status": "Applied",
                           "ats": "greenhouse", "match": 90, "sponsorship": "explicit", "url": "https://x/a",
                           "applied_at": "2026-11-15T15:00:00+00:00", "posted": "2026-11-14", "has_jd": True})
    return TestClient(app_mod.app, follow_redirects=False), app_mod


def test_requires_login(client):
    c, _ = client
    assert c.get("/api/summary").status_code == 401
    assert c.get("/").status_code in (302, 307)
    assert c.post("/login", data={"password": "nope"}).status_code == 401


def test_login_summary_jobs_and_actions(client):
    c, m = client
    r = c.post("/login", data={"password": "pw"}); assert r.status_code == 303
    c.cookies.set("jobai_session", r.cookies["jobai_session"])
    s = c.get("/api/summary").json()
    assert s["funnel"]["applied"] == 1 and s["budget"]["cap"] == 200 and s["flags"]["email"] == "alex@example.com"
    assert c.get("/api/jobs?status=Applied").json()[0]["company"] == "Acme"
    assert c.post("/api/jobs/a/status", json={"status": "Phone Screen"}).status_code == 200
    assert c.get("/api/summary").json()["funnel"]["interviews"] == 1
    assert c.post("/api/jobs/a/status", json={"status": "bogus"}).status_code == 400
    assert c.post("/api/pause", json={"paused": True}).json()["paused"] is True


def test_budget_alert_rejects_unsigned(client):
    c, _ = client
    assert c.post("/internal/budget-alert").status_code == 403


def test_private_link_signs_in_without_a_password(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "l.sqlite")); monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "s"); monkeypatch.setenv("DASHBOARD_LINK_TOKEN", "tok-" + "x" * 40)
    import jobai.dashboard.app as m
    m = importlib.reload(m)
    c = TestClient(m.app, follow_redirects=False)
    assert c.get("/api/summary").status_code == 401                      # still private without the link
    assert c.get("/open/wrong-token").status_code == 404                  # wrong token reveals nothing
    r = c.get("/open/tok-" + "x" * 40)
    assert r.status_code == 303 and "jobai_session" in r.cookies
    c.cookies.set("jobai_session", r.cookies["jobai_session"])
    assert c.get("/api/summary").status_code == 200                       # in, with nothing typed


def test_recovery_center_routes(client, monkeypatch):
    c, m = client
    r = c.post("/login", data={"password": "pw"})
    c.cookies.set("jobai_session", r.cookies["jobai_session"])
    m.store.put_job({"id": "h1", "company": "Pellmarsh", "title": "Software Engineer", "status": "Manual", "url": "https://jobs.ashbyhq.com/pellmarsh/1",
                     "last_reason": "captcha challenge after submit", "resume_pdf": "/tmp/r.pdf", "qa": [{"label": "Phone", "value": "555"}]})
    s = c.get("/api/recovery").json()
    assert s["counts"]["captcha"] == 1 and s["groups"]["captcha"][0]["next_action"]
    p = c.get("/api/jobs/h1/handoff").json()
    assert p["url"].endswith("/pellmarsh/1") and p["warning"] and p["answers"][0]["answer"] == "555"
    assert c.get("/api/jobs/missing/handoff").status_code == 404
    monkeypatch.setattr(m, "_fetcher", lambda: None)
    assert c.post("/api/jobs/h1/verify-submission").status_code == 503             # Gmail unavailable: no guess is made
    rr = c.post("/api/jobs/h1/approve-retry").json()
    assert rr["ok"] is False and m.store.get_job("h1")["status"] == "Manual"        # a CAPTCHA retry is refused
    assert c.post("/api/jobs/h1/verification-complete").json()["status"] == "Applied"
    assert "Recovery Center" in c.get("/agents").text


def test_mail_and_analytics_routes_are_wired_and_need_login(client):
    c, m = client
    for path in ("/api/mail/health", "/api/mail/events", "/api/analytics/summary"):
        assert c.get(path).status_code == 401, path                       # behind the same login as everything else
    r = c.post("/login", data={"password": "pw"}); assert r.status_code == 303
    c.cookies.set("jobai_session", r.cookies["jobai_session"])
    h = c.get("/api/mail/health").json()
    assert set(h) >= {"connected", "code", "reason", "source", "checked_at", "last_sync_at", "action"}
    assert "items" in c.get("/api/mail/events").json()
    a = c.get("/api/analytics/summary").json()
    assert set(a) >= {"funnel", "by_ats", "limits", "states", "generated_at"}
    s = c.get("/api/summary").json()
    assert "run_state" in s and (s["run_state"] is None or "lease" in s["run_state"])
