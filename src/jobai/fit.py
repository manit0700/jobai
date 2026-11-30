"""Fit council: four reviewer roles read the tailored resume against the job, score it,
argue in a short transcript, and vote apply or skip BEFORE anything is submitted.
Deterministic and free. Any hard veto skips the job."""
from __future__ import annotations

import re

from . import profile as _profile
from .filters import MY_SKILLS, OTHER_SKILLS, _present

_ALL = MY_SKILLS | OTHER_SKILLS
REQ_HDR = re.compile(r"(minimum|basic|required|key|must[- ]have) (qualifications|requirements|skills)|requirements|what you('ll)? (need|bring)|"
                     r"who you are|you (have|are)\b|qualifications", re.I)
PREF_HDR = re.compile(r"preferred|nice to have|bonus|a plus|\bplus\b|ideal|extra credit", re.I)
HARD_LINE = re.compile(r"\b(required|must|proficien\w*|strong (knowledge|experience|background)|experience (with|in)|"
                       r"hands-on|expertise)\b", re.I)
WEIGHTS = {"ats": 0.25, "recruiter": 0.20, "manager": 0.40, "visa": 0.15}


def split_requirements(jd: str) -> tuple[set[str], set[str]]:
    """Return (must_have_skills, nice_to_have_skills) from the JD's own structure."""
    must: set[str] = set(); nice: set[str] = set(); mode = None
    for raw in jd.splitlines():
        line = raw.strip()
        if not line:
            continue
        if len(line) < 80 and PREF_HDR.search(line):
            mode = "pref"; continue
        if len(line) < 80 and REQ_HDR.search(line):
            mode = "req"; continue
        skills = {s for s in _ALL if _present(s, line)}
        if not skills:
            continue
        if PREF_HDR.search(line):
            nice |= skills
        elif mode == "req" or HARD_LINE.search(line):
            must |= skills
        elif mode == "pref":
            nice |= skills
    return must - nice, nice


def _vote(score: int, veto: bool) -> str:
    return "skip" if veto else ("apply" if score >= 60 else "concern")


def review(job: dict, report: dict, min_fit: int = 65) -> dict:
    title, desc = job.get("title", ""), job.get("description", "") or ""
    jd = f"{title}\n{desc}"
    agents, vetoes = [], []

    # 1) ATS reviewer: does the resume parse and carry the JD's keywords?
    ats_score = int(report.get("coverage", 0))
    notes = [f"keyword coverage {ats_score}%", "parses clean on one page" if report.get("ok") else "parse problems: " + "; ".join(report.get("problems", []))]
    if report.get("missing"):
        notes.append("JD terms not on the resume: " + ", ".join(report["missing"][:6]))
    veto = not report.get("ok", False)
    if veto:
        vetoes.append("ATS parse problems")
    agents.append({"role": "ATS reviewer", "score": ats_score, "vote": _vote(ats_score, veto), "notes": notes})

    # 2) Recruiter: entry-level fit, seniority, and what a recruiter screen sees
    rec, notes, veto = 100, [], False
    yrs = [int(m) for m in re.findall(r"\b(\d{1,2})\s*\+?\s*(?:years|yrs)\b[^.\n]{0,50}(?:experience|exp)", jd, re.I)]
    if yrs and max(yrs) >= 3:
        rec -= 60; veto = True; notes.append(f"asks {max(yrs)}+ years of experience")
    elif yrs and max(yrs) == 2:
        rec -= 20; notes.append("asks 2 years; they have projects and no internship")
    if re.search(r"\b(senior|staff|principal|lead|manager)\b", title, re.I):
        rec -= 60; veto = True; notes.append("senior title")
    if re.search(r"internship experience (is )?(required|needed)|prior (industry|professional) experience (is )?required", jd, re.I):
        rec -= 30; notes.append("wants prior professional experience")
    gy = _profile.answer_profile()["grad_year"]
    cls = f"|class of {re.escape(gy)}" if gy else ""
    if not re.search(r"new grad|entry[- ]level|early career|recent graduate|university|junior|associate|engineer i\b|0\s*[-–]\s*[12]\s*years" + cls, jd, re.I) \
            and job.get("source", "").endswith("board"):
        rec -= 15; notes.append("no explicit entry-level signal in the posting")
    if not notes:
        notes.append("level and title read as entry-level; projects stand in for internship experience")
    if veto:
        vetoes.append("not entry-level")
    agents.append({"role": "Recruiter", "score": max(0, rec), "vote": _vote(rec, veto), "notes": notes})

    # 3) Hiring manager: can they do the required work? Check must-haves against their real skills.
    must, nice = split_requirements(jd)
    have = sorted(must & MY_SKILLS); miss = sorted(must - MY_SKILLS)
    if must:
        ratio = len(have) / len(must)
        mgr = round(100 * ratio) - 8 * max(0, len(miss) - 1)
        notes = [f"required skills they have: {', '.join(have) or 'none'}"]
        if miss:
            notes.append("required skills they lack (not claimed): " + ", ".join(miss))
        veto = len(miss) >= 3 or (len(miss) >= 2 and ratio < 0.5)
    elif len(desc.strip()) < 200:        # no real job description (e.g. Workday): cannot judge skills, stay neutral
        mgr = 65
        notes = ["no job description available; judged on the title only, so this is not a skills verdict"]
        veto = False
    else:
        mgr = int(job.get("match", 60))
        notes = [f"no clear required-skills list; overall skill match {mgr}%"]
        veto = False
    if veto:
        vetoes.append("missing hard requirements: " + ", ".join(miss))
    proj = ", ".join(report.get("projects", [])) if report.get("projects") else ""
    if proj:
        notes.append(f"projects shown: {proj}")
    agents.append({"role": "Hiring manager", "score": max(0, min(100, mgr)), "vote": _vote(mgr, veto), "notes": notes})

    # 4) Visa and eligibility
    sp = job.get("sponsorship", "silent")
    if not _profile.eligibility_needs()["needs_sponsorship"]:          # the profile says no sponsorship is needed: the posting's policy is moot
        vs, veto, notes = 100, False, ["your profile says you do not need sponsorship"]
    else:
        vs, veto = {"explicit": 100, "silent": 70, "denied": 0}.get(sp, 70), sp == "denied"
        silent = _profile.current().bank_get("fit.silent_sponsorship_note") or "posting is silent on sponsorship"
        notes = {"explicit": ["posting says it sponsors"], "silent": [str(silent)],
                 "denied": ["posting rules out sponsorship"]}.get(sp, [])
    if veto:
        vetoes.append("sponsorship ruled out")
    agents.append({"role": "Visa and eligibility", "score": vs, "vote": _vote(vs, veto), "notes": notes})

    keys = ["ats", "recruiter", "manager", "visa"]
    total = round(sum(WEIGHTS[k] * a["score"] for k, a in zip(keys, agents)))
    verdict = "skip" if vetoes or total < min_fit else "apply"
    lines = [f"{a['role']} ({a['score']}): {'; '.join(a['notes'])}. Vote: {a['vote']}." for a in agents]
    reason = ("veto: " + "; ".join(vetoes)) if vetoes else (f"weighted fit {total} is below the bar of {min_fit}" if verdict == "skip" else f"weighted fit {total}")
    lines.append(f"Council verdict: {verdict.upper()} ({reason}).")
    return {"verdict": verdict, "total": total, "bar": min_fit, "vetoes": vetoes, "agents": agents, "transcript": lines,
            "gaps": miss, "has": have}
