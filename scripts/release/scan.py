"""Personal-data scan for a release export (maintainer tool; standard library only, no network).

    python scripts/release/scan.py <dir> [--denylist FILE] [--allow-missing-denylist]

Walks every file under <dir> (text and binary; PNG text chunks and PDF streams are decoded too) and every relative path, and reports:
  * deny      any term from the local denylist (one term per line, case-insensitive, '#' comments). The denylist is the maintainer's own
              file, by default $JOBAI_HOME/release_denylist.txt (else ~/.jobai/release_denylist.txt). It must never live inside the scanned
              directory and is never shipped.
  * email     an address that is not a placeholder (example.com/.org/.net, reserved .test/.example/.invalid, noreply@, users.noreply.github.com)
  * phone     a formatted US phone number other than the fictional 555-0100..555-0199 range
  * gcp       a literal Google Cloud project id of the form project-<8 hex>-...
  * secret    private keys and token shapes (AKIA..., ghp_..., sk-..., xox?-..., -----BEGIN)
  * path      an absolute /Users/<name> path
Each finding prints as file:line:kind:masked, where masked is the first 2 characters of the match followed by ***.
Exit 0 = clean, 1 = findings, 2 = usage error (for example no denylist)."""
from __future__ import annotations

import argparse
import os
import re
import sys
import zlib
from pathlib import Path

PLACEHOLDER_DOMAINS = ("example.com", "example.org", "example.net", "users.noreply.github.com")
PLACEHOLDER_TLDS = (".test", ".example", ".invalid", ".localhost")
PLACEHOLDER_LOCALS = ("noreply", "no-reply")
PLACEHOLDER_USERS = {"you", "me", "user", "username", "example", "name", "runner", "shared"}

EMAIL = re.compile(r"(?<![A-Za-z0-9._%+-])([A-Za-z0-9._%+-]+)@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})(?![A-Za-z0-9-])")
PHONE = re.compile(r"(?<![\w-])(?:\+?1[ .-])?(?:\(([2-9]\d{2})\) ?|([2-9]\d{2})[ .-])([2-9]\d{2})[ .-](\d{4})(?![\w-])")
GCP = re.compile(r"project-[0-9a-f]{8}-")
SECRETS = [re.compile(p) for p in (r"AKIA[0-9A-Z]{16}", r"\bgh[pousr]_[A-Za-z0-9]{20,}", r"\bgithub_pat_[A-Za-z0-9_]{20,}",
                                   r"(?<![\w-])sk-[A-Za-z0-9_-]{16,}", r"\bxox[abposr]-[A-Za-z0-9-]{8,}", r"-----BEGIN[ A-Z0-9]*-----")]
USERS_PATH = re.compile(r"/Users/([A-Za-z0-9._-]+)")
TEXT_SAMPLE = 8192


def default_denylist() -> Path:
    return Path(os.environ.get("JOBAI_HOME") or Path.home() / ".jobai").expanduser() / "release_denylist.txt"


def mask(s: str) -> str:
    return s[:2] + "***"


def load_denylist(path: Path) -> list[str]:
    terms = []
    for ln in Path(path).read_text(encoding="utf-8").splitlines():
        t = ln.strip()
        if t and not t.startswith("#") and len(t) >= 3:
            terms.append(t)
    return sorted(set(terms), key=lambda x: (-len(x), x.lower()))


def _edge(ch: str, before: bool) -> str:
    """A term that starts (ends) with a letter must not be glued to another letter; with a digit, not to another digit."""
    if ch.isalpha():
        return r"(?<![A-Za-z])" if before else r"(?![A-Za-z])"
    if ch.isdigit():
        return r"(?<!\d)" if before else r"(?!\d)"
    return ""


def term_pattern(term: str) -> re.Pattern:
    return re.compile(_edge(term[0], True) + re.escape(term) + _edge(term[-1], False), re.I)


def _placeholder_email(local: str, domain: str) -> bool:
    d = domain.lower()
    return (local.lower() in PLACEHOLDER_LOCALS or any(d == p or d.endswith("." + p) for p in PLACEHOLDER_DOMAINS)
            or d.endswith(PLACEHOLDER_TLDS))


def _png_text(data: bytes) -> str:
    out, i = [], 8
    while i + 8 <= len(data):
        n, kind = int.from_bytes(data[i:i + 4], "big"), data[i + 4:i + 8]
        body = data[i + 8:i + 8 + n]
        if kind in (b"tEXt", b"iTXt"):
            out.append(body.replace(b"\0", b" ").decode("latin-1"))
        elif kind == b"zTXt":
            k, _, rest = body.partition(b"\0")
            try:
                out.append(k.decode("latin-1") + " " + zlib.decompress(rest[1:]).decode("latin-1"))
            except zlib.error:
                pass
        i += 12 + n
    return "\n".join(out)


def _pdf_streams(data: bytes) -> str:
    out = []
    for m in re.finditer(rb"stream\r?\n(.*?)endstream", data, re.S):
        try:
            out.append(zlib.decompress(m.group(1)).decode("latin-1"))
        except zlib.error:
            pass
    return "\n".join(out)


def file_text(path: Path) -> str:
    data = path.read_bytes()
    if b"\0" not in data[:TEXT_SAMPLE]:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            pass
    text = data.decode("latin-1")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        text += "\n" + _png_text(data)
    elif data.startswith(b"%PDF"):
        text += "\n" + _pdf_streams(data)
    return text


def scan_text(text: str, deny: list[re.Pattern]) -> list[tuple[int, str, str]]:
    """[(line, kind, matched)] for one text."""
    hits = []
    for n, line in enumerate(text.splitlines() or [text], 1):
        for p in deny:
            hits += [(n, "deny", m.group(0)) for m in p.finditer(line)]
        for m in EMAIL.finditer(line):
            templated = m.start() > 0 and line[m.start() - 1] in "}$>%"          # "${PROJECT_NUMBER}-compute@...": a template, not an address
            if not templated and not _placeholder_email(m.group(1), m.group(2)):
                hits.append((n, "email", m.group(0)))
        for m in PHONE.finditer(line):
            if not (m.group(3) == "555" and m.group(4).startswith("01")):
                hits.append((n, "phone", m.group(0)))
        hits += [(n, "gcp", m.group(0)) for m in GCP.finditer(line)]
        for p in SECRETS:
            hits += [(n, "secret", m.group(0)) for m in p.finditer(line)]
        hits += [(n, "path", m.group(0)) for m in USERS_PATH.finditer(line) if m.group(1).lower() not in PLACEHOLDER_USERS]
    return hits


def scan_dir(root: Path, terms: list[str]) -> list[str]:
    """Masked findings, one 'file:line:kind:masked' string each. The .git directory is skipped (a fresh export's history is the files)."""
    root = Path(root)
    deny = [term_pattern(t) for t in terms]
    out = []
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if rel == ".git" or rel.startswith(".git/") or p.is_dir() or p.is_symlink():
            continue
        out += [f"{rel}:0:{k}:{mask(s)}" for _, k, s in scan_text(rel, deny)]
        out += [f"{rel}:{n}:{k}:{mask(s)}" for n, k, s in scan_text(file_text(p), deny)]
    return out


def run(root: Path, denylist: Path | None = None, allow_missing_denylist: bool = False, stream=sys.stdout) -> int:
    root = Path(root).resolve()
    if not root.is_dir():
        print(f"scan: {root} is not a directory", file=stream)
        return 2
    dl = Path(denylist or default_denylist()).expanduser().resolve()
    if dl.is_relative_to(root):
        print("scan: the denylist must not be inside the scanned directory (it would ship)", file=stream)
        return 2
    if dl.exists():
        terms = load_denylist(dl)
    elif allow_missing_denylist:
        terms = []
        print("scan: WARNING no denylist; only the generic patterns are checked", file=stream)
    else:
        print(f"scan: no denylist at {dl} (make one with scripts/release/make_denylist.py, or pass --allow-missing-denylist)", file=stream)
        return 2
    hits = scan_dir(root, terms)
    for h in hits:
        print(h, file=stream)
    print(f"scan: {len(hits)} finding(s) in {root} ({len(terms)} denylist term(s))", file=stream)
    return 1 if hits else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("dir")
    ap.add_argument("--denylist", help="default: $JOBAI_HOME/release_denylist.txt, else ~/.jobai/release_denylist.txt")
    ap.add_argument("--allow-missing-denylist", action="store_true")
    a = ap.parse_args(argv)
    return run(Path(a.dir), Path(a.denylist) if a.denylist else None, a.allow_missing_denylist)


if __name__ == "__main__":
    sys.exit(main())
