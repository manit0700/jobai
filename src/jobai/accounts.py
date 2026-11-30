"""Employer accounts: detect what a site is asking for, decide whether JobAI may create or use an account, keep a registry (metadata only), move each account through a durable
state machine, and match verification emails to the registration they belong to.

Rules that hold throughout:
  * Account creation is OFF until the owner enables it, per ATS and employer, with a daily limit (`account_policy`). Detection and hand-off work regardless.
  * An account belongs to ONE employer on ONE ATS host. Credentials for one employer are never tried on another.
  * Only the approved application e-mail address is used; nothing is invented, aliased or substituted.
  * The registry holds metadata and a reference to the secret, never a password, token or session. See credstore.py.
  * CAPTCHA, MFA and any security-sensitive challenge go to the owner. A password reset is never started without their approval. Failed logins are not repeated.
  * A verification e-mail is acted on only after it matches the registration (recipient, sender family, time, link host); anything else is ignored.
  * A crash never causes a second account: an interrupted creation becomes 'verification pending with outcome unknown' and waits for the mailbox or the owner."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

from .store import now_iso

REGISTRY, POLICY, EMAIL_KEY = "account_registry", "account_policy", "application_email"
ACCOUNT_REQUIRED, CREATION_STARTED, VERIFICATION_PENDING = "ACCOUNT_REQUIRED", "ACCOUNT_CREATION_STARTED", "EMAIL_VERIFICATION_PENDING"
MFA_REQUIRED, ACCOUNT_READY, LOGIN_FAILED, RESUMED = "MFA_REQUIRED", "ACCOUNT_READY", "LOGIN_FAILED", "APPLICATION_RESUMED"
STATES = (ACCOUNT_REQUIRED, CREATION_STARTED, VERIFICATION_PENDING, MFA_REQUIRED, ACCOUNT_READY, LOGIN_FAILED, RESUMED)
NEXT = {
    ACCOUNT_REQUIRED: {CREATION_STARTED, ACCOUNT_READY, LOGIN_FAILED},
    CREATION_STARTED: {VERIFICATION_PENDING, MFA_REQUIRED, ACCOUNT_READY, ACCOUNT_REQUIRED, LOGIN_FAILED},
    VERIFICATION_PENDING: {ACCOUNT_READY, MFA_REQUIRED, LOGIN_FAILED, ACCOUNT_REQUIRED},
    MFA_REQUIRED: {ACCOUNT_READY, LOGIN_FAILED, ACCOUNT_REQUIRED},
    ACCOUNT_READY: {RESUMED, LOGIN_FAILED, MFA_REQUIRED},
    LOGIN_FAILED: {ACCOUNT_READY, ACCOUNT_REQUIRED},
    RESUMED: {ACCOUNT_READY, LOGIN_FAILED},
}
STALE_CREATION_MIN = 15
MAX_FAILED_LOGINS = 2                                  # then no more attempts until the owner fixes the credential
HUMANS = ("owner", "dashboard", "cli")
EMPLOYER_SPECIFIC = {"workday", "icims", "taleo", "oracle", "successfactors", "avature"}     # each employer's portal has its own accounts

# --- what a page is asking for --------------------------------------------------------------------------------------------------------------------
SIGNALS = {
    "create_account": r"create (an? |your )?(new )?(candidate )?account|sign[- ]?up|\bregister\b|new (user|candidate)|join (our|the) talent",
    "sign_in": r"sign[- ]?in|log[- ]?in|returning (user|candidate)|existing (user|account)",
    "forgot_password": r"forgot (your |my )?password|reset (your )?password|trouble (signing|logging) in",
    "email_verification": r"verify (your )?e-?mail|verification (link|email)|check your (e-?mail|inbox)|confirm your e-?mail|(we've|we have) sent (you )?(an? )?(e-?mail|link)",
    "mfa": r"verification code|one[- ]time (code|password|passcode)|two[- ]factor|\b2fa\b|multi[- ]factor|authenticator app|security code|enter the code",
    "captcha": r"captcha|i'?m not a robot|verify (that )?you are (a )?human|turnstile|are you human",
    "account_exists": r"already (have an? )?(account|registered)|(e-?mail|user(name)?) (is |address )?already (in use|exists|registered|taken)|account (with this e-?mail )?already exists",
}


def detect(text: str, fields: list[dict] | None = None, url: str = "") -> dict:
    """What the page is: registration, login, verification pending, mfa, captcha, account_exists or none, with every signal found. Pure: no browser, no network."""
    t = " ".join((text or "").lower().split())
    sig = {k: bool(re.search(rx, t, re.I)) for k, rx in SIGNALS.items()}
    f = fields or []
    n_pw = sum(1 for x in f if str(x.get("type")) == "password")
    has_email = any(str(x.get("type")) == "email" or re.search(r"e-?mail|username|user name", f"{x.get('label')} {x.get('name')}", re.I) for x in f)
    confirm = any(re.search(r"confirm|re-?enter|verify password|repeat", f"{x.get('label')} {x.get('name')}", re.I) for x in f if str(x.get("type")) == "password")
    if sig["captcha"]:
        page = "captcha"
    elif sig["account_exists"]:
        page = "account_exists"
    elif sig["email_verification"] and n_pw == 0:
        page = "verification_pending"
    elif sig["mfa"] and n_pw == 0:
        page = "mfa"
    elif n_pw >= 2 or confirm or (n_pw == 1 and sig["create_account"] and not re.search(r"sign[- ]?in to|log[- ]?in to", t) and not sig["sign_in"]):
        page = "registration"
    elif n_pw == 1 or (sig["sign_in"] and has_email and n_pw >= 1):
        page = "login"
    else:
        page = "none"
    host = (urlsplit(url).hostname or "").lower() if url else ""
    from .sourcing import detect_ats
    ats = detect_ats(url) if url else "unknown"
    scope = "employer_specific" if ats in EMPLOYER_SPECIFIC else "unknown_treated_as_employer_specific"
    return {"page": page, "signals": sig, "password_fields": n_pw, "has_email_field": has_email, "ats": ats, "host": host, "scope": scope,
            "needs_human": page in ("captcha", "mfa") or sig["captcha"] or sig["mfa"]}


# --- policy and the approved e-mail ------------------------------------------------------------------------------------------------------------
def policy(store) -> dict:
    return {"allow_account_creation": False, "allowed_ats": [], "allowed_employers": [], "max_per_day": 3, "accept_terms": False, **(store.get_setting(POLICY, {}) or {})}


def set_policy(store, by: str, **changes) -> dict:
    if by not in HUMANS:
        raise PermissionError("only the owner can change the account-creation policy")
    p = {**policy(store), **{k: v for k, v in changes.items() if k in ("allow_account_creation", "allowed_ats", "allowed_employers", "max_per_day", "accept_terms")},
         "approved_by": by, "approved_at": now_iso()}
    store.set_setting(POLICY, p)
    store.add_event(None, "account_policy", by=by, **{k: p[k] for k in ("allow_account_creation", "allowed_ats", "allowed_employers", "max_per_day", "accept_terms")})
    return p


def approved_email(store, cfg) -> str:
    """The one address used for employer accounts: the applicant profile's job-application email. A different one is used only if the owner set it explicitly."""
    return (store.get_setting(EMAIL_KEY) or {}).get("email") or cfg.applicant_email


def set_application_email(store, email: str, by: str) -> dict:
    if by not in HUMANS:
        raise PermissionError("only the owner can set the application email")
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email or ""):
        raise ValueError("not an email address")
    rec = {"email": email.strip(), "set_by": by, "set_at": now_iso()}
    store.set_setting(EMAIL_KEY, rec)
    store.add_event(None, "application_email_set", by=by)
    return rec


def may_create(store, employer: str, ats: str, now: datetime | None = None) -> tuple[bool, str]:
    p = policy(store)
    if not p["allow_account_creation"]:
        return False, "account creation is not enabled: the owner has not approved an account-creation policy"
    if "*" not in p["allowed_ats"] and ats not in p["allowed_ats"]:
        return False, f"the owner has not allowed account creation on {ats}"
    if "*" not in p["allowed_employers"] and employer.lower() not in [e.lower() for e in p["allowed_employers"]]:
        return False, f"the owner has not allowed account creation at {employer}"
    now = now or datetime.now(timezone.utc)
    today = sum(1 for e in registry(store).values() if _parse(e.get("creation_started_at")) and _parse(e["creation_started_at"]).date() == now.date())
    if today >= int(p["max_per_day"]):
        return False, f"the daily limit of {p['max_per_day']} new accounts is reached"
    return True, "allowed by the owner's account-creation policy"


# --- the registry (metadata only) ---------------------------------------------------------------------------------------------------------------------
def _parse(ts):
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def key_for(employer: str, ats: str, host: str) -> str:
    slug = lambda s: "".join(c if c.isalnum() else "-" for c in (s or "").lower()).strip("-")        # noqa: E731
    return f"{slug(employer)}|{slug(ats)}|{slug(host)}"


def registry(store) -> dict:
    return store.get_setting(REGISTRY, {}) or {}


def _save(store, key: str, entry: dict) -> dict:
    book = dict(registry(store))
    book[key] = entry
    store.set_setting(REGISTRY, book)
    return entry


def ensure(store, cfg, employer: str, ats: str, host: str, job_id: str | None = None) -> dict:
    """The registry entry for this employer account, created in ACCOUNT_REQUIRED if new. Idempotent: calling it again for the same employer never makes a second entry, and an existing
    entry is returned as it is. The job is linked so the application can be resumed after the account is ready."""
    from .credstore import secret_ref
    key = key_for(employer, ats, host)
    e = registry(store).get(key)
    if e is None:
        e = {"key": key, "employer": employer, "ats": ats, "host": host, "email": approved_email(store, cfg), "secret_ref": secret_ref(employer, ats, host), "credential_saved": False, "state": ACCOUNT_REQUIRED,
             "registration_status": "not_started", "verification_status": "not_started", "last_login_at": None, "failed_logins": 0, "application_ids": [], "needs_owner_action": None,
             "created_at": now_iso(), "history": [{"at": now_iso(), "state": ACCOUNT_REQUIRED, "by": "system", "note": "account required by the application"}]}
    if job_id and job_id not in e["application_ids"]:
        e["application_ids"] = e["application_ids"] + [job_id]
    _save(store, key, e)
    return e


def transition(store, key: str, to: str, by: str = "system", note: str = "", **fields) -> dict:
    e = registry(store).get(key)
    if e is None:
        raise KeyError(key)
    if to not in NEXT.get(e["state"], set()) and to != e["state"]:
        store.add_event(None, "account_transition_refused", key=key, frm=e["state"], to=to)
        raise ValueError(f"cannot move an account from {e['state']} to {to}")
    e = {**e, **fields, "state": to, "history": (e.get("history") or [])[-29:] + [{"at": now_iso(), "state": to, "by": by, "note": note[:200]}]}
    _save(store, key, e)
    store.add_event(None, "account_state", key=key, state=to, by=by, note=note[:200])           # no secret, no email body, no link
    return e


def begin_creation(store, key: str, by: str = "system") -> dict:
    """Claim the creation of this account. Refuses when one was already started or exists, so a retry, a second worker or a recovered crash never makes a duplicate."""
    e = registry(store)[key]
    if e["registration_status"] != "not_started" or e["state"] not in (ACCOUNT_REQUIRED,):
        raise ValueError(f"an account for {e['employer']} on {e['ats']} was already started ({e['state']}); no second one is created")
    return transition(store, key, CREATION_STARTED, by, "registration started", registration_status="started", creation_started_at=now_iso())


def recover_stale(store, now: datetime | None = None, max_min: int = STALE_CREATION_MIN) -> list[str]:
    """A creation that was started and never finished (a crash) becomes 'verification pending, outcome unknown'. It waits for the mailbox or the owner; it is never started again."""
    now = now or datetime.now(timezone.utc)
    out = []
    for key, e in registry(store).items():
        at = _parse(e.get("creation_started_at"))
        if e["state"] == CREATION_STARTED and at and now - at > timedelta(minutes=max_min):
            transition(store, key, VERIFICATION_PENDING, "system", "creation was interrupted; the outcome is unknown", verification_status="pending", creation_outcome_unknown=True,
                       needs_owner_action="check the application mailbox for a verification email from this employer; no second account will be created")
            out.append(key)
    return out


def login_allowed(e: dict) -> bool:
    """A login is attempted only when a credential is saved, fewer than two attempts have failed, and the account is not waiting on verification or MFA."""
    return bool(e.get("credential_saved")) and e["failed_logins"] < MAX_FAILED_LOGINS and e["state"] in (ACCOUNT_REQUIRED, ACCOUNT_READY, LOGIN_FAILED, RESUMED)


def credential_saved(store, key: str, by: str) -> dict:
    """The owner (or the creation flow) stored a credential under this entry's reference. After a failed login this re-arms the account for one new attempt."""
    e = registry(store)[key]
    e = _save(store, key, {**e, "credential_saved": True, "failed_logins": 0})
    if e["state"] == LOGIN_FAILED:
        e = transition(store, key, ACCOUNT_REQUIRED, by, "credential updated by the owner", needs_owner_action=None)
    store.add_event(None, "account_credential_saved", key=key, by=by)                  # the fact only; never the value
    return e


def login_result(store, key: str, ok: bool, by: str = "system") -> dict:
    e = registry(store)[key]
    if ok:
        return transition(store, key, ACCOUNT_READY, by, "login succeeded", last_login_at=now_iso(), failed_logins=0, needs_owner_action=None) if e["state"] != ACCOUNT_READY else _save(
            store, key, {**e, "last_login_at": now_iso(), "failed_logins": 0, "needs_owner_action": None})
    n = e["failed_logins"] + 1
    return transition(store, key, LOGIN_FAILED, by, f"login failed ({n})", failed_logins=n, needs_owner_action="the saved credential did not work: update it with `python -m jobai.cli account-credential`; "
                      "no password reset is started without your approval")


def mark_needs(store, key: str, what: str, state: str | None = None) -> dict:
    e = registry(store)[key]
    return transition(store, key, state, "system", what, needs_owner_action=what) if state and state != e["state"] else _save(store, key, {**e, "needs_owner_action": what})


def resume_application(store, key: str, job_id: str, by: str = "system") -> dict:
    """The account is ready: let the original application continue. Never creates an account, and re-queues the job only when no submission can exist."""
    from . import reconcile
    from .store import set_status
    e = registry(store)[key]
    if e["state"] not in (ACCOUNT_READY, RESUMED):
        raise ValueError("the account is not ready")
    j = store.get_job(job_id)
    if j is None:
        raise KeyError(job_id)
    if j.get("submit_claim") or reconcile.submission_may_exist(j):
        raise ValueError("a submission may already exist for this job; it is never re-queued here")
    if j.get("status") in ("Held", "Manual"):
        set_status(store, job_id, "Not applied", last_reason="", hold=None, account_ready=key)
    if e["state"] == ACCOUNT_READY:
        e = transition(store, key, RESUMED, by, f"application {job_id} resumed")
    store.add_event(job_id, "application_resumed", account=key)
    return e


# --- verification e-mail ----------------------------------------------------------------------------------------------------------------------------
SENDER_FAMILIES = {"workday": ("myworkday.com", "workday.com", "myworkdayjobs.com"), "icims": ("icims.com",), "greenhouse": ("greenhouse.io", "greenhouse-mail.io"),
                   "lever": ("lever.co",), "smartrecruiters": ("smartrecruiters.com",), "ashby": ("ashbyhq.com",), "oracle": ("oracle.com", "oraclecloud.com", "taleo.net"),
                   "taleo": ("taleo.net", "oracle.com"), "workable": ("workable.com",), "jazzhr": ("applytojob.com", "jazz.co"), "avature": ("avature.net",)}
SHORTENERS = {"bit.ly", "t.co", "tinyurl.com", "goo.gl", "ow.ly", "is.gd", "buff.ly", "rebrand.ly", "cutt.ly"}
VERIFY_SUBJECT = re.compile(r"verify|confirm|activate|welcome|complete (your )?(registration|account)|e-?mail address", re.I)


def _host_ok(host: str, allowed: set[str]) -> bool:
    return any(host == a or host.endswith("." + a) for a in allowed)


def link_problem(u: str, allowed: set[str]) -> str | None:
    """Why a link in an e-mail may not be followed (None = it may): https only; no credentials, IP addresses, look-alike hosts or shorteners;
    the host, and any redirect target in the query, must belong to `allowed`."""
    p = urlsplit(u)
    h = (p.hostname or "").lower()
    if p.scheme != "https":
        return "not https"
    if p.username or "@" in (p.netloc or ""):
        return "credentials or a second host inside the address"
    if re.fullmatch(r"[\d.]+|\[[0-9a-f:]+\]", h):
        return "an IP address, not a company host"
    if "xn--" in h:
        return "an internationalised look-alike host"
    if h in SHORTENERS:
        return "a link shortener"
    if not _host_ok(h, allowed):
        return f"host {h} is not this employer's or ATS's"
    for vals in parse_qs(p.query).values():                          # a redirect target must be allowed too
        for v in vals:
            if v.startswith("http") and not _host_ok((urlsplit(v).hostname or "").lower(), allowed):
                return "it redirects to a host that is not this employer's or ATS's"
    return None


def match_verification_email(msg: dict, entry: dict, now: datetime | None = None, max_age_h: int = 24) -> dict:
    """Is this e-mail the verification for THIS registration? msg = {from, to, subject, date (iso), links: [url, ...], body_has_code: bool}. Returns {ok, link, kind, reasons}; kind is
    'verification', 'mfa_code' (escalate to the owner) or 'unrelated'. A link is returned only when every check passes."""
    now = now or datetime.now(timezone.utc)
    why = []
    to = str(msg.get("to") or "").lower()
    if entry["email"].lower() not in to:
        why.append("the message was not sent to the application email used for this registration")
    sender = re.sub(r".*<([^>]+)>.*", r"\1", str(msg.get("from") or "")).lower().strip()
    sdom = sender.rsplit("@", 1)[-1] if "@" in sender else ""
    employer_root = ".".join(entry["host"].split(".")[-2:]) if entry.get("host") else ""
    allowed = set(SENDER_FAMILIES.get(entry["ats"], ())) | ({employer_root} if employer_root else set())
    if not sdom or not _host_ok(sdom, allowed):
        why.append(f"the sender domain {sdom or 'unknown'} does not belong to {entry['ats']} or {entry['employer']}")
    sent = _parse(msg.get("date"))
    started = _parse(entry.get("creation_started_at"))
    if not sent or (started and sent < started - timedelta(minutes=5)) or (sent and now - sent > timedelta(hours=max_age_h)):
        why.append("the message is older than this registration or too old to act on")
    if msg.get("body_has_code") and not msg.get("links"):
        return {"ok": False, "link": None, "kind": "mfa_code", "reasons": why + ["a one-time code is a security step for the owner"]}
    if not VERIFY_SUBJECT.search(str(msg.get("subject") or "")):
        why.append("the subject does not look like an account verification")
    link_why, good = [], None
    for u in msg.get("links") or []:
        bad = link_problem(u, allowed | ({entry["host"]} if entry.get("host") else set()))
        if bad:
            link_why.append(f"link rejected: {bad}")
        elif good is None:
            good = u
    if good is None:
        why += link_why or ["the message has no link"]
    ok = not why and good is not None
    return {"ok": ok, "link": good if ok else None, "kind": "verification" if ok else ("unrelated" if why else "verification"), "reasons": why}


def summary(store) -> dict:
    """For the dashboard: accounts and what needs the owner. Never a password, token, session or link."""
    rows = []
    for e in registry(store).values():
        rows.append({k: e.get(k) for k in ("key", "employer", "ats", "host", "email", "state", "registration_status", "verification_status", "last_login_at", "failed_logins",
                                           "application_ids", "needs_owner_action", "creation_outcome_unknown", "credential_saved")})
    pol = policy(store)
    return {"accounts": rows, "policy": {k: pol[k] for k in ("allow_account_creation", "allowed_ats", "allowed_employers", "max_per_day", "accept_terms")},
            "needs_action": [r for r in rows if r["needs_owner_action"] or r["state"] in (LOGIN_FAILED, MFA_REQUIRED)],
            "by_state": {s: sum(1 for r in rows if r["state"] == s) for s in STATES}}
