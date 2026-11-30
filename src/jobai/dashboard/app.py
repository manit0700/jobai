"""Dashboard: application record, funnel, pace, budget, queues, recruiter drafts.

This module builds the app and owns everything that decides who may use it: the sign-in, the session cookie, the private link, the
cross-site refusal and security headers, the loopback-only passwordless mode, and the budget-alert push. The data routes live in
routes_jobs.py, routes_settings.py, routes_agents.py and owner_api.py; each is registered here behind the dashboard login, in the order
the routes were first written (the order Starlette tries them). Those modules read `store`, `cfg`, `_fetcher` and `_agents_cache`
from this module on every call, so reloading it (as the tests do) gives them the new store and config."""
from __future__ import annotations

import base64
import logging
import re
import hashlib
import json
import hmac
import secrets
import time
from pathlib import Path

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .. import budget
from ..config import DEFAULT_SESSION_SECRET, is_loopback, load_config
from .. import reconcile
from ..store import open_store
from . import routes_agents, routes_jobs, routes_settings
from .routes_jobs import summary  # noqa: F401 - kept importable from this module (tests call it here)

cfg = load_config()


class _RedactLinkToken(logging.Filter):
    """The private link used to carry its token in the URL path, which servers log. Whatever is logged keeps the route and loses the token."""
    _PATH = re.compile(r"/open/[^\s\"?]+")

    def filter(self, record: logging.LogRecord) -> bool:
        record.args = tuple(self._PATH.sub("/open/[redacted]", a) if isinstance(a, str) else a for a in (record.args or ()))
        if isinstance(record.msg, str):
            record.msg = self._PATH.sub("/open/[redacted]", record.msg)
        return True


logging.getLogger("uvicorn.access").addFilter(_RedactLinkToken())


class Throttle:
    """Too many failed sign-ins from one client lock that client out for a while. In memory, per instance: it slows guessing, it is not the lock."""
    def __init__(self, limit: int = 10, window: float = 600.0, lock: float = 900.0):
        self.limit, self.window, self.lock = limit, window, lock
        self._fails: dict[str, list[float]] = {}
        self._until: dict[str, float] = {}

    def wait(self, key: str, now: float | None = None) -> int:
        now = time.time() if now is None else now
        return max(0, int(self._until.get(key, 0) - now))

    def fail(self, key: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        recent = [t for t in self._fails.get(key, []) if now - t < self.window] + [now]
        self._fails[key] = recent[-self.limit:]
        if len(recent) >= self.limit:
            self._until[key] = now + self.lock
            self._fails[key] = []
        if len(self._fails) > 5000:                         # bounded memory
            self._fails.clear(); self._until.clear()

    def ok(self, key: str) -> None:
        self._fails.pop(key, None)


throttle = Throttle()


def _client(request: Request) -> str:
    """The caller's address. Behind Google's front end the LAST X-Forwarded-For entry is the real one; earlier ones can be forged."""
    xff = [p.strip() for p in request.headers.get("x-forwarded-for", "").split(",") if p.strip()]
    return xff[-1] if xff else (request.client.host if request.client else "?")


def _same(a: str, b: str) -> bool:
    """Constant-time comparison that cannot raise on non-ASCII input."""
    return secrets.compare_digest(str(a).encode("utf-8", "replace"), str(b).encode("utf-8", "replace"))


class CachedStore:
    """Cache the full job list for a short time so dashboard polling costs few Firestore reads."""
    def __init__(self, inner, ttl: float = 45.0):
        self._inner, self._ttl, self._c, self._t = inner, ttl, None, 0.0

    def list_jobs(self, status=None):
        if self._c is None or time.time() - self._t > self._ttl:
            self._c, self._t = self._inner.list_jobs(), time.time()
        if status is None:
            return list(self._c)
        wanted = {status} if isinstance(status, str) else set(status)
        return [j for j in self._c if j["status"] in wanted]

    def put_job(self, job):
        self._c = None
        return self._inner.put_job(job)

    def __getattr__(self, name):
        return getattr(self._inner, name)


store = CachedStore(open_store(cfg))
app = FastAPI(title="Job sprint dashboard", docs_url=None, redoc_url=None, openapi_url=None)       # no public map of the API
HTML = (Path(__file__).parent / "index.html").read_text(encoding="utf-8")
AGENTS_HTML = (Path(__file__).parent / "agents.html").read_text(encoding="utf-8")
CONTROL_HTML = (Path(__file__).parent / "control.html").read_text(encoding="utf-8")
HANDOFF_HTML = (Path(__file__).parent / "handoff.html").read_text(encoding="utf-8")
APP_HTML = (Path(__file__).parent / "app.html").read_text(encoding="utf-8") if (Path(__file__).parent / "app.html").exists() else "<h1>app.html missing</h1>"
LOGIN = """<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><title>Sign in · JobAI</title>
<style>:root{--bg:#f6f7f9;--surface:#fff;--text:#14181f;--muted:#4b5565;--line:#c9d0da;--brand:#2f4bd8;--on:#fff;--bad:#9b1c1c}
@media (prefers-color-scheme:dark){:root{--bg:#0e1117;--surface:#161b24;--text:#e8ecf3;--muted:#a7b0bf;--line:#2c3544;--brand:#8da2ff;--on:#0b1020;--bad:#ff9d9d}}
body{font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;display:grid;place-items:center;min-height:100vh;margin:0;background:var(--bg);color:var(--text)}
main{width:min(380px,90vw);background:var(--surface);border:1px solid var(--line);border-radius:14px;padding:28px}h1{margin:0 0 4px;font-size:1.5rem}p{margin:0 0 16px;color:var(--muted)}
form{display:grid;gap:12px}label{font-weight:600}input,button{font:inherit;min-height:44px;padding:10px 12px;border-radius:10px;border:1px solid var(--line);background:var(--surface);color:inherit}
button{background:var(--brand);color:var(--on);border-color:var(--brand);font-weight:600;cursor:pointer}:focus-visible{outline:3px solid var(--brand);outline-offset:2px}.err{color:var(--bad);margin:0}</style>
<main><h1>JobAI</h1><p>Sign in to continue.</p><form method=post action=/login><label for=pw>Password</label>
<input id=pw type=password name=password autocomplete=current-password autofocus required>%s<button type=submit>Sign in</button></form></main>"""


# ---- auth: HMAC cookie; fails closed in the cloud when no password is set --------
def _sign(exp: int) -> str:
    return f"{exp}.{hmac.new(cfg.session_secret.encode(), str(exp).encode(), hashlib.sha256).hexdigest()}"


def _valid(tok: str | None) -> bool:
    try:
        exp, sig = (tok or "").split(".")
        return int(exp) > time.time() and _same(sig, _sign(int(exp)).split(".")[1])
    except (ValueError, TypeError):
        return False


def _local_caller(request: Request) -> bool:
    """The TCP peer is this computer. Forwarded headers are ignored, so a caller cannot claim to be local.
    A peer that is not an IP address at all (the in-process test client, a Unix socket) is not a network caller."""
    import ipaddress
    peer = request.client.host if request.client else ""
    try:
        ipaddress.ip_address(peer.strip("[]"))
    except ValueError:
        return True
    return is_loopback(peer) and _loopback_name(request.headers.get("host", ""))


def _loopback_name(host_header: str) -> bool:
    """The name the caller asked for (the Host header) is this computer's: 127.0.0.1, localhost or [::1], any port. A web page whose own name was
    re-pointed at 127.0.0.1 (DNS rebinding) reaches this server from this computer, but with its own name in Host; without a password it is refused.
    A request with no Host header at all (HTTP/1.0) is judged by its peer alone."""
    from urllib.parse import urlsplit
    host = str(host_header or "").strip()
    if not host:
        return True
    try:
        name = urlsplit(f"//{host}").hostname or ""
    except ValueError:
        return False
    return is_loopback(name)


def authed(request: Request) -> None:
    if cfg.open_dashboard:
        return                                             # owner chose no password: anyone with the address can open it
    if not cfg.dashboard_password:
        if cfg.store == "firestore":
            raise HTTPException(503, "DASHBOARD_PASSWORD is not set")
        if not is_loopback(cfg.host) or not _local_caller(request):
            raise HTTPException(403, "this dashboard has no password, so it answers only on this computer (127.0.0.1)")
        return                                             # local, loopback only, no password
    if (cfg.store == "firestore" or not is_loopback(cfg.host)) and cfg.session_secret == DEFAULT_SESSION_SECRET:
        raise HTTPException(503, "SESSION_SECRET is not set")     # the default secret is public: a cookie signed with it proves nothing
    if not _valid(request.cookies.get("jobai_session")):
        raise HTTPException(401)


@app.exception_handler(401)
async def _unauth(request: Request, exc):
    if request.url.path.startswith("/api"):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return RedirectResponse("/login")


@app.get("/login", response_class=HTMLResponse)
def login_page():
    if cfg.open_dashboard:
        return RedirectResponse("/")
    return LOGIN % ""


def _cross_origin(request: Request) -> bool:
    """A browser request from another site: its Origin (or, without one, its Referer) names a host other than this one.
    A request with neither header (curl, scripts, tests) is not judged here; the login still applies to it."""
    src = request.headers.get("origin") or request.headers.get("referer")
    if not src:
        return False
    from urllib.parse import urlsplit
    try:
        theirs = urlsplit(src).netloc.lower()
    except ValueError:
        return True
    return not theirs or theirs != request.headers.get("host", "").lower()


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path.startswith("/api/") and _cross_origin(request):
        r = JSONResponse({"error": "cross-site request refused"}, status_code=403)       # another site cannot press the owner's buttons with the owner's cookie
    else:
        r = await call_next(request)
    r.headers.setdefault("Cache-Control", "no-store")           # applicant data is never kept by a browser cache or a proxy
    r.headers["X-Frame-Options"] = "DENY"                       # the pages cannot be framed, so a buttons-under-a-mask attack has nowhere to run
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Referrer-Policy"] = "no-referrer"
    return r


def _locked(request: Request):
    wait = throttle.wait(_client(request))
    if wait:
        raise HTTPException(429, "too many attempts", headers={"Retry-After": str(wait)})


def _session_cookie(r, days: int):
    r.set_cookie("jobai_session", _sign(int(time.time()) + days * 86400), httponly=True, secure=cfg.store == "firestore", samesite="lax", max_age=days * 86400)
    return r


@app.post("/login")
def login(request: Request, password: str = Form("")):
    _locked(request)
    if cfg.dashboard_password and _same(password, cfg.dashboard_password):
        throttle.ok(_client(request))
        return _session_cookie(RedirectResponse("/", status_code=303), 14)
    throttle.fail(_client(request))
    return HTMLResponse(LOGIN % "<p class=err role=alert>Wrong password</p>", status_code=401)


OPEN_PAGE = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><title>Signing in</title>
<style>body{font:16px system-ui;display:grid;place-items:center;min-height:100vh;margin:0;background:#0f1115;color:#e8eaed}</style>
<p id=m>Signing in...</p>
<script>
const t=location.hash.slice(1);history.replaceState(null,'','/open');
fetch('/open',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:'token='+encodeURIComponent(t),credentials:'same-origin'})
 .then(r=>{if(r.ok)location='/';else document.getElementById('m').textContent=r.status===429?'Too many attempts. Try again later.':'That link is not valid.'})
 .catch(()=>{document.getElementById('m').textContent='Could not reach the server.'});
</script>"""


@app.get("/open", response_class=HTMLResponse)
def open_page():
    """The private link, token in the part of the address after '#': browsers never send that part to a server, so it is not logged anywhere."""
    return OPEN_PAGE


@app.post("/open")
def open_with_token(request: Request, token: str = Form("")):
    _locked(request)
    if not cfg.link_token or not _same(token, cfg.link_token):
        throttle.fail(_client(request))
        raise HTTPException(404)
    throttle.ok(_client(request))
    return _session_cookie(JSONResponse({"ok": True}), 180)


@app.get("/open/{token}")
def open_link(request: Request, token: str):
    """The old private link, token in the path. Kept so an existing bookmark keeps working until it is replaced; the token reaches request logs,
    so replace it with the /open#<token> form, then switch this off (DASHBOARD_LEGACY_LINK=false) and rotate the token."""
    _locked(request)
    if not cfg.legacy_link or not cfg.link_token or not _same(token, cfg.link_token):
        throttle.fail(_client(request))
        raise HTTPException(404)
    throttle.ok(_client(request))
    return _session_cookie(RedirectResponse("/", status_code=303), 180)


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/", response_class=HTMLResponse, dependencies=[Depends(authed)])
def index():
    return HTML


# ---- data routes: each route group is registered here behind the login, at the place its routes were first written --------------------------------
def _fetcher():
    """Gmail search for the applicant mailbox, or None when Gmail is not authorized."""
    from ..gmail_sync import _service
    try:
        svc = _service(cfg)
    except Exception:  # noqa: BLE001 - an expired token must not break the dashboard
        return None
    return reconcile.gmail_fetcher(svc, cfg.applicant_email) if svc else None


_agents_cache: dict = {"t": 0.0, "v": None}        # the /api/agents result for 20 seconds (routes_agents.py); a reload empties it

routes_jobs.router.register(app, authed)          # summary, jobs, approvals, recovery, holds, pause, files


@app.post("/internal/budget-alert")
async def budget_alert(request: Request):
    """Cloud Billing budget -> Pub/Sub push. Independent backstop that pauses everything."""
    try:
        from google.auth.transport import requests as greq
        from google.oauth2 import id_token
        tok = request.headers.get("authorization", "").split(" ")[-1]
        claims = id_token.verify_oauth2_token(tok, greq.Request(), audience=__import__("os").getenv("SERVICE_URL"))
        if claims.get("email") != __import__("os").getenv("BUDGET_PUSH_SA"):
            raise ValueError("wrong sender")
    except Exception:
        raise HTTPException(403)
    try:
        msg = (await request.json())["message"]["data"]
        data = json.loads(base64.b64decode(msg))
    except Exception:  # noqa: BLE001 - malformed push: acknowledge so Pub/Sub does not retry forever
        return {"stopped": False, "note": "unparseable"}
    return {"stopped": budget.from_gcp_notification(store, data)}


# ---- pages ----------------------------------------------------------------------------------------------------------------
@app.get("/agents", response_class=HTMLResponse, dependencies=[Depends(authed)])
def agents_page():
    return AGENTS_HTML


@app.get("/control", response_class=HTMLResponse, dependencies=[Depends(authed)])
def control_page():
    return CONTROL_HTML


@app.get("/handoff", response_class=HTMLResponse, dependencies=[Depends(authed)])
def handoff_page():
    return HANDOFF_HTML


routes_jobs.queue_router.register(app, authed)    # handoff queue, not submitted
routes_settings.router.register(app, authed)      # immigration answers, accounts, recruiters, status


@app.get("/app", response_class=HTMLResponse, dependencies=[Depends(authed)])
def app_page():
    return APP_HTML


routes_settings.pilot_router.register(app, authed)    # pilot, notifications


# --- owner API: writing policy, held answer drafts, per-job readiness, exclusions (owner_api.py) ---------------------------------------------------
from . import owner_api as _owner_api  # noqa: E402 - registered after the routes above so a fixed path is matched before a pattern

_owner_api.register(app, lambda: store, authed, cfg)

# --- mail health and mail events (mail_api.py), funnel/limits/states summary (analytics_api.py): read-only, behind the same login ---------------
from . import analytics_api as _analytics_api, mail_api as _mail_api  # noqa: E402

_mail_api.register(app, lambda: store, authed, cfg)
_analytics_api.register(app, lambda: store, authed, cfg)

routes_agents.router.register(app, authed)        # control center, agents, teach, forget
