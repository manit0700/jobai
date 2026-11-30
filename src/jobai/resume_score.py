"""Resume Agent, Phase 6: an explainable INTERNAL score for one tailored resume against one posting.

This is the agent's own estimate. It is NOT an employer ATS score: employers do not publish theirs, and a number here says only how well the verified
evidence on the page lines up with what the posting asks for and how cleanly the page parses. It is never the only gate (the gates are the claim and
identity checks in `resume_gate`), a low number never makes the resume claim more, and nothing optimizes for it at the cost of truth.

Components (weights renormalised over the ones that apply to this posting):
  required_coverage       weighted share of the posting's required items they have directly (transferable counts half)
  experience_relevance    share of the bullets shown that support at least one requirement of the posting
  responsibility_alignment same, for what the posting says the person will do
  ats_readability         the PDF parses: headings in order, contact present, dates uniform, one page, readable text
  clarity                 bullets are concise, start with an action, are not repeated, and are not a pile of keywords"""
from __future__ import annotations

import re

from . import evidence_map
from .jdparse import terms_in

SCALE = "internal estimate, 0-100, from the verified evidence on this page; not an employer ATS score"
WEIGHTS = {"required_coverage": 0.35, "experience_relevance": 0.20, "responsibility_alignment": 0.15, "ats_readability": 0.20, "clarity": 0.10}
ACTION = re.compile(r"^(built|added|designed|wrote|created|migrated|connected|trained|fine-tuned|used|developed|implemented|indexed|prepared|processed|"
                    r"containerized|maintain|write|work|supported|worked|deployed|shipped|fixed|ran|owned|led|automated|integrated)\b", re.I)
MAX_BULLET = 125                                 # the bank keeps bullets to 115 characters; an equivalent spelling may add a few
MAX_TECH_SHARE = 0.4                             # more than this share of a bullet's words being technology names reads as stuffing


def _pct(x: float | None) -> int | None:
    return None if x is None else round(100 * max(0.0, min(1.0, x)))


def _tech_share(text: str) -> float:
    words = re.findall(r"[A-Za-z0-9+#.]+", text)
    names = {key for kind, key in terms_in(text) if kind == "tech"}
    hits = sum(1 for w in words if w.lower().strip(".") in names)
    return hits / len(words) if words else 0.0


def clarity(bullets: list[str]) -> tuple[float, list[str]]:
    """(0-1, what is wrong). Concise, action-led, unique, not keyword-stuffed."""
    if not bullets:
        return 0.0, ["no bullets"]
    why, per = [], []
    for b in bullets:
        s, notes = 1.0, []
        if len(b) > MAX_BULLET:
            s -= 0.4; notes.append("long")
        if not ACTION.match(b):
            s -= 0.2; notes.append("no action verb first")
        if _tech_share(b) > MAX_TECH_SHARE:
            s -= 0.4; notes.append("mostly technology names")
        per.append(max(0.0, s))
        if notes:
            why.append(f"'{b[:50]}': {', '.join(notes)}")
    if len(set(bullets)) != len(bullets):
        per.append(0.0); why.append("a bullet is repeated")
    return sum(per) / len(per), why


def readability(report: dict) -> tuple[float, list[str]]:
    """From the ATS parse report: every problem costs a quarter; the page must be one page of readable text."""
    problems = list(report.get("problems") or [])
    return max(0.0, 1.0 - 0.25 * len(problems)), problems


def score(matches: list, shown: list[str], report: dict) -> dict:
    """`matches` from evidence_map.map_requirements, `shown` the bullets on the page, `report` from resume.ats_report."""
    s = evidence_map.summarize(matches)
    req, resp = s["required"]["score"], s["responsibility"]["score"]
    useful = [b for b in shown if evidence_map.covered_by(b, [m for m in matches if m.req.level != "mentioned"])]
    rel = len(useful) / len(shown) if shown and any(m.req.level != "mentioned" for m in matches) else None
    cl, cl_why = clarity(shown)
    rd, rd_why = readability(report)
    parts = {
        "required_coverage": (req, f"{s['required']['direct']} direct, {s['required']['transferable']} transferable, {s['required']['unsupported']} unsupported "
                                   f"of {s['required']['n']} required items" if s["required"]["n"] else "the posting lists no required items I could read"),
        "experience_relevance": (rel, f"{len(useful)} of {len(shown)} bullets support a requirement" if rel is not None else "nothing to compare"),
        "responsibility_alignment": (resp, f"{s['responsibility']['direct']} direct of {s['responsibility']['n']} responsibilities" if s["responsibility"]["n"]
                                     else "the posting lists no responsibilities I could read"),
        "ats_readability": (rd, "; ".join(rd_why) or "headings, contact, dates and layout all parse"),
        "clarity": (cl, "; ".join(cl_why[:3]) or "bullets are concise, action-led and unique"),
    }
    live = {k: v for k, v in parts.items() if v[0] is not None}
    wsum = sum(WEIGHTS[k] for k in live)
    overall = sum(WEIGHTS[k] * v[0] for k, v in live.items()) / wsum if wsum else None
    return {"scale": SCALE, "overall": _pct(overall),
            "components": {k: {"score": _pct(v[0]), "weight": WEIGHTS[k], "why": v[1]} for k, v in parts.items()},
            "gaps": {"unsupported": s["unsupported"], "transferable": s["transferable"]}}
