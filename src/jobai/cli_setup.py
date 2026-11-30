"""Setup and maintenance commands: init, doctor, export, uninstall, update, evidence-manifest.

They run before any configuration or store is opened (jobai.cli hands them over first), so they work on a fresh machine and never touch the job data
unless the command says so."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

COMMANDS = ("init", "doctor", "export", "uninstall", "update", "evidence-manifest")


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="jobai", description="JobAI setup and maintenance")
    sub = p.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("init", help="first-run onboarding (interactive, resumable)")
    i.add_argument("--answers", type=Path, help="YAML or JSON answers file: no prompts (for AI assistants and tests)")
    i.add_argument("--restart", action="store_true", help="start over, ignoring earlier answers")
    d = sub.add_parser("doctor", help="check the installation and print fixes")
    d.add_argument("--json", action="store_true")
    e = sub.add_parser("export", help="zip your profile, config, database, resumes and audit events")
    e.add_argument("--out", type=Path)
    e.add_argument("--include-secrets", action="store_true", help="also include credentials, keys, sessions and tokens (handle with care)")
    u = sub.add_parser("uninstall", help="show how to remove JobAI; deletes your data only with --delete-data")
    u.add_argument("--delete-data", action="store_true")
    up = sub.add_parser("update", help="check for or install a newer version (only when you run it)")
    g = up.add_mutually_exclusive_group(required=True)
    g.add_argument("--check", action="store_true", help="compare with the upstream repository's newest tag; changes nothing")
    g.add_argument("--apply", action="store_true", help="git pull --ff-only and reinstall, after a confirmation")
    up.add_argument("--yes", action="store_true", help="with --apply: skip the confirmation prompt")
    em = sub.add_parser("evidence-manifest", help="hash your own evidence folder into profile/evidence_manifest.json (names, sizes, SHA-256; no facts)")
    em.add_argument("--dir", type=Path, help="the evidence folder (default: $JOBAI_HOME/evidence)")
    return p


def _evidence_manifest(directory: Path | None) -> int:
    import os
    from . import evidence_store, profile
    try:
        dest, m = evidence_store.write_user_manifest(directory, key=os.getenv("JOBAI_EVIDENCE_HMAC_KEY"))
    except (OSError, ValueError) as e:
        print(f"evidence-manifest: nothing written ({e}). Put your evidence .json files in {evidence_store.user_evidence_dir()} or pass --dir PATH.")
        return 2
    n = len(m["files"])
    print(f"wrote {dest} (mode 600) for {n} file(s)" + ("; signed with JOBAI_EVIDENCE_HMAC_KEY" if m.get("signature") else ""))
    if not n:
        print("warning: the folder holds no .json evidence files, so the manifest lists nothing and evidence checks will not pass")
    if profile.profile_dir().resolve() != dest.parent.resolve():
        print(f"note: JobAI reads its profile files from {profile.profile_dir()}; copy the manifest there if you keep your profile in that folder")
    return 0


def run(argv: list[str]) -> int:
    """argv without the program name, e.g. ["doctor", "--json"]."""
    from . import maint
    try:
        a = _parser().parse_args(argv)
    except SystemExit as e:
        return int(e.code or 0)
    if a.cmd == "init":
        from . import onboard
        try:
            answers = onboard.load_answers(a.answers) if a.answers else None
            onboard.run(answers=answers, restart=a.restart)
        except (ValueError, OSError) as e:
            print(f"init stopped: {e}")
            return 2
        except (KeyboardInterrupt, EOFError):
            print("\ninit paused; run `jobai init` again to continue where you stopped")
            return 130
        return 0
    if a.cmd == "doctor":
        checks = maint.doctor()
        print(maint.doctor_json(checks) if a.json else maint.format_checks(checks))
        return 1 if any(c.status == "fail" for c in checks) else 0
    if a.cmd == "export":
        try:
            maint.export(out=a.out, include_secrets=a.include_secrets)
        except (OSError, ValueError) as e:
            print(f"export failed: {e}")
            return 2
        return 0
    if a.cmd == "evidence-manifest":
        return _evidence_manifest(a.dir)
    if a.cmd == "uninstall":
        return maint.uninstall(delete_data=a.delete_data)
    if a.check:
        r = maint.update_check()
        print(r["message"])
        return 0 if r.get("ok") else 1
    return maint.update_apply(yes=a.yes)


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
