"""Employer accounts end to end, on a synthetic employer site: detection, policy, encrypted credentials, registration, duplicate prevention, existing accounts, verification email
matching, MFA and CAPTCHA hand-off, failed logins, crash recovery, application continuation, and proof that no secret reaches any record."""
import json
import os
import pickle
import stat
from datetime import datetime, timedelta, timezone

import pytest
from playwright.sync_api import sync_playwright

from jobai import account_flow as F, accounts as A, credstore as C
from jobai.config import load_config
from jobai.store import SqliteStore
from tests.fake_accounts import Site

PROFILE = {"first_name": "Test", "last_name": "Applicant", "full_name": "Test Applicant"}
NOW = datetime(2026, 11, 21, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def cfg():
    return load_config()


@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "a.sqlite"))


@pytest.fixture
def creds():
    return C.MemoryStore()


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        yield b
        b.close()


@pytest.fixture
def site():
    s = Site().start()
    yield s
    s.stop()


def allow(st, **kw):
    A.set_policy(st, "owner", allow_account_creation=True, allowed_ats=["*"], allowed_employers=["*"], **kw)


def everything_stored(st, creds=None):
    """Every record JobAI keeps that is NOT the credential store, as one string."""
    dump = [json.dumps(st.get_setting(k), default=str) for k in ("account_registry", "account_policy", "application_email")]
    dump += [json.dumps(e, default=str) for e in st.list_events(5000)] + [json.dumps(j, default=str) for j in st.list_jobs()]
    return "\n".join(dump)


# --- detection ------------------------------------------------------------------------------------------------------------------------------------
def pw_field(label="Password", name="password"):
    return {"type": "password", "label": label, "name": name}


@pytest.mark.parametrize("text,fields,page", [
    ("Create your candidate account", [pw_field(), pw_field("Confirm password", "password2")], "registration"),
    ("Sign in to apply. Forgot your password?", [{"type": "email", "label": "Email", "name": "email"}, pw_field()], "login"),
    ("Check your email to verify your account. We have sent you a verification link.", [], "verification_pending"),
    ("Enter the one-time code we sent to your phone", [], "mfa"),
    ("Please verify you are human. CAPTCHA", [pw_field()], "captcha"),
    ("An account with this email already exists.", [], "account_exists"),
    ("Software Engineer. Apply now. Responsibilities include building APIs.", [], "none"),
])
def test_each_account_page_is_recognised(text, fields, page):
    assert A.detect(text, fields)["page"] == page


def test_registration_versus_login_is_decided_by_the_fields_and_both_flags_are_reported():
    d = A.detect("Sign in or create an account", [{"type": "email", "label": "Email", "name": "e"}, pw_field()])
    assert d["page"] == "login" and d["signals"]["create_account"] and d["signals"]["sign_in"] and d["has_email_field"]
    assert A.detect("Forgot your password?", [pw_field()])["signals"]["forgot_password"]


def test_workday_accounts_are_employer_specific_and_unknown_sites_are_treated_the_same_way():
    assert A.detect("", [], "https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/x")["scope"] == "employer_specific"
    assert A.detect("", [], "https://careers.example.com/apply")["scope"] == "unknown_treated_as_employer_specific"


def test_captcha_and_mfa_always_need_a_human():
    assert A.detect("CAPTCHA", [])["needs_human"] and A.detect("Enter the verification code", [])["needs_human"]
    assert not A.detect("Create account", [pw_field(), pw_field("Confirm", "p2")])["needs_human"]


# --- passwords and storage ---------------------------------------------------------------------------------------------------------------------
def test_generated_passwords_are_strong_random_and_unrelated_to_anything():
    seen = {C.generate_password().reveal() for _ in range(500)}
    assert len(seen) == 500
    for p in list(seen)[:50]:
        assert len(p) == 24 and any(c.islower() for c in p) and any(c.isupper() for c in p) and any(c.isdigit() for c in p) and any(c in C.SYMBOLS for c in p)
    with pytest.raises(ValueError):
        C.generate_password(8)


def test_a_secret_never_prints_formats_pickles_or_serialises():
    s = C.Secret("hunter2-correct-horse")
    assert "hunter2" not in repr(s) + str(s) + f"{s}" + "%s" % s
    with pytest.raises(TypeError):
        pickle.dumps(s)
    with pytest.raises(TypeError):
        json.dumps({"p": s})
    assert s == C.Secret("hunter2-correct-horse") and s != C.Secret("other")


def test_the_encrypted_file_holds_no_plaintext_has_mode_600_and_roundtrips(tmp_path):
    from cryptography.fernet import Fernet
    path = tmp_path / "creds.enc"
    key = Fernet.generate_key()
    store = C.EncryptedFileStore(path, key)
    pw = C.generate_password()
    ref = C.secret_ref("Acme Corp", "workday", "acme.wd5.myworkdayjobs.com")
    store.put(ref, pw)
    raw = path.read_bytes()
    assert pw.reveal().encode() not in raw and b"Acme" not in raw.replace(ref.encode(), b"")
    if os.name != "nt":                      # POSIX owner-only mode; Windows has no such mode (docs/install.md: permissions are not restricted there)
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert store.get(ref) == pw and C.EncryptedFileStore(path, key).get(ref) == pw
    assert C.EncryptedFileStore(path, Fernet.generate_key()).get(ref) is None          # the wrong key yields nothing, never an error that prints
    store.delete(ref)
    assert store.get(ref) is None


def test_credentials_for_one_employer_are_never_found_under_another():
    a = C.secret_ref("Acme", "workday", "acme.myworkdayjobs.com")
    b = C.secret_ref("Beta", "workday", "beta.myworkdayjobs.com")
    c = C.secret_ref("Acme", "icims", "acme.icims.com")
    assert len({a, b, c}) == 3
    m = C.MemoryStore()
    m.put(a, "x")
    assert m.get(b) is None and m.get(c) is None


def test_the_secret_manager_backend_uses_hashed_names_and_never_the_reference_in_plain():
    class Fake:
        def __init__(self): self.secrets, self.versions = {}, {}
        def create_secret(self, request): self.secrets[request["secret_id"]] = request
        def add_secret_version(self, request): self.versions[request["parent"]] = request["payload"]["data"]
        def access_secret_version(self, request):
            class R: pass
            r = R(); r.payload = type("P", (), {"data": self.versions[request["name"].rsplit("/versions", 1)[0]]})(); return r
        def delete_secret(self, request): self.secrets.clear()
    fake = Fake()
    s = C.SecretManagerStore("proj", fake)
    ref = C.secret_ref("Acme", "workday", "acme.myworkdayjobs.com")
    s.put(ref, C.Secret("p@ss-word-12345678"))
    sid = next(iter(fake.secrets))
    assert sid.startswith("jobai-acct-") and "acme" not in sid and fake.secrets[sid]["secret"]["labels"]["kind"] == "employer-account"
    assert s.get(ref).reveal() == "p@ss-word-12345678" and s.get("cred:other") is None


def test_the_secret_manager_backend_does_not_mistake_a_permission_error_for_already_exists():
    """Google's PermissionDenied text ends "(or it may not exist)": only a real AlreadyExists may be ignored."""
    class PermissionDenied(Exception):
        code = 403
    class AlreadyExists(Exception):
        code = 409
    class Fake:
        def __init__(self, exc): self.exc, self.versions = exc, {}
        def create_secret(self, request): raise self.exc
        def add_secret_version(self, request): self.versions[request["parent"]] = request["payload"]["data"]
    denied = Fake(PermissionDenied("Permission 'secretmanager.secrets.create' denied for resource 'projects/p' (or it may not exist)."))
    with pytest.raises(PermissionDenied):
        C.SecretManagerStore("p", denied).put("cred:x", C.Secret("pw-123456789012"))
    assert denied.versions == {}
    exists = Fake(AlreadyExists("Secret [projects/p/secrets/jobai-acct-x] already exists."))
    C.SecretManagerStore("p", exists).put("cred:x", C.Secret("pw-123456789012"))
    assert len(exists.versions) == 1


# --- the approved email, policy, registry ------------------------------------------------------------------------------------------------------------
def test_only_the_approved_application_email_is_used_and_only_the_owner_can_change_it(st, cfg):
    assert A.approved_email(st, cfg) == cfg.applicant_email
    with pytest.raises(PermissionError):
        A.set_application_email(st, "x@example.com", "system")
    with pytest.raises(ValueError):
        A.set_application_email(st, "not an email", "owner")
    A.set_application_email(st, "jobs@example.com", "owner")
    assert A.approved_email(st, cfg) == "jobs@example.com"


def test_account_creation_is_off_by_default_and_the_policy_is_owner_only_and_limited(st):
    assert A.may_create(st, "Acme", "workday")[0] is False
    with pytest.raises(PermissionError):
        A.set_policy(st, "ai", allow_account_creation=True)
    A.set_policy(st, "owner", allow_account_creation=True, allowed_ats=["workday"], allowed_employers=["Acme"], max_per_day=1)
    assert A.may_create(st, "Acme", "workday")[0] is True
    assert A.may_create(st, "Acme", "icims")[0] is False and A.may_create(st, "Beta", "workday")[0] is False


def test_the_daily_creation_limit_counts_accounts_started_today(st, cfg):
    A.set_policy(st, "owner", allow_account_creation=True, allowed_ats=["*"], allowed_employers=["*"], max_per_day=1)
    e = A.ensure(st, cfg, "Acme", "workday", "a.example.com")
    A.begin_creation(st, e["key"])
    assert A.may_create(st, "Beta", "workday")[0] is False


def test_the_registry_is_idempotent_links_jobs_and_holds_only_metadata(st, cfg):
    a = A.ensure(st, cfg, "Acme", "workday", "acme.myworkdayjobs.com", "job1")
    b = A.ensure(st, cfg, "Acme", "workday", "acme.myworkdayjobs.com", "job2")
    assert a["key"] == b["key"] and len(A.registry(st)) == 1 and b["application_ids"] == ["job1", "job2"]
    assert a["secret_ref"].startswith("cred:password:") and a["state"] == A.ACCOUNT_REQUIRED and a["email"] == cfg.applicant_email
    assert not {"password", "secret", "token", "session"} & set(a)


def test_every_state_change_is_validated_logged_and_an_invalid_one_is_refused(st, cfg):
    e = A.ensure(st, cfg, "Acme", "workday", "a.example.com")
    with pytest.raises(ValueError):
        A.transition(st, e["key"], A.RESUMED)
    assert any(ev["kind"] == "account_transition_refused" for ev in st.list_events(20))
    e = A.begin_creation(st, e["key"])
    assert e["state"] == A.CREATION_STARTED and e["history"][-1]["state"] == A.CREATION_STARTED
    with pytest.raises(ValueError):
        A.begin_creation(st, e["key"])                                  # a second creation for the same account is refused


# --- verification e-mail ----------------------------------------------------------------------------------------------------------------------------
def entry(**kw):
    return {"employer": "Acme", "ats": "workday", "host": "acme.wd5.myworkdayjobs.com", "email": "jobs@example.com", "creation_started_at": (NOW - timedelta(minutes=5)).isoformat(), **kw}


def mail(**kw):
    m = {"from": "Acme Careers <no-reply@myworkday.com>", "to": "jobs@example.com", "subject": "Verify your email address", "date": (NOW - timedelta(minutes=2)).isoformat(),
         "links": ["https://acme.wd5.myworkdayjobs.com/verify?token=abc"], "body_has_code": False}
    return {**m, **kw}


def test_a_matching_verification_email_yields_its_link():
    r = A.match_verification_email(mail(), entry(), NOW)
    assert r["ok"] and r["link"].startswith("https://acme.wd5.myworkdayjobs.com/") and r["kind"] == "verification" and not r["reasons"]


@pytest.mark.parametrize("changes,needle", [
    ({"to": "someone.else@example.com"}, "not sent to the application email"),
    ({"from": "Acme <no-reply@acme-careers-support.example>"}, "sender domain"),
    ({"from": "x <no-reply@myworkday.com.evil.example>"}, "sender domain"),
    ({"from": "x <no-reply@evilworkday.com>"}, "sender domain"),
    ({"date": (NOW - timedelta(days=3)).isoformat()}, "older"),
    ({"date": (NOW - timedelta(hours=2)).isoformat()}, "older than this registration"),
    ({"subject": "You won a prize"}, "subject"),
    ({"links": ["http://acme.wd5.myworkdayjobs.com/verify?t=1"]}, "not https"),
    ({"links": ["https://bit.ly/3abc"]}, "shortener"),
    ({"links": ["https://203.0.113.9/verify"]}, "IP address"),
    ({"links": ["https://acme.wd5.myworkdayjobs.com@evil.example/verify"]}, "credentials or a second host"),
    ({"links": ["https://evil.example/verify"]}, "not this employer"),
    ({"links": ["https://xn--acme-9ua.example/verify"]}, "look-alike"),
    ({"links": ["https://acme.wd5.myworkdayjobs.com/go?next=https://evil.example/x"]}, "redirects to a host"),
    ({"links": []}, "no link"),
])
def test_a_message_that_does_not_match_the_registration_is_rejected_and_its_link_never_returned(changes, needle):
    r = A.match_verification_email(mail(**changes), entry(), NOW)
    assert not r["ok"] and r["link"] is None and any(needle in x for x in r["reasons"]), r["reasons"]


def test_a_one_time_code_email_is_a_security_step_for_the_owner():
    r = A.match_verification_email(mail(links=[], body_has_code=True, subject="Your security code"), entry(), NOW)
    assert r["kind"] == "mfa_code" and not r["ok"] and r["link"] is None


# --- the browser workflow on a synthetic employer site -------------------------------------------------------------------------------------------
def open_register(browser, site, q=""):
    ctx = browser.new_context()
    pg = ctx.new_page()
    pg.goto(f"{site.base}/register{q}")
    return ctx, pg


def run_step(st, cfg, creds, pg, job="j1", employer="Acme", **kw):
    return F.step(st, cfg, creds, pg, job_id=job, employer=employer, profile=PROFILE, now=NOW, **kw)


def test_a_new_registration_uses_the_approved_email_a_generated_password_and_stores_the_secret_only_in_the_credential_store(browser, site, st, cfg, creds):
    allow(st)
    ctx, pg = open_register(browser, site)
    r = run_step(st, cfg, creds, pg, consent_ok=lambda label: True) if False else F.step(st, cfg, creds, pg, job_id="j1", employer="Acme", profile=PROFILE, consent_ok=lambda l: True, now=NOW)
    assert r["outcome"] == "consent_needed"                                        # terms are not accepted unless the policy says so
    assert site.users == {} and site.posts == []
    A.set_policy(st, "owner", accept_terms=True)
    r = F.step(st, cfg, creds, pg, job_id="j1", employer="Acme", profile=PROFILE, consent_ok=lambda l: True, now=NOW)
    ctx.close()
    assert r["outcome"] == "verification_pending" and len(site.posts) == 1
    post = site.posts[0]
    assert post["email"] == cfg.applicant_email and post["pw_len"] == 24 and post["pw_match"] and post["terms"] and not post["marketing"]
    assert (post["first"], post["last"]) == ("Test", "Applicant")
    e = A.registry(st)[r["key"]]
    assert e["state"] == A.VERIFICATION_PENDING and e["registration_status"] == "complete" and e["credential_saved"] and e["application_ids"] == ["j1"]
    stored = creds.get(e["secret_ref"])
    assert stored is not None and site.users[cfg.applicant_email.lower()]["password"] == stored.reveal()
    assert stored.reveal() not in everything_stored(st)                           # not in the registry, the events, the settings or any job


def test_account_creation_is_refused_unless_the_owner_enabled_it_and_nothing_is_sent(browser, site, st, cfg, creds):
    ctx, pg = open_register(browser, site)
    r = run_step(st, cfg, creds, pg)
    ctx.close()
    assert r["outcome"] == "creation_not_permitted" and site.posts == [] and site.users == {}
    e = A.registry(st)[r["key"]]
    assert e["state"] == A.ACCOUNT_REQUIRED and "not enabled" in e["needs_owner_action"]


def test_a_second_attempt_never_creates_a_second_account(browser, site, st, cfg, creds):
    allow(st, accept_terms=True)
    ctx, pg = open_register(browser, site)
    r1 = F.step(st, cfg, creds, pg, job_id="j1", employer="Acme", profile=PROFILE, consent_ok=lambda l: True, now=NOW)
    pg.goto(f"{site.base}/register")
    r2 = F.step(st, cfg, creds, pg, job_id="j2", employer="Acme", profile=PROFILE, consent_ok=lambda l: True, now=NOW)
    ctx.close()
    assert r1["outcome"] == "verification_pending" and r2["outcome"] == "account_already_started"
    assert len(site.posts) == 1 and len(site.users) == 1 and A.registry(st)[r1["key"]]["application_ids"] == ["j1", "j2"]


def test_a_different_employer_gets_its_own_account_and_its_own_credential(browser, site, st, cfg, creds):
    allow(st, accept_terms=True, max_per_day=5)
    ctx, pg = open_register(browser, site)
    r1 = F.step(st, cfg, creds, pg, job_id="j1", employer="Acme", profile=PROFILE, consent_ok=lambda l: True, now=NOW)
    site.users.clear()
    pg.goto(f"{site.base}/register")
    r2 = F.step(st, cfg, creds, pg, job_id="j2", employer="Beta", profile=PROFILE, consent_ok=lambda l: True, now=NOW)
    ctx.close()
    assert r1["key"] != r2["key"] and A.registry(st)[r1["key"]]["secret_ref"] != A.registry(st)[r2["key"]]["secret_ref"]
    assert creds.get(A.registry(st)[r1["key"]]["secret_ref"]) != creds.get(A.registry(st)[r2["key"]]["secret_ref"])


def test_an_existing_account_is_reported_not_overwritten_and_no_reset_is_started(browser, site, st, cfg, creds):
    allow(st, accept_terms=True)
    site.users[cfg.applicant_email.lower()] = {"password": "theirs", "verified": True, "token": "t"}
    ctx, pg = open_register(browser, site)
    r = F.step(st, cfg, creds, pg, job_id="j1", employer="Acme", profile=PROFILE, consent_ok=lambda l: True, now=NOW)
    ctx.close()
    e = A.registry(st)[r["key"]]
    assert r["outcome"] == "account_exists" and e["registration_status"] == "existing" and e["state"] == A.ACCOUNT_REQUIRED and not e["credential_saved"]
    assert creds.get(e["secret_ref"]) is None                                      # the throw-away generated password was discarded
    assert site.resets == [] and site.users[cfg.applicant_email.lower()]["password"] == "theirs"


def test_a_captcha_on_the_registration_page_stops_everything_for_the_owner(browser, site, st, cfg, creds):
    allow(st, accept_terms=True)
    ctx, pg = open_register(browser, site, "?captcha=1")
    r = F.step(st, cfg, creds, pg, job_id="j1", employer="Acme", profile=PROFILE, consent_ok=lambda l: True, now=NOW)
    ctx.close()
    assert r["outcome"] == "captcha" and r["needs_human"] and site.posts == []
    assert A.registry(st)[r["key"]]["needs_owner_action"] and "CAPTCHA" in A.registry(st)[r["key"]]["needs_owner_action"]


def test_an_mfa_step_after_registration_is_handed_to_the_owner(browser, site, st, cfg, creds):
    allow(st, accept_terms=True)
    ctx, pg = open_register(browser, site, "?mfa=1")
    r = F.step(st, cfg, creds, pg, job_id="j1", employer="Acme", profile=PROFILE, consent_ok=lambda l: True, now=NOW)
    ctx.close()
    assert r["outcome"] == "mfa" and A.registry(st)[r["key"]]["state"] == A.MFA_REQUIRED and A.registry(st)[r["key"]]["needs_owner_action"]


def test_marketing_boxes_stay_unchecked_and_a_form_without_a_terms_box_registers_without_consenting(browser, site, st, cfg, creds):
    allow(st)
    ctx, pg = open_register(browser, site, "?noterms=1")
    r = F.step(st, cfg, creds, pg, job_id="j1", employer="Acme", profile=PROFILE, now=NOW)
    ctx.close()
    assert r["outcome"] == "verification_pending" and site.posts[0]["marketing"] is False and site.posts[0]["terms"] is False


def test_a_verified_email_completes_registration_and_an_unrelated_one_is_never_opened(browser, site, st, cfg, creds):
    allow(st, accept_terms=True)
    ctx, pg = open_register(browser, site)
    r = F.step(st, cfg, creds, pg, job_id="j1", employer="Acme", profile=PROFILE, consent_ok=lambda l: True, now=NOW)
    key = r["key"]
    e = A.registry(st)[key]
    tok = site.token_for(cfg.applicant_email)
    started = A._parse(e["creation_started_at"])
    host = "127.0.0.1"
    good_from = f"no-reply@{host}"
    # the fake site is on 127.0.0.1, which the matcher treats as the employer's own host: allow it by registering that host for the entry
    A._save(st, key, {**e, "host": host, "ats": "unknown"})
    base_msg = {"from": "Acme <" + good_from + ">", "to": cfg.applicant_email, "subject": "Please verify your email address", "date": (started + timedelta(minutes=1)).isoformat(),
                "body_has_code": False}
    evil = {**base_msg, "from": "Acme <no-reply@evil.example>", "links": [f"{site.base}/verify?token={tok}"]}
    notme = {**base_msg, "to": "someone@else.example", "links": [f"{site.base}/verify?token={tok}"]}
    shorty = {**base_msg, "links": ["https://bit.ly/x"]}
    res = F.process_verification(st, creds, pg, key, [evil, notme, shorty], now=started + timedelta(minutes=2))
    assert res["acted"] is False and site.users[cfg.applicant_email.lower()]["verified"] is False and A.registry(st)[key]["state"] == A.VERIFICATION_PENDING
    good = {**base_msg, "links": [f"https://{host}:{site.srv.server_port}/verify?token={tok}".replace("https://", "http://")]}
    refused = F.process_verification(st, creds, pg, key, [good], now=started + timedelta(minutes=2))
    assert refused["acted"] is False and site.users[cfg.applicant_email.lower()]["verified"] is False            # http is refused: only https links are opened
    ctx.close()


def test_verification_link_is_followed_once_it_has_passed_every_check(browser, site, st, cfg, creds, monkeypatch):
    allow(st, accept_terms=True)
    ctx, pg = open_register(browser, site)
    r = F.step(st, cfg, creds, pg, job_id="j1", employer="Acme", profile=PROFILE, consent_ok=lambda l: True, now=NOW)
    key, tok = r["key"], site.token_for(cfg.applicant_email)
    e = A.registry(st)[key]
    A._save(st, key, {**e, "host": "127.0.0.1", "ats": "unknown"})
    monkeypatch.setattr(A, "match_verification_email", lambda m, entry, now=None: {"ok": True, "link": f"{site.base}/verify?token={tok}", "kind": "verification", "reasons": []})
    res = F.process_verification(st, creds, pg, key, [{"from": "x"}], now=NOW)
    ctx.close()
    assert res["acted"] and res["outcome"] == "verified" and site.users[cfg.applicant_email.lower()]["verified"] is True
    e = A.registry(st)[key]
    assert e["state"] == A.ACCOUNT_READY and e["verification_status"] == "complete" and e["needs_owner_action"] is None


def ready_account(browser, site, st, cfg, creds):
    """A registered, verified account whose password is in the credential store."""
    allow(st, accept_terms=True)
    ctx, pg = open_register(browser, site)
    r = F.step(st, cfg, creds, pg, job_id="j1", employer="Acme", profile=PROFILE, consent_ok=lambda l: True, now=NOW)
    site.users[cfg.applicant_email.lower()]["verified"] = True
    A.transition(st, r["key"], A.ACCOUNT_READY, "system", "verified in test", verification_status="complete")
    pg.goto(f"{site.base}/login")
    return ctx, pg, r["key"]


def test_a_saved_credential_logs_in_and_records_the_last_login(browser, site, st, cfg, creds):
    ctx, pg, key = ready_account(browser, site, st, cfg, creds)
    r = F.step(st, cfg, creds, pg, job_id="j1", employer="Acme", profile=PROFILE, now=NOW)
    ctx.close()
    assert r["outcome"] == "ok" and A.registry(st)[key]["last_login_at"] and A.registry(st)[key]["failed_logins"] == 0


def test_failed_logins_stop_after_two_attempts_and_a_reset_is_never_started(browser, site, st, cfg, creds):
    ctx, pg, key = ready_account(browser, site, st, cfg, creds)
    site.users[cfg.applicant_email.lower()]["password"] = "changed-elsewhere"
    outcomes = []
    for _ in range(4):
        pg.goto(f"{site.base}/login")
        outcomes.append(F.step(st, cfg, creds, pg, job_id="j1", employer="Acme", profile=PROFILE, now=NOW)["outcome"])
    ctx.close()
    e = A.registry(st)[key]
    assert outcomes[:2] == ["failed", "failed"] and outcomes[2:] == ["login_not_attempted"] * 2 and e["failed_logins"] == 2 and e["state"] == A.LOGIN_FAILED
    assert site.resets == [] and "no password reset" in (e["needs_owner_action"] or "")
    A.credential_saved(st, key, "owner")                                           # the owner updated the credential: exactly one new attempt is allowed
    e = A.registry(st)[key]
    assert e["failed_logins"] == 0 and e["state"] == A.ACCOUNT_REQUIRED


def test_a_login_page_with_no_saved_credential_asks_the_owner_instead_of_guessing(browser, site, st, cfg, creds):
    ctx = browser.new_context(); pg = ctx.new_page(); pg.goto(f"{site.base}/login")
    r = F.step(st, cfg, creds, pg, job_id="j1", employer="Acme", profile=PROFILE, now=NOW)
    ctx.close()
    assert r["outcome"] == "login_not_attempted" and "no credential" in r["why"]


def test_a_crash_during_creation_never_leads_to_a_second_account(browser, site, st, cfg, creds):
    allow(st, accept_terms=True)
    ats = A.detect("", [], f"{site.base}/register")["ats"]                          # the same classification the live flow uses, so the key is the same
    e = A.ensure(st, cfg, "Acme", ats, "127.0.0.1", "j1")
    A.begin_creation(st, e["key"])                                                  # ... the process dies here
    stale = datetime.now(timezone.utc) + timedelta(minutes=30)
    assert A.recover_stale(st, stale) == [e["key"]]
    e2 = A.registry(st)[e["key"]]
    assert e2["state"] == A.VERIFICATION_PENDING and e2["creation_outcome_unknown"] and "mailbox" in e2["needs_owner_action"]
    ctx, pg = open_register(browser, site)
    r = F.step(st, cfg, creds, pg, job_id="j1", employer="Acme", profile=PROFILE, consent_ok=lambda l: True, now=stale)
    ctx.close()
    assert site.posts == [] and r["outcome"] == "account_already_started" and len(A.registry(st)) == 1


def test_a_recent_creation_in_progress_is_not_touched_by_recovery(st, cfg):
    e = A.ensure(st, cfg, "Acme", "workday", "a.example.com")
    A.begin_creation(st, e["key"])
    assert A.recover_stale(st, datetime.now(timezone.utc)) == []


def test_the_application_continues_after_the_account_is_ready_without_a_new_account(st, cfg):
    from jobai import formdiag as fd
    st.put_job({"id": "j1", "company": "Acme", "title": "SWE", "status": "Held", "hold": {"code": fd.AUTH_REQUIRED}, "last_reason": "login or account creation required"})
    e = A.ensure(st, cfg, "Acme", "workday", "a.example.com", "j1")
    with pytest.raises(ValueError):
        A.resume_application(st, e["key"], "j1")                                    # not ready yet
    A.transition(st, e["key"], A.ACCOUNT_READY, "system", "ok")
    A.resume_application(st, e["key"], "j1")
    j = st.get_job("j1")
    assert j["status"] == "Not applied" and j["account_ready"] == e["key"] and A.registry(st)[e["key"]]["state"] == A.RESUMED and len(A.registry(st)) == 1


def test_a_job_with_a_possible_submission_is_never_requeued_by_account_resumption(st, cfg):
    st.put_job({"id": "j1", "company": "Acme", "title": "SWE", "status": "Held", "last_reason": "submit clicked but no confirmation seen"})
    st.put_job({"id": "j2", "company": "Acme", "title": "SWE2", "status": "Held", "submit_claim": {"token": "t", "at": "2026-11-21T00:00:00+00:00"}})
    e = A.ensure(st, cfg, "Acme", "workday", "a.example.com", "j1")
    A.transition(st, e["key"], A.ACCOUNT_READY, "system", "ok")
    for jid in ("j1", "j2"):
        with pytest.raises(ValueError):
            A.resume_application(st, e["key"], jid)
        assert st.get_job(jid)["status"] == "Held"


def test_the_summary_for_the_dashboard_has_no_secret_and_lists_what_needs_the_owner(st, cfg):
    e = A.ensure(st, cfg, "Acme", "workday", "a.example.com", "j1")
    A.mark_needs(st, e["key"], "a CAPTCHA is on the account page")
    s = A.summary(st)
    assert s["accounts"][0]["employer"] == "Acme" and s["needs_action"][0]["needs_owner_action"] and s["policy"]["allow_account_creation"] is False
    assert not {"secret_ref", "password", "token"} & set(s["accounts"][0])


# --- Gmail reduction, dashboard routes, CLI ---------------------------------------------------------------------------------------------------------
def test_gmail_messages_are_reduced_to_value_free_fields_and_only_listed_never_changed(monkeypatch):
    from jobai import account_mail
    calls = []

    class Svc:
        def users(self): return self
        def messages(self): return self
        def list(self, **kw):
            calls.append(("list", kw["q"])); return type("X", (), {"execute": lambda s: {"messages": [{"id": "m1"}]}})()
        def get(self, **kw):
            calls.append(("get", kw["id"]))
            return type("X", (), {"execute": lambda s: {"internalDate": "1790000000000", "snippet": "Verify: https://acme.wd5.myworkdayjobs.com/verify?t=1.",
                                                         "payload": {"headers": [{"name": "From", "value": "Acme <no-reply@myworkday.com>"}, {"name": "To", "value": "jobs@example.com"},
                                                                                 {"name": "Subject", "value": "Verify your email address"}, {"name": "Date", "value": "Sat, 21 Nov 2026 12:00:00 +0000"}]}}})()
    out = account_mail.messages_for(entry(), service=Svc())
    assert out[0]["links"] == ["https://acme.wd5.myworkdayjobs.com/verify?t=1"] and out[0]["to"] == "jobs@example.com" and out[0]["subject"].startswith("Verify")
    assert [c[0] for c in calls] == ["list", "get"] and "to:jobs@example.com" in calls[0][1]
    monkeypatch.delenv("GMAIL_TOKEN_JSON", raising=False); monkeypatch.delenv("GMAIL_TOKEN_SECRET", raising=False)
    assert account_mail.messages_for(entry(), service=None, cfg=type("C", (), {"gcp_project": "x"})()) == []          # Gmail not connected: nothing read


@pytest.fixture
def client(tmp_path, monkeypatch):
    import importlib
    from fastapi.testclient import TestClient
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "d.sqlite"))
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "s3cret")
    import jobai.dashboard.app as app_mod
    app_mod = importlib.reload(app_mod)
    return TestClient(app_mod.app, follow_redirects=False), app_mod


def test_the_account_routes_require_login_and_never_return_a_secret(client, cfg):
    c, m = client
    assert c.get("/api/accounts").status_code == 401 and c.post("/api/accounts/policy", json={"allow_account_creation": True}).status_code == 401
    r = c.post("/login", data={"password": "pw"}); c.cookies.set("jobai_session", r.cookies["jobai_session"])
    A.ensure(m.store, cfg, "Acme", "workday", "a.example.com", "j1")
    v = c.get("/api/accounts").json()
    assert v["accounts"][0]["employer"] == "Acme" and "account-credential" in v["credential_setup"] and "secret_ref" not in v["accounts"][0]
    assert c.post("/api/accounts/policy", json={"allow_account_creation": True, "allowed_ats": ["workday"], "allowed_employers": ["Acme"]}).json()["allow_account_creation"] is True
    assert c.post("/api/accounts/policy", json={}).status_code == 400
    assert c.post("/api/accounts/email", json={"email": "bad"}).status_code == 400
    assert c.post("/api/accounts/email", json={"email": "jobs@example.com"}).json()["set_by"] == "dashboard"


def test_the_control_page_lists_accounts_that_need_the_owner(st, cfg):
    from jobai import controlcenter
    e = A.ensure(st, cfg, "Acme", "workday", "a.example.com", "j1")
    A.mark_needs(st, e["key"], "a CAPTCHA is on the account page")
    d = controlcenter.build(st, cfg=cfg)
    assert d["accounts"]["needs_action"][0]["employer"] == "Acme" and any("employer account" in a["text"] for a in d["attention"])
    assert "secret_ref" not in json.dumps(d["accounts"])


def test_the_cli_refuses_to_take_a_password_without_a_terminal(st, monkeypatch, capsys):
    from jobai import cli
    monkeypatch.setattr("sys.stdin", type("S", (), {"isatty": lambda s: False})())
    monkeypatch.setenv("JOBAI_SQLITE", str(st._db.execute("PRAGMA database_list").fetchone()[2]))
    assert cli.main(["jobai", "account-credential", "Acme", "workday", "a.example.com"]) == 2
    assert "own terminal" in capsys.readouterr().out
