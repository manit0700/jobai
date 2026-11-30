"""What counts as a reliable confirmation (Phase 9). One definition, used by every path that can mark a job Applied.

  page   the employer's own confirmation text appeared AND the application form is gone from the page. Text alone is not enough: a form
         that still shows its fields (or a banner on a failed submit) is not a confirmation.
  email  a real receipt (not a 'finish your application' reminder, a security code, a digest or a job alert) from the mail of THIS company,
         that arrived after the submit, and that names this job's title, or is the only application at that company.
  owner  the owner says they applied (dashboard, 'I completed it'): their word, recorded as manual.

A submit click alone is never a confirmation. A 'submitted' result with no evidence is treated as an uncertain submission."""
from __future__ import annotations

import re
from email.utils import getaddresses, parseaddr

from . import formdiag as fd
from .store import SUBMITTED_STATUSES, now_iso

# Mail that mentions an application without confirming one.
NOT_A_RECEIPT = re.compile(
    r"(finish|complete|continue|resume|submit|update) (your|the|this) application|application (is |was )?(incomplete|not (yet )?(submitted|complete))|"
    r"(haven.t|have not|didn.t|did not) (yet )?(submit|complete|finish)|unable to (submit|process)|problem with your application|action (is )?required|"
    r"\b(reminder|draft)\b|saved your application|recommended|job alerts?|jobs? (for you|you may like)|(verify|confirm) your (e-?mail|account)|"
    r"(security|verification) code|we noticed you|don.t miss|about to expire|expires? (soon|in)|newsletter|digest", re.I)

_STOP = {"the", "and", "for", "with", "engineer", "software", "developer", "junior", "senior", "associate", "entry", "level", "full", "time",
         "remote", "new", "grad", "early", "career", "i", "ii", "iii", "intern", "team", "role", "position"}


def _words(s: str) -> str:
    return " " + re.sub(r"[^a-z0-9]+", " ", str(s).lower()).strip() + " "


def title_tokens(title: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9+#]+", str(title).lower()) if len(w) > 2 and w not in _STOP}


def company_words(company: str) -> str:
    return _words(re.sub(r"\b(inc|llc|ltd|corp|corporation|co|company|technologies|labs)\b\.?", "", str(company), flags=re.I))


def _title_hits(job: dict, text: str) -> tuple[set[str], set[str]]:
    want = title_tokens(job.get("title") or "")
    return want, want & set(_words(text).split())


def title_strength(job: dict, text: str) -> str:
    """'title' when the text names this job's title (at least half its distinctive words), else 'company'."""
    want, got = _title_hits(job, text)
    return "title" if want and len(got) >= max(1, len(want) // 2) else "company"


def _title_fit(job: dict, text: str) -> tuple[float, int]:
    """How fully the text names this job's title: (share of its distinctive words named, how many), for choosing among titled candidates."""
    want, got = _title_hits(job, text)
    return (len(got) / len(want) if want else 0.0, len(got))


def names_employer(job: dict, sender: str, subject: str) -> bool:
    """True when the sender (name or address) or the subject names this job's company as whole words. A company-level receipt must: a company name
    that only appears somewhere in the body ("check the box", "a notion of") does not make the mail that employer's receipt."""
    key = company_words(job.get("company") or "")
    return len(key.strip()) >= 3 and key in _words(f"{sender} {subject}")


# Hiring systems that send mail on an employer's behalf from their own domain. Staffing agencies use some of them too, so mail from one counts as the
# employer's only when its sender or subject names the employer.
HIRING_SYSTEM_DOMAINS = ("greenhouse.io", "greenhouse-mail.io", "lever.co", "ashbyhq.com", "workable.com", "smartrecruiters.com", "myworkday.com",
                         "myworkdayjobs.com", "icims.com", "jobvite.com", "bamboohr.com", "rippling.com", "pinpointhq.com", "teamtailor.com",
                         "recruitee.com", "breezy.hr", "applytojob.com", "paylocity.com", "successfactors.com", "taleo.net", "oraclecloud.com",
                         "avature.net", "dayforcehcm.com")
# Job boards: anyone, recruiting agencies included, can message an applicant through them. Only their own receipt for an application ("your
# application was sent to <employer>") is linked; any other mail from them is a suggestion.
JOB_BOARD_DOMAINS = ("linkedin.com", "indeed.com", "indeedemail.com", "joinhandshake.com", "handshake.com")
_DOMAIN_AFFIXES = ("", "hq", "inc", "corp", "careers", "jobs", "team", "labs", "ai", "app", "mail", "recruiting", "talent", "hiring")
EMPLOYER, HIRING_SYSTEM, THIRD_PARTY = "employer", "hiring_system", "third_party"


def _domain_of(sender: str) -> str:
    return parseaddr(str(sender or ""))[1].rpartition("@")[2].strip().lower()


def _on(domain: str, roots: tuple[str, ...]) -> bool:
    return any(domain == r or domain.endswith("." + r) for r in roots)


def sender_link(job: dict, sender: str, subject: str, kind: str | None = None) -> str:
    """How strongly a mail's SENDER ties it to this job's employer:
      employer       the sender is the employer: its display name names the company, or its address is on the company's own domain
                     (a domain label equal to the company name, optionally with a common suffix: acme.com, mail.acme.com, acmehq.com, joinacme.com).
      hiring_system  a hiring system (Greenhouse, Lever, ...) sent it and its sender or subject names the company; or a job board's own receipt
                     for an application that names the company in its subject.
      third_party    anyone else, typically a recruiting agency or a job-board message that mentions the employer. Such mail never changes an
                     application by itself; it is offered to the owner as a suggested match.
    Only the From header and the subject are judged: a company named in the body is what an agency's mail looks like too."""
    key = company_words(job.get("company") or "").strip()
    if len(key) < 3:
        return THIRD_PARTY
    name = parseaddr(str(sender or ""))[0]
    domain = _domain_of(sender)
    if f" {key} " in _words(name):
        if not _on(domain, JOB_BOARD_DOMAINS):              # "Acme via LinkedIn" is still a job-board message
            return EMPLOYER
    compact = key.replace(" ", "")
    if len(compact) >= 3 and domain and not _on(domain, HIRING_SYSTEM_DOMAINS + JOB_BOARD_DOMAINS):
        labels = [re.sub(r"[^a-z0-9]", "", x) for x in domain.split(".")[:-1]]
        shapes = {compact + a for a in _DOMAIN_AFFIXES} | {p + compact for p in ("get", "join", "try", "work", "team")}
        if any(lab in shapes for lab in labels):
            return EMPLOYER
    if _on(domain, HIRING_SYSTEM_DOMAINS) and names_employer(job, sender, subject):
        return HIRING_SYSTEM
    if _on(domain, JOB_BOARD_DOMAINS) and kind == "received" and names_employer(job, "", subject):
        return HIRING_SYSTEM
    return THIRD_PARTY


def pick_job(jobs: list[dict], sender: str, subject: str, body: str) -> tuple[dict | None, str]:
    """Which job a mail is about: (job, 'title') when it names the title, (job, 'company') when the company has only one candidate application,
    (None, 'ambiguous') when several applications at the company fit and nothing tells them apart, (None, 'none') otherwise."""
    hay = _words(f"{sender} {subject} {body[:1500]}")
    cands = [j for j in jobs if len(company_words(j["company"]).strip()) >= 3 and company_words(j["company"]) in hay]
    if not cands:
        return None, "none"
    text = f"{subject} {body[:1500]}"
    titled = [j for j in cands if title_strength(j, text) == "title"]
    if titled:                  # the title named most fully wins ("Backend Engineer, Payments" over "Backend Engineer"), then the latest application
        return max(titled, key=lambda j: (_title_fit(j, text), j.get("applied_at") or "")), "title"
    if len(cands) == 1:
        return cands[0], "company"
    return None, "ambiguous"


def names_another_job(job: dict, others: list[dict], text: str) -> bool:
    """True when the mail names a DIFFERENT application of the same company better than this one (a receipt for another role)."""
    mine = title_tokens(job.get("title") or "")
    key = company_words(job.get("company", ""))
    for o in others:
        if o.get("id") == job.get("id") or company_words(o.get("company", "")) != key:
            continue
        theirs = title_tokens(o.get("title") or "") - mine
        got = theirs & set(_words(text).split())
        if theirs and len(got) >= max(1, len(theirs) // 2):
            return True
    return False


def addressed_to(to_header: str, applicant: str) -> bool:
    """True when the To header lists the applicant's address (exact address, any case). Mail to someone else is never this applicant's evidence."""
    want = str(applicant or "").strip().lower()
    return bool(want) and any(addr.strip().lower() == want for _, addr in getaddresses([str(to_header or "")]))


def page_evidence(phrase: str, url: str, form_gone: bool) -> dict | None:
    """Evidence from the confirmation page; None unless the form is gone."""
    if not form_gone or not phrase:
        return None
    return {"kind": "page", "phrase": phrase[:80], "url": fd.safe_url(url), "form_gone": True, "at": now_iso()}


def has_evidence(job: dict) -> bool:
    """Does an Applied job carry any recorded evidence? (new: confirmation; older: email date, post-submit check, owner's manual mark)
    An application on the owner's unresolved list (2026-11-23) has none until they resolve it, whatever its stored fields say."""
    from . import unresolved
    if unresolved.is_unresolved(job):
        return False
    return bool(job.get("confirmation") or job.get("confirmed_at") or job.get("mode") == "manual"
                or (job.get("qa_post") or {}).get("verified") in ("confirmed", "likely"))


def unverified_applied(store) -> list[dict]:
    """Read-only audit: jobs marked Applied by the system with no recorded evidence at all. Nothing is changed."""
    return [{"id": j["id"], "company": j.get("company"), "title": j.get("title"), "applied_at": j.get("applied_at")}
            for j in store.list_jobs() if j.get("status") in SUBMITTED_STATUSES and j.get("mode") != "manual" and not has_evidence(j)]
