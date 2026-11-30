"""Notifications: tell the owner when something needs a person, without ever sending anything outside unless the owner has approved it.

What triggers one (derived from stored state, so a missed run loses nothing and a repeat scan never duplicates):
  immigration_approval   an unsubmitted application waits on an immigration wording that is not AUTO_ANSWER_APPROVED
  captcha_mfa            a CAPTCHA, anti-bot page, login wall or emailed verification code stopped an application
  uncertain_submission   a submit was clicked and not confirmed, or a claim was recovered
  critical_failure       a critical alert (a run aborted, a record could not be written)
  pilot_paused           the pilot guard or the budget stop paused the system on its own
  system_health          status is DEGRADED or ACTION_REQUIRED
  employer_reply         Gmail sync classified a reply as an interview invitation or an offer (recorded by `record_employer_reply`, once per message; it holds the
                         company, job id, kind, received date and a hash of the message id, never the subject or body; nothing is ever sent to the employer)

Channels: `inbox` (the dashboard, always on) and `log` (one structured line per new item to the run log, i.e. Cloud Logging) are local. `webhook` is the only channel that leaves the
system, and it is OFF until three things are all true: the owner approved external delivery (`approve_external`, never settable from the dashboard), the channel is enabled, and the
destination is supplied in the NOTIFY_WEBHOOK_URL environment variable (never stored in the database). What a webhook carries is counts and category names only: no company, no job, no
answer, no personal detail, no link with a token."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import urllib.request
from datetime import datetime, timedelta, timezone

from . import formdiag as fd
from .store import now_iso

log = logging.getLogger("jobai.notify")
CONFIG_KEY, INBOX_KEY, MAIL_KEY = "notify_config", "notify_inbox", "notify_mail"     # mail items live apart from the scanned inbox: scan() rewrites that one
MAX_ITEMS = 300
CATEGORIES = {
    "immigration_approval": ("An immigration question needs your approval", "warning"),
    "captcha_mfa": ("A CAPTCHA, login or verification code needs you", "warning"),
    "uncertain_submission": ("A submission could not be confirmed", "critical"),
    "critical_failure": ("An application run failed", "critical"),
    "pilot_paused": ("The system paused itself", "critical"),
    "system_health": ("A system health problem", "warning"),
    "employer_reply": ("An employer sent an interview invitation or an offer", "warning"),
}
HUMAN_CODES = {fd.CAPTCHA_PRESENT: "a CAPTCHA", fd.BOT_PROTECTION: "an anti-bot page", fd.AUTH_REQUIRED: "a login or account wall", fd.EMAIL_CODE_REQUIRED: "an emailed verification code"}
UNCERTAIN_ALERTS = ("CLAIM_RECOVERED", "RECORD_FAILED")
LOCAL = ("inbox", "log")


def default_config() -> dict:
    return {"channels": {"inbox": {"enabled": True}, "log": {"enabled": True}, "webhook": {"enabled": False}},
            "categories": {c: {"enabled": True, "channels": ["inbox", "log"]} for c in CATEGORIES},
            "external_approved": False, "external_since": None}


def get_config(store) -> dict:
    c, d = store.get_setting(CONFIG_KEY, None) or {}, default_config()
    d["channels"].update({k: {**d["channels"].get(k, {}), **v} for k, v in (c.get("channels") or {}).items()})
    for k, v in (c.get("categories") or {}).items():
        if k in d["categories"]:
            d["categories"][k].update(v)
    d["external_approved"], d["external_since"] = bool(c.get("external_approved")), c.get("external_since")
    return d


def webhook_ready(store) -> bool:
    c = get_config(store)
    return bool(c["external_approved"] and c["channels"]["webhook"].get("enabled") and os.getenv("NOTIFY_WEBHOOK_URL"))


def set_config(store, patch: dict, by: str = "owner") -> dict:
    """Turn categories and local channels on or off, or enable the webhook channel. Cannot grant external approval: that is `approve_external`, a separate deliberate act."""
    c = get_config(store)
    for ch, v in ((patch or {}).get("channels") or {}).items():
        if ch in c["channels"] and isinstance(v, dict) and "enabled" in v:
            c["channels"][ch]["enabled"] = bool(v["enabled"])
    for cat, v in ((patch or {}).get("categories") or {}).items():
        if cat in c["categories"] and isinstance(v, dict):
            if "enabled" in v:
                c["categories"][cat]["enabled"] = bool(v["enabled"])
            if "channels" in v:
                c["categories"][cat]["channels"] = [x for x in v["channels"] if x in c["channels"]]
    store.set_setting(CONFIG_KEY, c)
    store.add_event(None, "notify_config", by=by)
    return get_config(store)


def approve_external(store, by: str, approved: bool = True) -> dict:
    c = get_config(store)
    c["external_approved"] = bool(approved)
    c["external_since"] = now_iso() if approved else None            # nothing that existed before approval is ever sent: no backlog flood
    store.set_setting(CONFIG_KEY, c)
    store.add_event(None, "notify_external_approval", by=by, approved=bool(approved))
    return get_config(store)


# --- what is true now -----------------------------------------------------------------------------------------------------------------------------
def _item(category, key, title, detail, job_id=None, severity=None):
    return {"category": category, "key": key, "title": title, "detail": detail[:300], "job_id": job_id, "severity": severity or CATEGORIES[category][1]}


def conditions(store, cfg=None, now: datetime | None = None) -> tuple[list[dict], set[str]]:
    """(current items, categories whose items clear themselves when the condition ends). Pure: reads only."""
    now = now or datetime.now(timezone.utc)
    items: list[dict] = []
    from . import reconcile
    for j in store.list_jobs():
        code, st, rs = j.get("last_code"), j.get("status"), j.get("recovery_state")
        name = f"{j.get('company') or '?'}: {j.get('title') or '?'}"
        pending = bool(rs) and rs not in reconcile.FINAL                  # the dashboard's own definition (controlcenter.evidence_block): a record still in the recovery ladder
        if pending and reconcile.submission_may_exist(j):
            items.append(_item("uncertain_submission", f"uncertain:{j['id']}", f"{name} may have been submitted", "Submit was pressed and nothing proves the result. It is never retried automatically; Gmail is checked and you decide.", j["id"]))
        elif pending or (st == "Held" and code in HUMAN_CODES):
            why = HUMAN_CODES.get(code, "a CAPTCHA, login or verification step")
            items.append(_item("captcha_mfa", f"human:{j['id']}", f"{name} stopped at {why}", "Nothing was bypassed. Open the application yourself, or leave it.", j["id"]))
        elif st == "Held" and code == fd.SUBMIT_UNCONFIRMED:
            items.append(_item("uncertain_submission", f"uncertain:{j['id']}", f"{name} may have been submitted", "Submit was clicked and not confirmed. It is never retried automatically; Gmail is checked.", j["id"]))
    try:
        from . import immigration_review
        seen: dict[str, dict] = {}
        for r in immigration_review.review_queue(store):
            k = "imm:" + hashlib.sha1(" ".join(r["wording"].lower().split()).encode()).hexdigest()[:10]
            e = seen.setdefault(k, _item("immigration_approval", k, "Approve or answer: " + r["wording"][:110], "", r["job_id"]))
            e["n"] = e.get("n", 0) + 1
            e["detail"] = f"{e['n']} application(s) wait on this wording ({r['state'].replace('_', ' ').lower()}); nothing is answered for you."
        items += list(seen.values())
        for f in immigration_review.audit_submitted(store):                  # already-submitted answers that may be inconsistent: flagged for review, never changed
            if f["severity"] in ("HIGH", "MEDIUM"):
                k = "subrev:" + hashlib.sha1(f"{f['job_id']}|{f['wording']}".encode()).hexdigest()[:10]
                items.append(_item("immigration_approval", k, f"Review a submitted answer ({f['company']}): {f['wording'][:90]} -> {f['recorded_answer']}",
                                   f"{f['severity']}: {f['why']}. Nothing is changed and no employer is contacted unless you approve it.", f["job_id"], "warning"))
    except Exception as e:  # noqa: BLE001 - a broken review queue must not hide the other notifications
        log.warning("immigration review unavailable: %s", e)
    try:
        from . import immigration, immigration_owner
        for x in immigration_owner.expiry(immigration.load_profile(store)["facts"], now.date()):
            items.append(_item("immigration_approval", f"ownerexp:{x['rule']}:{x['expires_on']}",
                               f"Reconfirm your immigration facts: {x['rule']} " + ("has stopped applying" if x["expired"] else f"stops applying on {x['expires_on']}"),
                               f"The facts it rests on were last verified {x['oldest_fact_verified']}. Until you reconfirm them, matching questions are held for you instead of answered.", None, "critical" if x["expired"] else "warning"))
    except Exception as e:  # noqa: BLE001
        log.warning("owner-rule expiry unavailable: %s", e)
    cutoff = (now - timedelta(days=7)).isoformat()
    for e in store.list_events(1000):
        ts = str(e.get("ts") or "")
        if ts < cutoff:
            continue
        if e.get("kind") == "alert" and e.get("severity") == "critical":
            cat = "uncertain_submission" if e.get("code") in UNCERTAIN_ALERTS else "critical_failure"
            items.append(_item(cat, f"alert:{e.get('code')}:{e.get('job_id') or ''}:{ts}", f"{e.get('code')}: {e.get('text', '')[:120]}", e.get("text", ""), e.get("job_id")))
        elif e.get("kind") == "pilot_tripped":
            items.append(_item("pilot_paused", f"pilot:{ts}", "The pilot paused itself: " + str(e.get("why", ""))[:140], "Review the pilot report before resuming.", None))
        elif e.get("kind") == "run_pause" and e.get("by") == "pilot-guard":
            items.append(_item("pilot_paused", f"pause:{ts}", "Paused automatically: " + str(e.get("reason", ""))[:140], "Resume only after you have reviewed it.", None))
    try:
        from . import budget
        if (store.get_setting(budget.KEY, {}) or {}).get("stopped"):
            items.append(_item("pilot_paused", "budget-stop", "The budget stop is in force", "No application will start until the budget decision is made.", None, "critical"))
    except Exception:  # noqa: BLE001
        pass
    try:
        from . import status
        h = status.health(store, cfg, now)
        if h["status"] in ("DEGRADED", "ACTION_REQUIRED"):
            for d in h.get("degraded", []):
                items.append(_item("system_health", "health:" + hashlib.sha1(d["text"].encode()).hexdigest()[:10], d["text"], "Source: " + str(d.get("source", "")), None))
    except Exception as e:  # noqa: BLE001
        items.append(_item("system_health", "health:unavailable", "System status could not be computed", str(e)[:120], None))
    return items, {"captcha_mfa", "uncertain_submission", "immigration_approval", "system_health"}


# --- delivery -------------------------------------------------------------------------------------------------------------------------------------
def _digest(new: list[dict]) -> str:
    by: dict[str, int] = {}
    for n in new:
        by[n["category"]] = by.get(n["category"], 0) + 1
    return "JobAI: " + "; ".join(f"{k} x {CATEGORIES[c][0].lower()}" for c, k in by.items()) + ". Open the dashboard."


def _post(url: str, body: dict) -> bool:
    try:
        req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", "User-Agent": "jobai-notify"})
        with urllib.request.urlopen(req, timeout=5) as r:                       # noqa: S310 - the owner supplied this destination
            return 200 <= r.status < 300
    except Exception:  # noqa: BLE001
        return False


def deliver_external(store, new: list[dict]) -> dict:
    """One digest per scan, counts and category names only. Nothing is sent unless webhook_ready(); items older than the approval are never sent."""
    if not new or not webhook_ready(store):
        return {"sent": False, "reason": "external delivery is off" if not webhook_ready(store) else "nothing new"}
    since = get_config(store)["external_since"] or ""
    fresh = [n for n in new if n["created_at"] >= since and "webhook" in get_config(store)["categories"][n["category"]]["channels"]]
    if not fresh:
        return {"sent": False, "reason": "nothing new since external delivery was approved"}
    text = _digest(fresh)
    ok = _post(os.environ["NOTIFY_WEBHOOK_URL"], {"text": text, "content": text, "counts": {c: sum(1 for n in fresh if n["category"] == c) for c in {n["category"] for n in fresh}}})
    store.add_event(None, "notify_webhook", ok=ok, items=len(fresh))
    return {"sent": ok, "items": len(fresh)}


def scan(store, cfg=None, now: datetime | None = None) -> dict:
    """Update the inbox from the stored state, deliver anything new on the enabled channels, mark conditions that ended as resolved. Idempotent."""
    conf = get_config(store)
    items, clearing = conditions(store, cfg, now)
    inbox = dict(store.get_setting(INBOX_KEY, {}) or {})
    ts, new, current = now_iso(), [], set()
    for it in items:
        if not conf["categories"][it["category"]]["enabled"]:
            continue
        nid = hashlib.sha1(it["key"].encode()).hexdigest()[:12]
        current.add(nid)
        if nid in inbox:
            inbox[nid].update(last_seen=ts, resolved_at=None, title=it["title"], detail=it["detail"])
            continue
        inbox[nid] = {"id": nid, **it, "created_at": ts, "last_seen": ts, "ack": None, "resolved_at": None}
        new.append(inbox[nid])
    resolved = 0
    for nid, n in inbox.items():
        if n["category"] in clearing and nid not in current and not n.get("resolved_at"):
            n["resolved_at"] = ts
            resolved += 1
    if len(inbox) > MAX_ITEMS:                                                    # drop the oldest finished ones first
        done = sorted((n for n in inbox.values() if n.get("ack") or n.get("resolved_at")), key=lambda n: n["last_seen"])
        for n in done[:len(inbox) - MAX_ITEMS]:
            inbox.pop(n["id"], None)
    store.set_setting(INBOX_KEY, inbox)
    if conf["channels"]["log"]["enabled"]:
        for n in new:
            if "log" in conf["categories"][n["category"]]["channels"]:
                log.warning("jobai_notification %s", json.dumps({"id": n["id"], "category": n["category"], "severity": n["severity"], "job_id": n.get("job_id")}))
    external = deliver_external(store, new)
    if new:
        store.add_event(None, "notify_scan", new=len(new), resolved=resolved)
    return {"new": new, "resolved": resolved, "open": sum(1 for n in inbox.values() if not n.get("ack") and not n.get("resolved_at")), "external": external}


# --- employer replies found by Gmail sync (interview / offer) -----------------------------------------------------------------------------------
MAIL_KINDS = {"interview": "an interview invitation", "offer": "an offer"}
MAX_MAIL_ITEMS, MAX_MAIL_SEEN = 500, 5000


def message_hash(message_id: str) -> str:
    """A stable, non-reversible name for one Gmail message, for dedupe and audit without storing the id itself."""
    return hashlib.sha256(f"gmail-message:{message_id}".encode()).hexdigest()[:20]


def record_employer_reply(store, job: dict, kind: str, message_id: str, received_at: str | None = None, match: str | None = None,
                          unresolved: bool = False) -> dict | None:
    """An in-app notification that an employer replied with an interview invitation or an offer. Returns the new item, or None (another kind, the category is
    off, or this message was already notified: a re-sync never notifies twice). Holds no subject or body. External delivery goes through deliver_external,
    which sends nothing unless the owner approved it, the webhook channel is on, the destination is set and this category lists the webhook channel."""
    if kind not in MAIL_KINDS or not message_id:
        return None
    conf = get_config(store)
    cat = conf["categories"]["employer_reply"]
    if not cat["enabled"]:
        return None
    mh = message_hash(str(message_id))
    box = store.get_setting(MAIL_KEY, None) or {}
    items, seen = dict(box.get("items") or {}), list(box.get("seen") or [])
    nid = hashlib.sha1(f"mail:{mh}".encode()).hexdigest()[:12]
    if mh in seen or nid in items:
        return None
    ts, company = now_iso(), str(job.get("company") or "?")[:80]
    when = (received_at or "")[:10] or "an unknown date"
    item = {"id": nid, "category": "employer_reply", "key": f"mail:{mh}", "kind": kind, "company": company, "job_id": job.get("id"),
            "received_at": received_at, "message_hash": mh, "match": match, "unresolved": bool(unresolved),
            "title": f"{company}: {MAIL_KINDS[kind]}",
            "detail": f"Received {when}. Read it in Gmail and reply yourself; nothing was sent to the employer.",
            "severity": CATEGORIES["employer_reply"][1], "created_at": ts, "last_seen": ts, "ack": None, "resolved_at": None}
    items[nid] = item
    seen.append(mh)
    if len(items) > MAX_MAIL_ITEMS:                                              # drop the oldest acknowledged ones; their hashes stay in `seen`
        done = sorted((n for n in items.values() if n.get("ack")), key=lambda n: n["created_at"])
        for n in done[:len(items) - MAX_MAIL_ITEMS]:
            items.pop(n["id"], None)
    store.set_setting(MAIL_KEY, {"items": items, "seen": seen[-MAX_MAIL_SEEN:]})
    if conf["channels"]["log"]["enabled"] and "log" in cat["channels"]:
        log.warning("jobai_notification %s", json.dumps({"id": nid, "category": "employer_reply", "kind": kind, "severity": item["severity"], "job_id": item["job_id"]}))
    store.add_event(item["job_id"], "notify_employer_reply", reply_kind=kind, notification=nid, message_hash=mh)
    item_out = dict(item)
    item_out["external"] = deliver_external(store, [item])
    return item_out


def _mail_items(store) -> dict:
    return dict((store.get_setting(MAIL_KEY, None) or {}).get("items") or {})


# --- reading and acknowledging --------------------------------------------------------------------------------------------------------------------
def inbox(store, include_done: bool = False) -> list[dict]:
    rows = list((store.get_setting(INBOX_KEY, {}) or {}).values()) + list(_mail_items(store).values())
    if not include_done:
        rows = [n for n in rows if not n.get("ack") and not n.get("resolved_at")]
    return sorted(rows, key=lambda n: (n["severity"] != "critical", n["created_at"]), reverse=False)


def ack(store, nid: str, by: str = "owner") -> int:
    box = dict(store.get_setting(INBOX_KEY, {}) or {})
    targets = [k for k, n in box.items() if not n.get("ack")] if nid == "all" else [nid] if nid in box else []
    for k in targets:
        box[k]["ack"] = {"by": by, "at": now_iso()}
    store.set_setting(INBOX_KEY, box)
    mail = store.get_setting(MAIL_KEY, None) or {}
    items = dict(mail.get("items") or {})
    mine = [k for k, n in items.items() if not n.get("ack")] if nid == "all" else [nid] if nid in items else []
    for k in mine:
        items[k]["ack"] = {"by": by, "at": now_iso()}
    if mine:
        store.set_setting(MAIL_KEY, {**mail, "items": items})
    return len(targets) + len(mine)


def summary(store) -> dict:
    rows = inbox(store)
    by = {c: sum(1 for n in rows if n["category"] == c) for c in CATEGORIES}
    c = get_config(store)
    return {"open": len(rows), "critical": sum(1 for n in rows if n["severity"] == "critical"), "by_category": by,
            "channels": {"inbox": c["channels"]["inbox"]["enabled"], "log": c["channels"]["log"]["enabled"],
                         "webhook": {"enabled": c["channels"]["webhook"]["enabled"], "approved": c["external_approved"], "destination_set": bool(os.getenv("NOTIFY_WEBHOOK_URL")), "active": webhook_ready(store)}}}
