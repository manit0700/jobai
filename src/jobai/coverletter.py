"""One-page cover letter PDF per application, written from the verified facts only.

Gemini drafts it and a second agent reviews it (same guardrails as every other answer); when the model is
unavailable or rejected, a plain template built from the tailored resume's own projects is used instead.
The letter never mentions visa status and never names a skill the applicant does not have."""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import llm, profile as _profile
from .config import Config
from .llm_assist import FACTS, SYSTEM, _mentions_unlisted_skill, _review
from .resume import _nice_copy, compile_tex, esc, file_title

# One concrete, true sentence per project (bank.yml messages.cover_letter_project_lines).
PROJECT_LINES = dict(_profile.current().bank_get("messages.cover_letter_project_lines") or {})
DEFAULT_PROJECTS = [k for k in (_profile.current().bank_get("messages.cover_letter_default_projects") or list(PROJECT_LINES)[:2]) if k in PROJECT_LINES]


def _name() -> str:
    return _profile.signature()["name"] or ""


def _project_sentence(edits: dict) -> str:
    names = [str(p.get("name", p) if isinstance(p, dict) else p).lower() for p in (edits or {}).get("projects", [])]
    picked = [line for key, line in PROJECT_LINES.items() if any(key in n for n in names)][:2]
    if not picked:
        picked = [PROJECT_LINES[k] for k in DEFAULT_PROJECTS]
    if not picked:
        return ""
    return picked[0] + (f". I also built {picked[1]}" if len(picked) > 1 else "")


def fallback_text(job: dict, edits: dict) -> str:
    title, company = job.get("title", "this role"), job.get("company", "your company")
    me, proj = _profile.intro("cover_letter"), _project_sentence(edits)
    return (
        f"Dear Hiring Team,\n\n"
        f"I am writing to apply for the {title} position at {company}. " + (f"I am {me} and I" if me else "I") +
        " am looking for an entry-level software engineering role where I can build and ship real products.\n\n"
        + (f"The work I am proudest of is {proj}. These projects taught me to take a system from idea to deployment, "
           f"to test it, and to keep it maintainable, which is the kind of engineering the {title} role describes.\n\n" if proj else "")
        + f"Thank you for your time and consideration. I would welcome the chance to talk about how I can contribute to {company}.\n\n"
        f"Sincerely,\n{_name()}").rstrip()


def draft(store, cfg: Config, job: dict, edits: dict) -> str:
    prompt = (f"Job: {job.get('title', '')} at {job.get('company', '')}.\nJob description (may be partial):\n{(job.get('description') or '')[:1800]}\n\n"
              f"Verified facts about the applicant:\n{FACTS}\n\n"
              f"The tailored resume leads with these projects: {_project_sentence(edits)}.\n\n"
              "Write a cover letter of 170 to 230 words in three short paragraphs: why this role fits the applicant's real projects, one concrete project "
              f"result with a number from the facts, and a close. Start with 'Dear Hiring Team,' and end with 'Sincerely,' then '{_name()}' on its own line. "
              "Do not mention visa, sponsorship or work authorization. Do not claim anything about the company beyond what the posting says. "
              'Reply as JSON {"answer": the full letter text, "confidence": 0 to 1}.')
    r = llm.try_json(store, cfg, prompt, SYSTEM, max_tokens=900)
    try:
        text = str((r or {}).get("answer") or "").strip()
        ok = r and float(r.get("confidence", 0)) >= 0.6
    except (TypeError, ValueError):
        ok = False
    if not ok or not (120 <= len(text.split()) <= 300) or _mentions_unlisted_skill(text) or re.search(r"visa|sponsor|work authori", text, re.I):
        return fallback_text(job, edits)
    reviewed = _review(store, cfg, job, "Cover letter", text, prompt)
    if reviewed and 100 <= len(reviewed.split()) <= 300 and not re.search(r"visa|sponsor|work authori", reviewed, re.I):
        text = reviewed
    if not text.lower().startswith("dear"):
        text = "Dear Hiring Team,\n\n" + text
    if _name() and _name() not in text[-60:]:
        text = text.rstrip() + f"\n\nSincerely,\n{_name()}"
    return text


def _header(cfg: Config) -> str:
    """Name line and contact line from profile.yml (location, phone, configured email, website, GitHub); missing items are left out."""
    p = _profile.answer_profile()
    bare = lambda u: re.sub(r"^https?://(www\.)?", "", u).rstrip("/")          # noqa: E731
    items = [esc(x) for x in (p["location"], p["phone"], cfg.applicant_email) if x]
    items += [r"\href{" + u + "}{" + esc(bare(u)) + "}" for u in (p["website"], p["github"]) if u]
    return r"{\Large\textbf{" + esc(_name()) + r"}}\\[2pt]" + "\n" + r" \textbar{} ".join(items)


def render_tex(cfg: Config, body: str) -> str:
    today = datetime.now(ZoneInfo("America/Chicago")).strftime("%B %d, %Y").replace(" 0", " ")
    paras = "\n\n".join(esc(p.strip()).replace("\n", "\\\\\n") for p in re.split(r"\n\s*\n", body.strip()) if p.strip())
    return (r"""\documentclass[11pt,letterpaper]{article}
\usepackage[margin=1in]{geometry}
\usepackage[T1]{fontenc}
\usepackage{lmodern}
\usepackage[hidelinks]{hyperref}
\pagestyle{empty}
\setlength{\parindent}{0pt}
\setlength{\parskip}{10pt}
\begin{document}
""" + _header(cfg) + r"""
\vspace{4pt}\hrule\vspace{14pt}

""" + esc(today) + "\n\n" + paras + "\n\\end{document}\n")


def _pdf(cfg: Config, job: dict, body: str, workdir: Path | None = None) -> str:
    base = Path(workdir or cfg.data_dir) / "resumes" / job["id"]
    base.mkdir(parents=True, exist_ok=True)
    tex = base / "cover_letter.tex"
    tex.write_text(render_tex(cfg, body), encoding="utf-8")
    pdf = compile_tex(tex)
    return str(_nice_copy(pdf, f"{_name() + ' - ' if _name() else ''}{file_title(job.get('title', 'Role'), 70)} Cover Letter"))


def write(store, cfg: Config, job: dict, edits: dict, workdir: Path | None = None) -> str:
    """Build the cover letter PDF next to the resume. Returns its path. Not gated: the apply run uses write_if_allowed."""
    return _pdf(cfg, job, draft(store, cfg, job, edits), workdir)


def write_if_allowed(store, cfg: Config, job: dict, edits: dict, workdir: Path | None = None) -> tuple[str | None, str]:
    """(pdf path or None, reason). A generated letter (model draft or template) is built only when the owner's approved writing policy sets
    cover_letter to "auto", and is attached only when writing_policy.decide accepts its text. Otherwise nothing is drafted (no model call)."""
    from . import writing_policy
    pol = writing_policy.get(store)
    if not pol["approved"]:
        return None, "no writing policy approved by the owner"
    if pol["categories"].get("cover_letter") != "auto":
        return None, "the writing policy holds cover_letter"
    body = draft(store, cfg, job, edits)
    d = writing_policy.decide(store, "cover_letter", body, "Cover letter")
    if not d["use"]:
        return None, d["reason"]
    return _pdf(cfg, job, body, workdir), d["reason"]


_COVER = re.compile(r"cover", re.I)


def policy_hold(job: dict, res, code: str):
    """The applier never submits with a required upload empty (it holds MISSING_REQUIRED_ANSWER). When the empty one is the cover letter the
    writing policy withheld, the hold says so: code WRITING_POLICY with the policy's reason. Any other result is returned unchanged."""
    import dataclasses
    from .formdiag import MISSING_REQUIRED_ANSWER, WRITING_POLICY
    why = job.get("cover_withheld")
    waiting = list(getattr(res, "missing", None) or []) or list(getattr(res, "unanswered", None) or [])
    if not why or getattr(res, "outcome", "") != "held" or code != MISSING_REQUIRED_ANSWER or not any(_COVER.search(str(m)) for m in waiting):
        return res
    others = [m for m in waiting if not _COVER.search(str(m))]
    reason = f"writing_policy: a required cover letter was not attached ({why})" + (f"; also waiting for: {'; '.join(others[:3])}" if others else "")
    return dataclasses.replace(res, code=WRITING_POLICY, reason=reason[:300])
