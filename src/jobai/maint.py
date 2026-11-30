"""Maintenance commands for a self-hosted install: doctor, export, uninstall, update.

Rules every command here keeps:
  * Nothing runs in the background and nothing contacts the network, except `update --check` / `update --apply` (only when the user runs them, or
    `doctor` when the user opted in with `update_check = true` in config.toml).
  * Secret files (encrypted credentials, the credential key, saved browser sessions, Gmail tokens, anything under secrets/) are never opened or
    printed. doctor looks only at their names and permissions; export leaves them out unless --include-secrets is given.
  * Personal data is deleted only by `uninstall --delete-data` after a typed confirmation."""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime
from importlib.util import find_spec
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
MIN_PY = (3, 11)
DEPS = ("fastapi", "uvicorn", "yaml", "httpx", "playwright", "cryptography", "openpyxl")
SECRET_FILES = {"credentials.enc", "cred.key", "linkedin-state.json", "gmail_token.json", "token.json", "client_secret.json"}
SECRET_DIRS = {"secrets", "auth", "linkedin-profile"}
_SECRET_NAME = re.compile(r"(^\.dashboard_)|(\.key$)|(\.pem$)|(^client_secret.*\.json$)|(token.*\.json$)", re.I)
_SECRET_KEY = re.compile(r"password|secret|token|api_?key|private_?key|credential", re.I)
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
CONFIRM_PHRASE = "DELETE MY JOBAI DATA"


def home_dir() -> Path:
    """The JobAI home folder: jobai.home.jobai_home() ($JOBAI_HOME, else ~/.jobai)."""
    from .home import jobai_home
    return jobai_home()


def load_toml(path: Path) -> dict:
    import tomllib
    with open(path, "rb") as f:
        return tomllib.load(f)


def load_config_file(home: Path) -> tuple[dict, str]:
    """(config.toml as a dict, error text). A missing file is ({}, "")."""
    p = home / "config.toml"
    if not p.exists():
        return {}, ""
    try:
        return load_toml(p), ""
    except Exception as e:  # noqa: BLE001 - a broken file is reported, never fatal
        return {}, f"{type(e).__name__}: {str(e)[:160]}"


def is_secret(rel: Path) -> bool:
    """True for a path (relative to the home) that holds a credential, key, token or saved session."""
    parts = rel.parts
    return bool(parts) and (parts[0] in SECRET_DIRS or rel.name in SECRET_FILES or bool(_SECRET_NAME.search(rel.name)))


def db_path(home: Path, conf: dict | None = None) -> Path:
    conf = conf if conf is not None else load_config_file(home)[0]
    p = os.environ.get("JOBAI_SQLITE") or conf.get("sqlite_path")
    if p:
        return Path(p).expanduser()
    for cand in (home / "jobai.sqlite", home / "data" / "jobai.sqlite"):
        if cand.exists():
            return cand
    return home / "jobai.sqlite"


def strip_secrets(d):
    """A copy of a config mapping without any key that names a password, secret, token or key."""
    if isinstance(d, dict):
        return {k: strip_secrets(v) for k, v in d.items() if not _SECRET_KEY.search(str(k))}
    return d


# --- doctor -----------------------------------------------------------------------------------------------------------------------------------------
@dataclass
class Check:
    name: str
    status: str            # ok | warn | fail | info
    detail: str
    fix: str = ""


def _mode(p: Path) -> int:
    return p.stat().st_mode & 0o777


TECTONIC_DROP = "curl --proto '=https' --tlsv1.2 -fsSL https://drop-sh.fullyjustified.net | sh   (then move ./tectonic into a folder on your PATH)"


def _install_hint(tool: str, which=shutil.which) -> str:
    if sys.platform == "darwin":
        if which("brew"):
            return {"tectonic": "brew install tectonic", "pdftotext": "brew install poppler"}[tool]
        return {"tectonic": TECTONIC_DROP,                                       # the official installer; no Homebrew needed
                "pdftotext": "poppler has no official macOS download: install Homebrew (https://brew.sh) and run  brew install poppler,  "
                             "or use MacPorts (sudo port install poppler) or conda (conda install -c conda-forge poppler)"}[tool]
    if os.name == "nt":
        return {"tectonic": "scoop install tectonic  (or: conda install -c conda-forge tectonic)", "pdftotext": "scoop install poppler  (or: choco install poppler)"}[tool]
    return {"tectonic": "conda install -c conda-forge tectonic  (or your distribution's tectonic package)", "pdftotext": "sudo apt-get install poppler-utils  (Fedora: sudo dnf install poppler-utils)"}[tool]


def _browsers_dir() -> Path | None:
    env = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if env and env != "0":
        return Path(env).expanduser()
    if env == "0":
        return None
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "ms-playwright"
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "ms-playwright"
    return Path.home() / ".cache" / "ms-playwright"


def _chromium_missing_libs(bd: Path | None, run=subprocess.run) -> list[str]:
    """Linux only: shared libraries the downloaded Chromium binaries cannot load (`ldd` prints "not found"). [] when none or unknown.
    `playwright install chromium` downloads the browser but not its system libraries, so on a fresh Linux the directory exists and
    Chromium still cannot start."""
    if not sys.platform.startswith("linux") or not bd or not bd.is_dir():
        return []
    bins = [*bd.glob("chromium_headless_shell-*/chrome-*/headless_shell"), *bd.glob("chromium_headless_shell-*/chrome-*/chrome-headless-shell"),
            *bd.glob("chromium-*/chrome-*/chrome")]
    missing: set[str] = set()
    for b in sorted(bins):
        try:
            r = run(["ldd", str(b)], capture_output=True, text=True, timeout=30, encoding="utf-8", errors="replace")
        except (OSError, subprocess.SubprocessError):
            return []                                                    # no ldd (or it hung): unknown, not a failure
        missing |= {ln.split("=>")[0].strip() for ln in (r.stdout or "").splitlines() if "not found" in ln}
    return sorted(missing)


def _ro_uri(db: Path) -> str:
    """A read-only SQLite URI. Path.as_uri() percent-encodes '#', '?', '%' and spaces and gives file:///C:/... on Windows; a raw
    f"file:{db}" cuts the path at '#' or '?' (dropping mode=ro, so SQLite creates an empty file at the cut-off path)."""
    return Path(db).resolve().as_uri() + "?mode=ro"


def _settings(db: Path) -> dict:
    con = sqlite3.connect(_ro_uri(db), uri=True)
    try:
        rows = con.execute("SELECT key, data FROM settings WHERE key IN ('paused','pilot','run_state','writing_policy','owner_submit_approval')").fetchall()
    finally:
        con.close()
    out = {}
    for k, v in rows:
        try:
            out[k] = json.loads(v)
        except ValueError:
            out[k] = None
    return out


def _check_config(conf: dict) -> list[str]:
    problems = []
    email = conf.get("applicant_email", "")
    if not isinstance(email, str) or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email or ""):
        problems.append("applicant_email is missing or not an email address")
    for key, hi in (("daily_cap", 10), ("total_limit", 50)):
        v = conf.get(key)
        if v is not None and (isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= hi):
            problems.append(f"{key} must be a whole number from 1 to {hi}")
    ats = conf.get("allowed_ats")
    if ats is not None:
        from .onboard import known_ats
        if not isinstance(ats, list) or not ats or not set(map(str, ats)) <= known_ats():
            problems.append("allowed_ats must be a non-empty list of known ATS names")
    if conf.get("store", "sqlite") not in ("sqlite", "firestore"):
        problems.append("store must be 'sqlite' or 'firestore'")
    if any(_SECRET_KEY.search(str(k)) for k in conf if conf.get(k)):
        problems.append("config.toml contains a secret-looking key; keep secrets in the credential store or environment instead")
    return problems


def _profile_file(home: Path) -> Path:
    """The profile.yml the agent reads for this home: $HOME/profile/profile.yml when present, else $HOME/profile.yml (where init writes it)."""
    sub = home / "profile" / "profile.yml"
    return sub if sub.exists() else home / "profile.yml"


def _check_skills(home: Path) -> Check | None:
    """Empty skills: every job scores 0 against the profile's skill list and none is ever selected."""
    p = _profile_file(home)
    try:
        import yaml
        prof = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001 - a missing or broken profile is reported by the profile check
        return None
    skills = prof.get("skills") if isinstance(prof, dict) else None
    if isinstance(skills, list) and any(str(x).strip() for x in skills):
        return Check("skills", "ok", f"{sum(1 for x in skills if str(x).strip())} skills listed")
    return Check("skills", "warn", "profile.yml lists no skills: every job would score 0 and none would be selected",
                 f"add your skills under `skills:` in {p} (or run: jobai init --restart)")


def _check_profile(home: Path) -> Check:
    p = _profile_file(home)
    if not p.exists():
        return Check("profile", "fail", "no profile.yml", "run: jobai init")
    try:
        import yaml
        prof = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception as e:  # noqa: BLE001
        return Check("profile", "fail", f"profile.yml does not parse ({type(e).__name__})", "fix the file or run: jobai init --restart")
    ident = prof.get("identity") or {}
    missing = [k for k in ("name", "email", "phone") if not ident.get(k)]
    wa = prof.get("work_authorization") or {}
    unanswered = [k for k, v in wa.items() if v in (None, "")]
    note = ""
    try:
        import jobai.profile  # noqa: F401 - the profile loader, when this version has it
    except ImportError:
        note = " (the profile loader module is not in this version yet; checked profile.yml directly)"
    if missing or unanswered:
        parts = ([f"missing {', '.join(missing)}"] if missing else []) + ([f"work-authorization answers not given: {', '.join(unanswered)} "
                                                                           "(applications that ask them will be held for you)"] if unanswered else [])
        return Check("profile", "warn", "; ".join(parts) + note, "run: jobai init to fill them in (answers you skip stay empty)")
    return Check("profile", "ok", f"identity complete; status {prof.get('status', 'draft')}{note}")


def doctor(home: Path | None = None, which=shutil.which, run=subprocess.run) -> list[Check]:
    home = Path(home or home_dir())
    out: list[Check] = []
    v = sys.version_info
    out.append(Check("python", "ok" if v[:2] >= MIN_PY else "fail", f"{v.major}.{v.minor}.{v.micro}", "" if v[:2] >= MIN_PY else "install Python 3.11 or newer"))
    missing = [m for m in DEPS if find_spec(m) is None]
    out.append(Check("dependencies", "fail" if missing else "ok", f"missing: {', '.join(missing)}" if missing else "all importable", "rerun ./install.sh (or pip install -e .)" if missing else ""))
    bd = _browsers_dir()
    has_chromium = bool(bd and bd.is_dir() and any(bd.glob("chromium*")))
    libs = _chromium_missing_libs(bd, run) if has_chromium else []
    if libs:
        out.append(Check("playwright browser", "fail", f"chromium in {bd}, but it cannot start: missing system libraries "
                         f"{', '.join(libs[:4])}{f' and {len(libs) - 4} more' if len(libs) > 4 else ''}",
                         f"{sys.executable} -m playwright install-deps chromium   (installs them with your package manager; uses sudo)"))
    else:
        out.append(Check("playwright browser", "ok" if has_chromium else "fail", f"chromium in {bd}" if has_chromium else "chromium not found",
                         "" if has_chromium else "python -m playwright install chromium"))
    for tool, why in (("tectonic", "compiles tailored resumes"), ("pdftotext", "checks resume PDFs and imports PDF resumes"),
                      ("pdfinfo", "checks that a tailored resume fits one page; part of poppler")):
        p = which(tool)
        detail = p or f"not found ({why})"
        if tool == "tectonic" and p and not (which("pdftotext") and which("pdfinfo")):
            detail += " (resume tailoring also needs poppler: see pdftotext below)"
        out.append(Check(tool, "ok" if p else "warn", detail, "" if p else _install_hint("pdftotext" if tool == "pdfinfo" else tool, which)))

    if not home.exists():
        out.append(Check("home", "fail", f"{home} does not exist", "run: jobai init"))
        return out
    if os.name != "nt":
        m = _mode(home)
        out.append(Check("home", "ok" if m & 0o077 == 0 else "fail", f"{home} mode {m:o}", "" if m & 0o077 == 0 else f"chmod 700 {home}"))
        loose = []
        for f in home.rglob("*"):
            rel = f.relative_to(home)
            if f.is_file() and is_secret(rel) and _mode(f) & 0o077 and len(rel.parts) <= 3:
                loose.append(str(rel))
        out.append(Check("secret files", "fail" if loose else "ok", f"readable by others: {', '.join(loose[:5])}" if loose else "owner-only (contents not read)",
                         "chmod 600 " + " ".join(str(home / x) for x in loose[:5]) if loose else ""))
    else:
        out.append(Check("home", "info", f"{home} (permissions not checked on Windows; keep it inside your user profile)"))

    conf, err = load_config_file(home)
    if err:
        out.append(Check("config", "fail", f"config.toml does not parse: {err}", "fix it or run: jobai init --restart"))
    elif not conf:
        out.append(Check("config", "fail", "no config.toml", "run: jobai init"))
    else:
        probs = _check_config(conf)
        out.append(Check("config", "fail" if probs else "ok", "; ".join(probs) if probs else "valid", "edit config.toml or rerun: jobai init" if probs else ""))
    out.append(_check_profile(home))
    if sk := _check_skills(home):
        out.append(sk)

    if os.environ.get("GMAIL_TOKEN_JSON") or os.environ.get("GMAIL_TOKEN_SECRET"):
        out.append(Check("gmail", "ok", "token configured via environment (not read)"))
    elif (home / "secrets" / "gmail_token.json").exists():
        out.append(Check("gmail", "ok", "token file present (not read)"))
    elif (home / "gmail_token.json").exists():
        out.append(Check("gmail", "warn", "a token file sits in the home folder, where JobAI no longer looks (not read)",
                         f"move it to {home / 'secrets' / 'gmail_token.json'} (mode 600), or re-run scripts/gmail_auth.py --local"))
    else:
        out.append(Check("gmail", "info", "not connected (optional: confirmation and reply tracking)", "see docs/gmail.md"))

    store = os.environ.get("JOBAI_STORE") or conf.get("store", "sqlite")
    settings: dict = {}
    if store != "sqlite":
        out.append(Check("store", "info", f"{store} configured; not checked offline"))
    else:
        db = db_path(home, conf)
        if not db.exists():
            out.append(Check("store", "ok", f"{db} will be created on first run"))
        else:
            try:
                settings = _settings(db)
                out.append(Check("store", "ok", f"{db} readable"))
            except sqlite3.Error as e:
                out.append(Check("store", "fail", f"{db}: {e}", "check the file is a JobAI database and not locked"))

    host = os.environ.get("JOBAI_DASHBOARD_HOST") or (conf.get("dashboard") or {}).get("host") or "127.0.0.1"
    loop = host in LOOPBACK
    out.append(Check("dashboard bind", "ok" if loop else ("warn" if os.environ.get("DASHBOARD_PASSWORD") else "fail"), f"host {host}",
                     "" if loop else "set [dashboard] host = \"127.0.0.1\" in config.toml (anything else exposes your data to the network)"))
    try:
        if 'host="0.0.0.0"' in (Path(__file__).parent / "cli.py").read_text(encoding="utf-8"):
            out.append(Check("dashboard code", "warn", "this version's `serve` command binds 0.0.0.0 regardless of config",
                             "update JobAI; until then run the dashboard only on a trusted network or behind a firewall"))
    except OSError:
        pass

    auto = (os.environ.get("AUTO_SUBMIT", "").strip().lower() in ("1", "true", "yes", "on")) or conf.get("auto_submit") is True
    paused = settings.get("paused")
    pilot = settings.get("pilot") or {}
    state = [f"AUTO_SUBMIT {'ON (real submissions)' if auto else 'off (dry runs only)'}", f"paused {bool(paused)}",
             f"pilot {'active' if pilot.get('active') else 'off'}" + (f" (tripped: {pilot['tripped'].get('why')})" if pilot.get("tripped") else ""),
             f"writing policy {'approved' if (settings.get('writing_policy') or {}).get('approved') else 'hold everything'}"]
    out.append(Check("submission state", "warn" if auto else "ok", "; ".join(state), "pause from the dashboard to stop submissions" if auto else ""))

    if conf.get("update_check") is True:                                       # opt-in only
        try:
            u = update_check(run=run)
            out.append(Check("update", "warn" if u.get("update_available") else "ok", u.get("message", "")))
        except Exception as e:  # noqa: BLE001
            out.append(Check("update", "info", f"update check failed: {type(e).__name__}"))
    return out


def format_checks(checks: list[Check]) -> str:
    mark = {"ok": "[ ok ]", "warn": "[warn]", "fail": "[FAIL]", "info": "[info]"}
    lines = []
    for c in checks:
        lines.append(f"{mark.get(c.status, c.status)} {c.name:18} {c.detail}")
        if c.fix:
            lines.append(f"       {'':18} fix: {c.fix}")
    fails = sum(c.status == "fail" for c in checks)
    lines.append(f"\n{fails} problem(s) to fix." if fails else "\nNo blocking problems.")
    return "\n".join(lines)


def doctor_json(checks: list[Check]) -> str:
    return json.dumps([asdict(c) for c in checks], indent=1)


# --- export -----------------------------------------------------------------------------------------------------------------------------------------
def export(home: Path | None = None, out: Path | None = None, include_secrets: bool = False, say=print) -> Path:
    """A zip of the profile, config (secrets stripped), database, resumes and audit events. Secret files only with include_secrets."""
    home = Path(home or home_dir())
    if not home.exists():
        raise FileNotFoundError(f"{home} does not exist; nothing to export")
    out = Path(out or Path.cwd() / f"jobai-export-{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip").expanduser()
    if out.resolve().is_relative_to(home.resolve()):
        raise ValueError("write the export outside the JobAI home folder")
    if include_secrets:
        say("WARNING: this export includes credentials, keys, saved sessions and tokens. Anyone with the file can use them. Store it encrypted.")
    conf, _ = load_config_file(home)
    root = "jobai-export"
    out.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.close(fd)
    added: list[str] = []
    db = db_path(home, conf)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        if conf:
            z.writestr(f"{root}/config.json", json.dumps(strip_secrets(conf), indent=1))
            added.append("config (secrets removed)")
        for f in sorted(home.rglob("*")):
            rel = f.relative_to(home)
            if not f.is_file() or f.resolve() == db.resolve() or rel.name == "config.toml":
                continue
            if rel.parts[0] == "linkedin-profile":                              # a whole browser profile: never exported, even with secrets
                continue
            if rel.suffix in (".sqlite", ".sqlite-journal", ".sqlite-wal", ".sqlite-shm"):
                continue                                                        # databases go in as a consistent snapshot below
            if is_secret(rel):
                if not include_secrets:
                    continue
            elif not ((len(rel.parts) == 1 and rel.suffix in (".yml", ".yaml", ".json", ".jsonl")) or rel.parts[0] in ("resumes", "data")):
                continue
            z.write(f, f"{root}/{rel.as_posix()}")
            added.append(rel.as_posix())
        if db.exists():
            with tempfile.TemporaryDirectory() as td:
                snap = Path(td) / "jobai.sqlite"
                src = sqlite3.connect(_ro_uri(db), uri=True)
                dst = sqlite3.connect(snap)
                try:
                    src.backup(dst)                                             # a consistent copy even while JobAI runs
                    rows = dst.execute("SELECT ts, job_id, kind, data FROM events ORDER BY id").fetchall()
                finally:
                    src.close()
                    dst.close()
                z.write(snap, f"{root}/jobai.sqlite")
                z.writestr(f"{root}/audit_events.jsonl", "".join(json.dumps({"ts": t, "job_id": j, "kind": k, "data": json.loads(d or "{}")}) + "\n" for t, j, k, d in rows))
                added += ["jobai.sqlite", f"audit_events.jsonl ({len(rows)} events)"]
        z.writestr(f"{root}/MANIFEST.txt", f"JobAI export {datetime.now().isoformat(timespec='seconds')}\nsecrets included: {include_secrets}\n" + "\n".join(added) + "\n")
    say(f"exported {len(added)} item(s) to {out}" + ("" if include_secrets else " (secrets excluded)"))
    return out


# --- uninstall --------------------------------------------------------------------------------------------------------------------------------------
def _safe_to_delete(home: Path) -> str:
    r = home.resolve()
    if r == Path(r.anchor) or r == Path.home().resolve() or len(r.parts) < 3:
        return f"refusing: {r} is not a JobAI folder"
    if not any((r / m).exists() for m in ("config.toml", "profile.yml", "onboarding.json", "jobai.sqlite", "data/jobai.sqlite", "credentials.enc",
                                          "secrets/credentials.enc")) and r.name != ".jobai":
        return f"refusing: {r} does not look like a JobAI home (no config.toml, profile.yml or database)"
    return ""


def uninstall(home: Path | None = None, delete_data: bool = False, input_fn=input, isatty=None, say=print) -> int:
    home = Path(home or home_dir())
    in_venv = sys.prefix != getattr(sys, "base_prefix", sys.prefix)
    rm = "Remove-Item -Recurse -Force" if os.name == "nt" else "rm -rf"
    say("To remove the JobAI program (your data is not touched by these):")
    if in_venv:
        say(f"  {rm} {sys.prefix}          # the virtual environment")
    say(f"  {rm} {REPO}          # the cloned repository (after copying anything you changed)")
    say(f"  optional: {rm} {_browsers_dir()}   # Playwright browsers, shared with other tools")
    if sys.platform == "darwin":
        say("  optional: security delete-generic-password -s jobai-cred-key -a jobai   # only if you stored the key in the Keychain")
    say("JobAI installs no scheduled tasks, services or background processes.")
    if not delete_data:
        say(f"\nYour data is kept in {home}. To delete it: export first (jobai export), then run: jobai uninstall --delete-data")
        return 0
    if why := _safe_to_delete(home):
        say(why)
        return 2
    tty = sys.stdin.isatty() if isatty is None else isatty
    if not tty:
        say("refusing: deleting data needs a typed confirmation in an interactive terminal")
        return 2
    db = db_path(home)
    say(f"\nThis permanently deletes {home}: profile, config, database, resumes, credentials and tokens. It cannot be undone.")
    if not db.resolve().is_relative_to(home.resolve()):
        say(f"(the database at {db} is outside this folder and is NOT deleted)")
    say("Run `jobai export` first if you want a copy.")
    try:
        typed = input_fn(f"Type {CONFIRM_PHRASE} to continue: ")
    except EOFError:
        typed = ""
    if typed.strip() != CONFIRM_PHRASE:
        say("not confirmed; nothing was deleted")
        return 2
    shutil.rmtree(home)
    say(f"deleted {home}")
    return 0


# --- update -----------------------------------------------------------------------------------------------------------------------------------------
def _vkey(tag: str):
    nums = re.findall(r"\d+", tag)
    return tuple(int(n) for n in nums[:4]) if nums else (-1,)


def _git(run, *args: str, repo: Path = REPO):
    return run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=60, encoding="utf-8", errors="replace")


def update_check(repo: Path = REPO, run=subprocess.run) -> dict:
    """Compare the local tag with the upstream repository's newest tag (git ls-remote). Changes nothing."""
    if not (repo / ".git").exists():
        return {"ok": False, "message": f"{repo} is not a git checkout; compare your version with the project's releases page by hand"}
    loc = _git(run, "describe", "--tags", "--abbrev=0", repo=repo)
    local_tag = loc.stdout.strip() if loc.returncode == 0 else ""
    head = _git(run, "rev-parse", "--short", "HEAD", repo=repo).stdout.strip()
    rem = _git(run, "ls-remote", "--tags", "--refs", "origin", repo=repo)
    if rem.returncode != 0:
        return {"ok": False, "local_tag": local_tag, "commit": head, "message": f"could not reach the upstream repository: {(rem.stderr or '').strip()[:160]}"}
    tags = [ln.split("refs/tags/", 1)[1] for ln in rem.stdout.splitlines() if "refs/tags/" in ln]
    latest = max(tags, key=_vkey) if tags else ""
    newer = bool(latest) and (not local_tag or _vkey(latest) > _vkey(local_tag))
    msg = (f"update available: {latest} (you have {local_tag or 'an untagged commit ' + head}); install with: jobai update --apply" if newer
           else f"up to date ({local_tag or head})" if latest else "the upstream repository has no release tags yet")
    return {"ok": True, "local_tag": local_tag, "commit": head, "latest_tag": latest, "update_available": newer, "message": msg}


def update_apply(repo: Path = REPO, run=subprocess.run, yes: bool = False, input_fn=input, say=print) -> int:
    """git pull --ff-only, then reinstall. Only when the user runs it, after a confirmation (or --yes)."""
    if not (repo / ".git").exists():
        say(f"{repo} is not a git checkout; update by downloading the new release")
        return 2
    dirty = _git(run, "status", "--porcelain", "--untracked-files=no", repo=repo)
    if dirty.returncode != 0 or dirty.stdout.strip():
        say("refusing: the checkout has local changes; commit or stash them first")
        return 2
    if not yes:
        try:
            ok = input_fn("Pull the latest code and reinstall now? [y/N] ").strip().lower() in ("y", "yes")
        except EOFError:
            ok = False
        if not ok:
            say("not updated")
            return 1
    pull = _git(run, "pull", "--ff-only", repo=repo)
    say((pull.stdout or pull.stderr).strip())
    if pull.returncode != 0:
        return pull.returncode
    target = ["-e", str(repo)] if (repo / "pyproject.toml").exists() else ["-r", str(repo / "requirements.txt")]
    pip = run([sys.executable, "-m", "pip", "install", *target], capture_output=True, text=True, timeout=1800, encoding="utf-8", errors="replace")
    say("reinstalled" if pip.returncode == 0 else f"pip failed: {(pip.stderr or '')[-400:]}")
    if pip.returncode == 0:
        say("Run `jobai doctor` to check the result. Your data in the JobAI home folder was not touched.")
    return pip.returncode
