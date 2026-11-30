"""Application Recovery Agent: classify why each application is Held and safely recover what can be recovered.

Deterministic: no network, no LLM. It never invents or suggests inventing answers about work authorization,
visa/sponsorship, citizenship, references, salary, employment history or anything legal/personal: those either
come from verified profile rules (built by the lead) or go to the owner. A held job whose submit button was
clicked is NEVER retried (the application may already be in)."""
from __future__ import annotations

import re

from .answers import norm_q
from .store import set_status, update_job

AGENT = "Recovery agent"
MAX_TRIES = 2
QUEUE_MAX = 60
CLASSES = ("technical", "answerable", "needs_user", "impossible", "confirm_check")
KNOWN_ATS = {"greenhouse", "lever", "ashby", "smartrecruiters", "workable", "jazzhr", "rippling", "jobvite", "pinpoint",
             "paylocity", "bamboohr", "breezy", "recruitee", "teamtailor"}

# --- label rules (first match wins; sensitive/owner-only checks come BEFORE anything answerable) --------------------
_IMPOSSIBLE = re.compile(r"(do you|have you).{0,30}(hold|have|completed|earned|possess).{0,25}(ph\.?d|doctorate|doctoral|master'?s|mba)\b")
_OWNER = [
    (re.compile(r"^(?!.*(sms|text message|marketing|newsletter|promotion|talent (community|network)|future (opportunit|job)|job alerts?)).*"
                r"(privacy|terms (and|&) conditions|consent|i agree|agree to|acknowledg|certify|attest|data (processing|sharing|protection)|share (my|your) (information|data)|"
                r"considered for (other|future))"),
     "consent, privacy and legal acknowledgements need the owner's explicit authorization, never an automatic Yes"),
    (re.compile(r"reference|referee"), "professional references are the owner's own contacts"),
    (re.compile(r"salary history|previous salary|current salary|last salary|prior compensation|current compensation"), "salary history is personal"),
    (re.compile(r"security clearance|clearance|\bitar\b|u\.?s\.? person|export (control|compliance)"), "legal statement only the owner can confirm"),
    (re.compile(r"visa|sponsor|authori[sz]|citizen|nationality|immigration|work status|right to work|eligible to work|green card|permanent resident"),
     "work-authorization facts come from the verified profile rules or the owner, never invented"),
    (re.compile(r"criminal|convict|felony|background check|drug|disciplin|terminated|fired|lawsuit|litigation|conflict of interest"), "legal/personal declaration"),
    (re.compile(r"employment history|work history|previous employer|current employer|employer name|supervisor|reason for leaving"), "employment history is a personal fact"),
    (re.compile(r"\bgpa\b|grade point|transcript|degree|major|field of study|school|university|college"), "education facts are owner-verified"),
    (re.compile(r"why .{0,40}(company|us|this role|this position|you want|interested|join)|tell us about|describe (a|your|how)|"
                r"cover letter|essay|in your own words|what excites|motivat|passion|proud"), "free-text essay only the owner can write"),
    (re.compile(r"portfolio|github|work sample|writing sample|publication|certificat|license|licence"), "needs a document/link the owner may not have"),
    (re.compile(r"\bssn\b|social security|passport|national id|date of birth|\bdob\b|birth|driver"), "personal identifier"),
]
_GRAD = object()                                     # the answer is the profile's own graduation date (education.grad_date), never a fixed date


def _grad_date() -> str | None:
    try:
        from . import profile as P
        v = P.current().edu("grad_date")
    except Exception:  # noqa: BLE001 - no readable profile: no verified date
        return None
    return str(v).strip() or None if v else None


_ANSWERABLE = [
    (re.compile(r"sms|text message|marketing|newsletter|promotion|talent (community|network)|future (opportunit|job)|stay in touch|"
                r"receive (email|updates|communication)|job alerts?"), "No", "rule: marketing/SMS opt-in is always No"),
    (re.compile(r"(require|need).{0,20}relocation|relocation (assistance|support|required|needed|package)"), "No", "owner profile: relocation not required"),
    (re.compile(r"how did you (hear|find|learn)|where did you (hear|find)|source of application|referral source"), "LinkedIn", "rule: how-heard = LinkedIn"),
    (re.compile(r"start date|earliest (start|available)|when can you start|available to start|date available|availability date"), _GRAD,
     "verified profile: graduates {grad}"),
    (re.compile(r"graduation|expected (degree )?completion|expected to graduate"), _GRAD, "verified profile: graduation {grad}"),
    (re.compile(r"^(today'?s? )?date$|signature date|date signed|date of (signature|application)|mm ?/ ?dd ?/ ?yyyy|date picker"), "today's date",
     "rule: date pickers = today"),
]
_JOB_IMPOSSIBLE = re.compile(
    r"u\.?s\.? citizens?(hip)? (only|required)|must be a u\.?s\.? citizen|citizenship required|requires? (an )?active (secret|top secret|ts|security) clearance|"
    r"(phd|ph\.d\.?|doctorate|doctoral) (required|candidate)|requires? (a |an )?(phd|master|doctorate)|master'?s degree required")
_TECH = re.compile(r"timeout|timed out|no submit button|could not set|form not recogni[sz]ed|net::|navigation|detached|not attached|"
                   r"target (page|closed)|browser has been closed|intercepts pointer|not visible|not enabled|\berror\b|exception|"
                   r"crash|connection|reset by peer|\b50[0-4]\b")


def _field(label: str) -> dict:
    low = label.lower()
    base = {"label": label, "field": label, "retry_safe": False}
    if _IMPOSSIBLE.search(low):
        return {**base, "class": "impossible", "why": "requires a degree the owner does not have",
                "action": "skip this job: it needs a degree not on file"}
    for rx, why in _OWNER:
        if rx.search(low):
            return {**base, "class": "needs_user", "why": why, "action": f"owner answers '{label[:80]}' once; it is then remembered"}
    for rx, ans, src in _ANSWERABLE:
        if rx.search(low):
            if ans is _GRAD:
                grad = _grad_date()
                if not grad:
                    return {**base, "class": "needs_user", "why": "the profile has no verified graduation date",
                            "action": f"owner answers '{label[:80]}' once; it is then remembered"}
                ans, src = grad, src.format(grad=grad)
            return {**base, "class": "answerable", "needs_rule": True, "answer": ans, "why": src,
                    "action": f"add a rule: '{label[:80]}' = {ans} ({src})"}
    return {**base, "class": "needs_user", "why": "unknown required field with no verified answer",
            "action": f"owner answers '{label[:80]}' once; it is then remembered"}


def classify_fields(labels: list[str]) -> list[dict]:
    """Classify each unanswered label on its own so a job can show per-field recovery."""
    return [_field(str(x)) for x in labels if str(x).strip()]


def _out(cls: str, action: str, why: str, *, retry: bool = False, field: str | None = None, **extra) -> dict:
    return {"class": cls, "retry_safe": retry, "action": action, "why": why, "field": field, **extra}


def classify(job: dict) -> dict:
    reason = str(job.get("last_reason") or "").strip()
    low = reason.lower()
    tries = int(job.get("recovery_tries") or 0)
    ats = str(job.get("ats") or "").lower()
    labels = [str(x) for x in (job.get("unanswered") or []) if str(x).strip()]

    if low.startswith(("submit clicked", "captcha challenge after submit")):
        return _out("confirm_check", "wait for the confirmation email; if none arrives within 24h, apply by hand",
                    "a submission may already have happened, so it is never retried")
    if low.startswith("posting closed"):
        return _out("impossible", "skip: the posting is gone", reason)
    if low.startswith("captcha present"):
        return _out("impossible", "apply by hand: a captcha needs a human", reason)
    if low.startswith("login or account"):
        return _out("impossible", "apply by hand: the site forces an account", reason)
    if _JOB_IMPOSSIBLE.search(f"{low} {job.get('title', '')} {' '.join(labels)}".lower()):
        return _out("impossible", "skip: the role requires US citizenship/clearance or a degree the owner lacks", reason or "eligibility")

    def technical(action: str, why: str) -> dict:
        ok = tries < MAX_TRIES
        return _out("technical", action if ok else "retried twice already: apply by hand or skip", why, retry=ok, exhausted=not ok)

    if low.startswith("form not recognised"):
        if ats in KNOWN_ATS:
            return technical("retry once after the engine fix", f"{reason} on a known ATS ({ats})")
        return _out("impossible", "apply by hand: custom site the bot cannot read", reason)
    if low.startswith("email verification code"):
        return technical("retry once: the verification step can be re-run", reason)
    if low.startswith("validation errors"):
        fields = classify_fields(labels)
        blockers = [f for f in fields if f["class"] != "answerable"]
        if blockers:
            return _out(blockers[0]["class"], blockers[0]["action"], blockers[0]["why"], field=blockers[0]["label"], fields=fields)
        return technical("retry once: nothing was sent, validation stopped it", reason)
    if low.startswith("required fields"):
        if not labels:
            if any(q.get("status") == "could not set" for q in job.get("qa") or []):
                return technical("retry once: a field could not be set", "a required field could not be set")
            return _out("needs_user", "open the screenshot and answer the missing required field", "required field with no recorded label")
        fields = classify_fields(labels)
        for cls in ("impossible", "needs_user", "answerable"):         # the hardest blocker decides the job
            hit = next((f for f in fields if f["class"] == cls), None)
            if hit:
                extra = {"needs_rule": True} if cls == "answerable" else {}
                return _out(cls, hit["action"], hit["why"], field=hit["label"], fields=fields, **extra)
    if low.startswith("no submit button") or _TECH.search(low):
        return technical("retry once: flaky page or timing", reason)
    return _out("needs_user", "look at the screenshot and decide", reason or "no reason was recorded")


def _fields_of(job: dict, rec: dict) -> list[dict]:
    return [f for f in rec.get("fields") or [] if f["class"] in ("needs_user", "answerable")]


def _queue(rows: list[tuple[dict, dict]]) -> list[dict]:
    groups: dict[str, dict] = {}
    for job, rec in rows:
        if rec["class"] not in ("needs_user", "answerable"):
            continue
        items = [(f["label"], f["class"], f["action"]) for f in _fields_of(job, rec)] or [(rec["field"], rec["class"], rec["action"])]
        for label, cls, action in items:
            key = norm_q(label) if label else "reason: " + norm_q(str(job.get("last_reason") or "unknown"))
            g = groups.setdefault(key, {"job_id": job["id"], "company": job.get("company"), "title": job.get("title"),
                                        "field": label, "class": cls, "action": action, "jobs": set()})
            g["jobs"].add(job["id"])
    out = [{**{k: v for k, v in g.items() if k != "jobs"}, "count": len(g["jobs"])} for g in groups.values()]
    out.sort(key=lambda r: (-r["count"], norm_q(r["field"] or "")))
    return out[:QUEUE_MAX]


def run(store, max_retry: int = 40) -> dict:
    from . import unresolved
    held = store.list_jobs("Held")
    rows = [(j, classify(j)) for j in held]
    by: dict[str, int] = {c: 0 for c in CLASSES}
    requeued = 0
    for job, rec in rows:
        by[rec["class"]] += 1
        stored = {k: rec.get(k) for k in ("class", "action", "why", "field", "retry_safe", "needs_rule") if k in rec}
        if unresolved.is_unresolved(job):                 # the owner's unresolved list: classified for the counts, never re-queued or written
            continue
        if rec["class"] == "technical" and rec["retry_safe"] and requeued < max_retry:
            update_job(store, job["id"], recovery=stored, recovery_tries=int(job.get("recovery_tries") or 0) + 1, attempts=0)
            set_status(store, job["id"], "Not applied")
            store.add_event(job["id"], "agent", agent=AGENT, company=job.get("company"), title=job.get("title"),
                            text=f"Re-queued for one more try: {rec['why']}"[:500])
            requeued += 1
        elif job.get("recovery") != stored:
            update_job(store, job["id"], recovery=stored)
    queue = _queue(rows)
    store.set_setting("recovery_queue", queue)
    total = int(store.get_setting("recovery_requeued_total", 0) or 0) + requeued
    store.set_setting("recovery_requeued_total", total)
    tech_ok = sum(1 for _, r in rows if r["class"] == "technical" and r["retry_safe"])
    text = (f"Reviewed {len(held)} held applications: {tech_ok} recoverable technical, {by['answerable']} need a rule, "
            f"{by['needs_user']} need you, {by['impossible']} impossible, {by['confirm_check']} waiting for confirmation. "
            f"Re-queued {requeued}.")
    store.add_event(None, "agent", agent=AGENT, text=text)
    return {"reviewed": len(held), "by_class": by, "requeued": requeued, "queue": len(queue), "text": text}


def summary(store) -> dict:
    held = store.list_jobs("Held")
    by: dict[str, int] = {c: 0 for c in CLASSES}
    for j in held:
        by[(j.get("recovery") or classify(j))["class"]] += 1
    queue = store.get_setting("recovery_queue", []) or []
    return {"held": len(held), "by_class": by, "top_fields": [(q["field"], q["count"], q["class"]) for q in queue[:10]],
            "requeued_total": int(store.get_setting("recovery_requeued_total", 0) or 0)}
