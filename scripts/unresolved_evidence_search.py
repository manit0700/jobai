"""Read-only receipt search for the applications listed as unresolved in pilot_unresolved.json. Run it only after Gmail is authorized.

It reads the jobs, searches the applicant's mailbox (all folders) with the same matching rules as reconciliation, and prints a report.
It writes nothing: no job, no event, no setting, no label. A hit is evidence for you to judge, never stamped on a record.
It refuses to search any mailbox other than the applicant's (applicant_email in config.toml or APPLICANT_EMAIL; with none configured nothing is searched).

    JOBAI_STORE=firestore GCP_PROJECT=... GMAIL_TOKEN_SECRET=... PYTHONPATH=src python scripts/unresolved_evidence_search.py [--json out.json]
"""
from __future__ import annotations

import argparse
import json
import sys


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", help="also write the result to this file")
    a = ap.parse_args(argv)
    from jobai import gmail_sync, reconcile, store as S, unresolved
    from jobai.config import load_config
    cfg = load_config()
    svc = gmail_sync._service(cfg)
    if svc is None:
        print("Gmail is not authorized: nothing searched. Re-authorize first (scripts/gmail_auth.py).")
        return 2
    if not cfg.applicant_email:
        print("Refusing: no applicant email is configured (applicant_email in config.toml or APPLICANT_EMAIL). Nothing searched.")
        return 3
    who = (svc.users().getProfile(userId="me").execute() or {}).get("emailAddress", "")
    if who.lower() != cfg.applicant_email.lower():
        print(f"Refusing: the token is for a different mailbox than the applicant's ({cfg.applicant_email}). Nothing searched.")
        return 3
    jobs = S.open_store(cfg).list_jobs()
    rows = unresolved.evidence_search(jobs, reconcile.gmail_fetcher(svc, cfg.applicant_email))
    hits = [r for r in rows if r["hit"]]
    print(f"Searched {len(rows)} unresolved applications in {who}: {len(hits)} with a matching receipt or reply. Nothing was written.")
    for r in rows:
        h = r["hit"]
        print(f"- {r['company']} / {r['title']} ({r['kind']}): " + (f"{h['kind']} '{h['subject']}' from {h['sender']} at {h['at']} ({h['strength']} match)" if h else "no match"))
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(rows, f, indent=1, default=str)
    return 0


if __name__ == "__main__":
    sys.exit(main())
