"""Local queue for jobs the cloud engine cannot apply to by itself (status "Manual": the site needs a login).

Workflow (runs on the owner's Mac, in the owner's own logged-in browser session):

  1. python -m jobai.cli local-queue [--json]
        Read-only. Ranks every Manual job (plus LinkedIn jobs in Resume Ready) in three groups:
        (1) LinkedIn jobs the engine manages and already has a tailored resume for,
        (2) jobs whose recovered description passed the eligibility preview (match >= 65, jd_source present),
        (3) Greenhouse jobs still "Not applied" that the pipeline's own picker would choose (match >= 65; status is never changed),
        (4) every other Manual job. Each row says READY, NEEDS_SESSION or BLOCKED and gives the exact next step.
  2. For NEEDS_SESSION rows, sign in yourself once per site:  python scripts/auth_login.py <url>
        (LinkedIn: python -m jobai.cli linkedin-login). Nothing is typed or read for you; this module never touches a password.
  3. python -m jobai.cli local-prepare --ids=<id>[,<id>]
        Opens the application with the existing engine and your saved session, fills it, runs the existing QA checkpoint, and STOPS.
        The outcome is saved on the job as `local_prep`. You review the filled page and press Submit yourself, in your own browser.

NO-SUBMIT GUARANTEE: prepare() always calls the engine with submit=False (it has no submit parameter, and the CLI has no such flag),
never changes a job's status or `attempts`, never publishes a resume or screenshot, and refuses any job that is not READY. Eligibility
rules, the QA checkpoint, the $200 budget guard, duplicate protection and submission-confirmation logic are not touched; BLOCKED rows
reuse the same duplicate/cooldown rules the cloud pipeline applies. CAPTCHA, bot protection and rate limits are never bypassed."""
from __future__ import annotations

import json
import os
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path

from . import applier, dedupe, formdiag as fd, linkedin, unresolved
from .improve import host_of
from .sourcing import ACCOUNT_ATS, MANUAL_ATS
from .store import SUBMITTED_STATUSES, now_iso, update_job

STALE_DAYS = 60
MIN_MATCH = 65
READY, NEEDS_SESSION, BLOCKED = "READY", "NEEDS_SESSION", "BLOCKED"
GROUPS = ("linkedin", "recovered", "greenhouse", "other")            # priority order
_HELD_DUP_CODES = {fd.SUBMIT_UNCONFIRMED, fd.QA_BLOCKED}


# --- small readers --------------------------------------------------------------------------------------------------------
def _num(x, default=0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def _fit_total(j: dict) -> int:
    fit = j.get("fit")
    return int(round(_num(fit.get("total") if isinstance(fit, dict) else None)))


def _age(j: dict, today: date) -> int | None:
    try:
        return (today - date.fromisoformat(str(j.get("posted"))[:10])).days
    except (TypeError, ValueError):
        return None


def _code(j: dict) -> str:
    hold = j.get("hold")
    return str((hold.get("code") if isinstance(hold, dict) else "") or j.get("last_code") or "")


def _url(j: dict) -> str:
    return j.get("apply_url") or j.get("url") or ""


def _is_linkedin(j: dict) -> bool:
    return j.get("ats") == "linkedin" or "linkedin.com" in host_of(_url(j))


def _has_resume(j: dict) -> bool:
    return bool(j.get("resume_pdf") or j.get("resume_key"))


def _preview(j: dict) -> dict:
    p = j.get("eligibility_preview")
    return p if isinstance(p, dict) else {}


# --- session detection --------------------------------------------------------------------------------------------------------
def linkedin_session_saved(profile_dir: Path | str | None = None) -> bool:
    """LinkedIn keeps its login in a persistent Chromium profile (linkedin.login); it counts as saved once that profile holds browser data."""
    p = Path(profile_dir or linkedin.PROFILE_DIR)
    return p.is_dir() and (p / "Default").is_dir()


def needs_login(j: dict) -> bool:
    return _is_linkedin(j) or j.get("ats") in ACCOUNT_ATS or _code(j) == fd.AUTH_REQUIRED


def session_present(j: dict) -> bool:
    return linkedin_session_saved() if _is_linkedin(j) else applier.auth_state_file(_url(j)) is not None


# --- blockers ---------------------------------------------------------------------------------------------------------------------
def _anchors(jobs: list[dict]) -> list[dict]:
    """Jobs a queued posting must not duplicate: sent ones, held-unconfirmed ones, any whose submission may exist (Submit pressed, e.g. the
    CAPTCHA-after-submit records in the manual queue), and the owner's unresolved list."""
    return [j for j in jobs if j.get("status") in SUBMITTED_STATUSES or (j.get("status") == "Held" and _code(j) in _HELD_DUP_CODES)
            or dedupe._uncertain(j) or unresolved.is_unresolved(j)]


def _cooldown_counts(jobs: list[dict], days: int, today: date) -> dict[str, int]:
    """Same rule as pipeline.pick_candidates: submitted applications per company inside the cooldown window."""
    cutoff = datetime.combine(today, dtime.min, tzinfo=timezone.utc) - timedelta(days=days)
    out: dict[str, int] = {}
    for j in jobs:
        if j.get("status") in SUBMITTED_STATUSES and j.get("applied_at"):
            try:
                t = datetime.fromisoformat(j["applied_at"])
            except ValueError:
                continue
            if (t if t.tzinfo else t.replace(tzinfo=timezone.utc)) >= cutoff:
                k = dedupe.norm_company(j.get("company", ""))
                out[k] = out.get(k, 0) + 1
    return out


def _blocker(j: dict, idx: dict, cool: dict[str, int], limit: int, days: int, today: date) -> tuple[str, str]:
    """(code, plain sentence) or ("", "")."""
    code, reason = _code(j), str(j.get("last_reason") or "").lower()
    if code == fd.SUBMIT_UNCONFIRMED or reason.startswith("submit clicked") or dedupe._uncertain(j) or unresolved.is_unresolved(j):
        return "UNCERTAIN_SUBMISSION", ("Do not apply again: Submit was already pressed on this application (or its outcome is unresolved) and nothing "
                                        "confirms the result. Check the mailbox and the employer's portal, then record what you found "
                                        "('not submitted' or 'I completed it'); a second submit could duplicate it.")
    if code in (fd.BOT_PROTECTION, fd.CAPTCHA_PRESENT) or reason.startswith("captcha"):
        return "BOT_CHECK", ("Apply by hand in your own browser: this site served a bot check or CAPTCHA, and the engine never tries to get past one "
                             "(repeated automated visits also risk flagging your home connection).")
    pv = _preview(j)
    if pv.get("ok") is False:
        why = "; ".join(str(r) for r in (pv.get("reasons") or [])[:2]) or "see eligibility_preview"
        return "INELIGIBLE", f"Do not apply: the job description shows an eligibility block ({why[:140]})."
    hit = dedupe.classify_in_index(idx, j, datetime.combine(today, dtime(12), tzinfo=timezone.utc))
    if hit and hit["kind"] == dedupe.DUPLICATE:
        other, why = hit["job"], hit["reason"]
        return "DUPLICATE", (f"Do not apply: same position as {other.get('company')} {other.get('title')} "
                             f"({other.get('status')}, job {other.get('id')}): {why}.")
    if hit:
        other, why = hit["job"], hit["reason"]
        return "POSSIBLE_REPOST", (f"Your decision first: possibly a repost of {other.get('company')} {other.get('title')} ({other.get('status')}, "
                                   f"job {other.get('id')}): {why}. To apply to this posting as well, run: python -m jobai.cli repost-approve "
                                   f"--id={j['id']} --anchor={other.get('id')} --by='<who approved, and where>'; otherwise skip it.")
    if cool.get(dedupe.norm_company(j.get("company", "")), 0) >= limit:
        return "COOLDOWN", f"Wait: you already applied at {j.get('company')} within the last {days} days (company limit {limit})."
    age = _age(j, today)
    if age is not None and age > STALE_DAYS:
        return "STALE", f"Skip: posted {age} days ago (over {STALE_DAYS}); it is probably closed."
    return "", ""


def _next_action(j: dict) -> str:
    jid, url = j["id"], _url(j)
    if _is_linkedin(j):
        return f"Run: python -m jobai.cli linkedin-login (sign in yourself), then python -m jobai.cli local-prepare --ids={jid}"
    pre = "" if os.getenv("JOBAI_AUTH_DIR") else "export JOBAI_AUTH_DIR=$HOME/.jobai/auth; "
    return f"Run: {pre}python scripts/auth_login.py {url} then python -m jobai.cli local-prepare --ids={jid}"


# --- build ----------------------------------------------------------------------------------------------------------------------
def _exclusion_check(store):
    """exclusions.matcher, failing closed: when the owner's exclusion lists cannot be read, every job is treated as excluded."""
    try:
        from . import exclusions
        return exclusions.matcher(store)
    except Exception as e:  # noqa: BLE001
        why = f"the exclusion lists could not be read ({type(e).__name__})"
        return lambda j: {"kind": "error", "value": "", "why": why}


def _greenhouse_pickable(store, cfg, jobs: list[dict]) -> set[str]:
    """Ids of Greenhouse jobs the cloud pipeline's own picker would choose (every eligibility, freshness, pacing and duplicate rule it applies, read-only).
    Computed only when the store has a Greenhouse job that is still "Not applied"."""
    if not any(j.get("status") == "Not applied" and j.get("ats") == "greenhouse" for j in jobs):
        return set()
    from .pipeline import pick_candidates
    return {j["id"] for j in pick_candidates(store, cfg, 500) if j.get("ats") == "greenhouse" and j.get("status") == "Not applied"}


def _group(j: dict, greenhouse: bool = False) -> int:
    if j.get("linkedin_managed") and _has_resume(j):
        return 0
    pv = _preview(j)
    if pv.get("ok") is True and _num(j.get("match")) >= MIN_MATCH and j.get("jd_source"):
        return 1
    return 2 if greenhouse else 3


def build(store, cfg, today: date | None = None) -> list[dict]:
    """Ranked local queue. Pure read: nothing is written."""
    from .pipeline import strategy
    today = today or date.today()
    jobs = store.list_jobs()
    idx = dedupe.build_index(_anchors(jobs))
    days, limit = cfg.company_cooldown_days, int(strategy(store, cfg)["company_limit"])
    cool = _cooldown_counts(jobs, days, today)
    gh_ids = _greenhouse_pickable(store, cfg, jobs)
    excluded = _exclusion_check(store)
    rows = []
    for j in jobs:
        st = j.get("status")
        recovered = (st == "Not applied" and bool(j.get("jd_source")) and _preview(j).get("ok") is True and _num(j.get("match")) >= MIN_MATCH)
        gh = (st == "Not applied" and j.get("ats") == "greenhouse" and j["id"] in gh_ids and _num(j.get("match")) >= MIN_MATCH and _preview(j).get("ok") is not False)
        if not (st == "Manual" or (st == "Resume Ready" and _is_linkedin(j)) or recovered or gh):
            continue
        g = _group(j, greenhouse=gh and not recovered)
        blocker, why = _blocker(j, idx, cool, limit, days, today)
        if blocker != "UNCERTAIN_SUBMISSION":                # an unresolved earlier Submit keeps its own warning; otherwise these come first
            if hit := excluded(j):
                blocker, why = "EXCLUDED", (f"Do not apply: {hit['why']}. An excluded company or site never receives an application, approved or not; "
                                            "remove the exclusion yourself first if you change your mind.")
            elif j.get("ats") in MANUAL_ATS:
                blocker, why = "MANUAL_ONLY", (f"Apply by hand in your own browser: {j.get('ats')} is manual-only (its form sits behind bot protection, "
                                               "and the engine never fills or submits it).")
        if blocker:
            readiness, action = BLOCKED, why
        elif needs_login(j) and not session_present(j):
            readiness, action = NEEDS_SESSION, _next_action(j)
        else:
            readiness = READY
            action = f"Run: python -m jobai.cli local-prepare --ids={j['id']} (fills the form and stops before Submit; you review and submit yourself)"
        age = _age(j, today)
        fresh = 0 if age is None else min(999, max(0, 999 - age))
        prio = ((len(GROUPS) - g) * 10**9 + min(999, max(0, _fit_total(j))) * 10**6
                + min(999, max(0, int(_num(j.get("match"))))) * 10**3 + fresh)
        if readiness == BLOCKED:
            prio -= 10**10                                   # blocked rows sink below every actionable row, keeping their own order
        rows.append({"id": j["id"], "company": j.get("company", ""), "title": j.get("title", ""), "ats": j.get("ats", ""),
                     "host": host_of(_url(j)), "group": GROUPS[g], "priority": prio, "readiness": readiness, "blocker": blocker,
                     "next_action": action, "match": int(_num(j.get("match"))), "fit_total": _fit_total(j)})
    rows.sort(key=lambda r: (-r["priority"], r["id"]))
    return rows


def counts(rows: list[dict]) -> dict:
    out = {"total": len(rows), "by_group": {g: 0 for g in GROUPS}, "by_readiness": {READY: 0, NEEDS_SESSION: 0, BLOCKED: 0}}
    for r in rows:
        out["by_group"][r["group"]] += 1
        out["by_readiness"][r["readiness"]] += 1
    return out


def render(rows: list[dict]) -> str:
    c = counts(rows)
    lines = [f"local queue: {c['total']} jobs | " + " ".join(f"{g}={n}" for g, n in c["by_group"].items()) + " | "
             + " ".join(f"{k}={n}" for k, n in c["by_readiness"].items())]
    if rows:
        lines.append(f"{'READINESS':13} {'GROUP':9} {'FIT':>3} {'MAT':>3}  {'ID':16} {'ATS':10} {'COMPANY / TITLE':52} NEXT")
    for r in rows:
        who = f"{r['company']} / {r['title']}"
        nxt = f"[{r['blocker']}] " if r["blocker"] else ""
        lines.append(f"{r['readiness']:13} {r['group']:9} {r['fit_total']:>3} {r['match']:>3}  {r['id']:16} {r['ats'][:10]:10} "
                     f"{who[:52]:52} {nxt}{r['next_action'][:90]}")
    return "\n".join(lines)


def queue_cli(store, cfg, as_json: bool = False) -> str:
    rows = build(store, cfg)
    return json.dumps({"counts": counts(rows), "queue": rows}, indent=1) if as_json else render(rows)


# --- prepare ------------------------------------------------------------------------------------------------------------------------
def default_engine(items: list[dict], profile: dict, submit: bool = False, headless: bool = False):
    """The existing engines, dry-run only: applier.apply_batch for ATS sites (uses the saved per-host session) and
    linkedin.easy_apply for LinkedIn (uses the persistent profile; keeps its own hours, caps and pacing)."""
    if submit:
        raise ValueError("local-prepare never submits")
    out = []
    plain = [it for it in items if it.get("site") != "linkedin"]
    li = [it for it in items if it.get("site") == "linkedin"]
    if plain:
        out += list(applier.apply_batch(plain, profile, submit=False, headless=headless))
    if li:
        out += list(linkedin.easy_apply(li, profile, submit=False, headless=headless))
    return out


def _resolve_resume(cfg, j: dict) -> str | None:
    p = j.get("resume_pdf")
    if p and Path(p).is_file():
        return str(p)
    if j.get("resume_key") and getattr(cfg, "bucket", ""):                 # tailored in the cloud: download a read-only copy
        try:
            from . import blobs
            data = blobs.fetch(cfg, j["resume_key"])
            if data:
                dest = Path(cfg.data_dir) / "resumes" / j["id"] / Path(j["resume_key"]).name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
                return str(dest)
        except Exception:  # noqa: BLE001 - no resume copy means a clear refusal, not a crash
            return None
    return None


_DIAG_KEYS = ("type", "required", "status", "source", "pass", "key", "readback")


def field_diagnostics(qa_rows: list[dict], limit: int = 80) -> list[dict]:
    """One safe row per form field for diagnosing a preparation run: the question label and how it was handled (status, rule, pass, the
    read-back outcome for dropdowns). The answer itself is NEVER stored: no names, contact details, self-identification or immigration
    answers, not even a length or hash of them (short answers would be guessable). Only an owner-approved essay gets a fingerprint
    (`answer_sha12`, of long text) so the exact approved wording can be checked without keeping it."""
    import hashlib
    out = []
    for r in (qa_rows or [])[:limit]:
        ans = str(r.get("answer") or "")
        row = {"question": str(r.get("question") or "")[:120], **{k: r[k] for k in _DIAG_KEYS if k in r}}
        row["answered"] = bool(ans) and r.get("status") == "filled"
        if ans and r.get("source") == "owner-approved-essay":
            row["answer_sha12"] = hashlib.sha256(ans.encode()).hexdigest()[:12]
        if r.get("file_sha256"):
            row["file_sha12"] = str(r["file_sha256"])[:12]
        out.append(row)
    return out


def prepare(store, cfg, ids, headless: bool = False, apply_fn=None, make_resume=None) -> dict:
    """Fill the application for each READY id with the existing engine in dry-run mode and stop before Submit.
    Records `local_prep` on the job. Never changes status or attempts, never publishes, never submits."""
    from .answers import build_profile, owner_profile
    from .llm_assist import make_assist
    from .pipeline import make_qa
    apply_fn = apply_fn or default_engine
    ids = [i for i in dict.fromkeys(str(x).strip() for x in (ids or [])) if i]
    queue = {r["id"]: r for r in build(store, cfg)}
    out: dict = {"submit": False, "prepared": [], "refused": []}
    prof = owner_profile(store, cfg)
    items, meta = [], {}
    for jid in ids:
        row = queue.get(jid)
        if row is None:
            out["refused"].append({"id": jid, "reason": "not in the local queue (needs status Manual, a LinkedIn job in Resume Ready, or a recovered eligible job)"})
        elif row["readiness"] != READY:
            out["refused"].append({"id": jid, "reason": f"{row['readiness']}" + (f" ({row['blocker']})" if row["blocker"] else "") + f": {row['next_action']}"})
        else:
            j = store.get_job(jid)
            pdf = _resolve_resume(cfg, j)
            resume = {"ok": True, "coverage": j.get("ats_coverage"), "edits": j.get("edits") or {}, "pdf": pdf, "tex": j.get("resume_tex"),
                      "version": j.get("resume_version") or {}, "problems": []}    # the build stamp the resume gate checks (job, posting text, file hash)
            if not pdf:                                        # e.g. a job recovered from a public endpoint: tailor locally (deterministic, no model call, nothing stored)
                try:
                    from .resume import tailor
                    r = (make_resume or tailor)(j, cfg)
                except Exception as e:  # noqa: BLE001
                    out["refused"].append({"id": jid, "reason": f"no resume file and tailoring failed: {type(e).__name__}"}); continue
                if not r.get("ok"):
                    out["refused"].append({"id": jid, "reason": f"tailored resume failed its ATS check: {'; '.join(r.get('problems') or [])[:100]}"}); continue
                pdf = r["pdf"]
                resume = {"ok": True, "coverage": r.get("coverage"), "edits": r.get("edits") or {}, "pdf": pdf, "tex": r.get("tex"),
                          "version": r.get("version") or {}, "problems": []}
            items.append({"url": _url(j), "resume": pdf, "shot": str(Path(cfg.data_dir) / "shots" / f"local-{jid}.png"), "id": jid,
                          "site": "linkedin" if _is_linkedin(j) else "ats",
                          "extra": {"_job_id": jid, "_job_title": j.get("title", ""), "_company": j.get("company", ""), "_location": j.get("location", ""), "_job_description": (j.get("description") or "")[:8000]},
                          "assist": make_assist(store, cfg, j), "qa_fn": make_qa(store, j, prof, resume)})
            meta[jid] = j
    if not items:
        return out
    try:
        results = list(apply_fn(items, prof, submit=False, headless=headless))
    except Exception as e:  # noqa: BLE001 - the engine failing must not lose the other ids' state
        results = []
        for it in items:
            out["refused"].append({"id": it["id"], "reason": f"engine error: {type(e).__name__}: {str(e)[:120]}"})
    for it, res in results:
        diag = getattr(res, "diag", None) or {}
        rec = {"at": now_iso(), "outcome": res.outcome, "filled": int(getattr(res, "filled", 0) or 0),
               "qa_verdict": diag.get("qa_verdict") or "NOT_RUN", "qa_reasons": [str(x)[:160] for x in (diag.get("qa_reasons") or [])[:3]],
               "unanswered": [str(x)[:120] for x in (getattr(res, "unanswered", None) or [])[:5]],
               "screenshot": getattr(res, "screenshot", "") or "", "reason": str(getattr(res, "reason", "") or "")[:160],
               "fields": field_diagnostics(getattr(res, "qa", None) or [])}
        update_job(store, it["id"], local_prep=rec)                        # only this field: status and attempts stay as they were
        store.add_event(it["id"], "local_prep", outcome=rec["outcome"], qa_verdict=rec["qa_verdict"], company=meta[it["id"]].get("company"),
                        title=meta[it["id"]].get("title"), submit=False)
        out["prepared"].append({"id": it["id"], **rec})
    return out
