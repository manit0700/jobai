"""JOBAI_HOME, config.toml precedence, no personal defaults, empty applicant email fails closed, `serve` bind refusal, secret file modes.
Every test runs in a throwaway home (tmp_path) and a throwaway working directory: the real ~/.jobai is never read or written."""
import importlib
import inspect
import json
import os
import re
import stat
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from jobai import config, home

POSIX = os.name == "posix"
CLEAR = list(config.ENV.values()) + ["SESSION_SECRET", "DASHBOARD_PASSWORD", "DASHBOARD_LINK_TOKEN", "K_SERVICE",
                                     "GMAIL_TOKEN_JSON", "GMAIL_TOKEN_SECRET", "JOBAI_CRED_KEY"]


def mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    h = tmp_path / "home"
    monkeypatch.setenv("JOBAI_HOME", str(h))
    for k in CLEAR:
        monkeypatch.delenv(k, raising=False)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)                                     # no repo-relative data/jobai.sqlite here
    return h


def write_toml(h: Path, text: str) -> None:
    h.mkdir(parents=True, exist_ok=True)
    (h / "config.toml").write_text(text, encoding="utf-8")


# ---- home --------------------------------------------------------------------------------------------------------------
def test_home_is_JOBAI_HOME_else_dot_jobai(fresh, monkeypatch):
    assert home.jobai_home() == fresh
    monkeypatch.delenv("JOBAI_HOME")
    assert home.jobai_home() == Path.home() / ".jobai"


def test_ensure_home_makes_private_folders(fresh):
    h = home.ensure_home()
    for sub in home.SUBDIRS:
        assert (h / sub).is_dir()
        if POSIX:
            assert mode(h / sub) == 0o700
    if POSIX:
        assert mode(h) == 0o700
    assert home.secret_path("gmail_token.json") == h / "secrets" / "gmail_token.json"
    with pytest.raises(ValueError):
        home.secret_path("../escape")


@pytest.mark.skipif(not POSIX, reason="POSIX file modes")
def test_write_secret_is_0600_and_atomic(fresh):
    p = home.write_secret(home.secret_path("x.json"), "v1")
    assert mode(p) == 0o600 and mode(p.parent) == 0o700 and p.read_text(encoding="utf-8") == "v1"
    home.write_secret(p, "v2")
    assert p.read_text(encoding="utf-8") == "v2" and [f.name for f in p.parent.iterdir()] == ["x.json"]      # no temp file left behind


# ---- defaults: nothing personal ------------------------------------------------------------------------------------------
def test_defaults_hold_no_personal_values(fresh):
    c = config.load_config()
    assert c.gcp_project == "" and c.applicant_email == "" and c.bucket == ""
    assert c.target_interviews == 0 and not c.sprint_set and c.start_date == c.deadline == date.today()
    assert c.auto_submit is False and 0 < c.daily_cap <= 25 and c.store == "sqlite"
    assert c.host == "127.0.0.1"
    assert c.sqlite_path == str(fresh / "data" / "jobai.sqlite") and c.data_dir == str(fresh / "data")
    src = Path(config.__file__).read_text(encoding="utf-8")
    assert not re.search(r"[\w.+-]+@[\w-]+\.(com|org|net|edu)\b", src)                 # no email address
    assert not re.search(r"project-[0-9a-f]{8}-", src)                               # no GCP project id
    for personal in ("2026-11-14", "2027-01-14"):                                    # the test session's sprint dates are not code defaults
        assert personal not in src


def test_old_repo_relative_store_is_kept_when_it_exists(fresh):
    Path("data").mkdir()
    Path("data/jobai.sqlite").write_bytes(b"")
    c = config.load_config()
    assert Path(c.sqlite_path) == Path("data/jobai.sqlite") and c.data_dir == "data"          # str(Path) is data\\jobai.sqlite on Windows


def test_cloud_keeps_its_old_non_personal_defaults(fresh, monkeypatch):
    monkeypatch.setenv("JOBAI_STORE", "firestore")
    c = config.load_config()
    assert Path(c.sqlite_path) == Path("data/jobai.sqlite") and c.data_dir == "data" and c.host == "0.0.0.0"
    assert c.session_secret == config.DEFAULT_SESSION_SECRET          # the cloud dashboard refuses this one, as before
    assert not (fresh / "secrets" / "session_secret").exists()        # nothing is generated or written in the cloud


# ---- precedence: env > config.toml > default --------------------------------------------------------------------------------
def test_config_toml_then_env_wins(fresh, monkeypatch):
    write_toml(fresh, 'applicant_email = "ada@example.org"\ndaily_cap = 5\nsprint_start = 2027-02-01\nsprint_deadline = "2027-03-01"\n'
                      'target_interviews = 3\nhost = "127.0.0.1"\ndashboard_password = "from-toml"\nsession_secret = "from-toml-xxxxxxxxxxxxxxxxxxxxxxxx"\n'
                      '[llm]\nprovider = "none"\n')
    c = config.load_config()
    assert c.applicant_email == "ada@example.org" and c.daily_cap == 5 and c.target_interviews == 3
    assert c.sprint_set and c.start_date == date(2027, 2, 1) and c.deadline == date(2027, 3, 1)
    assert c.dashboard_password == "" and c.session_secret != "from-toml-xxxxxxxxxxxxxxxxxxxxxxxx"    # secrets never come from config.toml
    monkeypatch.setenv("DAILY_CAP", "7")
    monkeypatch.setenv("APPLICANT_EMAIL", "grace@example.org")
    c = config.load_config()
    assert c.daily_cap == 7 and c.applicant_email == "grace@example.org"


def test_bad_values_are_refused_by_name(fresh, monkeypatch):
    write_toml(fresh, 'daily_cap = "lots"\n')
    with pytest.raises(ValueError, match="daily_cap"):
        config.load_config()
    write_toml(fresh, 'sprint_start = "2027-03-01"\nsprint_deadline = "2027-02-01"\n')
    with pytest.raises(ValueError, match="sprint_deadline"):
        config.load_config()
    write_toml(fresh, "this is = = not toml")
    with pytest.raises(ValueError, match="config.toml"):
        config.load_config()


def test_one_sprint_date_alone_is_no_sprint(fresh, monkeypatch):
    monkeypatch.setenv("SPRINT_START", "2027-02-01")
    c = config.load_config()
    assert not c.sprint_set and c.start_date == c.deadline


# ---- session secret --------------------------------------------------------------------------------------------------------
def test_local_session_secret_is_generated_once_and_private(fresh):
    a = config.load_config().session_secret
    b = config.load_config().session_secret
    p = fresh / "secrets" / "session_secret"
    assert a == b and a != config.DEFAULT_SESSION_SECRET and len(a) >= 32 and p.is_file()
    if POSIX:
        assert mode(p) == 0o600 and mode(p.parent) == 0o700


def test_explicit_session_secret_wins(fresh, monkeypatch):
    monkeypatch.setenv("SESSION_SECRET", "s" * 40)
    assert config.load_config().session_secret == "s" * 40
    assert not (fresh / "secrets" / "session_secret").exists()


# ---- empty applicant email fails closed ---------------------------------------------------------------------------------------
def test_invalid_email_is_treated_as_not_configured(fresh, monkeypatch):
    for bad in ("nobody", "a@b", "@example.org", "a b@example.org", "a@@example.org"):
        monkeypatch.setenv("APPLICANT_EMAIL", bad)
        assert config.load_config().applicant_email == ""


def test_empty_applicant_email_accepts_no_mail():
    from jobai import confirmation
    for to in ("", "someone@example.org", "Someone <someone@example.org>", "a@example.org, b@example.net", '""'):
        assert confirmation.addressed_to(to, "") is False
        assert confirmation.addressed_to(to, None) is False
    assert confirmation.addressed_to("Ada <ada@example.org>", "ada@example.org") is True


def test_empty_applicant_email_gmail_fetcher_returns_nothing():
    from jobai import reconcile

    class Exec:
        def __init__(self, v): self.v = v
        def execute(self): return self.v

    class Msgs:
        def list(self, **k): return Exec({"messages": [{"id": "m1"}]})
        def get(self, **k): return Exec({"payload": {"headers": [{"name": "To", "value": "someone@example.org"}, {"name": "Subject", "value": "Thanks for applying"}]},
                                         "snippet": "", "internalDate": "0"})

    svc = SimpleNamespace(users=lambda: SimpleNamespace(messages=lambda: Msgs()))
    assert reconcile.gmail_fetcher(svc, "")("Acme", 0) == []


def test_empty_applicant_email_fails_the_resume_applicant_check(tmp_path, monkeypatch):
    from jobai import resume_gate
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(b"%PDF-1.4 placeholder")
    monkeypatch.setattr(resume_gate, "pdf_text", lambda p: f"{resume_gate.APPLICANT_NAME}\nstranger@example.org\n")
    monkeypatch.setattr(resume_gate, "_pages", lambda p: 1)                # only the applicant check is under test: no pdfinfo needed
    check = lambda email: next(c for c in resume_gate.verify({"id": "j"}, {"pdf": str(pdf)}, SimpleNamespace(applicant_email=email)) if c["name"] == "applicant")  # noqa: E731
    assert check("")["ok"] is False                                 # before: any one address passed when none was configured
    monkeypatch.setattr(resume_gate, "pdf_text", lambda p: f"{resume_gate.APPLICANT_NAME}\nada@example.org\n")
    assert check("")["ok"] is False and check("ada@example.org")["ok"] is True


# ---- serve: loopback by default, a password to go further -------------------------------------------------------------------
def _cfg(**kw):
    base = dict(store="sqlite", host="127.0.0.1", port=8080, dashboard_password="", session_secret="x" * 40)
    return SimpleNamespace(**(base | kw))


def test_serve_binds_loopback_by_default_with_a_notice():
    from jobai import cli
    host, port, refusal, notice = cli.serve_bind(_cfg(), ["jobai", "serve"])
    assert (host, port, refusal) == ("127.0.0.1", 8080, "") and "No dashboard password" in notice


@pytest.mark.parametrize("argv", [["jobai", "serve", "--host=0.0.0.0"], ["jobai", "serve", "--host", "192.168.1.20"]])
def test_serve_refuses_other_addresses_without_a_password(argv):
    from jobai import cli
    _, _, refusal, _ = cli.serve_bind(_cfg(), argv)
    assert refusal.startswith("refused") and "DASHBOARD_PASSWORD" in refusal


def test_serve_refuses_other_addresses_on_the_public_session_secret():
    from jobai import cli
    for secret in (config.DEFAULT_SESSION_SECRET, "", "short"):
        _, _, refusal, _ = cli.serve_bind(_cfg(dashboard_password="pw-123456", session_secret=secret), ["jobai", "serve", "--host=0.0.0.0"])
        assert "SESSION_SECRET" in refusal
    host, _, refusal, notice = cli.serve_bind(_cfg(dashboard_password="pw-123456"), ["jobai", "serve", "--host=0.0.0.0"])
    assert host == "0.0.0.0" and refusal == "" and "password is required" in notice
    assert "pw-123456" not in notice


def test_serve_host_from_env_and_bad_port(fresh, monkeypatch):
    from jobai import cli
    monkeypatch.setenv("JOBAI_HOST", "0.0.0.0")
    assert cli.serve_bind(config.load_config(), ["jobai", "serve"])[2].startswith("refused")
    assert cli.serve_bind(_cfg(), ["jobai", "serve", "--port=99999"])[2].startswith("refused")
    assert cli.serve_bind(_cfg(), ["jobai", "serve", "--port=9000"])[1] == 9000
    assert cli.serve_bind(_cfg(), ["jobai", "serve", "--host=::1"])[2] == ""


def test_serve_in_the_cloud_listens_everywhere_as_before(fresh, monkeypatch):
    from jobai import cli
    monkeypatch.setenv("JOBAI_STORE", "firestore")
    monkeypatch.setenv("PORT", "8080")
    host, port, refusal, _ = cli.serve_bind(config.load_config(), ["jobai", "serve"])
    assert (host, port, refusal) == ("0.0.0.0", 8080, "")


def test_serve_refusal_exits_before_uvicorn(fresh, monkeypatch, capsys):
    from jobai import cli
    import uvicorn
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: pytest.fail("uvicorn must not start"))
    monkeypatch.setenv("JOBAI_SQLITE", str(fresh / "s.sqlite"))
    assert cli.main(["jobai", "serve", "--host=0.0.0.0"]) == 2
    assert "refused" in capsys.readouterr().err


def test_console_script_entry_takes_no_arguments():
    from jobai import cli
    assert inspect.signature(cli.main).parameters["argv"].default is None


def test_loopback_detection():
    for h in ("127.0.0.1", "localhost", "::1", "[::1]", "127.0.0.2", "::ffff:127.0.0.1"):
        assert config.is_loopback(h), h
    for h in ("0.0.0.0", "::", "192.168.1.2", "example.org", ""):
        assert not config.is_loopback(h), h


# ---- the dashboard's own check when it has no password ---------------------------------------------------------------------
@pytest.fixture
def dash(fresh, monkeypatch):
    monkeypatch.setenv("JOBAI_SQLITE", str(fresh / "d.sqlite"))
    import jobai.dashboard.app as m
    return importlib.reload(m)


def _req(peer):
    return SimpleNamespace(client=SimpleNamespace(host=peer) if peer else None, cookies={}, headers={})


def test_passwordless_dashboard_answers_only_this_computer(dash, monkeypatch):
    from fastapi import HTTPException
    import dataclasses
    monkeypatch.setattr(dash, "cfg", dataclasses.replace(dash.cfg, dashboard_password="", open_dashboard=False, host="127.0.0.1"))
    for peer in ("127.0.0.1", "::1", "testclient", None):
        dash.authed(_req(peer))                                     # allowed
    for peer in ("192.168.1.9", "10.0.0.4", "8.8.8.8"):
        with pytest.raises(HTTPException) as e:
            dash.authed(_req(peer))
        assert e.value.status_code == 403
    monkeypatch.setattr(dash, "cfg", dataclasses.replace(dash.cfg, host="0.0.0.0"))
    with pytest.raises(HTTPException) as e:
        dash.authed(_req("127.0.0.1"))                              # listening beyond this computer with no password: nobody gets in
    assert e.value.status_code == 403


def test_passwordless_dashboard_ignores_forwarded_headers(dash, monkeypatch):
    from fastapi import HTTPException
    import dataclasses
    monkeypatch.setattr(dash, "cfg", dataclasses.replace(dash.cfg, dashboard_password="", open_dashboard=False, host="127.0.0.1"))
    r = _req("192.168.1.9")
    r.headers = {"x-forwarded-for": "127.0.0.1"}
    with pytest.raises(HTTPException):
        dash.authed(r)


def test_passwordless_dashboard_refuses_another_sites_name_even_from_this_computer(dash, monkeypatch):
    """DNS rebinding: a page on another site re-points its own name at 127.0.0.1. The TCP peer is this computer, the Origin matches the Host,
    but the Host is the other site's name: with no password that is refused, for reads and for button presses."""
    import dataclasses
    from fastapi.testclient import TestClient
    monkeypatch.setattr(dash, "cfg", dataclasses.replace(dash.cfg, dashboard_password="", open_dashboard=False, host="127.0.0.1"))
    for base, want in (("http://rebind.attacker.test:8080", 403), ("http://127.0.0.1:8080", 200), ("http://localhost:8080", 200), ("http://[::1]:8080", 200)):
        c = TestClient(dash.app, base_url=base, client=("127.0.0.1", 50123))
        origin = {"Origin": base}
        assert c.get("/api/jobs", headers=origin).status_code == want, base
        assert c.post("/api/pause", json={"paused": True}, headers=origin).status_code == want, base
    r = _req("127.0.0.1")
    r.headers = {"host": "rebind.attacker.test"}
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        dash.authed(r)
    assert e.value.status_code == 403


def test_no_sprint_shows_no_deadline_or_pace(dash, monkeypatch):
    import dataclasses
    from jobai import strategist
    c = dataclasses.replace(dash.cfg, sprint_set=False, start_date=date.today(), deadline=date.today(), target_interviews=0)
    f = strategist.funnel(dash.store, c)
    assert f["sprint_set"] is False and f["days_left"] is None and f["interviews_pace"] is None
    monkeypatch.setattr(dash, "cfg", c)
    s = dash.summary() if hasattr(dash, "summary") else None
    if s is not None:
        assert s["flags"]["deadline"] is None and s["flags"]["target"] is None and s["flags"]["sprint_set"] is False


# ---- Gmail token: local file, 0600, never printed -------------------------------------------------------------------------
def test_gmail_auth_local_token_is_private(fresh, monkeypatch):
    import gmail_auth
    monkeypatch.delenv("JOBAI_STORE", raising=False)
    assert gmail_auth.choose_mode(["x", "c.json"]) == "local"
    assert gmail_auth.choose_mode(["x", "c.json", "--cloud"]) == "cloud"
    monkeypatch.setenv("JOBAI_STORE", "firestore")
    assert gmail_auth.choose_mode(["x", "c.json"]) == "cloud" and gmail_auth.choose_mode(["x", "c.json", "--local"]) == "local"
    p = gmail_auth.save_local_token('{"refresh_token": "RT-SECRET-123"}')
    assert p == fresh / "secrets" / "gmail_token.json" and "RT-SECRET-123" in p.read_text(encoding="utf-8")
    if POSIX:
        assert mode(p) == 0o600 and mode(p.parent) == 0o700


def test_gmail_token_load_order_and_codes(fresh, monkeypatch, caplog):
    from jobai import gmail_sync
    cfg = SimpleNamespace(gcp_project="")
    svc, st = gmail_sync.load_service(cfg)
    assert svc is None and st["code"] == gmail_sync.GMAIL_NOT_CONFIGURED

    tok = home.write_secret(home.gmail_token_path(), "not json RT-SECRET-456")
    if POSIX:
        os.chmod(tok, 0o644)
    svc, st = gmail_sync.load_service(cfg)
    assert svc is None and st["code"] == gmail_sync.GMAIL_TOKEN_LOAD_ERROR and st["source"] == "local_file"
    assert "RT-SECRET-456" not in json.dumps(st) + caplog.text
    if POSIX:
        assert mode(tok) == 0o600                                   # a loose token file is tightened on read

    tok.write_text("", encoding="utf-8")
    assert gmail_sync.load_service(cfg)[1]["code"] == gmail_sync.GMAIL_TOKEN_LOAD_ERROR

    monkeypatch.setenv("GMAIL_TOKEN_JSON", "{broken")               # the environment comes first
    assert gmail_sync.load_service(cfg)[1]["source"] == "env"

    monkeypatch.delenv("GMAIL_TOKEN_JSON")
    tok.unlink()
    monkeypatch.setenv("GMAIL_TOKEN_SECRET", "GMAIL_TOKEN")         # then Secret Manager (no network: the client is replaced)
    import sys
    fake = SimpleNamespace(SecretManagerServiceClient=lambda: (_ for _ in ()).throw(PermissionError("nope")))
    monkeypatch.setitem(sys.modules, "google.cloud.secretmanager", fake)
    import google.cloud
    monkeypatch.setattr(google.cloud, "secretmanager", fake, raising=False)
    assert gmail_sync.load_service(cfg)[1]["source"] == "secret_manager"


# ---- credential store paths -----------------------------------------------------------------------------------------------------
def test_credstore_lives_under_secrets(fresh, monkeypatch, tmp_path):
    from jobai import credstore
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "userhome")
    assert credstore.key_path() == fresh / "secrets" / "cred.key"
    assert credstore.credentials_path() == fresh / "secrets" / "credentials.enc"
    legacy = tmp_path / "userhome" / ".jobai"
    legacy.mkdir(parents=True)
    (legacy / "cred.key").write_bytes(b"k")
    assert credstore.key_path() == legacy / "cred.key"              # an existing key from an older version keeps its saved passwords readable
    home.write_secret(home.secret_path("cred.key"), b"k2")
    assert credstore.key_path() == fresh / "secrets" / "cred.key"


@pytest.mark.skipif(not POSIX, reason="POSIX file modes")
def test_credstore_files_are_private(fresh, monkeypatch, tmp_path):
    pytest.importorskip("cryptography")
    from jobai import credstore
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "userhome")
    monkeypatch.setattr(credstore, "_keychain_key", lambda *a, **k: None)
    s = credstore.open_credential_store()
    s.put("ref", "pw")
    assert s.get("ref").reveal() == "pw"
    assert mode(credstore.key_path()) == 0o600 and mode(credstore.credentials_path()) == 0o600
    assert mode(fresh / "secrets") == 0o700


# ---- what `jobai init` writes ------------------------------------------------------------------------------------------------
def test_onboarding_config_toml_is_read(fresh, monkeypatch):
    write_toml(fresh, 'applicant_email = "ada@example.org"\nstore = "sqlite"\nauto_submit = false\ndaily_cap = 4\ntotal_limit = 40\n'
                      'allowed_ats = ["greenhouse"]\nupdate_check = true\n[dashboard]\nhost = "::1"\nport = 8765\n'
                      '[writing_policy]\nrequested_auto = []\nmax_words = 0\napplied = false\n[gmail]\nenabled = false\n[llm]\nprovider = "none"\n')
    c = config.load_config()
    assert (c.applicant_email, c.daily_cap, c.auto_submit, c.host, c.port) == ("ada@example.org", 4, False, "::1", 8765)
    monkeypatch.setenv("JOBAI_DASHBOARD_HOST", "127.0.0.1")
    assert config.load_config().host == "127.0.0.1"
    monkeypatch.setenv("JOBAI_HOST", "localhost")                  # the primary name wins over the alias
    assert config.load_config().host == "localhost"


# ---- cli commands that used to crash on `json` -------------------------------------------------------------------------------
@pytest.mark.parametrize("argv", [["jobai", "learn"], ["jobai", "accounts"], ["jobai", "notify"], ["jobai", "notify", "list"],
                                  ["jobai", "notify", "config"], ["jobai", "notify", "ack", "all"]])
def test_cli_json_commands_run(fresh, monkeypatch, capsys, argv):
    from jobai import cli
    monkeypatch.setenv("JOBAI_SQLITE", str(fresh / "c.sqlite"))
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    assert out.strip().startswith("{")


def test_cli_notify_reads_its_subcommand_from_argv2(fresh, monkeypatch, capsys):
    from jobai import cli, notify
    seen = {}
    monkeypatch.setattr(notify, "ack", lambda store, which, by: seen.setdefault("which", which) and 0)
    monkeypatch.setenv("JOBAI_SQLITE", str(fresh / "c.sqlite"))
    assert cli.main(["jobai", "notify", "ack", "n-42"]) == 0
    assert seen["which"] == "n-42"


# ---- language model settings -------------------------------------------------------------------------------------------------
def test_llm_settings_from_config_toml_env_wins(fresh, monkeypatch):
    c = config.load_config()
    assert (c.llm_provider, c.llm_model, c.llm_base_url, c.budget_limit_usd) == ("", "", "", None)
    assert config.budget_limit_usd is None and config.llm_provider == ""
    write_toml(fresh, '[llm]\nprovider = "Ollama"\nmodel = "llama-x"\nbase_url = "http://127.0.0.1:11434"\nbudget_limit_usd = 5\n')
    c = config.load_config()
    assert (c.llm_provider, c.llm_model, c.llm_base_url, c.budget_limit_usd) == ("ollama", "llama-x", "http://127.0.0.1:11434", 5.0)
    assert config.llm_provider == "ollama" and config.budget_limit_usd == 5.0          # module attributes for budget.py / llm_providers.py
    monkeypatch.setenv("JOBAI_LLM_PROVIDER", "none")
    monkeypatch.setenv("JOBAI_BUDGET_LIMIT_USD", "2.5")
    c = config.load_config()
    assert c.llm_provider == "none" and c.budget_limit_usd == 2.5
    from jobai import budget, llm_providers
    monkeypatch.delenv("JOBAI_BUDGET_LIMIT_USD")
    monkeypatch.delenv("JOBAI_LLM_PROVIDER")
    assert budget.limit() == 5.0 and llm_providers.provider_name() == "ollama"


def test_unreadable_budget_fails_closed_and_bad_toml_is_not_configured(fresh):
    write_toml(fresh, '[llm]\nbudget_limit_usd = "lots"\n')
    assert config.load_config().budget_limit_usd == 0.0
    write_toml(fresh, "not = = toml")
    assert config.budget_limit_usd is None and config.llm_provider == ""
    with pytest.raises(AttributeError):
        config.no_such_setting
