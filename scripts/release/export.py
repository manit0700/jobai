"""Build a public JobAI release tree from this repository (maintainer tool; no network, never adds a remote, never pushes).

    python scripts/release/export.py --out <new empty dir> [--denylist FILE] [--keep-failed] [--worktree]

1. Takes the files committed at HEAD (`git archive HEAD`; --worktree uses the tracked and untracked-not-ignored files on disk instead).
2. Keeps a file only when it matches ALLOW and no DENY rule (DENY always wins), renames per RENAME, then copies release/overlay/ on top
   (generic stand-ins for the developer's data files).
3. Runs scripts/release/scan.py over the result. On any finding the output is deleted, or with --keep-failed kept with a
   RELEASE_SCAN_FAILED.txt marker (never committed) so the maintainer can inspect it.
4. `git init` in the output and ONE commit "JobAI 0.1.0" by "JobAI contributors <noreply@example.com>", with the maintainer's git
   configuration ignored (no identity, signing key or hook of theirs reaches the new history).
Refuses when --out is inside this repository or already exists and is not empty."""
from __future__ import annotations

import argparse
import fnmatch
import importlib.util
import io
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

VERSION = "0.1.0"
AUTHOR_NAME, AUTHOR_EMAIL = "JobAI contributors", "noreply@example.com"
OVERLAY_DIR = "release/overlay"
FAILED_MARKER = "RELEASE_SCAN_FAILED.txt"

ALLOW = ["src/*", "tests/*", "examples/*", "docs/*", "deploy/gcp/*", ".github/*", "scripts/*",
         "install.sh", "install.ps1", "README.md", "AGENTS.md", "pyproject.toml", "requirements*.txt", "Dockerfile", ".dockerignore",
         ".gitignore", ".gcloudignore", "LICENSE", "LICENSE.*", "CHANGELOG.md"]
DENY = [
    # developer-only deployment of the developer's own project, and its release records
    "deploy/deploy.sh", "deploy/release.sh", "deploy/releases/*", "deploy/.verified/*",
    # developer notes, agents and assistant skills (personal history and facts)
    "JOB_AI_*.md", "SYSTEM_AUDIT.md", "agents/*", ".claude/*", "prototypes/*",
    # the developer's private profile fixture and developer-only scripts (their GCP test runner, their mailbox, the .claude research list).
    # scripts/cloud_test/local_only.txt and cloud_deselect.txt (test names only) ship: CI and tests/conftest.py read them.
    "tests/fixtures/profile_dev/*", "scripts/cloud_test/run.sh", "scripts/cloud_test/cloudbuild.yaml",
    "scripts/unresolved_evidence_search.py", "scripts/research_tracker.py",
    # tests of the files above (they only run against the developer-only files)
    "tests/test_skills.py", "tests/test_release_script.py",
    # the developer's data files: release/overlay/ supplies generic versions
    "src/jobai/data/master_resume.tex", "src/jobai/data/immigration_owner_rules.json", "src/jobai/data/pilot_unresolved.json",
    "src/jobai/data/evidence_manifest.json",
    # the developer's own list of target companies: release/overlay/config/targets.example.yml ships a short generic example instead
    "config/targets.yml",
    # never, wherever they appear
    "*.pdf", "*/.DS_Store", ".DS_Store", "secrets/*", "*/secrets/*", ".env", ".env.*", "*.key", "*.enc", "token*.json", "*/token*.json",
    "client_secret*.json", "*/client_secret*.json", ".dashboard_*", "*.sqlite", "release_denylist.txt", "*/release_denylist.txt",
    "release/*",
]
RENAME: dict[str, str] = {}                 # source path -> published path (none today: the example targets file comes from the overlay)


class ExportError(RuntimeError):
    pass


def _match(path: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(path, p) for p in patterns)


def allowed(path: str) -> bool:
    """DENY wins over ALLOW."""
    return _match(path, ALLOW) and not _match(path, DENY)


def _git(repo: Path, *args: str, binary: bool = False):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False)
    if r.returncode:
        raise ExportError(f"git {' '.join(args)} failed: {r.stderr.decode(errors='replace').strip()[:300]}")
    return r.stdout if binary else r.stdout.decode()


def repo_root(start: Path) -> Path:
    return Path(_git(start, "rev-parse", "--show-toplevel").strip()).resolve()


def source_files(repo: Path, worktree: bool = False) -> dict[str, tuple[bytes, int]]:
    """{path: (content, mode)} from HEAD, or from disk with --worktree."""
    out = {}
    if worktree:
        names = _git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0")
        for n in filter(None, names):
            p = repo / n
            if p.is_file() and not p.is_symlink():
                out[n] = (p.read_bytes(), p.stat().st_mode & 0o777)
        return out
    with tarfile.open(fileobj=io.BytesIO(_git(repo, "archive", "--format=tar", "HEAD", binary=True))) as tf:
        for m in tf.getmembers():
            if m.isfile():
                out[m.name] = (tf.extractfile(m).read(), m.mode & 0o777)
    return out


def plan(files: dict[str, tuple[bytes, int]]) -> tuple[dict[str, tuple[bytes, int]], list[str], list[str]]:
    """(the export's files, overlay paths applied, source paths dropped). Overlay files come from release/overlay/ in the same source."""
    keep, dropped = {}, []
    for path, v in sorted(files.items()):
        if path.startswith(OVERLAY_DIR + "/"):
            continue
        if allowed(path):
            keep[RENAME.get(path, path)] = v
        else:
            dropped.append(path)
    overlay = []
    for path, v in sorted(files.items()):
        if path.startswith(OVERLAY_DIR + "/"):
            dest = path[len(OVERLAY_DIR) + 1:]
            if dest.endswith(".DS_Store"):
                continue
            keep[dest] = v
            overlay.append(dest)
    return keep, overlay, dropped


def check_out(out: Path, repo: Path) -> Path:
    out = Path(out).expanduser().resolve()
    if out == repo or out.is_relative_to(repo):
        raise ExportError(f"--out {out} is inside the repository {repo}: choose a directory outside it")
    if repo.is_relative_to(out):
        raise ExportError(f"--out {out} contains the repository: choose a new directory")
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ExportError(f"--out {out} already exists and is not empty")
    return out


def _load_scan():
    spec = importlib.util.spec_from_file_location("jobai_release_scan", Path(__file__).with_name("scan.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _denylist_tracked(repo: Path, denylist: Path) -> bool:
    try:
        rel = denylist.resolve().relative_to(repo)
    except ValueError:
        return False
    return bool(_git(repo, "ls-files", "--", rel.as_posix()).strip())


def commit(out: Path, executables: list[str] | tuple[str, ...] = ()) -> str:
    """git init + one commit by the generic author. The maintainer's global/system git config is not read.
    `executables` (paths relative to `out`) are recorded as mode 100755 in the commit whatever the filesystem says: on Windows git cannot read
    an executable bit (core.filemode is off), so without this a release cut there would publish deploy/gcp/setup.sh as non-executable."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": AUTHOR_NAME, "GIT_AUTHOR_EMAIL": AUTHOR_EMAIL,
                "GIT_COMMITTER_NAME": AUTHOR_NAME, "GIT_COMMITTER_EMAIL": AUTHOR_EMAIL})

    def g(*a):
        r = subprocess.run(["git", "-C", str(out), "-c", "commit.gpgsign=false", "-c", "core.hooksPath=" + os.devnull, *a],
                           env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode:
            raise ExportError(f"git {a[0]} in the export failed: {r.stderr.strip()[:300]}")
        return r.stdout
    g("init", "-q", "--template=", "-b", "main")
    g("add", "-A", "--", ".", ":!" + FAILED_MARKER)
    if executables:
        g("update-index", "--chmod=+x", "--", *executables)
    g("commit", "-q", "-m", f"JobAI {VERSION}")
    return g("rev-parse", "HEAD").strip()


def export(out: Path, repo: Path | None = None, denylist: Path | None = None, keep_failed: bool = False, worktree: bool = False,
           allow_missing_denylist: bool = False, stream=sys.stdout) -> dict:
    repo = repo_root(Path(repo or Path(__file__).resolve().parent))
    out = check_out(out, repo)
    scan = _load_scan()
    dl = Path(denylist or scan.default_denylist()).expanduser()
    if _denylist_tracked(repo, dl):
        raise ExportError("the denylist is tracked by git in this repository: it must stay a private local file")
    files, overlay, dropped = plan(source_files(repo, worktree))
    out.mkdir(parents=True, exist_ok=True)
    for path, (data, mode) in files.items():
        dest = out / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        os.chmod(dest, mode or 0o644)
    print(f"export: {len(files)} file(s) written to {out} ({len(overlay)} from the overlay, {len(dropped)} source file(s) left out)", file=stream)
    buf = io.StringIO()
    rc = scan.run(out, dl, allow_missing_denylist, stream=buf)
    print(buf.getvalue(), end="", file=stream)
    result = {"out": str(out), "files": len(files), "overlay": overlay, "dropped": dropped, "scan_rc": rc, "commit": None}
    if rc != 0:
        if not keep_failed:
            shutil.rmtree(out)
            print("export: FAILED the scan; the output was deleted (use --keep-failed to inspect it)", file=stream)
            return result
        (out / FAILED_MARKER).write_text("This export FAILED the personal-data scan. Do not publish it.\n\n" + buf.getvalue(), encoding="utf-8")
        print(f"export: FAILED the scan; output kept for review and marked with {FAILED_MARKER}. Do not publish it.", file=stream)
    result["commit"] = commit(out, sorted(p for p, (_, mode) in files.items() if mode & 0o111))
    print(f"export: committed 'JobAI {VERSION}' as {result['commit']} (no remote; nothing pushed)", file=stream)
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", required=True, help="a new directory outside this repository")
    ap.add_argument("--denylist", help="default: $JOBAI_HOME/release_denylist.txt, else ~/.jobai/release_denylist.txt")
    ap.add_argument("--keep-failed", action="store_true", help="keep (and mark) the output when the scan finds something")
    ap.add_argument("--worktree", action="store_true", help="export the files on disk instead of HEAD (for trying rule changes before committing)")
    ap.add_argument("--allow-missing-denylist", action="store_true")
    a = ap.parse_args(argv)
    try:
        r = export(Path(a.out), denylist=Path(a.denylist) if a.denylist else None, keep_failed=a.keep_failed, worktree=a.worktree,
                   allow_missing_denylist=a.allow_missing_denylist)
    except ExportError as e:
        print(f"export: refused: {e}")
        return 2
    return 0 if r["scan_rc"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
