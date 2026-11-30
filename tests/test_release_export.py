"""The release tools (scripts/release): allow/deny precedence, overlay, refusals, fresh one-commit history, and the personal-data scan.

Synthetic personal values are assembled at run time (split literals) so this file itself passes the scan it tests."""
import importlib.util
import io
import os
import stat
import subprocess
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1] / "scripts" / "release"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"jobai_release_{name}", TOOLS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


E, S, D = _load("export"), _load("scan"), _load("make_denylist")
SECRET_NAME = "Zanzi" + "barquux"                     # a made-up personal term for the denylist


def git(repo, *a):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *a],
                          capture_output=True, text=True, check=True, encoding="utf-8", errors="replace").stdout


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    files = {
        "src/jobai/app.py": "print('hello')\n",
        "src/jobai/data/master_resume.tex": f"% {SECRET_NAME}\n",
        "release/overlay/src/jobai/data/master_resume.tex": "% fictional template\n",
        "release/overlay/scripts/tool.py": "# generic\n",
        "scripts/tool.py": f"# {SECRET_NAME}\n",
        "scripts/cloud_test/run.sh": "echo dev\n",
        "JOB_AI_NOTES.md": "notes\n",
        "README.md": "# JobAI\n",
        "config/targets.yml": "companies: [{name: Mine, ats: lever, token: mine}]\n",
        "release/overlay/config/targets.example.yml": "companies: [{name: Example, ats: lever, token: example}]\n",
        "tests/fixtures/profile_dev/profile.yml": "identity: {}\n",
        "tests/test_ok.py": "def test_ok():\n    pass\n",
        "docs/guide.md": "guide\n",
        "docs/poster.pdf": "%PDF-1.4\n",
        "deploy/deploy.sh": "echo dev\n",
        "deploy/gcp/setup.sh": "echo kit\n",
        "random.txt": "not allowed\n",
    }
    for p, body in files.items():
        (r / p).parent.mkdir(parents=True, exist_ok=True)
        (r / p).write_text(body, encoding="utf-8")
    os.chmod(r / "deploy/gcp/setup.sh", 0o755)
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "core.filemode", "false")                   # behave like Windows on every OS: git does not read the filesystem's executable bit
    git(r, "add", "-A")
    git(r, "update-index", "--chmod=+x", "--", "deploy/gcp/setup.sh")   # recorded in git, as in the real repository (100755)
    git(r, "commit", "-q", "-m", "dev history")
    return r


@pytest.fixture
def denylist(tmp_path):
    d = tmp_path / "private" / "release_denylist.txt"
    d.parent.mkdir()
    d.write_text("# private\n" + SECRET_NAME + "\n", encoding="utf-8")
    return d


def run_export(repo, out, denylist, **kw):
    return E.export(out, repo=repo, denylist=denylist, stream=io.StringIO(), **kw)


# --- rules ---------------------------------------------------------------------------------------------------------------------------------
def test_deny_wins_over_allow_and_unlisted_files_stay_out():
    for p in ("src/jobai/cli.py", "tests/test_x.py", "docs/install.md", "deploy/gcp/setup.sh", ".github/workflows/test.yml", "scripts/gmail_auth.py",
              "README.md", "requirements-dev.txt"):
        assert E.allowed(p), p
    for p in ("src/jobai/data/master_resume.tex", "src/jobai/data/immigration_owner_rules.json", "src/jobai/data/pilot_unresolved.json",
              "src/jobai/data/evidence_manifest.json", "tests/fixtures/profile_dev/profile.yml", "scripts/cloud_test/run.sh", "scripts/cloud_test/cloudbuild.yaml", "deploy/deploy.sh",
              "deploy/release.sh", "deploy/releases/x.previous", "docs/poster.pdf", "src/jobai/.DS_Store", "JOB_AI_TASKS.md", "SYSTEM_AUDIT.md",
              "agents/a.md", ".claude/skills/x/SKILL.md", "prototypes/x.py", "random.txt", "release/overlay/x",
              "config/targets.yml"):
        assert not E.allowed(p), p


def test_export_applies_rules_overlay_rename_and_makes_one_generic_commit(repo, tmp_path, denylist):
    out = tmp_path / "public"
    r = run_export(repo, out, denylist)
    assert r["scan_rc"] == 0 and r["commit"]
    got = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file() and ".git" not in p.relative_to(out).parts)
    assert got == ["README.md", "config/targets.example.yml", "deploy/gcp/setup.sh", "docs/guide.md", "scripts/tool.py",
                   "src/jobai/app.py", "src/jobai/data/master_resume.tex", "tests/test_ok.py"]
    assert (out / "src/jobai/data/master_resume.tex").read_text(encoding="utf-8") == "% fictional template\n"      # the overlay replaced the denied file
    assert (out / "scripts/tool.py").read_text(encoding="utf-8") == "# generic\n"                                  # and wins over an allowed one
    assert "token: example" in (out / "config/targets.example.yml").read_text(encoding="utf-8")                # the example list, never the developer's own
    assert "Mine" not in (out / "config/targets.example.yml").read_text(encoding="utf-8")
    staged = subprocess.run(["git", "-C", str(out), "ls-files", "-s", "--", "deploy/gcp/setup.sh", "README.md"], capture_output=True, text=True,
                            encoding="utf-8", errors="replace").stdout.split("\n")
    assert staged[0].startswith("100644") and staged[1].startswith("100755")              # the commit records the executable bit on every OS
    if os.name != "nt":                                                                  # Windows files have no POSIX executable bit
        assert os.stat(out / "deploy/gcp/setup.sh").st_mode & stat.S_IXUSR
    log = subprocess.run(["git", "-C", str(out), "log", "--format=%an <%ae>|%cn <%ce>|%s"], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.splitlines()
    assert log == ["JobAI contributors <noreply@example.com>|JobAI contributors <noreply@example.com>|JobAI 0.1.0"]
    assert subprocess.run(["git", "-C", str(out), "remote"], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout == ""


def test_export_reads_head_not_uncommitted_edits(repo, tmp_path, denylist):
    (repo / "src/jobai/app.py").write_text("uncommitted\n", encoding="utf-8")
    out = tmp_path / "public"
    run_export(repo, out, denylist)
    assert (out / "src/jobai/app.py").read_text(encoding="utf-8") == "print('hello')\n"


def test_refuses_out_inside_the_repo_or_not_empty(repo, tmp_path, denylist):
    with pytest.raises(E.ExportError, match="inside the repository"):
        run_export(repo, repo / "public", denylist)
    full = tmp_path / "full"
    full.mkdir()
    (full / "x").write_text("x", encoding="utf-8")
    with pytest.raises(E.ExportError, match="not empty"):
        run_export(repo, full, denylist)
    assert (full / "x").read_text(encoding="utf-8") == "x"


def test_a_failed_scan_deletes_the_output_or_keeps_it_marked_and_uncommitted(repo, tmp_path, denylist):
    (repo / "docs/leak.md").write_text(f"written by {SECRET_NAME}\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "leak")
    out = tmp_path / "public"
    r = run_export(repo, out, denylist)
    assert r["scan_rc"] == 1 and r["commit"] is None and not out.exists()
    r = run_export(repo, out, denylist, keep_failed=True)
    assert (out / E.FAILED_MARKER).exists() and SECRET_NAME not in (out / E.FAILED_MARKER).read_text(encoding="utf-8")
    tracked = subprocess.run(["git", "-C", str(out), "ls-files"], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.split()
    assert E.FAILED_MARKER not in tracked and "docs/leak.md" in tracked


def test_the_denylist_is_never_taken_from_the_repo(repo, tmp_path):
    inside = repo / "release_denylist.txt"
    inside.write_text(SECRET_NAME + "\n", encoding="utf-8")
    git(repo, "add", "-f", "release_denylist.txt")
    git(repo, "commit", "-q", "-m", "oops")
    with pytest.raises(E.ExportError, match="tracked"):
        run_export(repo, tmp_path / "public", inside)


# --- scan ----------------------------------------------------------------------------------------------------------------------------------
def scan(tmp_path, text, terms=(SECRET_NAME,), name="f.txt"):
    root = tmp_path / "tree"
    root.mkdir(exist_ok=True)
    (root / name).write_bytes(text if isinstance(text, bytes) else text.encode())
    dl = tmp_path / "dl.txt"
    dl.write_text("\n".join(terms) + "\n", encoding="utf-8")
    buf = io.StringIO()
    rc = S.run(root, dl, stream=buf)
    return rc, [ln for ln in buf.getvalue().splitlines() if not ln.startswith("scan:")]


@pytest.mark.parametrize("text,kind", [
    ("hi " + SECRET_NAME.lower() + " there", "deny"),
    ("mail " + "jane.q" + "@" + "corpmail.com", "email"),
    ("call (214) " + "867-5309", "phone"),
    ("call 214-" + "867-5309", "phone"),
    ("gcloud --project " + "project-" + "1a2b3c4d-" + "e5f6", "gcp"),
    ("key " + "AKIA" + "ABCDEFGHIJKLMNOP", "secret"),
    ("tok " + "ghp_" + "a" * 30, "secret"),
    ("tok " + "sk-" + "b" * 24, "secret"),
    ("tok " + "xoxb-" + "1234567890-abc", "secret"),
    ("-----" + "BEGIN OPENSSH PRIVATE KEY-----", "secret"),
    ("open " + "/Users" + "/alice/Desktop/x", "path"),
])
def test_scan_catches_each_pattern_and_masks_the_match(tmp_path, text, kind):
    rc, hits = scan(tmp_path, "line one\n" + text + "\n")
    assert rc == 1 and len(hits) == 1
    f, line, k, masked = hits[0].split(":", 3)
    assert (f, line, k) == ("f.txt", "2", kind) and masked.endswith("***") and len(masked) == 5


def test_scan_masks_denylist_terms_to_two_characters(tmp_path):
    rc, hits = scan(tmp_path, f"by {SECRET_NAME}\n")
    assert hits == ["f.txt:1:deny:Za***"] and SECRET_NAME not in "\n".join(hits)


def test_scan_passes_placeholders(tmp_path):
    text = ("alex@example.com noreply@greenhouse.io 12345+u@users.noreply.github.com ops@corp.example.org (214) 555-0123 555-0199\n"
            "a@b.test \"${PN}-compute@developer.gserviceaccount.com\" /Users/you/x /Users/<name>/y task-runner\n")
    assert scan(tmp_path, text) == (0, [])


def test_scan_reads_binary_files_png_text_and_file_names(tmp_path):
    import struct
    import zlib

    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"zTXt", b"Author\0\0" + zlib.compress(SECRET_NAME.encode())) + chunk(b"IEND", b"")
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    rc, hits = scan(tmp_path / "a", png, name="pic.png")
    assert rc == 1 and any(":deny:Za***" in h for h in hits)
    rc, hits = scan(tmp_path / "b", "clean\n", name=SECRET_NAME.lower() + ".txt")
    assert rc == 1 and hits == [SECRET_NAME.lower() + ".txt:0:deny:za***"]


def test_scan_needs_a_denylist_outside_the_tree(tmp_path, monkeypatch):
    root = tmp_path / "tree"
    root.mkdir()
    (root / "release_denylist.txt").write_text(SECRET_NAME + "\n", encoding="utf-8")
    assert S.run(root, root / "release_denylist.txt", stream=io.StringIO()) == 2
    monkeypatch.setenv("JOBAI_HOME", str(tmp_path / "home"))
    assert S.default_denylist() == tmp_path / "home" / "release_denylist.txt"
    assert S.run(root, None, stream=io.StringIO()) == 2                              # missing: refused, never silently skipped
    (root / "release_denylist.txt").unlink()
    assert S.run(root, None, allow_missing_denylist=True, stream=io.StringIO()) == 0


# --- make_denylist ---------------------------------------------------------------------------------------------------------------------------
def test_make_denylist_reads_a_profile_folder_and_writes_a_private_file(tmp_path):
    src = tmp_path / "profile"
    src.mkdir()
    (src / "profile.yml").write_text(
        "identity: {name: Quilla Vantorp, first_name: Quilla, last_name: Vantorp, phone_digits: '2148675309', "
        "linkedin: 'https://www.linkedin.com/in/quillav', github: 'https://github.com/qvantorp', website: 'https://quilla.dev'}\n"
        "address: {zip: '75011', county: Brixford}\neducation: [{school: Northgate Institute, school_short: NGI, school_aliases: [Northgate]}]\n"
        "current_role: {company: Lumenfold Labs}\nresume: {template_email: 'quilla" + "@" + "mailbox.net'}\n", encoding="utf-8")
    (src / "bank.yml").write_text("projects: {orbitalkit: {title: 'OrbitalKit -- Satellite Planner', date: '2026'}}\nexperience: [{org: Corvane Co}]\n", encoding="utf-8")
    out = tmp_path / "home" / "release_denylist.txt"
    assert D.main(["--from", str(src), "--out", str(out)]) == 0
    terms = {t.lower() for t in S.load_denylist(out)}
    for t in ("Quilla", "Vantorp", "QuillaVantorp", "2148675309", "214-867-" + "5309", "75011", "Brixford", "Northgate Institute", "NGI", "Lumenfold Labs",
              "Corvane Co", "quillav", "qvantorp", "quilla.dev", "OrbitalKit", "orbitalkit", "quilla" + "@" + "mailbox.net"):
        assert t.lower() in terms, t
    if os.name != "nt":                      # POSIX owner-only modes; Windows has no such mode (docs/install.md: permissions are not restricted there)
        assert stat.S_IMODE(out.stat().st_mode) == 0o600 and stat.S_IMODE(out.parent.stat().st_mode) == 0o700


def test_the_shipped_example_targets_are_a_short_generic_list_not_the_developers_own():
    """The public example board list is 5-8 public boards across the supported ATSs, loads as targets, and shares no board with the developer's
    own config/targets.yml (which never ships)."""
    import yaml
    from jobai import sourcing
    root = Path(__file__).resolve().parents[1]
    example = root / "release/overlay/config/targets.example.yml"
    if not example.is_file():                                       # the public copy: the overlay was applied at the top level
        example = root / "config/targets.example.yml"
    rows = sourcing.load_targets(example)
    assert 5 <= len(rows) <= 8
    assert {r["ats"] for r in rows} <= {"greenhouse", "lever", "ashby"} and len({r["ats"] for r in rows}) >= 3
    own = root / "config/targets.yml"
    if own.is_file():                                               # developer checkout only
        mine = {(c["ats"], c["token"]) for c in (yaml.safe_load(own.read_text(encoding="utf-8")) or {}).get("companies", [])}
        assert not mine & {(r["ats"], r["token"]) for r in rows}
    assert not E.allowed("config/targets.yml")


def test_the_commit_marks_executables_even_when_the_filesystem_has_no_executable_bit(repo, tmp_path, denylist, monkeypatch):
    """As on Windows: the exported files land on disk without an executable bit (chmod is a no-op there), yet the release commit must still
    record deploy/gcp/setup.sh as 100755, because the source commit says so."""
    monkeypatch.setattr(E.os, "chmod", lambda *a, **k: None)                 # files keep the default (non-executable) mode, like Windows
    out = tmp_path / "public_nochmod"
    r = run_export(repo, out, denylist)
    assert r["scan_rc"] == 0 and r["commit"]
    assert not os.stat(out / "deploy/gcp/setup.sh").st_mode & stat.S_IXUSR or os.name == "nt"
    modes = dict(reversed(line.split(maxsplit=3)[::3]) for line in subprocess.run(
        ["git", "-C", str(out), "ls-files", "-s"], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.splitlines())
    assert modes["deploy/gcp/setup.sh"] == "100755" and modes["README.md"] == "100644"
