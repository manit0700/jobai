"""Where one installation keeps its files: the JobAI home folder.

    $JOBAI_HOME, or ~/.jobai when it is unset (on every platform, Windows included: %USERPROFILE%\\.jobai).

    <home>/config.toml          settings (see config.py); never secrets
    <home>/profile/             the applicant's own profile files
    <home>/data/                jobai.sqlite, resumes/, shots/
    <home>/secrets/             gmail_token.json, credentials.enc, cred.key, session_secret   (files 0600)
    <home>/auth/                browser sign-in state
    <home>/logs/  <home>/backups/

Folders are created 0700 and secret files 0600 on POSIX. Windows has no POSIX modes, so chmod is skipped there and the
folder relies on the user profile's own access control.
"""
from __future__ import annotations

import os
import secrets as _secrets
from pathlib import Path

POSIX = os.name == "posix"
SUBDIRS = ("profile", "data", "secrets", "auth", "logs", "backups")


def jobai_home() -> Path:
    env = os.environ.get("JOBAI_HOME", "").strip()
    return Path(env).expanduser() if env else Path.home() / ".jobai"


def _chmod(p: Path, mode: int) -> None:
    if POSIX:
        try:
            os.chmod(p, mode)
        except OSError:
            pass


def ensure_dir(p: Path) -> Path:
    """Create a private folder (0700), parents included."""
    p = Path(p)
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    _chmod(p, 0o700)
    return p


def _sub(name: str, create: bool) -> Path:
    p = jobai_home() / name
    if create:
        ensure_dir(jobai_home())
        ensure_dir(p)
    return p


def config_path() -> Path:
    return jobai_home() / "config.toml"


def profile_dir(create: bool = False) -> Path:
    return _sub("profile", create)


def data_dir(create: bool = False) -> Path:
    return _sub("data", create)


def secrets_dir(create: bool = False) -> Path:
    return _sub("secrets", create)


def auth_dir(create: bool = False) -> Path:
    return _sub("auth", create)


def logs_dir(create: bool = False) -> Path:
    return _sub("logs", create)


def backups_dir(create: bool = False) -> Path:
    return _sub("backups", create)


def sqlite_path() -> Path:
    return data_dir() / "jobai.sqlite"


def secret_path(name: str) -> Path:
    """A file under secrets/ (gmail_token.json, credentials.enc, cred.key, session_secret). Only a plain file name is accepted."""
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise ValueError("secret file name must be a plain file name")
    return secrets_dir() / name


def gmail_token_path() -> Path:
    return secret_path("gmail_token.json")


def write_secret(path: Path, data: str | bytes) -> Path:
    """Write a secret file atomically with mode 0600 (its folder 0700). The value is never logged."""
    path = Path(path)
    ensure_dir(path.parent)
    raw = data.encode() if isinstance(data, str) else data
    tmp = path.with_name(f".{path.name}.{_secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
        _chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    _chmod(path, 0o600)
    return path


def ensure_home() -> Path:
    """Create the home folder and every standard subfolder (0700). Returns the home path."""
    h = ensure_dir(jobai_home())
    for s in SUBDIRS:
        ensure_dir(h / s)
    return h


def load_toml(path: Path | None = None) -> dict:
    """The parsed config.toml, or {} when it does not exist. A malformed file is an error (it names the file, not its values)."""
    import tomllib
    p = Path(path) if path else config_path()
    if not p.is_file():
        return {}
    try:
        with p.open("rb") as f:
            return tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"{p} is not valid TOML: {e}") from None
