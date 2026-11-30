"""An independent second reading of a finished resume PDF, the way a simple applicant-tracking parser would see it.

`resume_gate` already proves every word on the page comes from the approved bank. This check asks a different question: can a plain parser
recover the resume's STRUCTURE from the PDF? It reads word positions with poppler's `pdftotext -bbox-layout` (already a JobAI dependency; no new
library) and checks:

  contact     the applicant's name is the first line; one email address and one phone number can be read
  headings    every section heading is a line of its own, in the expected order
  bullets     every bullet the resume was built with comes back verbatim from the text layer
  columns     the body is one column (a second column of full sentences beside the first confuses most parsers); right-aligned dates are fine
  tiny text   no word is set so small that a person would not read it (hidden keyword stuffing)
  text layer  the page has a real, plain text layer (no garbled glyphs or replacement characters)

Each entry says whether it is critical. Critical (the resume must not be attached): text layer, contact, headings, bullets, tiny text. A parser that
cannot read these, or a page that hides text, misrepresents the resume. Warning only: columns, a layout heuristic the approved one-column template never
trips.

Written from the ideas in public resume-parser designs (text items, then lines, then sections); no third-party code is used. Reads files only."""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from html import unescape
from pathlib import Path

HEADER_BOTTOM = 110.0          # points from the top: name and contact lines live above this and are laid out side by side on purpose
TINY_HEIGHT = 5.0              # a word box shorter than this (normal body text is ~9pt) is treated as hidden text
MIN_COLUMN_WORDS = 4           # a line of fewer words beside another line is a date or a location, not a second column
COLUMN_ROWS = 3                # this many rows with two full-sentence lines side by side means a multi-column body
CRITICAL = frozenset({"text layer", "contact", "headings", "bullets", "tiny text"})      # everything else is a warning
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
PHONE = re.compile(r"(?<!\d)\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?!\d)")
_LINE = re.compile(r'<line xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</line>', re.S)
_WORD = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>', re.S)
_PAGE = re.compile(r'<page width="([\d.]+)" height="([\d.]+)">')


@dataclass
class Line:
    x0: float
    y0: float
    x1: float
    y1: float
    words: list[tuple[str, float]]          # (text, box height)

    @property
    def text(self) -> str:
        return " ".join(w for w, _ in self.words)


def read_lines(pdf: str | Path) -> tuple[list[Line], float]:
    """Every text line on the first page in top-to-bottom, left-to-right order, and the page width."""
    xml = subprocess.run(["pdftotext", "-f", "1", "-l", "1", "-bbox-layout", str(pdf), "-"], capture_output=True, text=True, timeout=60, encoding="utf-8", errors="replace").stdout
    m = _PAGE.search(xml)
    width = float(m.group(1)) if m else 612.0
    lines = []
    for x0, y0, x1, y1, body in _LINE.findall(xml):
        words = [(unescape(t), float(b) - float(a)) for _, a, _, b, t in _WORD.findall(body)]
        if words:
            lines.append(Line(float(x0), float(y0), float(x1), float(y1), words))
    return sorted(lines, key=lambda ln: (round(ln.y0), ln.x0)), width


def _raw_text(pdf: str | Path) -> str:
    return subprocess.run(["pdftotext", "-raw", str(pdf), "-"], capture_output=True, text=True, timeout=60, encoding="utf-8", errors="replace").stdout


def _flat(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def check(pdf: str | Path, *, name: str, headings: tuple[str, ...], bullets: list[str] | None = None) -> list[dict]:
    """[{'name', 'ok', 'critical', 'detail'}] for each check above. Never raises for an unreadable file: that is a failed (critical) 'text layer' check."""
    out: list[dict] = []
    add = lambda n, ok, detail: out.append({"name": n, "ok": bool(ok), "critical": n in CRITICAL, "detail": detail})          # noqa: E731
    try:
        lines, width = read_lines(pdf)
        raw = _raw_text(pdf)
    except Exception as e:  # noqa: BLE001
        return [{"name": "text layer", "ok": False, "critical": True, "detail": f"the PDF could not be read as text ({type(e).__name__})"}]
    if not lines:
        return [{"name": "text layer", "ok": False, "critical": True, "detail": "no text layer: the page reads as an image"}]

    odd = sorted({c for c in raw if c == "�" or (0xFB00 <= ord(c) <= 0xFB06) or (ord(c) < 32 and c not in "\n\t\f")})
    add("text layer", len(re.sub(r"\s", "", raw)) >= 1200 and not odd,
        "a plain text layer of normal length" if not odd else f"garbled or ligature glyphs in the text layer: {odd[:5]}")

    first = lines[0].text
    emails, phones = set(EMAIL.findall(raw)), set(PHONE.findall(raw))
    add("contact", first.lower() == name.lower() and len(emails) == 1 and len(phones) == 1,
        f"name first, one email, one phone" if first.lower() == name.lower() and len(emails) == 1 and len(phones) == 1
        else f"first line {first[:40]!r}; emails found {len(emails)}; phone numbers found {len(phones)}")

    pos = {h: next((i for i, ln in enumerate(lines) if ln.text.strip().lower() == h.lower()), None) for h in headings}
    missing = [h for h, i in pos.items() if i is None]
    order_ok = not missing and [pos[h] for h in headings] == sorted(pos[h] for h in headings)
    add("headings", order_ok, "every heading on a line of its own, in order" if order_ok
        else (f"heading(s) not found as their own line: {missing}" if missing else "headings are out of order"))

    if bullets is not None:
        joined, kept = _flat(re.sub(r"-\n", "", raw)), _flat(re.sub(r"-\n", "-", raw))
        lost = [b for b in bullets if _flat(b) not in joined and _flat(b) not in kept]
        add("bullets", not lost, f"all {len(bullets)} bullets read back verbatim" if not lost else f"{len(lost)} bullet(s) not read back verbatim, e.g. {lost[0][:70]!r}")

    body = [ln for ln in lines if ln.y0 > HEADER_BOTTOM]
    rows = 0
    for i, a in enumerate(body):
        for b in body[i + 1:]:
            if b.y0 > a.y1:
                break
            left, right = (a, b) if a.x0 <= b.x0 else (b, a)
            if min(a.y1, b.y1) - max(a.y0, b.y0) > 0 and right.x0 - left.x1 > 18 and len(left.words) >= MIN_COLUMN_WORDS and len(right.words) >= MIN_COLUMN_WORDS \
                    and right.x0 > width * 0.35:
                rows += 1
    add("columns", rows < COLUMN_ROWS, "one column" if rows < COLUMN_ROWS else f"{rows} rows read as two columns of sentences side by side")

    tiny = sorted({w for ln in lines for w, h in ln.words if 0 < h < TINY_HEIGHT})
    add("tiny text", not tiny, "no hidden or tiny text" if not tiny else f"tiny text a reader would not see: {tiny[:6]}")
    return out
