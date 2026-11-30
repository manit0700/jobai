"""doctor, export, uninstall and update on a temporary JOBAI_HOME; git and subprocess are mocked, nothing reaches the network."""
import json
import os
import sqlite3
import stat
import subprocess
import zipfile

import pytest

from jobai import cli, cli_setup, maint, onboard


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "jobai-home"
    monkeypatch.setenv("JOBAI_HOME", str(h))
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "browsers"))
    for k in ("AUTO_SUBMIT", "GMAIL_TOKEN_JSON", "GMAIL_TOKEN_SECRET", "JOBAI_SQLITE", "JOBAI_STORE", "JOBAI_DASHBOARD_HOST"):
        monkeypatch.delenv(k, raising=False)
    onboard.run(answers={"applicant_email": "jane@example.org", "profile": {"name": "Jane Q Example", "email": "jane@example.org", "phone": "555-0100"}},
                say=lambda *_: None)
    return h


def _db(home, settings=None, events=()):
    con = sqlite3.connect(home / "jobai.sqlite")
    con.executescript("CREATE TABLE jobs(id TEXT PRIMARY KEY, status TEXT, data TEXT);"
                      "CREATE TABLE events(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, job_id TEXT, kind TEXT, data TEXT);"
                      "CREATE TABLE settings(key TEXT PRIMARY KEY, data TEXT);")
    for k, v in (settings or {}).items():
        con.execute("INSERT INTO settings VALUES (?,?)", (k, json.dumps(v)))
    for kind in events:
        con.execute("INSERT INTO events(ts,job_id,kind,data) VALUES ('2026-11-26T00:00:00Z','j1',?,'{}')", (kind,))
    con.commit()
    con.close()


def _by_name(checks):
    return {c.name: c for c in checks}


def test_doctor_reports_and_suggests_fixes(home, tmp_path):
    (tmp_path / "browsers" / "chromium-1234").mkdir(parents=True)
    _db(home, {"paused": True, "pilot": {"active": True, "tripped": {"why": "1 uncertain submission(s) during the pilot"}}})
    c = _by_name(maint.doctor(home, which=lambda t: None))
    assert c["python"].status == "ok" and c["playwright browser"].status == "ok"
    assert c["tectonic"].status == "warn" and c["tectonic"].fix and c["pdftotext"].fix
    assert c["config"].status == "ok" and c["store"].status == "ok"
    assert c["dashboard bind"].status == "ok"
    assert "paused True" in c["submission state"].detail and "tripped: 1 uncertain" in c["submission state"].detail
    assert "AUTO_SUBMIT off" in c["submission state"].detail
    assert c["profile"].status == "warn" and "work-authorization" in c["profile"].detail      # unanswered: held, not guessed
    assert c["gmail"].status == "info"
    text = maint.format_checks(list(c.values()))
    assert "fix:" in text


def _fake_chromium(tmp_path):
    b = tmp_path / "browsers" / "chromium_headless_shell-1228" / "chrome-linux" / "headless_shell"
    b.parent.mkdir(parents=True)
    b.write_text("")
    (tmp_path / "browsers" / "chromium-1228").mkdir()
    return b


def test_doctor_fails_when_linux_chromium_lacks_system_libraries(home, tmp_path, monkeypatch):
    # A fresh Ubuntu after `playwright install chromium`: the browser directory exists, but libnss3 & co. are not installed.
    _fake_chromium(tmp_path)
    monkeypatch.setattr(maint.sys, "platform", "linux")
    calls = []

    def ldd(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="\tlibc.so.6 => /lib/libc.so.6 (0x1)\n\tlibnss3.so => not found\n\tlibgbm.so.1 => not found\n", stderr="")

    c = _by_name(maint.doctor(home, which=lambda t: None, run=ldd))["playwright browser"]
    assert calls and calls[0][0] == "ldd"
    assert c.status == "fail" and "libnss3.so" in c.detail and "libgbm.so.1" in c.detail
    assert "playwright install-deps chromium" in c.fix


def test_doctor_chromium_ok_when_libraries_resolve_or_ldd_is_missing(home, tmp_path, monkeypatch):
    _fake_chromium(tmp_path)
    monkeypatch.setattr(maint.sys, "platform", "linux")
    ok = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="\tlibnss3.so => /usr/lib/libnss3.so (0x1)\n", stderr="")  # noqa: E731
    assert _by_name(maint.doctor(home, which=lambda t: None, run=ok))["playwright browser"].status == "ok"

    def no_ldd(cmd, **kw):
        raise FileNotFoundError("ldd")

    assert _by_name(maint.doctor(home, which=lambda t: None, run=no_ldd))["playwright browser"].status == "ok"     # unknown is not a failure


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_doctor_flags_loose_permissions_without_reading_secrets(home, tmp_path, monkeypatch):
    secret = home / "credentials.enc"
    secret.write_text("SHOULD-NOT-BE-READ", encoding="utf-8")
    os.chmod(secret, 0o644)
    os.chmod(home, 0o755)
    reads = []
    real_read = type(secret).read_text
    monkeypatch.setattr(type(secret), "read_text", lambda self, *a, **k: (reads.append(self.name), real_read(self, *a, **k))[1])
    c = _by_name(maint.doctor(home, which=lambda t: "/bin/x"))
    assert c["home"].status == "fail" and "chmod 700" in c["home"].fix
    assert c["secret files"].status == "fail" and "credentials.enc" in c["secret files"].detail
    assert "credentials.enc" not in reads
    assert "SHOULD-NOT-BE-READ" not in maint.format_checks(list(c.values()))


def test_doctor_fails_on_bad_config_and_open_bind(home, monkeypatch):
    (home / "config.toml").write_text('applicant_email = ""\ndaily_cap = 99\n[dashboard]\nhost = "0.0.0.0"\n', encoding="utf-8")
    c = _by_name(maint.doctor(home, which=lambda t: None))
    assert c["config"].status == "fail" and "daily_cap" in c["config"].detail and "applicant_email" in c["config"].detail
    assert c["dashboard bind"].status == "fail"
    monkeypatch.setenv("AUTO_SUBMIT", "true")
    assert "ON (real submissions)" in _by_name(maint.doctor(home, which=lambda t: None))["submission state"].detail


def test_doctor_command_exit_code(home, capsys):
    rc = cli.main(["jobai", "doctor", "--json"])                     # the hook in cli.main hands over before any config or store is opened
    out = json.loads(capsys.readouterr().out)
    assert {"python", "config", "store"} <= {c["name"] for c in out}
    assert rc in (0, 1)


def test_export_excludes_secrets(home, tmp_path):
    KEY = "sk-" + "should-not-export"                      # key-shaped, built at run time
    _db(home, {"paused": False}, events=["submit_approved", "local_submit"])
    (home / "credentials.enc").write_text("ENC", encoding="utf-8")
    (home / "cred.key").write_text("KEY", encoding="utf-8")
    (home / "auth").mkdir()
    (home / "auth" / "boards.example.com.json").write_text("{\"cookies\": []}", encoding="utf-8")
    (home / "gmail_token.json").write_text("{\"refresh_token\": \"x\"}", encoding="utf-8")
    (home / ".dashboard_secret").write_text("S", encoding="utf-8")
    (home / "linkedin-profile").mkdir()
    (home / "linkedin-profile" / "Cookies").write_text("C", encoding="utf-8")
    with open(home / "config.toml", "a", encoding="utf-8") as f:
        f.write(f'\n[extra]\napi_key = "{KEY}"\nnote = "kept"\n')
    out = maint.export(home, tmp_path / "out.zip", say=lambda *_: None)
    names = zipfile.ZipFile(out).namelist()
    assert "jobai-export/profile.yml" in names and "jobai-export/jobai.sqlite" in names and "jobai-export/audit_events.jsonl" in names
    assert not [n for n in names if any(s in n for s in ("credentials.enc", "cred.key", "auth/", "gmail_token", ".dashboard_", "linkedin-profile"))]
    z = zipfile.ZipFile(out)
    conf = json.loads(z.read("jobai-export/config.json"))
    assert conf["extra"] == {"note": "kept"} and KEY not in z.read("jobai-export/config.json").decode()
    ev = [json.loads(ln) for ln in z.read("jobai-export/audit_events.jsonl").decode().splitlines()]
    assert [e["kind"] for e in ev] == ["submit_approved", "local_submit"]
    if os.name != "nt":
        assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_export_with_secrets_warns(home, tmp_path):
    (home / "credentials.enc").write_text("ENC", encoding="utf-8")
    said = []
    out = maint.export(home, tmp_path / "s.zip", include_secrets=True, say=said.append)
    assert "jobai-export/credentials.enc" in zipfile.ZipFile(out).namelist()
    assert any("WARNING" in s for s in said)
    with pytest.raises(ValueError):
        maint.export(home, home / "inside.zip", say=lambda *_: None)


def test_uninstall_keeps_data_without_flag_and_confirmation(home):
    said = []
    assert maint.uninstall(home, say=said.append) == 0
    assert home.exists() and any("Your data is kept" in s for s in said)
    assert maint.uninstall(home, delete_data=True, isatty=False, say=said.append) == 2                       # no terminal: refused
    assert maint.uninstall(home, delete_data=True, isatty=True, input_fn=lambda p: "yes", say=said.append) == 2   # wrong phrase
    assert home.exists() and (home / "profile.yml").exists()
    assert any("jobai export" in s for s in said)
    assert maint.uninstall(home, delete_data=True, isatty=True, input_fn=lambda p: maint.CONFIRM_PHRASE, say=said.append) == 0
    assert not home.exists()


def test_uninstall_refuses_non_jobai_folder(tmp_path):
    odd = tmp_path / "somewhere" / "else"
    odd.mkdir(parents=True)
    (odd / "important.txt").write_text("x", encoding="utf-8")
    assert maint.uninstall(odd, delete_data=True, isatty=True, input_fn=lambda p: maint.CONFIRM_PHRASE, say=lambda *_: None) == 2
    assert (odd / "important.txt").exists()


class FakeGit:
    def __init__(self, local="v0.1.0", remote=("v0.1.0", "v0.2.0")):
        self.calls, self.local, self.remote = [], local, remote

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        sub = cmd[3:] if cmd[:2] == ["git", "-C"] else cmd
        if sub[:1] == ["describe"]:
            return subprocess.CompletedProcess(cmd, 0 if self.local else 128, f"{self.local}\n", "")
        if sub[:1] == ["rev-parse"]:
            return subprocess.CompletedProcess(cmd, 0, "abc1234\n", "")
        if sub[:1] == ["ls-remote"]:
            return subprocess.CompletedProcess(cmd, 0, "".join(f"{i:040x}\trefs/tags/{t}\n" for i, t in enumerate(self.remote)), "")
        if sub[:1] == ["status"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        raise AssertionError(f"unexpected command {cmd}")


def test_update_check_changes_nothing(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    git = FakeGit()
    r = maint.update_check(repo, run=git)
    assert r["update_available"] and r["latest_tag"] == "v0.2.0" and "jobai update --apply" in r["message"]
    verbs = [c[3] for c in git.calls]
    assert set(verbs) <= {"describe", "rev-parse", "ls-remote"}                         # read-only git only: no pull, fetch, checkout or pip
    assert not maint.update_check(repo, run=FakeGit(remote=("v0.1.0",)))["update_available"]


def test_update_apply_needs_confirmation(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    git = FakeGit()
    assert maint.update_apply(repo, run=git, input_fn=lambda p: "n", say=lambda *_: None) == 1
    assert [c[3] for c in git.calls] == ["status"]                                     # declined: nothing pulled or installed


def test_update_requires_explicit_flag(capsys):
    assert cli_setup.run(["update"]) == 2                                              # neither --check nor --apply: refused by the parser


def test_doctor_warns_when_the_profile_lists_no_skills(home):
    c = _by_name(maint.doctor(home, which=lambda t: None))
    assert c["skills"].status == "warn" and "score 0" in c["skills"].detail and "none would be selected" in c["skills"].detail
    import yaml
    prof = yaml.safe_load((home / "profile.yml").read_text(encoding="utf-8"))
    (home / "profile.yml").write_text(yaml.safe_dump({**prof, "skills": ["Python", "SQL"]}), encoding="utf-8")
    assert _by_name(maint.doctor(home, which=lambda t: None))["skills"].status == "ok"
    (home / "profile").mkdir()
    (home / "profile" / "profile.yml").write_text(yaml.safe_dump({**prof, "skills": []}), encoding="utf-8")      # the folder the agent reads wins
    assert _by_name(maint.doctor(home, which=lambda t: None))["skills"].status == "warn"


def test_read_only_db_uri_survives_hash_percent_and_space_in_the_path(tmp_path):
    """A home under a folder named like 'Jane #1 50%' (or C:\\Users\\Jane Doe on Windows) is still opened read-only, not cut at '#'."""
    d = tmp_path / "Jane #1 50% off"
    d.mkdir()
    db = d / "jobai.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE settings(key TEXT PRIMARY KEY, data TEXT)")
    con.execute("INSERT INTO settings VALUES ('paused', 'true')")
    con.commit()
    con.close()
    assert maint._settings(db)["paused"] is True
    assert sorted(p.name for p in tmp_path.iterdir()) == ["Jane #1 50% off"]          # no stray file at the cut-off path
    with pytest.raises(sqlite3.OperationalError):
        sqlite3.connect(maint._ro_uri(db), uri=True).execute("CREATE TABLE t(x)")    # mode=ro really applies


def test_doctor_hint_on_macos_without_homebrew(monkeypatch):
    """A Mac without Homebrew must not be told to run brew: tectonic gets its official installer, poppler the routes that exist."""
    monkeypatch.setattr(maint.sys, "platform", "darwin")
    assert maint._install_hint("tectonic", which=lambda t: "/opt/homebrew/bin/brew") == "brew install tectonic"
    no_brew = lambda t: None  # noqa: E731
    assert "brew" not in maint._install_hint("tectonic", which=no_brew) and "drop-sh.fullyjustified.net" in maint._install_hint("tectonic", which=no_brew)
    assert "https://brew.sh" in maint._install_hint("pdftotext", which=no_brew)


def test_doctor_says_tailoring_needs_poppler_when_only_tectonic_is_installed(home):
    c = _by_name(maint.doctor(home, which=lambda t: "/x/bin/tectonic" if t == "tectonic" else None))
    assert c["tectonic"].status == "ok" and "also needs poppler" in c["tectonic"].detail
    assert c["pdfinfo"].status == "warn" and c["pdfinfo"].fix
