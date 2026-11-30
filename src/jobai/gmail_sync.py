"""Read replies in the applicant Gmail, classify them, and update job status. Read-only by default (gmail.readonly); the one mailbox change,
filing job mail into a Jobs label, needs the user's explicit opt-in (scripts/gmail_auth.py --allow-filing).
Needs one-time OAuth consent (scripts/gmail_auth.py). Without a token it is skipped, never fatal."""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import threading
import time

from .config import Config
from . import confirmation, improve, unresolved
from .store import INTERVIEW_STATUSES, SUBMITTED_STATUSES, set_status, update_job

RANK = {"Applied": 1, "OA / Assessment": 2, "Phone Screen": 3, "Interviewing": 4, "Offer": 5}

# A rejection is checked first: "we are unable to extend an offer" and "thank you for your interview, we won't be moving forward" are rejections.
_NEG = r"(?:\bnot|n['\u2019]t|unable to|not able to|cannot)(?: to)?\s+(?:be\s+)?"      # n't needs the apostrophe: "recruitment moving forward" is no rejection
PATTERNS = [
    ("rejected", _NEG + r"(?:mov|proceed|progress|continu)\w*\s+(?:forward|ahead|further|with your (?:application|candidacy))|"
                 + _NEG + r"advanc\w*\s+(?:your|with your|you)\b|not to (move|proceed|go) forward|"
                 r"decided to (move|proceed|go) (forward )?with (other|another)|(moving|move|proceeding|going) forward with (other|another|a different|candidates whose)|"
                 r"no longer (being )?(considered|under consideration)|regret to inform you|"
                 r"(have|has|were|was) not (been )?selected|not been selected|pursu\w+ (other|another) (candidates?|applicants?)|"
                 r"(a |in a )?(different|another) direction|(unable|not able) to extend (you )?(an|the|this) offer|not (be )?extending (you )?an offer|"
                 r"unable to offer you (a|an|the) (position|role|job)"),
    ("offer", r"(pleased|happy|excited|thrilled|delighted) to (offer you|extend (you )?(an|the|this|a formal) offer)|we('d| would) like to offer you|"
              r"like to extend (you )?an offer|extend(ing)? you an offer|offer letter|offer of employment|(formal|official|written|verbal) offer\b"),
    ("oa", r"online assessment|coding (challenge|assessment|test)|hackerrank|codility|codesignal|hirevue|take-?home|"
           r"karat|assessment (link|invitation)|complete (the|an|your) assessment"),
    ("interview", r"(schedule|set up|arrange|book).{0,50}(call|interview|chat|conversation|screen|meeting)|phone screen|"
                  r"invite you to (an? )?(interview|call|chat|conversation|onsite|virtual onsite)|your availability|calendly\.com|goodtime|interview (with|invitation)|"
                  r"speak with (you|one of)|like to (chat|speak|connect|talk)|(are you|would you be) (available|free) (for|to)|(pick|choose|select|book) a (time|slot)"),
    ("received", r"(thank you|thanks) for (applying|your (interest|application))|we('ve| have) received your application|"
                 r"application (has been )?(successfully )?(received|submitted)|your application (to|for)"),
]
# The employer closed, filled or cancelled the position: an outcome of its own ("Position Closed"), never a rejection of the applicant. A mail that
# also rejects the applicant explicitly ("we have decided to move forward with other candidates") is a rejection: that is checked first.
CLOSED = re.compile(
    r"\b(position|role|job|opening|requisition|req|posting|vacancy)\b[^.!?\n]{0,60}?\s"           # "the Software Engineer position at Example Co has been filled"
    r"(?:has|have|was|were|is|are)\s+(?:now\s+)?(?:been\s+)?(?:filled|closed|cancell?ed|withdrawn|put on hold indefinitely|no longer (?:open|available|being filled))|"
    r"\b(?:no longer|not) (?:hiring|recruiting|accepting applications) for (?:this|the|that) (?:position|role|job|opening)|"
    r"\b(?:decided|chose|chosen|had) (?:not to fill|to close|to cancel) (?:this|the|that) (?:position|role|job|opening|requisition|search)", re.I)
# Bulk mail (job alerts, newsletters, digests, "recruiters would like to connect"): never an interview, an assessment, an offer or a receipt.
BULK = re.compile(r"job alerts?|jobs? (for you|you may (like|be interested in))|recommended (jobs|roles|for you)|newsletter|digest|webinar|"
                  r"would like to connect|(new|similar) jobs (at|like)", re.I)


RECEIPT_SUBJECT = re.compile(r"(thank you|thanks) for (applying|your (interest|application)|submitting)|application (has been )?received|"
                             r"we('ve| have) received your application|your application (to|for|with)", re.I)     # a security-code email is NOT a receipt
CONDITIONAL = re.compile(r"\b(if|should|in the event|once|when|unless|whether)\b", re.I)


CODE_SUBJECT = re.compile(r"(security|verification|confirmation|one[- ]time|login|sign[- ]?in) (code|passcode|pin)\b|\bverify your (email|identity)", re.I)


# Mail that asks the applicant for money, bank or card details, a cheque deposit or a move to a chat app: the shape of a recruiting scam. Such a mail is
# never an offer, an interview or an assessment here; the sync logs it for the owner (`email_suspicious`) and changes nothing.
SCAM = re.compile(r"\b(bank (account|details|information)|routing number|wire (transfer|the funds)|gift ?cards?|"
                  r"(equipment|training|processing|onboarding|application|registration|visa) fee|pay (a|the|for) .{0,30}(fee|equipment|laptop)|"
                  r"send (us )?(money|payment)|(cashier'?s?|certified) che(ck|que)|deposit (the|a|this) che(ck|que)|"
                  r"telegram|whatsapp|bitcoin|crypto ?currency)\b", re.I)


def looks_like_scam(subject: str, body: str) -> bool:
    return bool(SCAM.search(f"{subject}\n{body[:3000]}"))


def classify(subject: str, body: str) -> str | None:
    """The kind of mail this is, or None. A 'received' verdict is withheld from mail that only mentions an application without confirming one
    (finish your application, a reminder, a draft, a digest, a job alert); bulk mail (a job alert, a newsletter) is never an interview, an assessment
    or an offer, and neither is mail that asks for money or bank details (SCAM). A firm rejection is a rejection whatever else the mail says."""
    kind = _classify(subject, body)
    if kind == "received" and confirmation.NOT_A_RECEIPT.search(f"{subject}\n{body[:300]}"):
        return None
    if kind not in (None, "rejected") and BULK.search(f"{subject}\n{body[:300]}"):
        return None
    if kind in ("offer", "interview", "oa") and looks_like_scam(subject, body):
        return None
    return kind


_CLAUSE = re.compile(r"(?<=[.!?])\s+|\n+|[,;:]\s+|\s+\b(?:but|however|although|though)\b\s+", re.I)


def _classify(subject: str, body: str) -> str | None:
    """Acknowledgment emails ("Thank you for applying") are full of conditional boilerplate such as
    "if selected we will schedule an interview" or "unfortunately we cannot reply to everyone".
    They are receipts, never interviews or rejections. Other mail is judged on non-conditional sentences;
    a rejection is also looked for clause by clause, so "we won't be moving forward, but we will keep your resume should a role open" is still one."""
    if CODE_SUBJECT.search(subject):            # a code email is sent BEFORE the application is accepted: never a receipt
        return None
    sentences = re.split(r"(?<=[.!?])\s+|\n+", body[:3000])
    firm = " ".join(x for x in sentences if not CONDITIONAL.search(x))
    clauses = " . ".join(x for x in _CLAUSE.split(body[:3000]) if x and not CONDITIONAL.search(x))
    text = f"{subject}\n{firm}"
    kinds = dict(PATTERNS)
    if re.search(kinds["rejected"], text, re.I) or re.search(kinds["rejected"], clauses, re.I):
        return "rejected"
    if CLOSED.search(text) or CLOSED.search(clauses):
        return "closed"                         # the employer closed the position; a candidate rejection was looked for first
    if RECEIPT_SUBJECT.search(subject):
        # a receipt can still carry a firm rejection, offer or assessment, but never counts as an interview invite
        for kind in ("offer", "oa"):
            if re.search(kinds[kind], text, re.I):
                return kind
        return "received"
    for kind, rx in PATTERNS[1:]:
        if re.search(rx, text, re.I):
            return kind
    return None


def apply_signal(store, job: dict, kind: str, subject: str, strength: str = "title", mail_ts: float | None = None,
                 evidence: dict | None = None) -> str | None:
    """Move the job forward (never backward) based on an email. Returns the new status or None.
    A 'closed' mail (the employer closed or filled the position) sets "Position Closed", never "Rejected", and keeps the mail's evidence
    (`evidence`: subject, sender, message hash, received date; never the body) on the job as `closure`. An explicit rejection already recorded stays.
    `strength` is how well the mail identifies THIS job ('title' or 'company'); a job that was never confirmed as submitted is moved only by a mail
    that names its title, and a receipt counts only when it arrived after the submit (`mail_ts`, epoch seconds).
    An application on the owner's unresolved list is never changed by mail: the caller logs the email as an event for the owner to judge."""
    from . import unresolved
    if unresolved.is_unresolved(job):
        return None
    cur = job["status"]
    target = {"received": None, "oa": "OA / Assessment", "interview": "Phone Screen",
              "offer": "Offer", "rejected": "Rejected", "closed": "Position Closed"}[kind]
    if kind == "received":
        # confirmed_at is evidence (confirmation.has_evidence, reconcile.retry_check): it is written only after the status and timing checks pass
        from . import reconcile
        if cur in ("Held", "Manual") and str(job.get("last_reason", "")).startswith(("submit clicked", "captcha challenge after submit", "email verification code")):
            if mail_ts is not None and mail_ts < reconcile.submitted_at_cached(job).timestamp() - 600:
                return None                                             # a receipt from BEFORE this submit (an earlier application) proves nothing about it
            reconcile.confirm(store, job, {"subject": subject[:140], "sender": "", "kind": "received", "strength": strength, "at": None, "email_id": None})
            return "Applied"                                            # the confirmation email proves it went through (confirm stamps confirmed_at)
        if cur in SUBMITTED_STATUSES and not job.get("confirmed_at"):
            sent = reconcile._parse(job.get("applied_at")) or reconcile.submitted_at_cached(job)
            if mail_ts is None or mail_ts >= sent.timestamp() - 600:
                update_job(store, job["id"], confirmed_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        return None                                                     # a never-submitted job, or a receipt from before the submit: no evidence stamped
    if cur not in SUBMITTED_STATUSES and strength != "title":
        return None                                                     # a reply that does not name the job cannot turn a never-confirmed job into a submitted one
    if cur == "Offer" and kind != "offer":
        return None
    if target == "Position Closed":
        if cur in ("Rejected", "Position Closed"):
            return None                                                 # an explicit rejection is the stronger record; a second closure adds nothing
        closure = {"kind": "position_closed", "subject": subject[:140], "match": strength, "prior_status": cur,
                   "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())} | {k: v for k, v in (evidence or {}).items() if v}
        set_status(store, job["id"], target, last_email=subject[:120])
        update_job(store, job["id"], closure=closure)
        return target                                                   # not a reply about the applicant: improve.record_response is not told
    if target == "Rejected" or RANK.get(target, 0) > RANK.get(cur, 0):
        set_status(store, job["id"], target, last_email=subject[:120])
        improve.record_response(store, job, target)               # a real reply teaches which track and site get answers
        return target
    return None


def reply_draft(job: dict, kind: str) -> str | None:
    """A reply for the owner to edit and send. The applicant's lines (name, phone, time zone, the context sentence) come from profile.yml
    (signature, identity.phone, reply_drafts); one that is not there is left out, never filled in."""
    from . import profile
    me = profile.reply_drafts()
    sign = "\n".join(["Best,", *[v for v in (me["name"], me["phone"] if kind == "interview" else None) if v]])
    if kind == "interview":
        tz = f" {me['time_zone']}" if me["time_zone"] else ""
        context = f"{me['interview_context']}\n\n" if me["interview_context"] else ""
        return (f"Hi,\n\nThank you for reaching out about the {job['title']} role at {job['company']}. I'd be glad to talk. "
                f"I'm available [add 2-3 time windows]{tz} and can adjust to your schedule.\n\n{context}{sign}")
    if kind == "oa":
        return (f"Hi,\n\nThank you for sending the assessment for the {job['title']} role. I'll complete it within the "
                f"window. Please let me know if the deadline can be extended should I need it.\n\n{sign}")
    return None


# Why Gmail is unavailable. Each one is a distinct code for the dashboard (setting `gmail_auth_status`, event `gmail_auth_error`) and the run log; none carries a token value.
GMAIL_OK = "GMAIL_OK"
GMAIL_NOT_CONFIGURED = "GMAIL_NOT_CONFIGURED"                # no GMAIL_TOKEN_JSON, no local token file, no GMAIL_TOKEN_SECRET: Gmail was never connected
GMAIL_SECRET_MISSING = "GMAIL_SECRET_MISSING"                # Secret Manager: the secret (or its latest version) does not exist
GMAIL_SECRET_ACCESS_DENIED = "GMAIL_SECRET_ACCESS_DENIED"    # Secret Manager: the runtime service account may not read the secret
GMAIL_TOKEN_EXPIRED_OR_REVOKED = "GMAIL_TOKEN_EXPIRED_OR_REVOKED"   # Google refused to refresh the token (invalid_grant: expired, or consent revoked)
GMAIL_TOKEN_LOAD_ERROR = "GMAIL_TOKEN_LOAD_ERROR"            # anything else: an unreadable token, a Secret Manager outage, a library error
# Not token-loading codes, but reported the same way by sync() and health():
GMAIL_NO_APPLICANT_EMAIL = "GMAIL_NO_APPLICANT_EMAIL"        # applicant_email is empty: nothing can be matched, so sync reads no mail at all
GMAIL_API_ERROR = "GMAIL_API_ERROR"                          # the token worked, but the Gmail API kept failing (rate limit, outage) after retries
GMAIL_FIX = {
    GMAIL_NOT_CONFIGURED: "gmail not authorized (run scripts/gmail_auth.py once)",
    GMAIL_SECRET_MISSING: "gmail token secret not found in Secret Manager; run scripts/gmail_auth.py and store the token",
    GMAIL_SECRET_ACCESS_DENIED: "gmail token secret exists but this service account may not read it (Secret Manager accessor role needed)",
    GMAIL_TOKEN_EXPIRED_OR_REVOKED: "gmail token expired; re-run scripts/gmail_auth.py",
    GMAIL_TOKEN_LOAD_ERROR: "gmail token could not be loaded",
    GMAIL_NO_APPLICANT_EMAIL: "no applicant email is set: Gmail sync is skipped, no mail is matched and no notification is made",
    GMAIL_API_ERROR: "the Gmail API kept failing after retries; progress is kept and the next sync continues",
}
_log = logging.getLogger("jobai.gmail")
_last = threading.local()                                   # the status of this thread's most recent _service() call, for sync() to report


def _status(code: str, error_type: str | None = None, reason: str | None = None, source: str | None = None) -> dict:
    """A report safe to log and show: a code, a fixed sentence, the exception's class name. Never the exception text, which can quote a response body."""
    return {"ok": code == GMAIL_OK, "code": code, "reason": reason or GMAIL_FIX.get(code, ""), "error_type": error_type, "source": source}


def _secret_error(e: Exception) -> dict:
    """Sort a Secret Manager failure into missing / access denied / other, by class (google.api_core) or, without that library, by class name."""
    names = {c.__name__ for c in type(e).__mro__}
    try:
        from google.api_core import exceptions as gexc
        if isinstance(e, gexc.NotFound):
            names.add("NotFound")
        if isinstance(e, gexc.PermissionDenied):
            names.add("PermissionDenied")
    except ImportError:
        pass
    if "NotFound" in names:
        return _status(GMAIL_SECRET_MISSING, type(e).__name__, source="secret_manager")
    if "PermissionDenied" in names:
        return _status(GMAIL_SECRET_ACCESS_DENIED, type(e).__name__, source="secret_manager")
    return _status(GMAIL_TOKEN_LOAD_ERROR, type(e).__name__, "gmail token secret could not be read from Secret Manager", source="secret_manager")


def refresh_error_status(e: Exception) -> dict:
    """A RefreshError: invalid_grant means the token expired or the consent was revoked; any other refresh failure is reported under the same code with its own reason."""
    grant = "invalid_grant" in repr(getattr(e, "args", ())).lower()      # only searched, never logged or returned
    return _status(GMAIL_TOKEN_EXPIRED_OR_REVOKED, type(e).__name__,
                   "gmail token expired or revoked (invalid_grant); re-run scripts/gmail_auth.py" if grant else
                   "gmail token could not be refreshed; re-run scripts/gmail_auth.py", source="google_oauth")


def load_service(cfg: Config):
    """(Gmail service or None, status). An unusable token always means no service; the status says why.
    The token is looked for in order: GMAIL_TOKEN_JSON, the local file $JOBAI_HOME/secrets/gmail_token.json, Secret Manager (GMAIL_TOKEN_SECRET)."""
    raw, source = os.getenv("GMAIL_TOKEN_JSON"), "env"
    if not raw:
        from . import home
        tok = home.gmail_token_path()
        if tok.is_file():
            source = "local_file"
            try:
                if home.POSIX and tok.stat().st_mode & 0o077:
                    os.chmod(tok, 0o600)                     # the token is a credential: owner-only, whatever it was saved with
                raw = tok.read_text(encoding="utf-8").strip()
            except OSError as e:
                return None, _status(GMAIL_TOKEN_LOAD_ERROR, type(e).__name__, "the local gmail token file could not be read; re-run scripts/gmail_auth.py", source)
            if not raw:
                return None, _status(GMAIL_TOKEN_LOAD_ERROR, None, "the local gmail token file is empty; re-run scripts/gmail_auth.py", source)
    if not raw and os.getenv("GMAIL_TOKEN_SECRET"):
        source = "secret_manager"
        try:
            from google.cloud import secretmanager
            name = f"projects/{cfg.gcp_project}/secrets/{os.environ['GMAIL_TOKEN_SECRET']}/versions/latest"
            raw = secretmanager.SecretManagerServiceClient().access_secret_version(name=name).payload.data.decode()
        except Exception as e:  # noqa: BLE001 - Gmail sync stays off; the status says which failure it was
            return None, _secret_error(e)
    if not raw:
        return None, _status(GMAIL_NOT_CONFIGURED, source=None if source == "env" else source)
    try:
        from google.auth.exceptions import RefreshError
    except ImportError:                                     # pragma: no cover - google-auth is a dependency
        RefreshError = ()                                   # noqa: N806
    try:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
        info = json.loads(raw)
        creds = Credentials.from_authorized_user_info(info, info.get("scopes") or ["https://www.googleapis.com/auth/gmail.readonly"])
        svc = build("gmail", "v1", credentials=creds, cache_discovery=False)
    except RefreshError as e:
        return None, refresh_error_status(e)
    except Exception as e:  # noqa: BLE001 - a malformed token is unusable: no sync, and a report that names only the error class
        return None, _status(GMAIL_TOKEN_LOAD_ERROR, type(e).__name__, "gmail token is unreadable or incomplete; re-run scripts/gmail_auth.py", source)
    svc._jobai_can_modify = any(s.endswith("gmail.modify") for s in (info.get("scopes") or []))     # filing needs the modify permission
    return svc, _status(GMAIL_OK, source=source)


def _service(cfg: Config):
    """The Gmail service, or None when it cannot be used. The reason is kept for this thread (last_status) so sync() can report it."""
    svc, st = load_service(cfg)
    _last.status = st
    return svc


def last_status() -> dict | None:
    return getattr(_last, "status", None)


def record_auth_status(store, st: dict) -> None:
    """Keep the current Gmail status for the dashboard, log it, and add an audit event only when the code changes (a sync every few minutes must not flood the events)."""
    prev = store.get_setting("gmail_auth_status", None) or {}
    row = {k: st.get(k) for k in ("code", "reason", "error_type", "source")} | {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    store.set_setting("gmail_auth_status", row)
    if st["code"] not in (GMAIL_OK, GMAIL_NOT_CONFIGURED):         # never connected is the normal local state, not an error
        _log.warning("gmail_auth %s", json.dumps({k: row[k] for k in ("code", "error_type", "source")}))
        if prev.get("code") != st["code"]:
            store.add_event(None, "gmail_auth_error", code=row["code"], reason=row["reason"], error_type=row["error_type"], source=row["source"])


SYNC_FINISHED_KEY = "gmail_sync_finished_at"
MAX_LIST_PAGES = 30                                         # 3,000 message ids per sync at most (the size of the `gmail_seen` memory)


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


_HTML_DROP = re.compile(r"<(script|style|head)\b.*?</\1\s*>", re.I | re.S)
_HTML_BREAK = re.compile(r"<\s*(br|/p|/div|/li|/tr|/h\d)\b[^>]*>", re.I)
_HTML_TAG = re.compile(r"<[^>]+>")


def _html_text(html: str) -> str:
    """Readable text from an HTML part: no scripts or styles, a line break per paragraph, entities decoded."""
    import html as _h
    t = _HTML_TAG.sub(" ", _HTML_BREAK.sub("\n", _HTML_DROP.sub(" ", html)))
    return "\n".join(re.sub(r"[ \t\xa0]+", " ", ln).strip() for ln in _h.unescape(t).splitlines() if ln.strip())


def _text(payload: dict) -> str:
    """The message text: its text/plain parts, or, for mail sent as HTML only (common from hiring systems), the text of its HTML parts."""
    out, html = [], []
    def walk(p):
        mt, data = p.get("mimeType", ""), (p.get("body") or {}).get("data")
        if data and mt.startswith(("text/plain", "text/html")):
            (out if mt.startswith("text/plain") else html).append(base64.urlsafe_b64decode(data + "==").decode("utf-8", "ignore"))
        for c in p.get("parts", []) or []:
            walk(c)
    walk(payload)
    return "\n".join(out) if out else "\n".join(_html_text(h) for h in html)


def _retry(call, tries: int = 4):
    """Gmail rate-limits per minute: back off and retry, then give up for this run."""
    from googleapiclient.errors import HttpError
    for n in range(tries):
        try:
            return call()
        except HttpError as e:
            if e.resp.status in (403, 429, 500, 503) and n < tries - 1:
                time.sleep(2 ** (n + 1)); continue
            raise


FOLDER = "Jobs"
# Mail that belongs in the Jobs folder: hiring-system senders and application subject lines.
JOB_SENDERS = ("greenhouse.io", "greenhouse-mail.io", "lever.co", "hire.lever.co", "ashbyhq.com", "workable.com", "smartrecruiters.com", "myworkday.com",
               "myworkdayjobs.com", "icims.com", "jobvite.com", "bamboohr.com", "rippling.com", "pinpointhq.com", "teamtailor.com", "recruitee.com",
               "breezy.hr", "applytojob.com", "paylocity.com", "successfactors.com", "taleo.net", "oraclecloud.com", "avature.net", "dayforcehcm.com",
               "linkedin.com", "indeed.com", "handshake")
JOB_SUBJECTS = ('"your application"', '"thank you for applying"', '"thanks for applying"', '"application received"', '"application update"',
                '"application status"', '"your candidacy"', '"interview"', '"assessment"', '"next steps"', '"verification code"', '"security code"',
                '"thank you for your interest"', '"we received your application"')


def folder_query() -> str:
    senders = " OR ".join(JOB_SENDERS)
    subjects = " OR ".join(JOB_SUBJECTS)
    return f"in:inbox -label:{FOLDER} (from:({senders}) OR subject:({subjects}))"


FILING_OFF = {"filed": 0, "disabled": True, "reason": "read-only Gmail access (the default): JobAI changes nothing in the mailbox"}


def file_job_mail(svc, store, max_n: int = 500) -> dict:
    """Put job mail in the Jobs folder and take it out of the inbox, so the inbox stays clean. This is the only call that changes the mailbox,
    and it is OFF by default: it runs only when the user explicitly granted the extra permission (scripts/gmail_auth.py --allow-filing, which
    asks for gmail.modify). With the default read-only token it touches nothing and logs nothing: read-only is the normal state, not an error."""
    if not getattr(svc, "_jobai_can_modify", False):
        return dict(FILING_OFF)
    labels = _retry(lambda: svc.users().labels().list(userId="me").execute()).get("labels", [])
    lid = next((x["id"] for x in labels if x["name"] == FOLDER), None)
    if not lid:
        lid = _retry(lambda: svc.users().labels().create(userId="me", body={
            "name": FOLDER, "labelListVisibility": "labelShow", "messageListVisibility": "show"}).execute())["id"]
    ids, token = [], None
    while len(ids) < max_n:
        r = _retry(lambda: svc.users().messages().list(userId="me", q=folder_query(), pageToken=token, maxResults=100).execute())
        ids += [m["id"] for m in r.get("messages", [])]
        token = r.get("nextPageToken")
        if not token:
            break
    ids = ids[:max_n]
    for i in range(0, len(ids), 100):
        chunk = ids[i:i + 100]
        _retry(lambda: svc.users().messages().batchModify(userId="me", body={"ids": chunk, "addLabelIds": [lid], "removeLabelIds": ["INBOX"]}).execute())
    if ids:
        store.add_event(None, "agent", agent="Gmail tracker", text=f"Moved {len(ids)} job email(s) into the {FOLDER} folder so the inbox stays clean.")
    return {"filed": len(ids)}


def _notify_owner(store, job: dict, kind: str, mid: str, meta: dict, strength: str, held: bool) -> None:
    """An in-app notification for an interview invitation or an offer (notify.record_employer_reply: once per message, no subject or body, nothing external
    unless the owner enabled it). Never a reply to the employer. A notification failure never stops the sync."""
    from . import notify
    try:
        ms = int(meta.get("internalDate", 0) or 0)
        received = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ms / 1000)) if ms else None
        notify.record_employer_reply(store, job, kind, mid, received_at=received, match=strength, unresolved=held)
    except Exception as e:  # noqa: BLE001
        _log.warning("gmail_notify_failed %s", json.dumps({"error_type": type(e).__name__, "job_id": job.get("id")}))


def sync(store, cfg: Config, max_messages: int = 150) -> dict:
    """Read new replies, match them to applications, update status. Gentle on Gmail's quota:
    promotions are excluded, only headers+snippet are read until a message matches a job,
    and a rate limit ends the run early without losing progress."""
    _last.status = None
    svc = _service(cfg)
    if svc is None:
        st = last_status() or _status(GMAIL_NOT_CONFIGURED)    # a replaced _service (tests) leaves no status: report it as not connected
        record_auth_status(store, st)
        return {"skipped": st["reason"], "code": st["code"]}
    if not str(cfg.applicant_email or "").strip():
        # Without the applicant's address no mail can be matched (confirmation.addressed_to): read nothing, mark nothing seen, keep the cursor,
        # so the same mail is read once the address is set. No status, receipt, notification or reply draft comes from this run.
        if store.get_setting("gmail_sync_skip", None) != GMAIL_NO_APPLICANT_EMAIL:
            store.set_setting("gmail_sync_skip", GMAIL_NO_APPLICANT_EMAIL)
            store.add_event(None, "gmail_sync_skipped", code=GMAIL_NO_APPLICANT_EMAIL, reason=GMAIL_FIX[GMAIL_NO_APPLICANT_EMAIL])
        return {"skipped": GMAIL_FIX[GMAIL_NO_APPLICANT_EMAIL], "code": GMAIL_NO_APPLICANT_EMAIL, "reason": GMAIL_FIX[GMAIL_NO_APPLICANT_EMAIL]}
    if store.get_setting("gmail_sync_skip", None):
        store.set_setting("gmail_sync_skip", None)
    loaded = last_status()
    from . import notify
    from google.auth.exceptions import RefreshError
    from googleapiclient.errors import HttpError
    last = store.get_setting("gmail_last_sync", int(time.time()) - 3 * 86400)
    seen = set(store.get_setting("gmail_seen", []))
    jobs = [j for j in store.list_jobs() if j["status"] in SUBMITTED_STATUSES | {"Held", "Manual"}]
    stats = {"messages": 0, "matched": 0, "updated": 0, "unmatched": 0, "not_to_applicant": 0, "suggested": 0, "complete": True}
    others = None                               # every application, loaded only when a company-level receipt needs the other-role check
    q = f"after:{last} -from:me -category:promotions -category:social -category:forums"
    try:
        ids, token, pages = [], None, 0
        while True:
            r = _retry(lambda: svc.users().messages().list(userId="me", q=q, pageToken=token, maxResults=100).execute())
            ids += [m["id"] for m in r.get("messages", [])]
            token = r.get("nextPageToken")
            pages += 1
            if not token or pages >= MAX_LIST_PAGES:
                break
        # Gmail lists newest first. Mail is read oldest first, so a later reply has the last word (an older invitation never undoes a newer rejection).
        todo = [i for i in reversed(ids) if i not in seen]
        if len(todo) > max_messages or token:
            # More mail than one run reads, or the listing stopped with pages left: the cursor stays where it is, so nothing older is skipped.
            stats["complete"] = False
            if token:
                stats["stopped"] = f"more than {MAX_LIST_PAGES * 100} messages since the last complete sync"
        for mid in todo[:max_messages]:
            meta = _retry(lambda: svc.users().messages().get(userId="me", id=mid, format="metadata",
                                                             metadataHeaders=["From", "To", "Subject"]).execute())
            h = {x["name"].lower(): x["value"] for x in meta["payload"].get("headers", [])}
            subject, sender, snippet = h.get("subject", ""), h.get("from", ""), meta.get("snippet", "")
            stats["messages"] += 1
            if not confirmation.addressed_to(h.get("to", ""), cfg.applicant_email):
                seen.add(mid); stats["unmatched"] += 1; stats["not_to_applicant"] += 1
                continue                                # mail not addressed to the applicant is not about the applicant's applications
            ms = int(meta.get("internalDate", 0) or 0)
            mh, received = notify.message_hash(str(mid)), (_iso(ms / 1000) if ms else None)      # the dashboard's mail list keys on the hash, never the id
            job, strength = confirmation.pick_job(jobs, sender, subject, snippet)
            if not job:
                seen.add(mid); stats["unmatched"] += 1
                if strength == "ambiguous":
                    store.add_event(None, "email_ambiguous", subject=subject[:100], message_hash=mh, received_at=received,
                                    note="several applications at this company fit and nothing names the role; left unmatched")
                continue
            full = _retry(lambda: svc.users().messages().get(userId="me", id=mid, format="full").execute())
            body = _text(full["payload"]) or snippet
            kind = classify(subject, body)
            seen.add(mid)
            if not kind:
                if looks_like_scam(subject, body):
                    store.add_event(job["id"], "email_suspicious", subject=subject[:100], company=job["company"], message_hash=mh, received_at=received,
                                    note="asks for money, bank details or a chat app; status not changed")
                continue
            if kind == "received" and not ms:
                stats["unmatched"] += 1                 # a receipt with no date cannot be placed after the submit: it is no evidence
                continue
            if kind == "received" and strength == "company" and not confirmation.names_employer(job, sender, subject):
                stats["unmatched"] += 1                 # a company-level receipt must name the employer in its sender or subject, not only in passing in the body
                continue
            if kind == "received" and strength == "company":
                others = others if others is not None else store.list_jobs()
                if confirmation.names_another_job(job, others, f"{subject} {body[:1500]}"):
                    stats["unmatched"] += 1             # a company-level receipt that names a different role at that company is not this job's receipt
                    store.add_event(None, "email_ambiguous", subject=subject[:100], email_kind=kind, company=job["company"], message_hash=mh, received_at=received,
                                    note="receipt names another application at this company; left unmatched")
                    continue
            if confirmation.sender_link(job, sender, subject, kind) == confirmation.THIRD_PARTY:
                # A recruiting agency or a job-board message that names the employer: it may be about this application, but nothing ties it to
                # this employer's application strongly enough. It is offered to the owner as a suggested match; no status, receipt, reply draft
                # or notification comes from it.
                stats["suggested"] += 1
                store.add_event(job["id"], "email_match_suggested", email_kind=kind, subject=subject[:100], company=job["company"], match=strength,
                                message_hash=mh, received_at=received,
                                note="sent by a third party (for example a recruiting agency or a job board), not by the employer or its hiring "
                                     "system; status not changed. Review it and update the application yourself if it is about this one")
                continue
            stats["matched"] += 1
            job = store.get_job(job["id"]) or job               # an earlier message in this run may have moved it: judge the stored status, not the list's
            new = apply_signal(store, job, kind, subject, strength, int(meta.get("internalDate", 0) or 0) / 1000 or None,
                               evidence={"sender": sender[:120], "message_hash": mh, "received_at": received})
            held = unresolved.is_unresolved(job)               # owner's unresolved list: the mail is logged, the record is not touched
            d = None if held else reply_draft(job, kind)
            if d:
                update_job(store, job["id"], reply_draft=d, needs_reply=True)
            if new:
                stats["updated"] += 1
            extra = {"unresolved": True} if held else {}
            store.add_event(job["id"], "email", email_kind=kind, subject=subject[:100], company=job["company"], new_status=new, match=strength,
                            message_hash=mh, received_at=received, **extra)
            if kind in ("interview", "offer"):
                _notify_owner(store, job, kind, mid, meta, strength, held)
    except RefreshError as e:                   # Testing-mode tokens expire after 7 days; a revoked consent looks the same (invalid_grant)
        st = refresh_error_status(e)
        store.add_event(None, "gmail_token_expired", note="re-run scripts/gmail_auth.py to restore reply tracking", code=st["code"], reason=st["reason"])
        record_auth_status(store, st)
        return {"skipped": "gmail token expired; re-run scripts/gmail_auth.py", "code": st["code"], "reason": st["reason"], "complete": False}
    except HttpError as e:                      # still rate-limited after retries: keep progress, try next run
        if getattr(e.resp, "status", None) == 401:  # the token was refused outright: the same as an expired or revoked consent
            st = _status(GMAIL_TOKEN_EXPIRED_OR_REVOKED, type(e).__name__, "gmail refused the token (401); re-run scripts/gmail_auth.py", source=(loaded or {}).get("source"))
            store.add_event(None, "gmail_token_expired", note="re-run scripts/gmail_auth.py to restore reply tracking", code=st["code"], reason=st["reason"])
            record_auth_status(store, st)
            store.set_setting("gmail_seen", sorted(seen)[-3000:])
            return {"skipped": st["reason"], "code": st["code"], "reason": st["reason"], "complete": False}
        stats["complete"] = False
        stats["stopped"] = f"gmail api {e.resp.status}"
        stats["code"] = GMAIL_API_ERROR
    try:
        stats["filing"] = file_job_mail(svc, store)
    except Exception as e:  # noqa: BLE001 - filing is a convenience; never breaks reply tracking
        stats["filing"] = {"error": type(e).__name__}
    if (loaded or {}).get("code") == GMAIL_OK:
        record_auth_status(store, loaded)               # only after the token was actually used: a token that loads but cannot refresh stays reported as expired
    if stats["complete"]:
        store.set_setting("gmail_last_sync", int(time.time()) - 600)
    store.set_setting("gmail_seen", sorted(seen)[-3000:])
    store.set_setting(SYNC_FINISHED_KEY, _iso(time.time()))
    store.add_event(None, "gmail_sync", **stats)
    return stats
