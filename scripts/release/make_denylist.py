"""Build the maintainer's local release denylist from a private profile folder (maintainer tool; standard library + PyYAML, no network).

    python scripts/release/make_denylist.py --from <profile folder> [--out FILE] [--gcp-project-from FILE ...] [--extra TERM ...]

Reads profile.yml, bank.yml and test_env.json (whichever exist) at run time and writes one term per line: name parts and joined names,
every email address (and its local part), phone digits in the usual formats, ZIP, county and street, school names and aliases, employer
names, GitHub user, project folder names, LinkedIn handle, other profile handles, website domains, project names from bank.yml, and any Google Cloud project id
found in the --gcp-project-from files. The output defaults to $JOBAI_HOME/release_denylist.txt (else ~/.jobai/release_denylist.txt),
mode 0600 in a 0700 folder. The script holds no personal data and never prints a term in full."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

import yaml

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
URL = re.compile(r"(?:https?://)?(?:www\.)?((?:linkedin|github|leetcode|gitlab|x|twitter)\.com/[^\s\"')<>]+|[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[a-z]{2,}/?[^\s\"')<>]*)")
GCP_ID = re.compile(r"project-[0-9a-f]{8}-[0-9a-z]+(?:-[0-9a-z]+)*")
HANDLE_HOSTS = ("linkedin.com", "github.com", "leetcode.com", "gitlab.com", "x.com", "twitter.com")
GENERIC = {"in", "u", "pub", "profile", "school", "company", "www", "http", "https", "com", "org", "edu"}
MIN_LEN = 3
SLUG_MIN = 8


def default_out() -> Path:
    return Path(os.environ.get("JOBAI_HOME") or Path.home() / ".jobai").expanduser() / "release_denylist.txt"


def _strings(x):
    if isinstance(x, dict):
        for v in x.values():
            yield from _strings(v)
    elif isinstance(x, list):
        for v in x:
            yield from _strings(v)
    elif isinstance(x, str):
        yield x


def _get(d, *keys):
    for k in keys:
        d = d.get(k) if isinstance(d, dict) else None
    return d


def _phone_forms(digits: str) -> list[str]:
    d = re.sub(r"\D", "", digits or "")[-10:]
    if len(d) != 10:
        return []
    a, b, c = d[:3], d[3:6], d[6:]
    return [d, f"{a}-{b}-{c}", f"({a}) {b}-{c}", f"{a}.{b}.{c}", f"{a} {b} {c}", f"({a}){b}-{c}", f"+1{d}", f"{b}-{c}"]


def _handle(url: str) -> list[str]:
    """The account part of a profile URL (linkedin.com/in/<handle>, github.com/<user>), or the site's domain."""
    u = urlsplit(url if "://" in url else "https://" + url)
    host = (u.hostname or "").lower().removeprefix("www.")
    parts = [p for p in u.path.split("/") if p and p.lower() not in GENERIC]
    if host in HANDLE_HOSTS:
        return parts[:1]
    return [host] if host and "." in host else []


def _project_names(bank: dict) -> list[str]:
    """Each project's key (when at least SLUG_MIN long), each title, and the name part of each title (the text before ' -- ', ' — ', ' | ', ':' or '(')."""
    out = []
    for key, p in (bank.get("projects") or {}).items():
        if len(str(key)) >= SLUG_MIN:             # a short key ('laser', 'fusion') is an ordinary word; the titles below still name the project
            out.append(str(key))
        for k, v in (p.items() if isinstance(p, dict) else ()):
            if k.startswith("title") and isinstance(v, str):
                out.append(v.strip())
                out.append(re.split(r"\s+(?:--|[—–|-])\s+|\s*[(|:]", v, maxsplit=1)[0].strip())
    return out


def terms_from(folder: Path, gcp_files: list[Path] = (), extra: list[str] = ()) -> list[str]:
    folder = Path(folder)
    prof = yaml.safe_load((folder / "profile.yml").read_text(encoding="utf-8")) if (folder / "profile.yml").exists() else {}
    bank = yaml.safe_load((folder / "bank.yml").read_text(encoding="utf-8")) if (folder / "bank.yml").exists() else {}
    env = json.loads((folder / "test_env.json").read_text(encoding="utf-8")) if (folder / "test_env.json").exists() else {}
    t: list[str] = list(extra)
    ident = prof.get("identity") or {}
    first, last, middle = (ident.get(k) or "" for k in ("first_name", "last_name", "middle_name"))
    t += [ident.get(k) or "" for k in ("name", "first_name", "last_name", "legal_name", "middle_name")]
    t += [prof.get("signature", {}).get("name") or ""] if isinstance(prof.get("signature"), dict) else []
    if first and last:
        t += [first + last, last + first, f"{first}.{last}", f"{first}_{last}", f"{first}-{last}", f"{last}, {first}", f"{first[0]}{last}"]
    t += _phone_forms(ident.get("phone_digits") or ident.get("phone") or "")
    addr = prof.get("address") or {}
    t += [addr.get(k) or "" for k in ("zip", "county", "street", "street1", "street2", "line1", "line2", "address1", "address2")]
    for e in prof.get("education") or []:
        t += [e.get("school") or "", e.get("school_short") or ""] + list(e.get("school_aliases") or [])
    t += [_get(prof, "current_role", "company") or ""]
    t += [x.get("org") or "" for x in bank.get("experience") or [] if isinstance(x, dict)]
    t += [_get(prof, "kb_sources", "github_user") or ""]
    t += [b for b in (Path(str(d)).name for d in _get(prof, "kb_sources", "project_dirs") or []) if len(b) >= SLUG_MIN]
    for k in ("linkedin", "github", "website", "leetcode"):
        t += _handle(ident.get(k) or "")
    t += _project_names(bank)
    for s in list(_strings(prof)) + list(_strings(bank)) + [str(v) for v in env.values()]:
        for m in EMAIL.findall(s):
            local, _, domain = m.partition("@")
            if not domain.lower().endswith(("example.com", "example.org", "example.net")):
                t += [m, local]
    for f in gcp_files:
        if Path(f).exists():
            t += GCP_ID.findall(Path(f).read_text(errors="replace", encoding="utf-8"))
    seen, out = set(), []
    for x in (str(x).strip() for x in t):
        if len(x) >= MIN_LEN and x.lower() not in GENERIC and x.lower() not in seen:
            seen.add(x.lower())
            out.append(x)
    return sorted(out, key=str.lower)


def write(terms: list[str], out: Path) -> Path:
    out = Path(out).expanduser()
    if not out.parent.exists():
        out.parent.mkdir(parents=True, mode=0o700)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("# JobAI release denylist: private, local only, never commit or ship. One term per line, case-insensitive.\n")
        f.write("\n".join(terms) + "\n")
    os.chmod(out, 0o600)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--from", dest="src", required=True, help="a profile folder (profile.yml, bank.yml, optional test_env.json)")
    ap.add_argument("--out", help="default: $JOBAI_HOME/release_denylist.txt, else ~/.jobai/release_denylist.txt")
    ap.add_argument("--gcp-project-from", action="append", default=[], help="file(s) to read Google Cloud project ids from")
    ap.add_argument("--extra", action="append", default=[], help="an extra term (repeatable)")
    a = ap.parse_args(argv)
    if not (Path(a.src) / "profile.yml").exists():
        print(f"make_denylist: no profile.yml in {a.src}")
        return 2
    terms = terms_from(Path(a.src), [Path(p) for p in a.gcp_project_from], a.extra)
    out = write(terms, Path(a.out) if a.out else default_out())
    print(f"make_denylist: wrote {len(terms)} term(s) to {out} (mode 600); preview: " + ", ".join(x[:2] + "***" for x in terms[:5]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
