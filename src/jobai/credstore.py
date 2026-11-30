"""Encrypted credential storage for employer accounts. Passwords and saved login sessions live ONLY here, never in Firestore, logs, events, dashboard output, source or git.

Backends (same interface):
  EncryptedFileStore   local: one file of Fernet tokens (AES-128-CBC + HMAC), mode 600, outside the repository. The key comes from the environment (JOBAI_CRED_KEY), the macOS
                       Keychain (`security`), or a 600-mode key file in $JOBAI_HOME/secrets/, in that order. Losing the key loses the passwords: they are generated, so reset them.
  SecretManagerStore   cloud: Google Cloud Secret Manager, one secret per credential, named from a hash of the reference. Needs the runtime service account to be allowed to
                       create and read those secrets (an IAM change the owner must approve). Not exercised against real Google Cloud here.
  MemoryStore          tests only.
Every stored value is wrapped in `Secret` when it leaves a store, so printing or logging it shows `<redacted>`. Only `reveal()` returns the text, and only the browser flow calls it."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import string
import subprocess
import tempfile
from pathlib import Path


class Secret:
    """A value that refuses to be printed, logged or serialised by accident."""
    __slots__ = ("_v",)

    def __init__(self, value: str):
        self._v = value

    def reveal(self) -> str:
        return self._v

    def __repr__(self) -> str:
        return "<redacted>"

    __str__ = __repr__

    def __format__(self, spec: str) -> str:
        return "<redacted>"

    def __reduce__(self):
        raise TypeError("a Secret cannot be pickled or serialised")

    def __bool__(self) -> bool:
        return bool(self._v)

    def __eq__(self, other) -> bool:
        return isinstance(other, Secret) and secrets.compare_digest(self._v.encode(), other._v.encode())

    __hash__ = None


SYMBOLS = "!@#$%^&*-_"


def generate_password(length: int = 24) -> Secret:
    """A random password from the operating system's secure generator: at least one lower-case, upper-case, digit and symbol, never derived from anything about the applicant,
    never reused (each call is new)."""
    if length < 16:
        raise ValueError("passwords are at least 16 characters")
    pools = [string.ascii_lowercase, string.ascii_uppercase, string.digits, SYMBOLS]
    chars = [secrets.choice(p) for p in pools] + [secrets.choice("".join(pools)) for _ in range(length - 4)]
    secrets.SystemRandom().shuffle(chars)
    return Secret("".join(chars))


def secret_ref(employer: str, ats: str, host: str, kind: str = "password") -> str:
    """A stable, non-secret name for one credential: the employer, the ATS and the host, so credentials for one employer are never found under another's name."""
    slug = lambda s: "".join(c if c.isalnum() else "-" for c in (s or "").lower()).strip("-")[:40] or "x"      # noqa: E731
    return f"cred:{kind}:{slug(employer)}:{slug(ats)}:{hashlib.sha1((employer + '|' + ats + '|' + host).lower().encode()).hexdigest()[:8]}"


class CredentialStore:
    def put(self, ref: str, value: str | Secret) -> None: raise NotImplementedError
    def get(self, ref: str) -> Secret | None: raise NotImplementedError
    def delete(self, ref: str) -> None: raise NotImplementedError
    def exists(self, ref: str) -> bool: return self.get(ref) is not None


def _text(v: str | Secret) -> str:
    return v.reveal() if isinstance(v, Secret) else str(v)


class MemoryStore(CredentialStore):
    def __init__(self):
        self._d: dict[str, str] = {}

    def put(self, ref, value): self._d[ref] = _text(value)
    def get(self, ref): return Secret(self._d[ref]) if ref in self._d else None
    def delete(self, ref): self._d.pop(ref, None)


def _keychain_key(service: str = "jobai-cred-key", account: str = "jobai") -> str | None:
    """Read the file key from the macOS Keychain when one was stored there (read only; this module never writes it onto a command line)."""
    try:
        r = subprocess.run(["security", "find-generic-password", "-a", account, "-s", service, "-w"], capture_output=True, text=True, timeout=10, encoding="utf-8", errors="replace")
        return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None
    except (OSError, subprocess.SubprocessError):
        return None


def _home_secret(name: str) -> Path:
    """$JOBAI_HOME/secrets/<name>. A file an older version kept at ~/.jobai/<name> is used while the new one does not exist,
    so existing saved passwords stay readable (losing the key would lose them)."""
    from . import home
    new = home.secret_path(name)
    legacy = Path.home() / ".jobai" / name
    return legacy if not new.exists() and legacy.is_file() else new


def key_path() -> Path:
    return _home_secret("cred.key")


def credentials_path() -> Path:
    return _home_secret("credentials.enc")


def load_key(key_file: Path | None = None) -> bytes:
    """Environment, then Keychain, then a 600-mode key file (created on first use). The key is 32 random bytes, URL-safe base64, as Fernet needs."""
    from cryptography.fernet import Fernet
    env = os.environ.get("JOBAI_CRED_KEY")
    if env:
        return env.encode()
    kc = _keychain_key()
    if kc:
        return kc.encode()
    kf = key_file or key_path()
    if kf.exists():
        return kf.read_bytes().strip()
    kf.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = Fernet.generate_key()
    fd = os.open(kf, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key)
    return key


class EncryptedFileStore(CredentialStore):
    def __init__(self, path: Path, key: bytes | None = None):
        from cryptography.fernet import Fernet
        self.path = Path(path)
        self._fernet = Fernet(key or load_key())

    def _read(self) -> dict[str, str]:
        return json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}

    def _write(self, d: dict[str, str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".cred-")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(d, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)                                  # atomic: a crash never leaves a half-written file

    def put(self, ref, value):
        d = self._read()
        d[ref] = self._fernet.encrypt(_text(value).encode()).decode()
        self._write(d)

    def get(self, ref):
        tok = self._read().get(ref)
        if tok is None:
            return None
        try:
            return Secret(self._fernet.decrypt(tok.encode()).decode())
        except Exception:  # noqa: BLE001 - a wrong key or a damaged entry is "no credential", never a crash that prints anything
            return None

    def delete(self, ref):
        d = self._read()
        if d.pop(ref, None) is not None:
            self._write(d)


class SecretManagerStore(CredentialStore):
    """Google Cloud Secret Manager. `client` is injectable so tests never reach Google Cloud."""
    def __init__(self, project: str, client=None):
        self.project, self._client = project, client

    @property
    def client(self):
        if self._client is None:
            from google.cloud import secretmanager
            self._client = secretmanager.SecretManagerServiceClient()
        return self._client

    def _name(self, ref: str) -> str:
        return "jobai-acct-" + hashlib.sha1(ref.encode()).hexdigest()[:24]

    def put(self, ref, value):
        parent, sid = f"projects/{self.project}", self._name(ref)
        try:
            self.client.create_secret(request={"parent": parent, "secret_id": sid, "secret": {"replication": {"automatic": {}}, "labels": {"app": "jobai", "kind": "employer-account"}}})
        except Exception as e:  # noqa: BLE001 - only 'already exists' is fine. Google's permission error also says "(or it may not
            # exist)", so the message is not enough: check the exception type (google.api_core AlreadyExists, gRPC code 409/ALREADY_EXISTS).
            if type(e).__name__ != "AlreadyExists" and getattr(e, "code", None) not in (409,):
                raise
        self.client.add_secret_version(request={"parent": f"{parent}/secrets/{sid}", "payload": {"data": _text(value).encode()}})

    def get(self, ref):
        try:
            r = self.client.access_secret_version(request={"name": f"projects/{self.project}/secrets/{self._name(ref)}/versions/latest"})
        except Exception:  # noqa: BLE001
            return None
        return Secret(r.payload.data.decode())

    def delete(self, ref):
        try:
            self.client.delete_secret(request={"name": f"projects/{self.project}/secrets/{self._name(ref)}"})
        except Exception:  # noqa: BLE001
            pass


def open_credential_store(cfg=None, path: Path | None = None) -> CredentialStore:
    """The right store for where JobAI runs: Secret Manager in the cloud, the encrypted file locally."""
    if cfg is not None and getattr(cfg, "store", "") == "firestore":
        return SecretManagerStore(cfg.gcp_project)
    return EncryptedFileStore(path or credentials_path())
