"""Resume Agent, Phase 7: the gate between "a resume was built" and "an application may carry it".

`verify(job, result, cfg)` re-checks the FINISHED PDF, not only the source it was built from:

  claims         every word and number in the PDF is one the approved bank, the template or a recognised spelling already has, so an invented employer,
                 technology, internship, certification or metric cannot ride in through any path (the source check in resume_check stops the build; this
                 proves the file)
  applicant      the PDF names the applicant and carries their email, and no other email address
  job            the resume was tailored to THIS job: same id, same posting text (a posting that changed since is stale), same track
  file           the file on disk is the file that was built (its hash), and it is one readable page
  attached       when the form recorded which file it uploaded, that is the same file
  ats_parse      an independent second reading (resume_parse_check) recovers the name, contact, headings and every bullet, with no tiny or hidden
                 text; layout heuristics (columns) are reported separately as the non-critical ats_parse_warnings

Every check returns an entry; a failed critical one means the application must not proceed. Reads files and runs pdftotext only: no network, no store."""
from __future__ import annotations

import hashlib
import re
import subprocess
from functools import lru_cache
from pathlib import Path

from . import bank, evidence_map
from .filters import MY_SKILLS
from .resume import APPLICANT_NAME, HEADINGS, TEMPLATE, detect_track, sha256_file

FORBIDDEN = {"intern", "internship", "interned", "certified", "certification", "certificate", "patent", "patented", "published", "publication", "award", "awarded"}
WORD = re.compile(r"[a-z0-9][a-z0-9+#./'%-]*", re.I)


def _norm_words(text: str) -> list[str]:
    return [w.lower().strip(".,;:'/-") for w in WORD.findall(text.replace("\u2013", " ").replace("\u2014", " "))]


@lru_cache(maxsize=1)
def vocabulary() -> frozenset[str]:
    """Every word the approved material can legitimately print: the bank, the template, the alias spellings and the section headings."""
    parts = [TEMPLATE.read_text(encoding="utf-8"), "Also familiar with", " ".join(HEADINGS)]
    parts += list(bank.SUMMARIES.values())
    for name, items in bank.SKILL_GROUPS:
        parts += [name, *items]
    for k, al in bank.ALIASES.items():
        parts += [k, *al]
    for p in bank.PROJECTS.values():
        parts += [p["title"], p.get("title_ai", ""), p["date"], *(v for b, _ in p["bullets"] for v in evidence_map.variants(b))]
    for e in bank.EXPERIENCE:
        parts += [e["org"], e["dates"], e["role"], *e["bullets"]]
    parts += [x for pair in evidence_map.SPELLINGS for x in pair]
    parts += sorted(MY_SKILLS)                                         # the "Also familiar with" line may print their own skill list
    return frozenset(w for t in parts for w in _norm_words(re.sub(r"\\[a-zA-Z]+\*?|[{}\\]", " ", t)))


def pdf_text(pdf: str | Path) -> str:
    """The PDF's text, or "" when pdftotext is missing (poppler is optional, e.g. on Windows): the checks then fail closed instead of crashing."""
    try:
        return subprocess.run(["pdftotext", "-layout", str(pdf), "-"], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
    except OSError:
        return ""


def _pages(pdf: str | Path) -> int:
    """Page count, or 0 (fails the page check) when pdfinfo is missing."""
    try:
        out = subprocess.run(["pdfinfo", str(pdf)], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
    except OSError:
        return 0
    m = re.search(r"Pages:\s+(\d+)", out)
    return int(m.group(1)) if m else 0


def _check(name: str, ok: bool, detail: str, critical: bool = True) -> dict:
    return {"name": name, "ok": bool(ok), "critical": critical, "detail": detail}


def verify(job: dict, result: dict, cfg=None, uploaded: dict | None = None) -> list[dict]:
    """`result` is what resume.tailor returned; `uploaded` the form's own record of the file it attached ({'file_sha256', 'file_name'}), when known."""
    out: list[dict] = []
    pdf = Path(str((result or {}).get("pdf") or ""))
    ver = (result or {}).get("version") or {}
    if not pdf.is_file() or pdf.stat().st_size == 0:
        return [_check("file", False, "the resume PDF does not exist or is empty")]
    text = pdf_text(pdf)

    email = (getattr(cfg, "applicant_email", "") or "").lower()
    own = set(_norm_words(email))                                    # the applicant's own email comes from configuration, not from the bank
    joined, kept = re.sub(r"-[ \t]*\n\s*", "", text), re.sub(r"-[ \t]*\n\s*", "-", text)         # a line-end hyphen may be a split word or a real hyphen: it is unknown only if both readings are
    miss = lambda t: {w for w in _norm_words(t) if w not in vocabulary() and w not in own}              # noqa: E731
    unknown = sorted(miss(joined) & miss(kept))
    banned = sorted(FORBIDDEN & set(_norm_words(text)) - vocabulary())
    out.append(_check("claims", not unknown and not banned, "every word and number in the PDF comes from the approved bank or template" if not (unknown or banned)
                      else f"the PDF contains wording the approved material does not: {', '.join((banned + unknown)[:8])}"))

    emails = set(re.findall(r"[\w.+-]+@[\w-]+\.[\w.-]+", text.lower()))
    name_ok = APPLICANT_NAME.lower() in text.lower()
    mail_ok = bool(email) and email in emails                     # no configured applicant email: no PDF passes (fails closed)
    out.append(_check("applicant", name_ok and mail_ok and len(emails) <= 1,
                      "the PDF names the applicant and carries only their email" if name_ok and mail_ok and len(emails) <= 1
                      else f"applicant check failed (name present: {name_ok}, their email present: {mail_ok}, other addresses: {sorted(emails - {email})[:2]})"))

    jd_text = f"{job.get('title', '')}\n{job.get('description', '')}"
    sha = hashlib.sha256(jd_text.encode()).hexdigest()[:12]
    bound = (ver.get("job_id") in (None, "", job.get("id"))) and bool(ver.get("jd_sha")) and ver.get("jd_sha") == sha and ver.get("track") == detect_track(job.get("title", ""), job.get("description", ""))
    why = []
    if ver.get("job_id") not in (None, "", job.get("id")):
        why.append("made for a different job id")
    if ver.get("jd_sha") != sha:
        why.append("the posting text changed since it was tailored (or has no stamp)")
    if ver.get("track") != detect_track(job.get("title", ""), job.get("description", "")):
        why.append("its track no longer matches the posting")
    out.append(_check("job", bound, "tailored to this job and this posting text" if bound else "; ".join(why) or "not bound to this job"))

    built = ver.get("pdf_sha256")
    same = bool(built) and built == sha256_file(pdf)
    pages = _pages(pdf)
    out.append(_check("file", same and pages == 1 and len(re.sub(r"\s+", "", text)) >= 1200,
                      "the file is the one that was built: one page of readable text" if same and pages == 1
                      else f"file check failed (unchanged since the build: {same}, pages: {pages}, text length: {len(text.strip())})"))

    if uploaded and uploaded.get("file_sha256"):
        match = uploaded["file_sha256"] == sha256_file(pdf)
        out.append(_check("attached", match, "the file the form uploaded is this resume" if match
                          else f"the form uploaded a different file ({uploaded.get('file_name', 'unknown')}) than the tailored resume"))
    else:
        out.append(_check("attached", True, "the form did not record the uploaded file's hash (older run); the upload itself is checked separately", critical=False))

    # an independent second reading of the same file: can a plain parser recover name, contact, headings and every bullet?
    # critical readability failures block the attachment (ats_parse); layout heuristics are reported only (ats_parse_warnings)
    from . import resume_parse_check
    edits = (result or {}).get("edits") or {}
    bullets = [b for p in edits.get("projects", []) for b in p.get("bullets", [])] + [b for e in bank.EXPERIENCE for b in e["bullets"]] if edits else None
    try:
        parsed = resume_parse_check.check(pdf, name=APPLICANT_NAME, headings=HEADINGS, bullets=bullets)
    except Exception as e:  # noqa: BLE001 - a PDF the second reader cannot handle is not attached
        parsed = [{"name": "text layer", "ok": False, "critical": True, "detail": f"the readability check could not run ({type(e).__name__})"}]
    hard = [c for c in parsed if not c["ok"] and c.get("critical", True)]
    soft = [c for c in parsed if not c["ok"] and not c.get("critical", True)]
    why = lambda cs: "; ".join(f"{c['name']}: {c['detail']}" for c in cs)[:300]          # noqa: E731
    out.append(_check("ats_parse", not hard, "an independent parser reads the name, contact, headings and every bullet; no tiny or hidden text" if not hard
                      else "the PDF is not reliably readable: " + why(hard)))
    out.append(_check("ats_parse_warnings", not soft, "no layout warnings (one column)" if not soft else why(soft), critical=False))
    return out


def failed(checks: list[dict]) -> list[dict]:
    return [c for c in checks if not c["ok"] and c["critical"]]
