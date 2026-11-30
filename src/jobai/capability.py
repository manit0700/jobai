"""Capability agent: what the applicant can do and what they cannot, applied to every job before a resume is built.

The summary lists (CAN_DO / CANNOT_DO) come from bank.yml. It reads the posting and answers three things: CAN (this is their field and their level), STRETCH
(their field, but the posting asks for several skills they have not used), CANNOT (wrong field, wrong degree,
wrong level, export-controlled, or a specialty they have not done). Deterministic and free; every reason is shown."""
from __future__ import annotations

import re

from .filters import MY_SKILLS, OTHER_SKILLS, _present, check_eligibility
from . import employment, profile as _profile
from .fit import split_requirements

# What the applicant can and cannot do, in the applicant's own words (bank.yml capability). Empty when the bank does not say.
CAN_DO = [tuple(x) for x in (_profile.current().bank_get("capability.can_do") or [])]
CANNOT_DO = [tuple(x) for x in (_profile.current().bank_get("capability.cannot_do") or [])]

SOFTWARE_WORDS = re.compile(r"\b(software|python|java(script)?|typescript|c\+\+|code|coding|programming|api|apis|backend|back-end|frontend|front-end|"
                            r"full[- ]?stack|cloud|database|sql|machine learning|\bml\b|\bai\b|llm|data (pipeline|engineer|science)|"
                            r"web|mobile|devops|kubernetes|docker|microservice|algorithm|developer)\b", re.I)
NON_CS_DEGREE = re.compile(r"\b(mechanical|electrical|aerospace|aeronautical|chemical|civil|biomedical|materials?|physics|industrial|nuclear|"
                           r"petroleum|environmental|electronic)\b", re.I)
CS_OK = re.compile(r"computer (science|engineering)|software engineering|information (technology|systems)|\bcs\b|\bstem\b|related (technical )?field|"
                   r"or (a )?(related|equivalent)|computer", re.I)
DEEP_SPECIALTY = re.compile(r"\b(firmware|embedded|fpga|rtos|verilog|vhdl|cuda|gpu (kernel|programming)|kernel (development|engineer)|compiler|"
                            r"signal processing|\bdsp\b|real-?time (operating|systems?)|device driver|quant(itative)? (research|trading)|"
                            r"hardware description|silicon|asic)\b", re.I)
DEGREE_LINE = re.compile(r"(bachelor'?s?|b\.?s\.?|b\.?e\.?|degree)[^.\n]{0,40}\b(in|of)\b[^.\n]{0,140}", re.I)


def assess(job: dict) -> dict:
    """Verdict for one job: {"verdict": can|stretch|cannot, "can": [...], "cannot": [...], "stretch": [...]}."""
    title, desc = job.get("title", ""), job.get("description", "") or ""
    jd = f"{title}\n{desc}"
    cannot: list[str] = []
    can: list[str] = []
    stretch: list[str] = []
    if (why := employment.reason(employment.judge(job))):          # contract / part-time / temporary / internship: not the full-time roles they want
        cannot.append(why)

    from .sourcing import EXCLUDE_TITLE                       # late import: sourcing imports this module's neighbours
    if EXCLUDE_TITLE.search(title):
        cannot.append("not a software role (the title is for another kind of engineering or job)")
    if desc and len(SOFTWARE_WORDS.findall(jd[:4000])) < 3:
        cannot.append("the posting describes little software work")

    for m in DEGREE_LINE.finditer(desc):
        line = m.group(0)
        if NON_CS_DEGREE.search(line) and not CS_OK.search(line):
            cannot.append("requires a non-computer-science engineering degree"); break

    if re.search(r"\b(participants?|survey|study|studies|respondents?|volunteers?)\b", title, re.I):
        cannot.append("not a job (a research participant or survey listing)")
    spec_title = DEEP_SPECIALTY.search(title)
    spec_hits = DEEP_SPECIALTY.findall(desc)
    if spec_title or len(spec_hits) >= 3:                   # one passing mention ("CUDA a plus") is not a requirement
        word = (spec_title or DEEP_SPECIALTY.search(desc)).group(0).lower()
        cannot.append(f"needs a deep specialty they have not worked in ({word})")

    e = check_eligibility(title, desc, "New Grad", job.get("sponsorship_hint", ""), job.get("company", ""), job.get("location", ""))
    review = list(e.reasons) if e.state == "needs_review" else []              # could go either way: the job waits for the owner, it is not discarded
    if e.state == "ineligible":
        cannot += [r for r in e.reasons if r not in cannot]

    must, _ = split_requirements(jd)
    lacking = sorted((must & OTHER_SKILLS) - MY_SKILLS)
    have = sorted(s for s in MY_SKILLS if _present(s, jd))
    if have:
        can.append("skills they have that the posting names: " + ", ".join(have[:8]))
    if len(lacking) >= 4:
        cannot.append("requires many skills they have not used: " + ", ".join(lacking[:6]))
    elif len(lacking) >= 2:
        stretch.append("asks for skills they have not used: " + ", ".join(lacking))

    verdict = "cannot" if cannot else ("stretch" if stretch else "can")
    return {"verdict": verdict, "can": can, "cannot": cannot, "stretch": stretch, "review": review}


def line(a: dict) -> str:
    """One readable sentence for the journal."""
    why = a["cannot"] or a["stretch"] or a["can"]
    return {"can": "CAN do this.", "stretch": "STRETCH: possible but a reach.", "cannot": "CANNOT do this."}[a["verdict"]] + " " + "; ".join(why[:2]) + "."
