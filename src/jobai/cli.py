"""Entry points for Cloud Run jobs and local runs:  python -m jobai.cli <command>"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from . import budget
from .config import load_config
from .store import open_store


USAGE = """usage: jobai <command> [options]

Set up and check
  init                 first-run onboarding (resumable; nothing is submitted)
  doctor               check the install and print a fix for every problem
  export | uninstall | update --check

Run
  serve                the dashboard on http://127.0.0.1:8080
  daily                one full pass: sync mail, source, dedupe, screen, prepare, (dry-run) apply, follow-ups
  source | apply | sync | reconcile | pause | resume | lease show

Your hands
  local-queue | local-prepare --ids=<id> | local-submit-approve --id=<id> --by='<you, where>' | local-submit --id=<id>
  writing-policy show | optimize | learn | notify list | accounts | list-consents

See README.md for what each command does. Real submissions stay off until you turn them on (docs/safety.md)."""


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv if argv is None else argv              # the `jobai` console script calls main() with no arguments
    from . import cli_setup
    if len(argv) > 1 and argv[1] in cli_setup.COMMANDS:     # init, doctor, export, uninstall, update: before any config or store is opened
        return cli_setup.run(argv[1:])
    if len(argv) < 2 or argv[1] in ("-h", "--help", "help"):  # a bare `jobai` must not start a full pass (sourcing, dry-run form filling)
        print(USAGE)
        return 0 if len(argv) > 1 else 2
    cfg, cmd = load_config(), argv[1]
    store = open_store(cfg)
    t0 = time.time()

    if cmd == "source":
        from .sourcing import run_sourcing
        print(run_sourcing(store, cfg))
    elif cmd == "apply":
        from .pipeline import run_apply
        print(run_apply(store, cfg, limit=int(argv[2]) if len(argv) > 2 else None,
                        submit=False if "--dry-run" in argv else None, diverse="--diverse" in argv))
    elif cmd == "strategist":
        from .strategist import decide
        print(decide(store, cfg)["why"])
    elif cmd == "selftest":                        # read-only check of this image against the live data; the release script runs it before any traffic moves
        from . import selftest
        r = selftest.run(cfg, store)
        print(json.dumps(r, indent=1))
        return 0 if r["ok"] else 1                 # returns before the budget ledger below, so nothing is written
    elif cmd == "backfill-evidence":               # attach receipts already in the mailbox to Applied jobs that have none; a dry run unless --apply
        from . import backfill, gmail_sync, reconcile
        svc, st = gmail_sync.load_service(cfg)
        if svc is None:
            print(f"Gmail is unavailable ({st.get('code') or gmail_sync.GMAIL_TOKEN_LOAD_ERROR}): {st.get('reason') or ''}; nothing was searched"); return 2
        planned = backfill.plan(store, reconcile.gmail_fetcher(svc, cfg.applicant_email))
        brief = lambda rows: [{k: r.get(k) for k in ("id", "company", "title")} | ({"subject": r["hit"]["subject"], "strength": r["hit"]["strength"]} if r.get("hit") else {}) for r in rows]   # noqa: E731
        print(json.dumps({"candidates": planned["candidates"], "attach": brief(planned["attach"]), "ambiguous": brief(planned["ambiguous"]), "no_receipt": brief(planned["none"])}, indent=1, default=str))
        if "--apply" in argv:
            print(json.dumps(backfill.apply(store, planned)))
        else:
            print("dry run: nothing was written (add --apply to attach the evidence above)")
        return 0                                   # returns before the budget ledger below, so a dry run writes nothing
    elif cmd == "lease":                           # the run lease: show | clear --by <name> --reason <text> [--force]. CLI only, never the dashboard
        return _lease(store, argv)
    elif cmd in ("pause", "resume"):               # the dashboard's Pause / Resume switch (runstate), from the terminal
        return _pause_resume(store, cfg, cmd, argv)
    elif cmd == "learn":                           # read-only: funnel, failure analysis and improvement proposals; nothing is changed
        from . import outcome_learning
        r = outcome_learning.run(store, cfg)
        print(json.dumps({k: r[k] for k in ("metrics", "failures_by_stage", "failures_by_recovery", "hypotheses", "withheld_as_already_settled")}, indent=1, default=str))
    elif cmd == "notify":                          # notifications: scan | list | ack <id|all> | config | approve-external | revoke-external. Nothing leaves the system unless approved.
        from . import notify
        sub = argv[2] if len(argv) > 2 else "list"
        if sub == "scan":
            r = notify.scan(store, cfg)
            print(json.dumps({"new": len(r["new"]), "resolved": r["resolved"], "open": r["open"], "external": r["external"]}, default=str))
        elif sub == "ack":
            print(json.dumps({"acknowledged": notify.ack(store, argv[3] if len(argv) > 3 else "all", "cli")}))
        elif sub in ("approve-external", "revoke-external"):
            notify.approve_external(store, "cli", sub == "approve-external")
            print(json.dumps(notify.summary(store), indent=1, default=str))
        elif sub == "config":
            print(json.dumps({"config": notify.get_config(store), "summary": notify.summary(store)}, indent=1, default=str))
        else:
            print(json.dumps({"summary": notify.summary(store), "items": [{k: n[k] for k in ("id", "category", "severity", "title", "created_at")} for n in notify.inbox(store)]}, indent=1, default=str))
    elif cmd == "accounts":                        # employer accounts: metadata only
        from . import accounts
        print(json.dumps(accounts.summary(store), indent=1, default=str))
    elif cmd == "account-policy":                  # python -m jobai.cli account-policy enable|disable [ats,ats] [employer,employer] [max_per_day] [accept-terms]
        from . import accounts
        act = argv[2] if len(argv) > 2 else ""
        if act not in ("enable", "disable"):
            print("usage: account-policy enable|disable [ats,...|*] [employer,...|*] [max_per_day] [accept-terms]"); return 2
        ch = {"allow_account_creation": act == "enable"}
        if act == "enable":
            ch.update(allowed_ats=(argv[3] if len(argv) > 3 else "").split(",") if len(argv) > 3 else [], allowed_employers=(argv[4] if len(argv) > 4 else "").split(",") if len(argv) > 4 else [],
                      max_per_day=int(argv[5]) if len(argv) > 5 else 3, accept_terms="accept-terms" in argv)
        print(json.dumps(accounts.set_policy(store, "cli", **ch), indent=1, default=str))
    elif cmd == "account-credential":              # python -m jobai.cli account-credential <employer> <ats> <host>   (asks for the password with hidden input)
        import getpass
        from . import accounts
        from .credstore import open_credential_store, secret_ref, Secret
        if len(argv) < 5 or not sys.stdin.isatty():
            print("usage (in your own terminal): account-credential <employer> <ats> <host>"); return 2
        e = accounts.ensure(store, cfg, argv[2], argv[3], argv[4])
        pw, pw2 = getpass.getpass("Password for this employer account (hidden): "), getpass.getpass("Again: ")
        if not pw or pw != pw2 or len(pw) < 8:
            print("not saved: the two entries differ or are too short"); return 2
        open_credential_store(cfg).put(e["secret_ref"], Secret(pw))
        pw = pw2 = ""
        accounts.credential_saved(store, e["key"], "cli")
        print(f"saved for {argv[2]} on {argv[3]}; stored encrypted, never shown")
    elif cmd == "optimize":                        # read-only: verified-outcome report; proposals are stored, nothing is changed
        from . import optimize
        if len(argv) > 3 and argv[2] in ("accept", "reject"):         # records the owner's decision only; it changes no threshold
            print(json.dumps(optimize.resolve(store, argv[3], "accepted" if argv[2] == "accept" else "rejected", " ".join(argv[4:])), indent=1, default=str))
        else:
            r = optimize.run(store, cfg)
            print(json.dumps({k: r[k] for k in ("submitted", "verified", "unverified", "too_recent", "cohort", "proposals")}, indent=1, default=str))
    elif cmd == "sync":
        from .gmail_sync import sync
        print(sync(store, cfg))
    elif cmd == "reconcile":                       # Recovery agent: Gmail check of uncertain submits (runs every 15 minutes)
        from . import reconcile
        print(reconcile.run(store, cfg, force="--force" in argv))
    elif cmd == "reprocess":                       # re-look at held applications with the current engine; never submits
        from . import reprocess
        ids = next((a.split("=", 1)[1].split(",") for a in argv[2:] if a.startswith("--ids=")), [])
        print(json.dumps(reprocess.run(store, cfg, ids), indent=1, default=str))
    elif cmd == "employment-sweep":                # one-off: screen every open job for contract / part-time / temporary roles
        from . import employment
        from .pipeline import say
        pool = [j for j in store.list_jobs(["Not applied", "Held", "Ready to Submit", "Resume Ready", "Manual"])]
        kept = employment.screen(store, pool, say)
        print({"checked": len(pool), "skipped": len(pool) - len(kept)})
    elif cmd == "repair-plan":                     # read-only: build the data-repair plan, write its backup + diff files; changes nothing in the store
        from . import repair
        out = Path(next((a.split("=", 1)[1] for a in argv[2:] if a.startswith("--out=")), "backups"))
        p = repair.plan(store)
        out.mkdir(parents=True, exist_ok=True)
        (out / "repair-plan.json").write_text(json.dumps(p, default=str, indent=1), encoding="utf-8")
        print("backup", repair.dump_backup(store, p, out))
        print(json.dumps({k: p[k] for k in ("summary", "code_sources", "unverified_manual", "recovered", "rejected_descriptions")}, indent=1, default=str))
    elif cmd == "repair-apply":                    # writes ONLY what repair-plan produced, after re-checking each job against the backup
        from . import repair
        out = Path(next((a.split("=", 1)[1] for a in argv[2:] if a.startswith("--out=")), "backups"))
        backup = next(a.split("=", 1)[1] for a in argv[2:] if a.startswith("--backup="))
        if "--confirm" not in argv:
            print("refusing: pass --confirm to write"); return 2
        print(json.dumps(repair.apply(store, json.loads((out / "repair-plan.json").read_text(encoding="utf-8")), backup), indent=1, default=str))
    elif cmd == "kb-build":                        # local only: read every source about the applicant, reconcile, write ref/kb_facts.json + ref/kb_reconciliation.json
        from . import kb_sources
        rep = kb_sources.build(memory=store.get_setting("qa_memory", {}))
        print(json.dumps({k: rep[k] for k in ("fact_counts", "missing", "contradictions")}, indent=1, default=str))
    elif cmd in ("authorize-consent", "revoke-consent", "list-consents"):       # the owner authorizes ONE exact consent wording at a time; there is no global switch
        from .answers import norm_q
        from .store import now_iso
        cur = list(store.get_setting("authorized_consents", []) or [])
        wording = " ".join(a for a in argv[2:] if not a.startswith("--")).strip()
        if cmd == "list-consents":
            print("\n".join(cur) or "(none authorized)")
        elif not wording:
            print(f"usage: {cmd} \"<the exact question or checkbox text>\""); return 2
        elif cmd == "authorize-consent":
            if wording not in cur:
                store.set_setting("authorized_consents", cur + [wording])
                store.add_event(None, "consent_authorized", wording=wording[:200], by="owner (cli)", at=now_iso())
            print("authorized (only this exact wording):", wording)
        else:
            store.set_setting("authorized_consents", [w for w in cur if norm_q(w) != norm_q(wording)])
            store.add_event(None, "consent_revoked", wording=wording[:200], by="owner (cli)", at=now_iso())
            print("revoked:", wording)
    elif cmd in ("writing-policy", "approve-draft"):    # the owner's writing policy, and approving one held draft (exact text) for one job
        return _writing(store, cmd, argv)
    elif cmd == "recruiter":
        from .recruiter import draft_outreach
        print(draft_outreach(store, cfg))
    elif cmd == "import-xlsx":
        from .importer import import_xlsx
        print(import_xlsx(store, argv[2], argv[3] if len(argv) > 3 else None))
    elif cmd == "linkedin-manual":          # no sign-in: source public LinkedIn jobs, tailor resumes, queue for manual apply
        from .linkedin_run import queue_for_manual, source_linkedin
        print("source", source_linkedin(store, cfg))
        print("queue ", queue_for_manual(store, cfg, int(argv[2]) if len(argv) > 2 else 25))
        return 0
    elif cmd == "linkedin-login":                       # owner signs in personally in a visible browser; nothing is typed or read
        from .linkedin import login
        print(login()); return 0
    elif cmd == "linkedin-source":                      # public guest search, no login
        from .linkedin_run import source_linkedin
        print(source_linkedin(store, cfg)); return 0
    elif cmd == "linkedin-apply":                       # Easy Apply on the owner's Mac; dry-run unless AUTO_SUBMIT=true
        from .linkedin_run import apply_linkedin
        nums = [a for a in argv[2:] if a.isdigit()]
        print(apply_linkedin(store, cfg, limit=int(nums[0]) if nums else None, submit=False if "--dry-run" in argv else None)); return 0
    elif cmd == "local-queue":                     # read-only: rank the Manual jobs for the owner's local workflow
        from . import localq
        print(localq.queue_cli(store, cfg, as_json="--json" in argv)); return 0
    elif cmd == "local-prepare":                   # fill the form with the owner's saved session, run QA, STOP before Submit (dry-run only)
        from . import localq
        bad = [a for a in argv[2:] if a.startswith("--") and not a.startswith("--ids=") and a != "--headless"]
        if bad:
            print(f"unknown option {bad[0]}; usage: local-prepare --ids=a,b [--headless]"); return 2
        ids = next((a.split("=", 1)[1].split(",") for a in argv[2:] if a.startswith("--ids=")), [])
        print(json.dumps(localq.prepare(store, cfg, ids, headless="--headless" in argv), indent=1, default=str)); return 0
    elif cmd in ("local-submit-approve", "local-submit"):   # ONE owner-approved submission while production stays paused (see localsubmit.py)
        from . import localsubmit
        jid = next((a.split("=", 1)[1] for a in argv[2:] if a.startswith("--id=")), "")
        by = next((a.split("=", 1)[1] for a in argv[2:] if a.startswith("--by=")), "")
        if not jid or "," in jid:
            print(f"usage: {cmd} --id=<one job id>" + (" --by='<who approved, and where>' [--resume-sha256=<hex>]" if cmd == "local-submit-approve" else " [--headed]")); return 2
        if cmd == "local-submit-approve":
            if not by:
                print("--by is required: record who approved this submission and where"); return 2
            sha = next((a.split("=", 1)[1] for a in argv[2:] if a.startswith("--resume-sha256=")), "")
            try:
                print(json.dumps(localsubmit.approve(store, jid, by, resume_sha256=sha), indent=1)); return 0
            except ValueError as e:
                print(f"not approved: {e}"); return 2
        if (store.get_job(jid) or {}).get("ats") == "linkedin":    # LinkedIn Easy Apply: always a visible window, the owner can watch
            from .localsubmit_linkedin import submit_linkedin_one
            print(json.dumps(submit_linkedin_one(store, cfg, jid, headless=False), indent=1, default=str)); return 0
        print(json.dumps(localsubmit.submit_one(store, cfg, jid, headless="--headed" not in argv), indent=1, default=str)); return 0
    elif cmd == "repost-approve":                   # the owner approves applying to a possible repost (see repost.py); never applies anything itself
        from . import repost
        opt = lambda k: next((a.split("=", 1)[1] for a in argv[2:] if a.startswith(f"--{k}=")), "")  # noqa: E731
        if not opt("id") or not opt("by"):
            print("usage: repost-approve --id=<job id> --by='<who approved, and where>' [--anchor=<earlier job id>[,<id>]]"); return 2
        print(json.dumps(repost.approve_repost(store, opt("id"), opt("by"), [a for a in opt("anchor").split(",") if a] or None), indent=1)); return 0
    elif cmd == "serve":                           # serve [--host=127.0.0.1] [--port=8080]
        host, port, refusal, notice = serve_bind(cfg, argv)
        if refusal:
            print(refusal, file=sys.stderr); return 2
        if notice:
            print(notice)
        os.environ["JOBAI_HOST"] = host                     # the dashboard's own auth check sees the address it really listens on
        import uvicorn
        uvicorn.run("jobai.dashboard.app:app", host=host, port=port)
        return 0
    elif cmd == "daily":
        from .gmail_sync import sync
        from .pipeline import run_apply
        from .recruiter import draft_outreach
        from .sourcing import run_sourcing
        from .strategist import decide

        def step(name, fn):
            """Every step is independent: one failure is logged and never blocks the others."""
            try:
                print(f"{name:10}", fn())
            except Exception as e:  # noqa: BLE001
                print(f"{name:10} FAILED {type(e).__name__}: {str(e)[:160]}")
                store.add_event(None, "step_failed", step=name, error=f"{type(e).__name__}: {str(e)[:160]}")

        budget.add_fixed_daily(store)
        if budget.can_spend(store):
            step("sync", lambda: sync(store, cfg))
            step("source", lambda: run_sourcing(store, cfg))
            from . import audit, dedupe, followup, prep, recovery, sponsorship
            step("dedupe", lambda: dedupe.mark_duplicates(store))
            step("sponsor", lambda: sponsorship.annotate(store))
            step("strategist", lambda: decide(store, cfg)["why"])
            step("recovery", lambda: recovery.run(store)["text"])
            from . import reconcile
            step("reconcile", lambda: reconcile.run(store, cfg))
            step("followup", lambda: followup.run(store))
            step("prep", lambda: prep.run(store))
            if os.getenv("DAILY_APPLY", "true").lower() == "true":          # the parallel apply job does this when off
                step("apply", lambda: run_apply(store, cfg))
            step("recruiter", lambda: draft_outreach(store, cfg))
            from .learning import plan_missing
            step("learning", lambda: plan_missing(store, cfg))
            step("audit", lambda: audit.run(store).get("flags", [])[:3])
            from . import optimize
            step("optimize", lambda: f"{len(optimize.run(store, cfg)['proposals'])} proposal(s); nothing changed")
            from . import notify
            step("notify", lambda: (lambda r: f"{len(r['new'])} new, {r['open']} open; external delivery {'sent' if r['external'].get('sent') else 'off or nothing new'}")(notify.scan(store, cfg)))
            from . import outcome_learning
            step("learn", lambda: (lambda r: f"{r['metrics']['counts']['confirmed']} confirmed, {len(r['failures'])} stalled, {len(r['hypotheses'])} proposal(s); nothing changed")(outcome_learning.run(store, cfg)))
        else:
            print("budget cap reached; nothing run")
    else:
        print(f"unknown command {cmd}; run  jobai --help  for the list"); return 2
    budget.add_infra_seconds(store, time.time() - t0) if cmd not in ("apply", "serve") else None
    return 0


def _arg(argv: list[str], name: str) -> str | None:
    for i, a in enumerate(argv[2:], 2):
        if a.startswith(f"--{name}="):
            return a.split("=", 1)[1]
        if a == f"--{name}" and i + 1 < len(argv):
            return argv[i + 1]
    return None


def serve_bind(cfg, argv: list[str]) -> tuple[str, int, str, str]:
    """(host, port, refusal, notice) for `serve`. Locally the dashboard listens on 127.0.0.1 unless told otherwise (--host or JOBAI_HOST),
    and any other address needs DASHBOARD_PASSWORD and a SESSION_SECRET of its own. In the cloud (firestore / Cloud Run) it listens on
    every interface as before, and the dashboard itself refuses every request until a password is set."""
    from .config import DEFAULT_SESSION_SECRET, is_cloud, is_loopback
    host = (_arg(argv, "host") or cfg.host or "127.0.0.1").strip()
    raw_port = _arg(argv, "port")
    try:
        port = int(raw_port) if raw_port is not None else int(cfg.port)
        if not 0 < port < 65536:
            raise ValueError
    except ValueError:
        return host, 0, "refused: --port must be a number from 1 to 65535", ""
    if is_cloud(cfg.store):
        return host, port, "", ""
    if is_loopback(host):
        notice = ("" if cfg.dashboard_password else
                  "No dashboard password is set: only this computer can open it. Set DASHBOARD_PASSWORD before listening on another address.")
        return host, port, "", f"Dashboard: http://{'[' + host + ']' if ':' in host else host}:{port}" + (f"\n{notice}" if notice else "")
    if not cfg.dashboard_password:
        return host, port, (f"refused: listening on {host} would let other computers reach the dashboard. "
                            "Set DASHBOARD_PASSWORD first, or listen on 127.0.0.1 (the default)."), ""
    if not cfg.session_secret or cfg.session_secret == DEFAULT_SESSION_SECRET or len(cfg.session_secret) < 16:
        return host, port, f"refused: listening on {host} needs a SESSION_SECRET of at least 16 characters that is not the public default.", ""
    return host, port, "", f"Dashboard listening on {host}:{port}; a password is required to sign in."


def _pause_resume(store, cfg, cmd: str, argv: list[str], input_fn=None, isatty=None) -> int:
    """pause [--by NAME] [--reason TEXT] | resume [--by NAME] [--reason TEXT] [--yes]. The same runstate calls the dashboard makes (each records an
    audit event). Resume asks first: it needs an interactive yes, or --yes."""
    from . import runstate
    by = (_arg(argv, "by") or "").strip() or "owner (cli)"
    reason = (_arg(argv, "reason") or "").strip()
    if cmd == "pause":
        r = runstate.pause(store, by=by, reason=reason)
        flying = f"; {r['in_flight']} attempt(s) already in flight finish on their own" if r.get("in_flight") else ""
        print(f"paused: no new submission starts{flying}. Discovery, sync, reconcile and learning continue.")
        print(json.dumps({k: r.get(k) for k in ("mode", "since", "by", "in_flight")}, default=str))
        return 0
    from . import pilot
    pl = pilot.get(store)
    caps = f"daily cap {cfg.daily_cap}" + (f"; pilot active: {pl['daily_cap']} per day, {pl['total_limit']} in total" if pl.get("active") else "")
    print(f"Resuming allows scheduled runs to apply within the configured caps ({caps}; AUTO_SUBMIT is "
          f"{'ON: real submissions' if cfg.auto_submit else 'off: dry runs only'}). Approval policy, QA, duplicate checks and the budget stop still apply.")
    if "--yes" not in argv:
        interactive = sys.stdin.isatty() if isatty is None else isatty()
        if not interactive:
            print("refused: not resumed. Run it in your own terminal to confirm, or pass --yes."); return 2
        if (input_fn or input)("Resume? Type 'yes' to confirm: ").strip().lower() != "yes":
            print("not resumed"); return 2
    r = runstate.resume(store, by=by, reason=reason)
    if not r.get("ok"):
        print(f"refused: {r.get('refused')}"); return 2
    print(json.dumps({k: r.get(k) for k in ("mode", "since", "by")}, default=str))
    return 0


def _lease(store, argv: list[str]) -> int:
    """lease show | lease clear --by <name> --reason <text> [--force]. Clears only an expired lease unless --force (then a warning is printed)."""
    from . import runlease
    sub = argv[2] if len(argv) > 2 else "show"
    if sub == "show":
        print(json.dumps(runlease.view(store) or {"lease": None, "note": "no apply run holds the run lease"}, indent=1, default=str)); return 0
    by, reason = _arg(argv, "by"), _arg(argv, "reason")
    if sub != "clear" or not (by or "").strip() or not (reason or "").strip():
        print("usage: lease show | lease clear --by <name> --reason <text> [--force]"); return 2
    r = runlease.clear(store, by, reason, force="--force" in argv)
    if r.get("warning"):
        print(r["warning"], file=sys.stderr)
    print(json.dumps(r, indent=1, default=str))
    return 0 if r["ok"] else 2


def _writing(store, cmd: str, argv: list[str]) -> int:
    """writing-policy show | approve --auto=cat,cat --max-words=N --by='...' | revoke --by='...'
    approve-draft --job=<id> --question='<exact question>' --text-file=<path> --by='...'"""
    import json
    from . import answer_drafts, writing_policy
    opt = lambda k: next((a.split("=", 1)[1] for a in argv[2:] if a.startswith(f"--{k}=")), "")   # noqa: E731
    try:
        if cmd == "approve-draft":
            jid, q, path, by = opt("job"), opt("question"), opt("text-file"), opt("by")
            if not (jid and q and path and by):
                print("usage: approve-draft --job=<id> --question='<exact question>' --text-file=<path> --by='<who approved, and where>'"); return 2
            text = Path(path).read_text(encoding="utf-8")
            print(json.dumps(answer_drafts.approve_draft(store, jid, q, text, by), indent=1)); return 0
        sub = argv[2] if len(argv) > 2 else "show"
        if sub == "show":
            print(json.dumps(writing_policy.get(store), indent=1)); return 0
        if sub not in ("approve", "revoke") or not opt("by"):
            print("usage: writing-policy show | approve --auto=routine_textarea,cover_letter --max-words=150 --by='...' | revoke --by='...'"); return 2
        if sub == "revoke":
            print(json.dumps(writing_policy.revoke(store, opt("by")), indent=1)); return 0
        auto = [c.strip() for c in opt("auto").split(",") if c.strip()]
        cats = {c: ("auto" if c in auto else "hold") for c in writing_policy.CATEGORIES} | {c: "auto" for c in auto}   # an unknown name is refused
        mw = opt("max-words")
        print(json.dumps(writing_policy.approve(store, cats, int(mw) if mw.lstrip("-").isdigit() else -1, opt("by")), indent=1)); return 0
    except (ValueError, OSError) as e:
        print(f"refused: {e}"); return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
