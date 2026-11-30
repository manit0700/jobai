"""Is this posting real? Cheap, deterministic screens that run before any resume is built.

Catches scam wording, payment or off-platform requests, free-mail recruiters, body-shop and aggregator
"employers", link shorteners and form-only applications, plus pages that say the job is closed.
Anything doubtful is skipped with the reason shown on the dashboard."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

SCAM = re.compile(
    r"wire transfer|gift ?cards?|western union|money ?gram|cashier'?s check|"
    r"(pay|deposit|send)[^.\n]{0,30}(training|registration|processing|equipment|background check) fee|"
    r"purchase (your own )?(equipment|laptop|software)|crypto(currency)? (payment|wallet)|"
    r"\b(whatsapp|telegram|signal)\b[^.\n]{0,40}(interview|contact|apply|message|text)|"
    r"earn \$\s?\d{3,}[^.\n]{0,20}(per|a|/) ?(day|week|hour)|commission[- ]only|unlimited earning|"
    r"reship|package forwarding|check cashing|data entry clerk|work from home and earn", re.I)
FREEMAIL = re.compile(r"(send|email|submit|forward)[^.\n]{0,60}(resume|cv|application)[^.\n]{0,60}[\w.+-]+@"
                      r"(gmail|yahoo|outlook|hotmail|aol|proton(mail)?)\.", re.I)
SPAM_TITLE = re.compile(r"urgent(ly)?\s+(hiring|need)|hiring immediately|immediate joiners?|work from home|data entry|\bcorp[- ]to[- ]corp\b|\bc2c\b|"
                        r"w2 only|1099|contract to hire", re.I)
BAD_COMPANIES = {"synergisticit", "revature", "lensa", "jobot", "jooble", "talentify", "jobgether", "crossing hurdles",
                 "hirebus", "jobs via dice", "dice", "ziprecruiter", "learn4good", "adzuna", "recruit.net"}
BAD_HOSTS = ("bit.ly", "tinyurl.com", "t.co", "goo.gl", "is.gd", "cutt.ly", "rb.gy", "forms.gle", "docs.google.com",
             "typeform.com", "airtable.com", "jotform.com", "wa.me", "t.me")
CLOSED_RX = re.compile(
    r"no longer (accepting|available|open|active)|position (has been|is|was) (filled|closed)|"
    r"(job|posting|listing|requisition) (is )?(no longer|not found|has (expired|been (closed|removed|filled)))|"
    r"(posting|job|position|role) (has )?(expired|closed)|this (job|position|role) (has been|is|was) (closed|filled|removed)|"
    r"page (not found|you.re looking for)|we couldn.t find (that|this) (job|page)|job (is )?unavailable", re.I)


@dataclass
class Legit:
    ok: bool = True
    reasons: list[str] = field(default_factory=list)


def check_legit(company: str, title: str, url: str, description: str = "") -> Legit:
    out = Legit()
    def bad(why: str) -> None:
        out.ok = False
        out.reasons.append("not legit: " + why)
    host = (urlparse(url).hostname or "").lower()
    if not url.startswith("https://") or "." not in host or re.fullmatch(r"[\d.]+", host):
        bad("application link is not a normal https site")
    if any(host == h or host.endswith("." + h) for h in BAD_HOSTS):
        bad(f"application goes through {host}, not a real applicant system")
    if (company or "").strip().lower() in BAD_COMPANIES:
        bad(f"{company} is a job-board or body shop, not the hiring employer")
    if SPAM_TITLE.search(title or ""):
        bad("spam-style title")
    if m := SCAM.search(description or ""):
        bad(f"scam wording ({m.group(0)[:40]!r})")
    if FREEMAIL.search(description or ""):
        bad("asks to send the resume to a free-mail address")
    return out


def is_closed(text: str) -> bool:
    return bool(CLOSED_RX.search((text or "")[:2500]))
