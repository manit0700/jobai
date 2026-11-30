"""Save a logged-in browser session for ONE site so a login-gated application can resume without you re-typing anything.

    JOBAI_AUTH_DIR=~/.jobai/auth python scripts/auth_login.py https://intuit.avature.net/...

A visible browser opens. YOU log in (the script never types, reads or stores your password). When you press Enter in
this terminal, the browser session (cookies only) is saved to $JOBAI_AUTH_DIR/<host>.json with owner-only permissions.
The applier uses that file when it exists; it is never logged and never uploaded. A headless Cloud Run worker has no such
file, so there a login wall always becomes a saved application for you to finish by hand."""
import os
import sys
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright


def main(url: str) -> int:
    d = os.getenv("JOBAI_AUTH_DIR")
    if not d:
        print("Set JOBAI_AUTH_DIR to a private folder first, e.g. export JOBAI_AUTH_DIR=$HOME/.jobai/auth")
        return 2
    host = urlparse(url).hostname or ""
    Path(d).mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=False)
        ctx = browser.new_context()
        ctx.new_page().goto(url)
        input(f"Log in to {host} in the browser window, then press Enter here to save the session... ")
        out = Path(d) / f"{host}.json"
        ctx.storage_state(path=str(out))
        os.chmod(out, 0o600)
        browser.close()
    print(f"Saved session for {host}. Applications on that host will now resume with it.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]) if len(sys.argv) > 1 else print(__doc__) or 2)
