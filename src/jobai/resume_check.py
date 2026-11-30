"""Phase 7: a tailored resume is checked against the truthful bank BEFORE it is compiled, and the bank itself is checked for internal problems.

The tailoring code only selects and orders approved wording. This module proves it: every sentence on the rendered page must be a bank
sentence of that very project or job, every skill must be a bank skill (or one from their own skill list in the "Also familiar with" line), the
summary must be the track's summary, and the job entries must match the bank. Anything else raises `ResumeInvalid` and nothing is sent."""
from __future__ import annotations

import re

from . import bank, evidence_map
from .filters import MY_SKILLS, OTHER_SKILLS, _present


HIDDEN = re.compile(r"\\(?:color|textcolor|colorbox|tiny|scriptsize|phantom|hphantom|vphantom|scalebox|fontsize|special|char)\b")


class ResumeInvalid(RuntimeError):
    """The rendered resume contains something the bank does not."""


_UNESC = (("\\kern0pt ", ""), ("\\textbackslash{}", "\\"), ("\\&", "&"), ("\\%", "%"), ("\\$", "$"), ("\\#", "#"), ("\\_", "_"))


def unescape(s: str) -> str:
    for a, b in _UNESC:
        s = s.replace(a, b)
    return s.strip()


def _section(tex: str, name: str, nxt: str | None) -> str:
    start = tex.find(f"\\section{{{name}}}")
    if start < 0:
        return ""
    end = tex.find(f"\\section{{{nxt}}}", start) if nxt else tex.find("\\end{document}", start)
    return tex[start: end if end > 0 else len(tex)]


def allowed_skill_names() -> set[str]:
    out = set()
    for _, items in bank.SKILL_GROUPS:
        for i in items:
            out |= {i, *bank.ALIASES.get(i, [])}
    return {x.lower() for x in out}


def validate_render(tex: str, track: str, extra: list[str] | None = None) -> list[str]:
    """Every problem found in a rendered resume (empty list = it contains only approved content)."""
    problems: list[str] = []
    if track not in bank.SUMMARIES:
        return [f"unknown track {track!r}"]

    if hid := HIDDEN.findall(tex):
        problems.append(f"hidden or resized text is not allowed on a resume ({hid[0]})")
    m = re.search(r"\\section\{Summary\}\n\n(.*?)\n\n", tex, re.S)
    if not m or unescape(m.group(1)) != bank.SUMMARIES[track]:
        problems.append("the summary is not the approved summary of this track")

    skills = _section(tex, "Technical Skills", "Projects")
    names, ok_items = {n for n, _ in bank.SKILL_GROUPS}, allowed_skill_names()
    for gname, items in re.findall(r"\\textbf\{(.+?):\}\n(.+?)\n\n", skills, re.S):
        gname = unescape(gname)
        parts = [unescape(x) for x in items.split(", ")]
        if gname == "Also familiar with":
            for x in parts:
                if x.lower() not in MY_SKILLS:
                    problems.append(f"'{x}' is not on the owner's own skill list but is claimed as 'also familiar with'")
        elif gname not in names:
            problems.append(f"unknown skill group '{gname}'")
        else:
            for x in parts:
                if x.lower() not in ok_items:
                    problems.append(f"skill '{x}' is not in the bank")
    if extra:
        for x in extra:
            if x.lower() not in MY_SKILLS:
                problems.append(f"extra keyword '{x}' is not on the owner's own skill list")

    titles = {}
    for key, p in bank.PROJECTS.items():
        titles[p["title"]] = key
        if p.get("title_ai"):
            titles[p["title_ai"]] = key
    proj = _section(tex, "Projects", "Experience")
    blocks = re.split(r"\\resumeProject\n", proj)[1:]
    n_expected = len(bank.TRACK_PROJECTS[track])
    shown = []
    for blk in blocks:
        head = re.match(r"\{(.*?)\}\n\{(.*?)\}", blk, re.S)
        name = unescape(head.group(1)) if head else ""
        key = titles.get(name)
        if key is None:
            problems.append(f"project '{name}' is not in the bank"); continue
        shown.append(bank.PROJECTS[key]["title"])
        if head and unescape(head.group(2)) != bank.PROJECTS[key]["date"]:
            problems.append(f"project '{name}' has a date the bank does not")
        items = [unescape(x) for x in re.findall(r"\\item (.+)", blk)]
        allowed = {v for b, _ in bank.PROJECTS[key]["bullets"] for v in evidence_map.variants(b)}      # the bank's words, or the same words in an equivalent spelling
        problems += [f"bullet not in the bank for '{name}': {x[:70]}" for x in items if x not in allowed]
        if not 1 <= len(items) <= 3 or len(set(items)) != len(items):
            problems.append(f"project '{name}' shows {len(items)} bullets (need 1-3, no repeats)")
    if len(shown) != n_expected or len(set(shown)) != len(shown):
        problems.append(f"{len(shown)} projects shown ({len(set(shown))} distinct); every resume shows {n_expected} different bank projects")

    exp = _section(tex, "Experience", None)
    jobs = re.split(r"\\resumeSubheading\n", exp)[1:]
    if len(jobs) != len(bank.EXPERIENCE):
        problems.append(f"{len(jobs)} experience entries; the bank has {len(bank.EXPERIENCE)}")
    for blk, e in zip(jobs, bank.EXPERIENCE):
        head = re.match(r"\{(.*?)\}\n\{(.*?)\}\n\{(.*?)\}", blk, re.S)
        got = tuple(unescape(g) for g in head.groups()) if head else ()
        if got != (e["org"], e["dates"], e["role"]):
            problems.append(f"experience entry {got} does not match the bank's {(e['org'], e['dates'], e['role'])}")
        if [unescape(x) for x in re.findall(r"\\item (.+)", blk)] != e["bullets"]:
            problems.append(f"experience bullets for '{e['role']}' differ from the bank")
    return problems


def assert_valid(tex: str, track: str, extra: list[str] | None = None) -> None:
    if problems := validate_render(tex, track, extra):
        raise ResumeInvalid("; ".join(problems[:4]))


# --- the bank itself ---------------------------------------------------------------------------------------------------------------
def bank_report() -> dict:
    """{'problems': defects in the bank, 'conflicts': skills the bank claims but filters.OTHER_SKILLS lists as ones they lack}.
    Conflicts are reported, never auto-resolved: which side is right is the owner's call."""
    problems: list[str] = []
    for t in bank.TRACK_KEYWORDS:
        if t not in bank.SUMMARIES:
            problems.append(f"track {t} has no summary")
        if t not in bank.TRACK_PROJECTS:
            problems.append(f"track {t} has no projects")
    for t, keys in bank.TRACK_PROJECTS.items():
        for k in keys:
            if k not in bank.PROJECTS:
                problems.append(f"track {t} names a project that does not exist: {k}")
        if len(set(keys)) != len(keys):
            problems.append(f"track {t} repeats a project")
    seen: set[str] = set()
    for k, p in bank.PROJECTS.items():
        if len(p["bullets"]) < 3:
            problems.append(f"project {k} has fewer than 3 bullets")
        for b, _ in p["bullets"]:
            if len(b) > 115:
                problems.append(f"bullet over 115 characters in {k}: {b[:50]}")
            if b in seen:
                problems.append(f"bullet repeated: {b[:50]}")
            seen.add(b)
    for e in bank.EXPERIENCE:
        if len(e["bullets"]) != 3:
            problems.append(f"experience '{e['role']}' does not have exactly 3 bullets")
    names = [n for n, _ in bank.SKILL_GROUPS]
    if len(set(names)) != len(names):
        problems.append("a skill group name is repeated")
    for n, items in bank.SKILL_GROUPS:
        if len(set(items)) != len(items):
            problems.append(f"group {n} repeats a skill")
    flat = {i for _, items in bank.SKILL_GROUPS for i in items}
    problems += [f"alias for '{k}' but no such skill in any group" for k in bank.ALIASES if k not in flat]
    claimed = " ".join(flat | {a for al in bank.ALIASES.values() for a in al})
    text = " ".join(b for p in bank.PROJECTS.values() for b, _ in p["bullets"]) + " " + " ".join(bank.SUMMARIES.values()) + " " + claimed
    conflicts = sorted(s for s in OTHER_SKILLS if _present(s, text))
    return {"problems": problems, "conflicts": conflicts}
