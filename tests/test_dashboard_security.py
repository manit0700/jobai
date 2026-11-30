"""Dashboard security: with the login required, nobody anonymous can reach a page, an API or applicant data; a forged, expired or tampered session is
refused; guessing is throttled; the private link keeps its token out of logs; and no credential is ever sent back or logged."""
import dataclasses
import hashlib
import hmac
import importlib
import logging
import time

import pytest
from fastapi.testclient import TestClient

PASSWORD = "pw-CORRECT-horse-9731"
SESSION = "session-secret-4471-zz"
LINK = "link-token-" + "q7" * 20
MARKER = "ZZ-MARKER-COMPANY"
PUBLIC = {("/login", "GET"), ("/login", "POST"), ("/open", "GET"), ("/open", "POST"), ("/open/{token}", "GET"), ("/healthz", "GET"),
          ("/internal/budget-alert", "POST")}


def load(tmp_path, monkeypatch, **env):
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "s.sqlite"))
    for k, v in {"DASHBOARD_PASSWORD": PASSWORD, "SESSION_SECRET": SESSION, "DASHBOARD_LINK_TOKEN": LINK, **env}.items():
        monkeypatch.setenv(k, v)
    import jobai.dashboard.app as m
    m = importlib.reload(m)
    m.store.put_job({"id": "a1", "company": MARKER, "title": "Secret Role", "status": "Applied", "ats": "greenhouse", "match": 90, "url": "https://x/a",
                     "applied_at": "2026-11-15T15:00:00+00:00", "posted": "2026-11-14", "has_jd": True, "description": "applicant details " + MARKER,
                     "confirmation": {"kind": "page"}})
    m.store.put_job({"id": "h1", "company": MARKER + "-HELD", "title": "Held Role", "status": "Held", "ats": "lever", "last_code": "CAPTCHA_PRESENT",
                     "hold": {"code": "CAPTCHA_PRESENT", "title": "t", "who": "you", "next_action": "n", "detail": MARKER}})
    return TestClient(m.app, follow_redirects=False), m


@pytest.fixture
def client(tmp_path, monkeypatch):
    return load(tmp_path, monkeypatch)


def signed(secret, exp):
    return f"{exp}.{hmac.new(secret.encode(), str(exp).encode(), hashlib.sha256).hexdigest()}"


def sign_in(c):
    r = c.post("/login", data={"password": PASSWORD})
    c.cookies.set("jobai_session", r.cookies["jobai_session"])
    return c


def routes(m):
    out = []
    for r in m.app.routes:
        for method in sorted(getattr(r, "methods", None) or ()):
            if method in ("HEAD", "OPTIONS"):
                continue
            out.append((r.path, method))
    return out


def fill(path):
    return path.replace("{token}", "x").replace("{job_id}", "a1").replace("{kind}", "resume")


# --- every route ----------------------------------------------------------------------------------------------------------------------
def test_the_only_public_routes_are_the_expected_ones(client):
    _, m = client
    public = {(p, mt) for p, mt in routes(m) if (p, mt) in PUBLIC}
    assert public == PUBLIC
    assert {(p, mt) for p, mt in routes(m)} - PUBLIC, "no protected routes found: the route walk is broken"


def test_every_protected_route_refuses_an_anonymous_caller(client):
    c, m = client
    protected = [(p, mt) for p, mt in routes(m) if (p, mt) not in PUBLIC]
    assert len(protected) > 20
    for path, method in protected:
        r = c.request(method, fill(path), json={} if method == "POST" else None)
        assert r.status_code in (401, 302, 307), (method, path, r.status_code)
        if r.status_code in (302, 307):
            assert r.headers["location"] == "/login", (method, path)
        assert MARKER not in r.text and MARKER not in str(r.headers), (method, path)


def test_no_anonymous_response_carries_applicant_data(client):
    c, m = client
    for path, method in routes(m):
        if method == "GET":
            r = c.get(fill(path))
            assert MARKER not in r.text and "Secret Role" not in r.text and "applicant details" not in r.text, path


def test_the_api_map_and_docs_are_not_public(client):
    c, _ = client
    for path in ("/openapi.json", "/docs", "/redoc"):
        assert c.get(path).status_code in (404, 401, 302, 307)


def test_a_signed_in_owner_does_reach_the_data(client):
    c, _ = client
    sign_in(c)
    assert MARKER in c.get("/api/jobs").text and c.get("/api/summary").status_code == 200 and c.get("/control").status_code == 200


# --- sessions ---------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("cookie", [
    "garbage", "", "1.2.3", "9999999999.deadbeef", "not-a-number." + "a" * 64,
    signed("some-other-secret", int(time.time()) + 3600),                       # signed with a key that is not ours
    signed(SESSION, int(time.time()) - 10),                                      # ours, but expired
], ids=["garbage", "empty", "three-parts", "bad-signature", "not-a-number", "other-key", "expired"])   # fixed ids: parallel workers must collect the same names
def test_a_forged_expired_or_malformed_session_is_refused_without_an_error(client, cookie):
    c, _ = client
    c.cookies.set("jobai_session", cookie)
    r = c.get("/api/jobs")
    assert r.status_code == 401 and MARKER not in r.text


@pytest.mark.parametrize("token", ["9999999999." + "é" * 8, "éé.éé", "9999999999.\u0000", None, "." * 5])
def test_the_session_check_cannot_be_crashed_by_odd_bytes(client, token):
    _, m = client
    assert m._valid(token) is False


def test_a_valid_signature_with_a_changed_expiry_is_refused(client):
    c, _ = client
    exp = int(time.time()) + 100
    sig = signed(SESSION, exp).split(".")[1]
    c.cookies.set("jobai_session", f"{exp + 10 ** 6}.{sig}")
    assert c.get("/api/jobs").status_code == 401


# --- login --------------------------------------------------------------------------------------------------------------------------------
def test_a_wrong_password_is_refused_and_sets_no_cookie(client):
    c, _ = client
    r = c.post("/login", data={"password": "wrong"})
    assert r.status_code == 401 and "set-cookie" not in r.headers and PASSWORD not in r.text


@pytest.mark.parametrize("pw", ["é", "пароль", "\u0000", "p" * 5000, ""])
def test_odd_passwords_are_refused_not_crashed(client, pw):
    c, _ = client
    assert c.post("/login", data={"password": pw}).status_code == 401


def test_the_session_cookie_is_httponly_and_samesite(client):
    c, _ = client
    cookie = c.post("/login", data={"password": PASSWORD}).headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and PASSWORD not in cookie and SESSION not in cookie


def test_the_cookie_is_secure_in_the_cloud(client, monkeypatch):
    c, m = client
    monkeypatch.setattr(m, "cfg", dataclasses.replace(m.cfg, store="firestore"))
    assert "secure" in c.post("/login", data={"password": PASSWORD}).headers["set-cookie"].lower()


def test_ten_wrong_passwords_lock_the_caller_out_even_for_the_right_one(client):
    c, _ = client
    for _ in range(10):
        assert c.post("/login", data={"password": "nope"}).status_code == 401
    r = c.post("/login", data={"password": PASSWORD})
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0 and "set-cookie" not in r.headers


def test_one_callers_failures_do_not_lock_out_another(client):
    c, _ = client
    for _ in range(10):
        c.post("/login", data={"password": "nope"}, headers={"x-forwarded-for": "6.6.6.6"})
    assert c.post("/login", data={"password": PASSWORD}, headers={"x-forwarded-for": "6.6.6.6"}).status_code == 429
    assert c.post("/login", data={"password": PASSWORD}, headers={"x-forwarded-for": "7.7.7.7"}).status_code == 303


def test_a_forged_forwarded_header_does_not_dodge_the_lockout(client):
    c, _ = client
    for i in range(10):
        c.post("/login", data={"password": "nope"}, headers={"x-forwarded-for": f"1.1.1.{i}, 9.9.9.9"})        # the last entry is the real one
    assert c.post("/login", data={"password": PASSWORD}, headers={"x-forwarded-for": "2.2.2.2, 9.9.9.9"}).status_code == 429


def test_the_throttle_lets_go_after_its_lock_and_forgets_a_success():
    from jobai.dashboard.app import Throttle
    t = Throttle(limit=3, window=60, lock=100)
    for i in range(3):
        t.fail("k", now=i)
    assert t.wait("k", now=10) > 0 and t.wait("k", now=103) == 0
    t.fail("j", now=0); t.fail("j", now=1); t.ok("j"); t.fail("j", now=2); t.fail("j", now=3)
    assert t.wait("j", now=4) == 0                                  # the success cleared the earlier failures
    t.fail("old", now=0); t.fail("old", now=1); t.fail("old", now=1000)
    assert t.wait("old", now=1001) == 0                             # failures outside the window do not count


# --- the private link -----------------------------------------------------------------------------------------------------------------
def test_the_link_page_is_public_and_holds_no_token(client):
    c, _ = client
    r = c.get("/open")
    assert r.status_code == 200 and LINK not in r.text and "location.hash" in r.text


def test_the_link_token_in_the_fragment_form_signs_the_owner_in(client):
    c, _ = client
    r = c.post("/open", data={"token": LINK})
    assert r.status_code == 200 and "httponly" in r.headers["set-cookie"].lower()
    c.cookies.set("jobai_session", r.cookies["jobai_session"])
    assert c.get("/api/summary").status_code == 200


@pytest.mark.parametrize("token", ["wrong", "", "é" * 40, LINK[:-1], LINK + "x"])
def test_a_wrong_link_token_gets_a_404_and_no_cookie(client, token):
    c, _ = client
    r = c.post("/open", data={"token": token})
    assert r.status_code == 404 and "set-cookie" not in r.headers


def test_with_no_link_token_configured_no_link_works(tmp_path, monkeypatch):
    c, _ = load(tmp_path, monkeypatch, DASHBOARD_LINK_TOKEN="")
    assert c.post("/open", data={"token": ""}).status_code == 404 and c.get("/open/anything").status_code == 404


def test_guessing_the_link_token_is_throttled(client):
    c, _ = client
    for i in range(10):
        c.post("/open", data={"token": f"guess{i}"})
    assert c.post("/open", data={"token": LINK}).status_code == 429


def test_the_old_link_form_works_until_it_is_switched_off(tmp_path, monkeypatch):
    c, _ = load(tmp_path, monkeypatch)
    assert c.get("/open/" + LINK).status_code == 303
    c2, _ = load(tmp_path, monkeypatch, DASHBOARD_LEGACY_LINK="false")
    assert c2.get("/open/" + LINK).status_code == 404 and c2.post("/open", data={"token": LINK}).status_code == 200


# --- the signed budget webhook ------------------------------------------------------------------------------------------------------------
def test_the_budget_webhook_refuses_unsigned_and_forged_callers(client):
    c, _ = client
    assert c.post("/internal/budget-alert").status_code == 403
    assert c.post("/internal/budget-alert", headers={"authorization": "Bearer forged.token.value"}, json={}).status_code == 403


# --- headers, secrets and logs ------------------------------------------------------------------------------------------------------------
def test_responses_are_not_cacheable_framable_or_sniffable(client):
    c, _ = client
    sign_in(c)
    for path in ("/", "/control", "/api/summary", "/login", "/healthz"):
        h = c.get(path).headers
        assert h["cache-control"] == "no-store" and h["x-frame-options"] == "DENY" and h["x-content-type-options"] == "nosniff" and h["referrer-policy"] == "no-referrer", path
    assert c.get("/api/jobs", cookies={}).headers["x-frame-options"] == "DENY"


def test_no_credential_appears_in_any_signed_in_response(client):
    c, m = client
    sign_in(c)
    for path, method in routes(m):
        if method == "GET" and "{" not in path and not path.startswith(("/files", "/open", "/login")):
            r = c.get(path)
            for secret in (PASSWORD, SESSION, LINK):
                assert secret not in r.text and secret not in str(r.headers), (path, secret[:6])


def test_no_credential_is_logged_by_signing_in_or_failing_to(client, caplog):
    c, _ = client
    with caplog.at_level(logging.DEBUG):
        c.post("/login", data={"password": "wrong-guess-1"})
        c.post("/login", data={"password": PASSWORD})
        c.post("/open", data={"token": "wrong-token-1"})
        c.post("/open", data={"token": LINK})
        c.get("/open/" + LINK)
    log = "\n".join(r.getMessage() for r in caplog.records if not r.name.startswith("httpx"))       # the server's logs, not the test client's own
    assert PASSWORD not in log and SESSION not in log and LINK not in log and "wrong-guess-1" not in log


def test_the_access_log_loses_the_token_in_the_old_link_path():
    from jobai.dashboard.app import _RedactLinkToken
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', ("1.2.3.4:5", "GET", "/open/" + LINK, "1.1", 303), None)
    _RedactLinkToken().filter(rec)
    assert LINK not in rec.getMessage() and "/open/[redacted]" in rec.getMessage()
    rec2 = logging.LogRecord("x", logging.INFO, "", 0, "GET /api/jobs?q=acme", (), None)
    _RedactLinkToken().filter(rec2)
    assert rec2.getMessage() == "GET /api/jobs?q=acme"                         # other lines are untouched


def test_the_filter_is_installed_on_the_server_access_log(client):
    assert any(f.__class__.__name__ == "_RedactLinkToken" for f in logging.getLogger("uvicorn.access").filters)


# --- configuration that fails closed ---------------------------------------------------------------------------------------------------
class Req:
    def __init__(self, cookies=None):
        self.cookies = cookies or {}


def test_in_the_cloud_with_no_password_set_the_dashboard_refuses_everyone(client, monkeypatch):
    c, m = client
    from fastapi import HTTPException
    monkeypatch.setattr(m, "cfg", dataclasses.replace(m.cfg, store="firestore", dashboard_password="", open_dashboard=False))
    with pytest.raises(HTTPException) as e:
        m.authed(Req())
    assert e.value.status_code == 503


def test_an_open_dashboard_is_reported_as_a_critical_warning_on_the_control_page(tmp_path, monkeypatch):
    c, m = load(tmp_path, monkeypatch, DASHBOARD_OPEN="true")
    d = c.get("/api/control").json()
    assert d["access"]["open"] is True and any("OPEN" in a["text"] and a["level"] == "critical" for a in d["attention"])
    assert c.get("/api/jobs").status_code == 200                               # open means open: the warning is the only protection


def test_a_closed_dashboard_reports_login_required_and_never_the_values(client):
    c, _ = client
    sign_in(c)
    d = c.get("/api/control").json()
    assert d["access"] == {"open": False, "password_set": True, "link_set": True, "weak_session_secret": False, "store": "sqlite"}
    assert not any("OPEN" in a["text"] for a in d["attention"])


# --- the default session secret is public: in the cloud the dashboard refuses to run on it --------------------------------------------------------------------------
def test_in_the_cloud_with_the_default_session_secret_every_cookie_is_refused(client, monkeypatch):
    c, m = client
    from fastapi import HTTPException
    from jobai.config import DEFAULT_SESSION_SECRET
    monkeypatch.setattr(m, "cfg", dataclasses.replace(m.cfg, store="firestore", session_secret=DEFAULT_SESSION_SECRET, open_dashboard=False))
    forged = signed(DEFAULT_SESSION_SECRET, int(time.time()) + 3600)
    with pytest.raises(HTTPException) as e:
        m.authed(Req({"jobai_session": forged}))
    assert e.value.status_code == 503
    c.cookies.set("jobai_session", forged)
    assert c.get("/api/summary").status_code == 503


def test_locally_the_default_session_secret_still_works(client, monkeypatch):
    c, m = client
    from jobai.config import DEFAULT_SESSION_SECRET
    monkeypatch.setattr(m, "cfg", dataclasses.replace(m.cfg, store="sqlite", session_secret=DEFAULT_SESSION_SECRET))
    m.authed(Req({"jobai_session": signed(DEFAULT_SESSION_SECRET, int(time.time()) + 3600)}))          # no exception


# --- CSRF: another site cannot use the owner's cookie to press a button -------------------------------------------------------------------------------------------
@pytest.mark.parametrize("path,body", [("/api/pause", {"paused": True}), ("/api/answers/mode", {"mode": "shadow"})])
@pytest.mark.parametrize("hdr", [{"Origin": "https://evil.example"}, {"Referer": "https://evil.example/page"}, {"Origin": "null"},
                                 {"Origin": "http://testserver.evil.example"}])
def test_a_cross_site_post_is_refused_even_when_signed_in(client, path, body, hdr):
    c, m = client
    sign_in(c)
    r = c.post(path, json=body, headers=hdr)
    assert r.status_code == 403 and not m.store.get_setting("paused") and m.store.get_setting("auth_engine_mode") is None


@pytest.mark.parametrize("path,body", [("/api/pause", {"paused": False}), ("/api/answers/mode", {"mode": "shadow"})])
@pytest.mark.parametrize("hdr", [{"Origin": "http://testserver"}, {"Referer": "http://testserver/control"}, {}])
def test_a_same_site_or_headerless_post_is_allowed(client, path, body, hdr):
    c, _ = client
    sign_in(c)
    assert c.post(path, json=body, headers=hdr).status_code == 200


def test_a_cross_site_get_and_the_budget_webhook_are_not_judged_by_origin(client):
    c, _ = client
    sign_in(c)
    assert c.get("/api/summary", headers={"Origin": "https://evil.example"}).status_code == 200
    r = c.post("/internal/budget-alert", json={}, headers={"Origin": "https://evil.example"})
    assert r.json() != {"error": "cross-site request refused"}                        # its own Google signature check decides


# --- audit: an approval is always recorded, even without a status change ---------------------------------------------------------------------------------------
def test_approving_a_job_always_writes_an_event(client):
    c, m = client
    sign_in(c)
    assert c.post("/api/jobs/a1/approve").status_code == 200                         # status Applied: no status change happens
    ev = [e for e in m.store.list_events(20, "a1") if e["kind"] == "owner_approved"]
    assert ev and ev[0]["by"] == "dashboard" and ev[0]["status"] == "Applied"
