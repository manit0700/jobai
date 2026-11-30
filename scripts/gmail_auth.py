"""One-time Gmail consent. Run on your own computer:

    python scripts/gmail_auth.py path/to/client_secret.json [--local | --cloud] [--allow-filing]

By default JobAI asks Google for READ-ONLY access (gmail.readonly): it reads job mail and never changes the mailbox. --allow-filing asks
for gmail.modify instead, which also lets JobAI move job mail into a `Jobs` label; Google's description of that scope also covers sending
and trashing mail, so grant it only if you want the filing.

A browser opens to sign in as the applicant's Gmail account. Then the refresh token is stored:
  --local (the default unless JOBAI_STORE=firestore): in $JOBAI_HOME/secrets/gmail_token.json, mode 0600
  --cloud: in Google Cloud Secret Manager as GMAIL_TOKEN (the cloud jobs read it from there; needs gcloud signed in)
The token is never printed."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

READONLY = "https://www.googleapis.com/auth/gmail.readonly"     # the default: read mail, change nothing
MODIFY = "https://www.googleapis.com/auth/gmail.modify"         # opt-in (--allow-filing): also file job mail into the Jobs label. Google lets this
                                                               # scope send and trash mail too; JobAI never does, but the token is as sensitive as a password
SCOPES = [READONLY]
USAGE = "usage: python scripts/gmail_auth.py path/to/client_secret.json [--local | --cloud] [--allow-filing]"
KNOWN_FLAGS = {"--local", "--cloud", "--allow-filing"}


def scopes_for(argv: list[str]) -> list[str]:
    """The permission to ask Google for: read-only unless the user explicitly passed --allow-filing."""
    return [MODIFY] if "--allow-filing" in argv else list(SCOPES)


def choose_mode(argv: list[str]) -> str:
    if "--local" in argv and "--cloud" in argv:
        raise SystemExit("choose one of --local or --cloud")
    if "--cloud" in argv:
        return "cloud"
    if "--local" in argv:
        return "local"
    return "cloud" if os.getenv("JOBAI_STORE", "") == "firestore" else "local"


def _home():
    try:
        from jobai import home
    except ImportError:                                         # run from a checkout without PYTHONPATH=src
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
        from jobai import home
    return home


def save_local_token(token_json: str) -> Path:
    """Write the token to $JOBAI_HOME/secrets/gmail_token.json (0600, folder 0700). Returns the path, never the token."""
    home = _home()
    return home.write_secret(home.gmail_token_path(), token_json)


def save_cloud_token(token_json: str) -> int:
    gcloud = shutil.which("gcloud") or "gcloud"                      # gcloud.cmd on Windows: a bare "gcloud" is not found by CreateProcess
    proc = subprocess.run([gcloud, "secrets", "create", "GMAIL_TOKEN", "--data-file=-", "--replication-policy=automatic"],
                          input=token_json, text=True, capture_output=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:     # secret exists: add a new version
        proc = subprocess.run([gcloud, "secrets", "versions", "add", "GMAIL_TOKEN", "--data-file=-"],
                              input=token_json, text=True, capture_output=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        print(f"Secret Manager refused the token (gcloud exit {proc.returncode}). Check `gcloud auth list` and the project.", file=sys.stderr)
    return proc.returncode


def main(argv: list[str]) -> int:
    args = [a for a in argv[1:] if not a.startswith("--")]
    unknown = [a for a in argv[1:] if a.startswith("--") and a not in KNOWN_FLAGS]
    if unknown or not args or not Path(args[0]).is_file():
        print(USAGE, file=sys.stderr)
        return 2
    mode = choose_mode(argv)
    scopes = scopes_for(argv)
    from google_auth_oauthlib.flow import InstalledAppFlow
    creds = InstalledAppFlow.from_client_secrets_file(args[0], scopes).run_local_server(port=0)
    token = creds.to_json()
    access = "read and file job mail (gmail.modify)" if MODIFY in scopes else "read-only (gmail.readonly)"
    if mode == "local":
        path = save_local_token(token)
        print(f"Done. Gmail token saved to {path} (readable only by you). Access: {access}.")
        return 0
    rc = save_cloud_token(token)
    if rc == 0:
        print(f"Done. Gmail token stored in Secret Manager as GMAIL_TOKEN. Access: {access}.")
    return 0 if rc == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
