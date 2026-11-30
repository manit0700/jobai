"""Tracker storage. One `jobs` collection holds every posting and its
application state; `events` is the append-only audit trail; `settings`
holds the kill switch and learned form answers."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit, urlunsplit

from .config import Config

# Every status a job can be in. Order matters for "furthest stage reached".
STATUSES = [
    "Not applied", "Skipped", "Resume Ready", "Ready to Submit", "Held", "Manual",
    "Applied", "OA / Assessment", "Phone Screen", "Interviewing", "Offer",
    "Rejected", "Position Closed", "Ghosted", "Withdrawn",
]
# "Position Closed": the employer closed, filled or cancelled the position. It is an outcome of its own, never a rejection of the applicant: the
# employer did not say no to this candidate. The closing email is kept on the job (`closure`) as the evidence.
# The one definition of "an interview" for every count (funnel, analytics `interview - oa`, strategist, the dashboard series, recruiter
# outreach results): the employer talked to the applicant. An offer implies an interview happened; an online assessment (OA) does not, and is
# counted on its own. state_model.INTERVIEW_STATE_STATUSES is derived from this set: it is a different question (which statuses put a job in
# the derived Interview *state*, where Offer has its own state and an OA is an active employer step). No submit, claim, refusal or confirmation
# rule reads either set: those use SUBMITTED_STATUSES, APPLY_ELIGIBLE and the recorded evidence (state_model.receipt). Tests pin both.
INTERVIEW_STATUSES = {"Phone Screen", "Interviewing", "Offer"}
SUBMITTED_STATUSES = {"Applied", "OA / Assessment", "Phone Screen", "Interviewing",
                      "Offer", "Rejected", "Position Closed", "Ghosted"}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def canonical_url(url: str) -> str:
    """Strip query/fragment so the same posting dedupes across sources."""
    p = urlsplit(url.strip())
    return urlunsplit((p.scheme, p.netloc.lower(), p.path.rstrip("/"), "", ""))


def job_id_for(url: str) -> str:
    return hashlib.sha1(canonical_url(url).encode()).hexdigest()[:16]


class _ClaimOps:
    """Atomic submit-claim primitives shared by both stores. Each store supplies `_transact_job(job_id, fn)`: inside ONE transaction it reads the
    job, calls fn(job) (None when the job does not exist) and, when fn returns a dict of fields, merges and writes them before anything else can."""

    def claim_submit(self, job_id: str, claim: dict) -> bool:
        """Set the job's submit claim only if it has none. True when this call wrote it; False when the job is missing or a claim is already there."""
        def fn(job):
            return None if job is None or job.get("submit_claim") else {"submit_claim": dict(claim), "updated_at": now_iso()}
        return self._transact_job(job_id, fn)

    def release_submit(self, job_id: str, token: str) -> bool:
        """Clear the claim only when it carries this token, so a run can never release a claim another attempt holds."""
        def fn(job):
            claim = (job or {}).get("submit_claim")
            if not token or not isinstance(claim, dict) or claim.get("token") != token:
                return None
            return {"submit_claim": None, "updated_at": now_iso()}
        return self._transact_job(job_id, fn)


class SqliteStore(_ClaimOps):
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, status TEXT, data TEXT);
                CREATE TABLE IF NOT EXISTS events(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, job_id TEXT, kind TEXT, data TEXT);
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, data TEXT);
            """)

    def put_job(self, job: dict) -> None:
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO jobs VALUES (?,?,?)",
                             (job["id"], job.get("status", "Not applied"), json.dumps(job)))
            self._db.commit()

    def get_job(self, job_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT data FROM jobs WHERE id=?", (job_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def list_jobs(self, status: str | Iterable[str] | None = None) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT status, data FROM jobs").fetchall()
        wanted = {status} if isinstance(status, str) else (set(status) if status else None)
        return [json.loads(d) for s, d in rows if wanted is None or s in wanted]

    def add_event(self, job_id: str | None, kind: str, **data: Any) -> None:
        with self._lock:
            self._db.execute("INSERT INTO events(ts,job_id,kind,data) VALUES (?,?,?,?)",
                             (now_iso(), job_id, kind, json.dumps(data)))
            self._db.commit()

    def list_events(self, limit: int = 100, job_id: str | None = None) -> list[dict]:
        q, args = "SELECT ts,job_id,kind,data FROM events", []
        if job_id:
            q += " WHERE job_id=?"; args.append(job_id)
        q += " ORDER BY id DESC LIMIT ?"; args.append(limit)
        with self._lock:
            rows = self._db.execute(q, args).fetchall()
        return [{"ts": t, "job_id": j, "kind": k, **json.loads(d)} for t, j, k, d in rows]

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._db.execute("SELECT data FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_setting(self, key: str, value: Any) -> None:
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, json.dumps(value)))
            self._db.commit()

    def _immediate(self, body):
        """Run body() inside BEGIN IMMEDIATE: the write lock is taken before the read, so another connection (another process on the same file)
        cannot read the same row and write in between. The thread lock covers this connection's other users."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                result = body()
            except BaseException:
                self._db.rollback()
                raise
            self._db.commit()
            return result

    def _transact_job(self, job_id: str, fn) -> bool:
        def body():
            row = self._db.execute("SELECT data FROM jobs WHERE id=?", (job_id,)).fetchone()
            job = json.loads(row[0]) if row else None
            fields = fn(job)
            if job is None or not fields:
                return False
            job.update(fields)
            self._db.execute("UPDATE jobs SET status=?, data=? WHERE id=?", (job.get("status", "Not applied"), json.dumps(job), job_id))
            return True
        return self._immediate(body)

    def transact_setting(self, key: str, fn) -> tuple[bool, Any]:
        """Atomic read-decide-write of one setting: fn(current or None) returns (write, value); value is written only when write is True.
        Returns what fn returned."""
        def body():
            row = self._db.execute("SELECT data FROM settings WHERE key=?", (key,)).fetchone()
            write, value = fn(json.loads(row[0]) if row else None)
            if write:
                self._db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, json.dumps(value)))
            return write, value
        return self._immediate(body)


class FirestoreStore(_ClaimOps):
    def __init__(self, project: str):
        from google.cloud import firestore  # imported lazily: not needed locally
        self._fs = firestore.Client(project=project)
        self._firestore = firestore

    def put_job(self, job: dict) -> None:
        self._fs.collection("jobs").document(job["id"]).set(job)

    def get_job(self, job_id: str) -> dict | None:
        snap = self._fs.collection("jobs").document(job_id).get()
        return snap.to_dict() if snap.exists else None

    def list_jobs(self, status: str | Iterable[str] | None = None) -> list[dict]:
        col = self._fs.collection("jobs")
        if isinstance(status, str):
            return [d.to_dict() for d in col.where("status", "==", status).stream()]
        docs = [d.to_dict() for d in col.stream()]
        return [d for d in docs if not status or d.get("status") in set(status)]

    def add_event(self, job_id: str | None, kind: str, **data: Any) -> None:
        self._fs.collection("events").add({"ts": now_iso(), "job_id": job_id, "kind": kind, **data})

    def list_events(self, limit: int = 100, job_id: str | None = None) -> list[dict]:
        col = self._fs.collection("events")
        if job_id:                                   # equality-only query avoids needing a composite index
            rows = [d.to_dict() for d in col.where("job_id", "==", job_id).stream()]
            return sorted(rows, key=lambda e: e.get("ts", ""), reverse=True)[:limit]
        q = col.order_by("ts", direction=self._firestore.Query.DESCENDING).limit(limit)
        return [d.to_dict() for d in q.stream()]

    def get_setting(self, key: str, default: Any = None) -> Any:
        snap = self._fs.collection("settings").document(key).get()
        return snap.to_dict().get("value", default) if snap.exists else default

    def set_setting(self, key: str, value: Any) -> None:
        self._fs.collection("settings").document(key).set({"value": value})

    def _transactional(self, body):
        """Run body(tx) in a Firestore transaction (retried by the client on contention, so body must only decide from what it reads)."""
        return self._firestore.transactional(body)(self._fs.transaction())

    def _transact_job(self, job_id: str, fn) -> bool:
        ref = self._fs.collection("jobs").document(job_id)

        def body(tx):
            snap = ref.get(transaction=tx)
            job = (snap.to_dict() or {}) if snap.exists else None
            fields = fn(job)
            if job is None or not fields:
                return False
            tx.update(ref, fields)
            return True
        return self._transactional(body)

    def transact_setting(self, key: str, fn) -> tuple[bool, Any]:
        ref = self._fs.collection("settings").document(key)

        def body(tx):
            snap = ref.get(transaction=tx)
            write, value = fn((snap.to_dict() or {}).get("value") if snap.exists else None)
            if write:
                tx.set(ref, {"value": value})
            return write, value
        return self._transactional(body)


def open_store(cfg: Config):
    return FirestoreStore(cfg.gcp_project) if cfg.store == "firestore" else SqliteStore(cfg.sqlite_path)


def update_job(store, job_id: str, **fields: Any) -> dict:
    """Merge fields into a job and write it back."""
    job = store.get_job(job_id)
    if job is None:
        raise KeyError(job_id)
    job.update(fields)
    job["updated_at"] = now_iso()
    store.put_job(job)
    return job


APPLY_ELIGIBLE = {"Not applied", "Resume Ready", "Ready to Submit"}          # statuses from which the apply run may submit
_UNCERTAIN_STATES = {"SUBMISSION_UNCONFIRMED", "RECONCILIATION_IN_PROGRESS"}


def refusal(job: dict, to: str) -> str | None:
    """Why a status move is not allowed, or None. Two rules keep a duplicate submission impossible by construction:
    a submitted application never goes back to a pre-submit status, and a job whose submission is uncertain (or whose attempt claim
    is unresolved) is never queued for another attempt except by the owner. A Withdrawn application counts as submitted here: it was sent, so it never
    goes back to a pre-submit status without the owner. "Uncertain" is reconcile.submission_may_exist (Submit pressed, a CAPTCHA or emailed code after
    Submit, or recovery still looking), on top of the older markers, which are kept."""
    from .reconcile import submission_may_exist          # imported here: reconcile imports this module
    frm = job.get("status")
    if (frm in SUBMITTED_STATUSES or frm == "Withdrawn") and to not in SUBMITTED_STATUSES and to != "Withdrawn":
        return f"a submitted application ('{frm}') never moves back to '{to}'"
    if to in APPLY_ELIGIBLE and (job.get("last_code") == "SUBMIT_UNCONFIRMED" or job.get("recovery_state") in _UNCERTAIN_STATES or job.get("submit_claim")
                                 or submission_may_exist(job)):
        return "an uncertain submission is never queued for another attempt without the owner"
    return None


def set_status(store, job_id: str, status: str, owner: bool = False, **fields: Any) -> dict:
    """Move a job. `owner=True` marks a move the owner made (dashboard, approved retry); everything else is checked against `refusal`.
    A refused move changes nothing, is written to the audit trail and raises an alert; it never raises, so one job cannot stop a batch."""
    assert status in STATUSES, status
    current = store.get_job(job_id) or {}
    old = current.get("status")
    if not owner and (why := refusal(current, status)):
        store.add_event(job_id, "transition_refused", frm=old, to=status, why=why, company=current.get("company"), title=current.get("title"))
        from .alerts import alert
        alert(store, "warning", "TRANSITION_REFUSED", why, current)
        return current
    if status == "Applied" and not owner and not (fields.get("confirmation") or current.get("confirmation") or fields.get("mode") == "manual"):
        why = "a job is marked Applied only on a recorded confirmation (confirmation page with the form gone, a matching receipt email, or the owner's own mark)"
        store.add_event(job_id, "transition_refused", frm=old, to=status, why=why, company=current.get("company"), title=current.get("title"))
        from .alerts import alert
        alert(store, "warning", "APPLIED_WITHOUT_EVIDENCE", why, current)
        return current
    if current and (move := graph_move(current, status, fields)) and not move["listed"]:
        if GRAPH_MODE == "block" and not owner and move["to_state"] not in GRAPH_NEVER_REFUSED:
            why = f"the lifecycle graph (audit.ALLOWED) has no move {move['frm_state']} -> {move['to_state']}"
            store.add_event(job_id, "transition_refused", frm=old, to=status, why=why, graph=True, frm_state=move["frm_state"], to_state=move["to_state"],
                            company=current.get("company"), title=current.get("title"))
            from .alerts import alert
            alert(store, "warning", "TRANSITION_NOT_IN_GRAPH", why, current)
            return current
        store.add_event(job_id, "transition_unlisted", frm=old, to=status, frm_state=move["frm_state"], to_state=move["to_state"], mode=GRAPH_MODE,
                        owner=owner, company=current.get("company"), title=current.get("title"))
    job = update_job(store, job_id, status=status, **fields)
    store.add_event(job_id, "status", frm=old, to=status, company=job.get("company"), title=job.get("title"))
    return job


# The lifecycle graph (audit.ALLOWED) is checked on every status move, after `refusal` and the Applied-evidence rule.
#   "record" (default): a move the graph does not list goes ahead and is written to the audit trail as `transition_unlisted`.
#   "block": such a move is refused like any other (`transition_refused` with graph=True, plus an alert) and changes nothing.
# Since 2026-11-27 the apply run takes an explicit READY step right before its claim (pipeline_record.ReadyClaim), so its real submissions are
# READY -> SUBMITTED and its dry runs end at READY; the submission edges VERIFIED/ELIGIBLE/TAILORED/REVIEWED -> SUBMITTED stay out of the graph.
# Record-only stays the default until the owner switches it: other submit paths (LinkedIn Easy Apply, until it takes the same step) still submit
# straight from 'Not applied' / 'Resume Ready', and those moves are recorded. Even in "block": the owner's own moves are never refused (recorded only), and
# neither is a move into HELD, SKIPPED, SUBMITTED or CONFIRMED: refusing a hold or a skip keeps a job queued that something chose to stop, and refusing
# the record of a submission would leave the job re-queueable, which is how a duplicate application happens.
GRAPH_MODE = "record"
GRAPH_NEVER_REFUSED = {"HELD", "SKIPPED", "SUBMITTED", "CONFIRMED"}


def graph_move(current: dict, status: str, fields: dict) -> dict:
    """The lifecycle states (audit.state_of) before and after a status move, and whether audit.ALLOWED lists it. Staying in the same state is listed."""
    from . import audit                                  # imported here: audit imports this module
    a = audit.state_of(current)["state"]
    b = audit.state_of({**current, **fields, "status": status})["state"]
    return {"frm_state": a, "to_state": b, "listed": a == b or audit.transition_ok(a, b)}
