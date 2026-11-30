"""Recruiter discovery and outreach preparation.

Finds publicly published recruiting contacts for a job from permitted sources (the posting text, careers or team pages the owner or the crawler already holds, the applicant's own
e-mail correspondence, or an authorized directory API the owner connects), checks them, scores how relevant each is to the job, merges duplicates, and prepares an outreach DRAFT
from verified facts. It never sends anything: there is no send function in this module, and a draft becomes 'sent' only when the owner records that they sent it themselves.

Hard rules: no e-mail address is ever built from a naming pattern; free-mail (private) addresses are never stored; an inferred contact is never called verified; a contact is tied to a
job only by what a source says; no referral, relationship or achievement is invented; follow-ups are limited and need the owner."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone

from .store import INTERVIEW_STATUSES, now_iso

CONTACTS, OUTREACH = "recruiter_contacts", "recruiter_outreach"
STALE_DAYS = 180
FOLLOW_UP_AFTER_DAYS = 7
MAX_MESSAGES_PER_CONTACT_JOB = 2                       # one message and at most one follow-up, both approved by the owner
HUMANS = ("owner", "dashboard", "cli")
FREE_MAIL = {"gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "outlook.com", "hotmail.com", "live.com", "msn.com", "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com",
             "gmx.com", "mail.com", "zoho.com", "qq.com", "163.com"}
GENERIC_BOX = re.compile(r"^(no-?reply|do-?not-?reply|info|hello|contact|support|jobs?|careers?|hr|recruit(ing|ment|er)?s?|talent|people|hiring|apply|applications?|team|admin|help)$", re.I)
NOREPLY = re.compile(r"^(no-?reply|do-?not-?reply|notifications?|mailer-daemon|bounce)", re.I)
RECRUITER_ROLE = re.compile(r"recruit|talent acquisition|talent partner|sourcer|sourcing|hiring (manager|partner|lead)|people (partner|operations)|\bhr\b|human resources|campus|university|early[- ]career|staffing", re.I)
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
NAME = r"([A-Z][a-z]+(?:[ -][A-Z][a-z'.-]+){1,2})"
CONTACT_LINE = re.compile(r"(?:recruiter|talent (?:partner|acquisition)|sourcer|contact|hiring manager|posted by|questions\?? (?:contact|email|reach out to))\s*[:\-]?\s*" + NAME +
                          r"(?:\s*[,\-–]\s*([A-Za-z &/]{3,60}))?\s*(?:[(<\[]\s*([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\s*[)>\]])?", re.I)


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def employer_domains(job: dict) -> set[str]:
    """Domains this employer is known to use, from the posting URL and any domain recorded on the job. Used to check that a published address really belongs to the employer."""
    from urllib.parse import urlsplit
    out = set()
    for k in ("url", "apply_url", "company_url", "company_domain"):
        v = job.get(k)
        if v:
            h = (urlsplit(v if "//" in v else "//" + v).hostname or "").lower()
            if h and not any(x in h for x in ("greenhouse.io", "lever.co", "ashbyhq.com", "workable.com", "myworkdayjobs.com", "smartrecruiters.com", "icims.com", "linkedin.com", "indeed.com")):
                out.add(".".join(h.split(".")[-2:]))
    return out | set(job.get("known_domains") or [])


def _email_ok(email: str, domains: set[str]) -> tuple[bool, str]:
    dom = email.lower().rsplit("@", 1)[-1]
    local = email.split("@", 1)[0]
    if dom in FREE_MAIL:
        return False, "a private (free-mail) address is never stored"
    if NOREPLY.match(local):
        return False, "an automated no-reply address is not a recruiter"
    if domains and not any(dom == d or dom.endswith("." + d) for d in domains):
        return False, f"the address domain {dom} is not a domain known for this employer"
    return True, ""


def contact_id(c: dict) -> str:
    key = (c.get("email") or "").lower() or f"{_norm(c.get('employer'))}|{_norm(c.get('name'))}"
    return "r" + hashlib.sha1(key.encode()).hexdigest()[:10]


def extract_from_text(text: str, *, source: str, source_url: str, job: dict, now: datetime | None = None) -> list[dict]:
    """Contacts a page states explicitly. A name with no address stays without an address: nothing is guessed from a pattern. Addresses that are private, automated, or on a domain
    unknown for the employer are dropped, with the reason kept in `rejected`."""
    now = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    domains = employer_domains(job)
    out, seen = [], set()
    for m in CONTACT_LINE.finditer(text or ""):
        name, role, email = m.group(1).strip(), (m.group(2) or "").strip(" ,"), (m.group(3) or "").strip()
        c = {"name": name, "employer": job.get("company"), "role": role or None, "email": None, "email_source": None, "source": source, "source_url": source_url, "source_verified_at": now,
             "relationship": "listed_on_posting" if source == "job_posting" else "company_recruiter", "job_ids": [job.get("id")], "rejected": []}
        if email:
            ok, why = _email_ok(email, domains)
            if ok:
                c.update(email=email.lower(), email_source=source)
            else:
                c["rejected"].append({"email_domain": email.rsplit("@", 1)[-1].lower(), "why": why})
        if (c["email"] or c["name"].lower()) not in seen:
            seen.add(c["email"] or c["name"].lower())
            out.append(c)
    # a bare published business address (not tied to a person) is recorded as a mailbox, not as a recruiter
    for e in EMAIL.findall(text or ""):
        ok, why = _email_ok(e, domains)
        if ok and e.lower() not in seen and not any(c["email"] == e.lower() for c in out):
            kind = "generic_mailbox" if GENERIC_BOX.match(e.split("@")[0]) else "unattributed_address"
            out.append({"name": None, "employer": job.get("company"), "role": None, "email": e.lower(), "email_source": source, "source": source, "source_url": source_url,
                        "source_verified_at": now, "relationship": kind, "job_ids": [job.get("id")], "rejected": []})
            seen.add(e.lower())
    return out


def from_correspondence(messages: list[dict], job: dict, now: datetime | None = None) -> list[dict]:
    """People at the employer who already wrote to the applicant about this application. They wrote from that address, so it is real; automated senders are skipped."""
    now_s = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    domains, out = employer_domains(job), []
    co = _norm(job.get("company"))
    for m in messages:
        mm = re.match(r"\s*\"?([^<\"]*?)\"?\s*<([^>]+)>", str(m.get("from") or ""))
        name, email = (mm.group(1).strip(), mm.group(2).strip().lower()) if mm else ("", str(m.get("from") or "").strip().lower())
        ok, _ = _email_ok(email, domains) if domains else (email.rsplit("@", 1)[-1] not in FREE_MAIL and not NOREPLY.match(email.split("@")[0]), "")
        if not ok or (not domains and co.split(" ")[0] not in _norm(email.rsplit("@", 1)[-1])):
            continue
        out.append({"name": name or None, "employer": job.get("company"), "role": None, "email": email, "email_source": "correspondence", "source": "correspondence", "source_url": None,
                    "source_verified_at": str(m.get("date") or now_s), "relationship": "previous_correspondence", "job_ids": [job.get("id")], "rejected": []})
    return out


class DirectoryProvider:
    """Interface for an authorized directory API (Hunter, Apollo or similar) the owner connects with their own key. `lookup` returns records
    {name, role, email, verification: 'valid'|'accept_all'|'unknown'|'invalid', source_url}. No provider is connected by default."""
    def lookup(self, company: str, domain: str, department: str | None = None) -> list[dict]:
        return []


def from_directory(provider: DirectoryProvider, job: dict, now: datetime | None = None) -> list[dict]:
    now_s = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    out = []
    for dom in sorted(employer_domains(job)):
        for r in provider.lookup(job.get("company", ""), dom, job.get("track")):
            if r.get("verification") == "invalid" or not r.get("email"):
                continue
            ok, why = _email_ok(r["email"], {dom})
            if ok:
                out.append({"name": r.get("name"), "employer": job.get("company"), "role": r.get("role"), "email": r["email"].lower(), "email_source": "directory_api", "source": "directory_api",
                            "source_url": r.get("source_url"), "source_verified_at": now_s, "directory_verification": r.get("verification", "unknown"), "relationship": "company_recruiter",
                            "job_ids": [job.get("id")], "rejected": []})
    return out


# --- verification and relevance ------------------------------------------------------------------------------------------------------------------------
def verify(c: dict, job: dict, now: datetime | None = None) -> dict:
    """Confidence and an explainable relevance score (0 to 100). 'verified' means a source PUBLISHED this person's business address on a domain known for the employer, recently. A name and
    role without an address is 'likely'. Anything else is 'unverified'. Inference is never labelled verified."""
    now = now or datetime.now(timezone.utc)
    pts, why, flags = 0, [], []
    published = c.get("email_source") in ("job_posting", "careers_page", "team_page", "correspondence") or (c.get("email_source") == "directory_api" and c.get("directory_verification") == "valid")
    domains = employer_domains(job)
    dom_ok = bool(c.get("email")) and (not domains or any(c["email"].rsplit("@", 1)[-1] == d or c["email"].rsplit("@", 1)[-1].endswith("." + d) for d in domains))
    got = None
    try:
        got = datetime.fromisoformat(str(c.get("source_verified_at")).replace("Z", "+00:00"))
        got = got if got.tzinfo else got.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    stale = got is None or now - got > timedelta(days=STALE_DAYS)
    if c.get("relationship") == "listed_on_posting":
        pts += 50; why.append("named on this job's posting (+50)")
    elif c.get("relationship") == "previous_correspondence":
        pts += 40; why.append("wrote to the applicant about this application (+40)")
    elif c.get("relationship") == "company_recruiter":
        pts += 20; why.append("a recruiter at the company, not tied to this job (+20)")
    elif c.get("relationship") in ("generic_mailbox", "unattributed_address"):
        pts += 5; why.append("a published mailbox, not a named person (+5)")
    if c.get("role") and RECRUITER_ROLE.search(c["role"]):
        pts += 20; why.append("the role is a recruiting or talent role (+20)")
    if c.get("role") and job.get("track") and _norm(job["track"]) in _norm(c["role"]):
        pts += 10; why.append("the role matches the job's area (+10)")
    if c.get("email") and published and dom_ok:
        pts += 15; why.append("a business address published by the source, on the employer's domain (+15)")
    if c.get("relationship") == "generic_mailbox":
        pts -= 20; flags.append("generic mailbox")
    if stale:
        pts -= 30; flags.append(f"source older than {STALE_DAYS} days or undated")
    if c.get("conflicts"):
        pts -= 25; flags.append("conflicting records")
    if c.get("email") and not dom_ok:
        pts -= 30; flags.append("address domain not confirmed for this employer")
    verified = bool(c.get("email") and published and dom_ok and not stale and not c.get("conflicts") and c.get("relationship") != "generic_mailbox" and c.get("name"))
    likely = bool(not verified and c.get("name") and c.get("role") and RECRUITER_ROLE.search(c["role"] or "") and c.get("relationship") in ("listed_on_posting", "company_recruiter") and not stale)
    return {"confidence": "verified" if verified else "likely" if likely else "unverified", "relevance": max(0, min(100, pts)), "relevance_explained": why, "flags": flags, "stale": stale,
            "company_identity_confirmed": bool(dom_ok or c.get("relationship") == "listed_on_posting")}


# --- registry, duplicates, conflicts -------------------------------------------------------------------------------------------------------------------
def contacts(store) -> dict:
    return store.get_setting(CONTACTS, {}) or {}


def add_contact(store, c: dict, job: dict, now: datetime | None = None) -> dict:
    """Store a contact, merging with an existing record for the same address (or the same name at the same employer). Differing details are recorded as conflicts, never overwritten."""
    book = dict(contacts(store))
    cid = contact_id(c)
    same_name = next((k for k, v in book.items() if v.get("name") and c.get("name") and _norm(v["name"]) == _norm(c["name"]) and _norm(v.get("employer")) == _norm(c.get("employer"))), None)
    cid = same_name or cid
    old = book.get(cid)
    rec = {**c, "id": cid, "status": "candidate", "created_at": now_iso(), "conflicts": [], "sources": [{"source": c["source"], "url": c.get("source_url"), "at": c.get("source_verified_at")}]}
    if old:
        merged = dict(old)
        merged["job_ids"] = sorted(set((old.get("job_ids") or []) + (c.get("job_ids") or [])) - {None})
        merged["sources"] = (old.get("sources") or []) + rec["sources"]
        conf = list(old.get("conflicts") or [])
        for field in ("email", "role"):
            if c.get(field) and old.get(field) and _norm(str(c[field])) != _norm(str(old[field])):
                conf.append({"field": field, "recorded": old[field], "new": c[field], "at": now_iso()})
        if c.get("email") and not old.get("email"):
            merged.update(email=c["email"], email_source=c["email_source"])
        if c.get("role") and not old.get("role"):
            merged["role"] = c["role"]
        merged["conflicts"] = conf
        merged["duplicate_seen"] = int(old.get("duplicate_seen", 0)) + 1
        rec = merged
    rec.update({k: v for k, v in verify(rec, job, now).items()})
    book[cid] = rec
    store.set_setting(CONTACTS, book)
    return rec


def discover(store, job: dict, *, posting_text: str = "", page_text: str = "", page_url: str = "", correspondence: list[dict] | None = None,
             provider: DirectoryProvider | None = None, now: datetime | None = None) -> list[dict]:
    """Collect contacts for one job from the sources given and register them. Returns the registered records, most relevant first."""
    found = []
    if posting_text:
        found += extract_from_text(posting_text, source="job_posting", source_url=job.get("url") or "", job=job, now=now)
    if page_text:
        found += extract_from_text(page_text, source="careers_page", source_url=page_url, job=job, now=now)
    if correspondence:
        found += from_correspondence(correspondence, job, now)
    if provider is not None:
        found += from_directory(provider, job, now)
    recs = [add_contact(store, c, job, now) for c in found]
    store.add_event(job.get("id"), "recruiter_discovery", found=len(recs), verified=sum(1 for r in recs if r["confidence"] == "verified"))
    return sorted(recs, key=lambda r: -r["relevance"])


# --- outreach drafts (never sent from here) -------------------------------------------------------------------------------------------------------------
def outreach(store) -> dict:
    return store.get_setting(OUTREACH, {}) or {}


def _verified_claims(job: dict, facts: dict | None) -> tuple[list[dict], dict | None]:
    """The only claims a draft may make: the applicant's verified standing and ONE project from the approved bank, chosen by overlap with the job's own words. Each claim carries its source."""
    claims = []
    f = facts or {}
    if f.get("standing"):
        claims.append({"text": f["standing"], "source": f.get("standing_source", "owner profile")})
    proj = None
    try:
        from . import bank
        words = set(re.findall(r"[a-z0-9+#.]{3,}", " ".join(str(job.get(k) or "") for k in ("title", "description")).lower()))
        best, score = None, 0
        for key, p in bank.PROJECTS.items():
            kws = {w for b in p.get("bullets", []) for w in str(b[1]).lower().split()} if p.get("bullets") else set()
            s = len(words & kws)
            if s > score:
                best, score = (key, p, sorted(words & kws)[:3]), s
        if best:
            key, p, overlap = best
            first = p["bullets"][0][0] if p.get("bullets") else ""
            proj = {"key": key, "title": p.get("title"), "bullet": first, "overlap": overlap}
            claims.append({"text": f"{p.get('title')}: {first}", "source": f"bank.PROJECTS[{key!r}]"})
    except Exception:  # noqa: BLE001 - no bank available: the draft simply carries no project claim
        pass
    return claims, proj


def draft(store, contact_id_: str, job: dict, facts: dict | None = None, now: datetime | None = None) -> dict:
    """Prepare (not send) an outreach draft. Refuses contacts that are unverified with no address, stale or conflicting ones, repeats beyond the limit, and contacts who declined."""
    c = contacts(store).get(contact_id_)
    if c is None:
        raise KeyError(contact_id_)
    if c.get("status") in ("rejected", "declined"):
        raise ValueError("this contact was rejected or asked not to be contacted")
    if c["confidence"] == "unverified" or c.get("stale") or c.get("conflicts"):
        raise ValueError("this contact is unverified, stale or has conflicting records: it is not recommended for outreach until the owner checks it")
    if not c.get("email"):
        raise ValueError("no published business address: find the person through the posting or their public profile yourself; none is guessed")
    jid = job.get("id")
    prior = [o for o in outreach(store).values() if o["contact_id"] == contact_id_ and o["job_id"] == jid and o["status"] != "rejected"]
    now = now or datetime.now(timezone.utc)
    follow_up = False
    if prior:
        last = max(prior, key=lambda o: o["created_at"])
        if last["status"] == "replied":
            raise ValueError("this contact already replied: no further message is drafted")
        if last["status"] in ("drafted", "approved"):
            raise ValueError("a draft for this contact and job is already waiting for the owner")
        sent = last.get("sent_at")
        if len(prior) >= MAX_MESSAGES_PER_CONTACT_JOB or not sent or now - datetime.fromisoformat(sent) < timedelta(days=FOLLOW_UP_AFTER_DAYS):
            raise ValueError(f"no second message yet: at most {MAX_MESSAGES_PER_CONTACT_JOB} per contact and job, a follow-up only {FOLLOW_UP_AFTER_DAYS}+ days after the first was sent")
        follow_up = True
    claims, proj = _verified_claims(job, facts)
    first = (c["name"] or "").split(" ")[0] or "there"
    ref = job.get("req_id") or job.get("job_id") or jid
    lines = [f"Hi {first},", "",
             (f"I'm following up on my application for the {job['title']} role at {job.get('company')} (reference {ref})." if follow_up else f"I'm writing about the {job['title']} role at {job.get('company')} (reference {ref}).")]
    if claims and claims[0]["source"] != (claims[1]["source"] if len(claims) > 1 else None) and (facts or {}).get("standing"):
        lines.append(f"I am {facts['standing']}.")
    if proj:
        lines.append(f"One project relevant to the role: {proj['title']}. {proj['bullet']}" + (f" (It touches {', '.join(proj['overlap'])}, which the posting mentions.)" if proj["overlap"] else ""))
    lines += ["", "I would be glad to share my resume or answer any question. Thank you for your time.", "", (facts or {}).get("signature", "")]
    subject = f"{job['title']} ({ref}): {'follow-up' if follow_up else 'application interest'}"
    o = {"id": "o" + hashlib.sha1(f"{contact_id_}|{jid}|{len(prior)}".encode()).hexdigest()[:10], "contact_id": contact_id_, "job_id": jid, "channel": "email", "to": c["email"], "subject": subject,
         "body": "\n".join(lines).strip(), "claims": claims, "follow_up": follow_up, "status": "drafted", "created_at": now.isoformat(timespec="seconds"), "history": [{"at": now_iso(), "status": "drafted"}],
         "approved_by": None, "sent_at": None, "replied_at": None, "note": "A draft for the owner. Nothing is sent by JobAI."}
    book = dict(outreach(store))
    book[o["id"]] = o
    store.set_setting(OUTREACH, book)
    store.add_event(jid, "recruiter_draft", outreach=o["id"], contact=contact_id_, follow_up=follow_up)
    return o


def _set(store, oid: str, by: str, status: str, **fields) -> dict:
    if by not in HUMANS:
        raise PermissionError("only the owner can approve, send-record or answer an outreach draft")
    book = dict(outreach(store))
    o = book[oid]
    o = {**o, **fields, "status": status, "history": o["history"] + [{"at": now_iso(), "status": status, "by": by}]}
    book[oid] = o
    store.set_setting(OUTREACH, book)
    store.add_event(o["job_id"], f"recruiter_outreach_{status}", outreach=oid, by=by)
    return o


def approve(store, oid: str, by: str, edited_body: str | None = None) -> dict:
    o = outreach(store)[oid]
    if o["status"] != "drafted":
        raise ValueError(f"the draft is {o['status']}")
    return _set(store, oid, by, "approved", approved_by=by, **({"body": edited_body, "edited_by_owner": True} if edited_body else {}))


def reject(store, oid: str, by: str) -> dict:
    return _set(store, oid, by, "rejected")


def mark_sent(store, oid: str, by: str, when: str | None = None) -> dict:
    """The OWNER says they sent it themselves (from their own mail or LinkedIn). JobAI never sends."""
    if outreach(store)[oid]["status"] != "approved":
        raise ValueError("only an approved draft can be recorded as sent")
    return _set(store, oid, by, "sent_by_owner", sent_at=when or now_iso())


def record_reply(store, oid: str, by: str, kind: str = "reply", when: str | None = None) -> dict:
    if kind not in ("reply", "declined", "interview"):
        raise ValueError("kind must be reply, declined or interview")
    if outreach(store)[oid]["status"] not in ("sent_by_owner", "replied"):
        raise ValueError("a reply can only be recorded for a message the owner sent")
    o = _set(store, oid, by, "replied", replied_at=when or now_iso(), reply_kind=kind)
    if kind == "declined":
        book = dict(contacts(store))
        if o["contact_id"] in book:
            book[o["contact_id"]] = {**book[o["contact_id"]], "status": "declined"}
            store.set_setting(CONTACTS, book)
    return o


def analytics(store) -> dict:
    """Counts and associations. A reply or interview after outreach is reported as an association; nothing here says the outreach caused it."""
    cs, os_ = contacts(store), outreach(store)
    jobs = {j["id"]: j for j in store.list_jobs()}
    sent = [o for o in os_.values() if o["status"] in ("sent_by_owner", "replied")]
    replied = [o for o in os_.values() if o["status"] == "replied"]
    interviewed = [o for o in sent if (jobs.get(o["job_id"]) or {}).get("status") in INTERVIEW_STATUSES]
    return {"relevant_contacts": sum(1 for c in cs.values() if c.get("relevance", 0) >= 50), "verified_business_emails": sum(1 for c in cs.values() if c.get("confidence") == "verified" and c.get("email")),
            "contacts_total": len(cs), "drafts_prepared": len(os_), "drafts_approved": sum(1 for o in os_.values() if o["status"] in ("approved", "sent_by_owner", "replied")),
            "messages_sent_by_owner": len(sent), "recruiter_responses": len(replied), "interviews_after_outreach": len(interviewed),
            "association_only": True, "note": "A response or interview after a message is an association. Nothing here shows the message caused it."}
