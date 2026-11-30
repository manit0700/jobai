"""Application deadline detection from a posting's own text. Pure: no network, no store. A deadline is reported only when the text ties a date to words like 'apply by', 'deadline',
'applications close' or 'open until'; a posted date, a start date or an event date is never read as a deadline. A date written without a year gets the next sensible year and is marked
`year_inferred`. 'Rolling' and 'until filled' postings have no deadline and say so. This is advisory evidence for ranking and for skipping a posting that has already closed; it never
submits or changes anything."""
from __future__ import annotations

import re
from datetime import date

MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
MONTH = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
DATE = (rf"(?:{MONTH}\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(\d{{4}}))?|(\d{{1,2}})(?:st|nd|rd|th)?\s+{MONTH}\.?(?:,?\s+(\d{{4}}))?|(\d{{4}})-(\d{{2}})-(\d{{2}})|(\d{{1,2}})/(\d{{1,2}})(?:/(\d{{2,4}}))?)")
KEY = (r"(?:apply|applications?(?:\s+(?:are\s+)?(?:accepted|due|close[sd]?|open))?|application\s+deadline|deadline|closing\s+date|close[sd]?|closes|open|accepting\s+applications?|submit)"
       r"(?:\s+(?:by|before|until|through|on|is|are|due))?\s*[:\-–]?\s*")
PATTERN = re.compile(rf"\b(?:apply\s+(?:by|before)|applications?\s+(?:are\s+)?(?:due|close[sd]?|accepted\s+(?:until|through))|application\s+deadline|deadline(?:\s+to\s+apply)?|closing\s+date|"
                     rf"(?:this\s+)?(?:role|position|posting|job)\s+(?:closes|will\s+close)|accepting\s+applications?\s+(?:until|through)|open\s+until|apply\s+no\s+later\s+than)\s*(?:is|are|on|by)?\s*[:\-–]?\s*(?:the\s+)?{DATE}", re.I)
ROLLING = re.compile(r"rolling\s+(?:basis|admission|review)|until\s+(?:the\s+)?(?:position|role|job)\s+is\s+filled|open\s+until\s+filled|applications?\s+reviewed\s+as\s+received|no\s+(?:application\s+)?deadline", re.I)


def _to_date(m: re.Match, today: date) -> tuple[date | None, bool]:
    g = m.groups()
    # groups after the keyword: (mon1, day1, year1, day2, mon2, year2, iy, im, id, m3, d3, y3)
    mon1, day1, yr1, day2, mon2, yr2, iy, im, idd, m3, d3, y3 = g[-12:]
    try:
        if mon1:
            mo, d, y = MONTHS[mon1[:3].lower()], int(day1), yr1
        elif mon2:
            mo, d, y = MONTHS[mon2[:3].lower()], int(day2), yr2
        elif iy:
            return date(int(iy), int(im), int(idd)), False
        else:
            mo, d, y = int(m3), int(d3), y3
            if y3 and len(y3) == 2:
                y = "20" + y3
        if y:
            return date(int(y), mo, d), False
        cand = date(today.year, mo, d)
        if (today - cand).days > 30:                 # more than a month ago this year: the next one
            cand = date(today.year + 1, mo, d)
        return cand, True
    except (ValueError, KeyError, TypeError):
        return None, False


def find_deadline(text: str, today: date | None = None) -> dict:
    today = today or date.today()
    t = " ".join((text or "").split())
    found = []
    for m in PATTERN.finditer(t):
        d, inferred = _to_date(m, today)
        if d:
            found.append((d, inferred, t[max(0, m.start() - 10):m.end() + 10][:140]))
    rolling = bool(ROLLING.search(t))
    if not found:
        return {"deadline": None, "rolling": rolling, "evidence": ROLLING.search(t).group(0) if rolling else None, "past": False, "days_left": None, "year_inferred": False, "all": []}
    future = sorted(f for f in found if f[0] >= today)
    d, inferred, ev = future[0] if future else max(found)
    return {"deadline": d.isoformat(), "rolling": rolling and False, "evidence": ev, "past": d < today, "days_left": (d - today).days, "year_inferred": inferred,
            "all": [x[0].isoformat() for x in sorted(found)]}


def closed(job_text: str, today: date | None = None) -> bool:
    """True only when the posting itself states a deadline that has already passed and says nothing about rolling review."""
    r = find_deadline(job_text, today)
    return bool(r["deadline"] and r["past"] and not ROLLING.search(job_text or ""))
