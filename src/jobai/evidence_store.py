"""Where the applicant's verified evidence files live, and proof that they are the approved ones.

The evidence (profile ledger, education and resume facts, bullet bank ...) is private applicant data. It is never baked into the container image and never committed. In production it
sits in a private, versioned Cloud Storage bucket (JOBAI_EVIDENCE_BUCKET, optional prefix JOBAI_EVIDENCE_PREFIX) that the runtime service account can only READ. At start the files are downloaded
to the run's temp directory and every one is checked against `data/evidence_manifest.json`: a list of file names, sizes and SHA-256 hashes (no facts) that ships inside the immutable image, so
the manifest is protected by the image digest and by the owner-approved release. If JOBAI_EVIDENCE_HMAC_KEY is set the manifest's HMAC signature is verified as well.
A missing, changed or extra-unlisted file means the evidence is NOT usable: strict callers (the release self-test and the apply run) fail closed.

Local development reads the repo's own `ref/` directory (never committed) and only warns on a mismatch unless JOBAI_EVIDENCE_STRICT=1."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path

from . import profile as _profile

MANIFEST_PATH = _profile.data_file("evidence_manifest")       # the profile folder's copy, else the bundled data/ one
DEFAULT_REF = Path(__file__).resolve().parents[2] / "ref"
REF_ENV = "JOBAI_REF_DIR"
_verified_dir: Path | None = None            # set by ensure() once a downloaded copy has passed verification


class EvidenceError(RuntimeError):
    pass


def ref_dir() -> Path:
    """The directory the evidence modules read: the verified download in production, the repo's ref/ in development."""
    if _verified_dir is not None:
        return _verified_dir
    return Path(os.environ[REF_ENV]) if os.environ.get(REF_ENV) else DEFAULT_REF


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _canon(files: dict) -> bytes:
    return json.dumps(files, sort_keys=True, separators=(",", ":")).encode()


def build_manifest(directory: Path, key: str | None = None) -> dict:
    """Hashes of every .json file in a directory. Run by the owner when an evidence file is deliberately changed; commit the result, never the files."""
    files = {p.name: {"sha256": sha256_file(p), "size": p.stat().st_size} for p in sorted(Path(directory).glob("*.json"))}
    m = {"version": 1, "about": "File names, sizes and SHA-256 hashes of the approved applicant evidence files. Contains no facts.", "files": files}
    if key:
        m["signature"] = hmac.new(key.encode(), _canon(files), hashlib.sha256).hexdigest()
    return m


DATA_FILE = _profile.DATA_FILES["evidence_manifest"]


def user_evidence_dir() -> Path:
    """A self-hosted user's own evidence folder: $JOBAI_HOME/evidence (never the developer's ref/ directory)."""
    return _profile.jobai_home() / "evidence"


def user_manifest_path() -> Path:
    return _profile.jobai_home() / "profile" / DATA_FILE


def write_user_manifest(directory: Path | None = None, out: Path | None = None, key: str | None = None) -> tuple[Path, dict]:
    """Build the manifest of the user's OWN evidence folder (default $JOBAI_HOME/evidence) with the same hashing as build_manifest, and write it
    owner-only (0600) to $JOBAI_HOME/profile/evidence_manifest.json. The developer's ref directory is read only when it is passed as `directory`.
    Raises FileNotFoundError when the folder does not exist; nothing is written then."""
    d = Path(directory).expanduser() if directory else user_evidence_dir()
    if not d.is_dir():
        raise FileNotFoundError(f"no evidence folder at {d}")
    m = build_manifest(d, key)
    dest = Path(out) if out else user_manifest_path()
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(dest.parent, 0o700)
    except OSError:
        pass
    tmp = dest.with_name(dest.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(m, indent=1) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, dest)
    return dest, m


def load_manifest(path: Path | None = None) -> dict:
    return json.loads(Path(path or MANIFEST_PATH).read_text(encoding="utf-8"))


def verify_dir(directory: Path, manifest: dict | None = None, key: str | None = None) -> dict:
    """{'ok', 'missing', 'changed', 'unlisted', 'signature'}. Reads and hashes only."""
    directory = Path(directory)
    try:
        m = manifest or load_manifest()
    except (OSError, ValueError) as e:
        return {"ok": False, "missing": [], "changed": [], "unlisted": [], "signature": "manifest unreadable: " + type(e).__name__, "dir": str(directory)}
    files = m.get("files") or {}
    missing = [n for n in files if not (directory / n).is_file()]
    changed = [n for n, v in files.items() if (directory / n).is_file() and sha256_file(directory / n) != v["sha256"]]
    unlisted = sorted(p.name for p in directory.glob("*.json") if p.name not in files) if directory.is_dir() else []
    sig = "not signed"
    if m.get("signature"):
        if key:
            good = hmac.compare_digest(m["signature"], hmac.new(key.encode(), _canon(files), hashlib.sha256).hexdigest())
            sig = "valid" if good else "INVALID"
        else:
            sig = "present, not checked (no key)"
    ok = bool(files) and not missing and not changed and sig != "INVALID"
    return {"ok": ok, "missing": missing, "changed": changed, "unlisted": unlisted, "signature": sig, "dir": str(directory)}


def fetch(bucket: str, prefix: str, dest: Path, manifest: dict | None = None, client=None) -> dict:
    """Download the manifest's files from the private bucket into `dest` and verify them. Read-only toward the bucket (no upload, no delete)."""
    m = manifest or load_manifest()
    if client is None:
        from google.cloud import storage
        client = storage.Client()
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    b = client.bucket(bucket)
    for name in m["files"]:
        b.blob(f"{prefix.strip('/')}/{name}".lstrip("/")).download_to_filename(str(dest / name))
    return verify_dir(dest, m, os.getenv("JOBAI_EVIDENCE_HMAC_KEY"))


def ensure(strict: bool | None = None, client=None, data_dir: str | None = None) -> dict:
    """Make the evidence available and verified. With JOBAI_EVIDENCE_BUCKET set: download and verify, then point the evidence modules at the download. Otherwise verify the local directory.
    Strict (the default when a bucket is configured, or when JOBAI_EVIDENCE_STRICT=1) raises EvidenceError on any problem; otherwise the problem is returned for the caller to show."""
    bucket = os.getenv("JOBAI_EVIDENCE_BUCKET")
    if strict is None:
        strict = bool(bucket) or os.getenv("JOBAI_EVIDENCE_STRICT") == "1" or bool(os.getenv("CLOUD_RUN_JOB") or os.getenv("K_SERVICE"))      # in the cloud, never run blind
    key = os.getenv("JOBAI_EVIDENCE_HMAC_KEY")
    try:
        if bucket:
            dest = Path(data_dir or os.getenv("JOBAI_DATA_DIR") or "/tmp/jobai-data") / "evidence"
            r = fetch(bucket, os.getenv("JOBAI_EVIDENCE_PREFIX", "evidence"), dest, client=client)
            global _verified_dir
            if r["ok"]:
                _verified_dir = dest
            source = f"gs://{bucket}"
        else:
            r, source = verify_dir(ref_dir(), key=key), "local ref directory"
    except Exception as e:  # noqa: BLE001 - an unreadable bucket is an evidence failure, never a crash that hides it
        r, source = {"ok": False, "missing": [], "changed": [], "unlisted": [], "signature": "", "error": f"{type(e).__name__}: {str(e)[:120]}", "dir": ""}, "bucket"
    r = {**r, "source": source, "strict": strict}
    if strict and not r["ok"]:
        raise EvidenceError("applicant evidence is not usable (" + "; ".join(f"{k}: {v}" for k, v in r.items() if k in ("missing", "changed", "signature", "error") and v) + ")")
    return r


if __name__ == "__main__":                      # python -m jobai.evidence_store manifest   (writes data/evidence_manifest.json from ref/)
    import sys
    if sys.argv[1:2] == ["manifest"]:
        out = build_manifest(ref_dir(), os.getenv("JOBAI_EVIDENCE_HMAC_KEY"))
        MANIFEST_PATH.write_text(json.dumps(out, indent=1) + "\n", encoding="utf-8")
        print(f"wrote {MANIFEST_PATH} for {len(out['files'])} file(s)")
    else:
        print(json.dumps(verify_dir(ref_dir(), key=os.getenv("JOBAI_EVIDENCE_HMAC_KEY")), indent=1))
