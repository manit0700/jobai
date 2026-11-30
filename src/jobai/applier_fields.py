"""Per-field widget handling for the form filler: set one field and read it back.

Text boxes, native selects, radios, checkboxes, toggle buttons and styled dropdowns (comboboxes). Every setter confirms the page took the
value; False means the caller treats the field as unfilled. Split out of applier.py without behaviour changes; applier re-exports every name.
"""
from __future__ import annotations

import re

from playwright.sync_api import Page

from .answers import Answer, fuzzy_option, pick_option


def _kb(scope):
    """The keyboard belongs to the Page; a Frame reaches it through .page."""
    return (scope if hasattr(scope, "keyboard") else scope.page).keyboard


def _same_text(got: str, want: str) -> bool:
    """Exact match apart from line-ending style and trailing whitespace."""
    def n(s):
        return "\n".join(line.rstrip() for line in str(s or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")).strip()
    return n(got) == n(want)


# reads the value a styled dropdown displays after a choice (react-select "single-value" and similar). None: the widget shows no such element,
# so there is nothing to compare against (other ATS widgets keep the old behaviour).
SHOWN_JS = """e => { let n = e; for (let i = 0; i < 4 && n; i++, n = n.parentElement) {
  const v = n.querySelector && n.querySelector('[class*="single-value"], [class*="singleValue"], [class*="SingleValue"]');
  if (v) return (v.innerText || v.textContent || '').trim(); } return null; }"""


PLACEHOLDER_SHOWN = re.compile(r"^\s*(select|choose|please select|--|-)\b.*$|^\s*$", re.I)
DIAL = re.compile(r"^\+\d{1,4}$")


def _norm_choice(s: str) -> str:
    s = str(s or "").splitlines()[0] if str(s or "").strip() else ""
    s = s.replace("\u2013", "-").replace("\u2014", "-").replace("\u00a0", " ").replace("\u2019", "'")
    return " ".join(s.split()).lower()


def shown_matches(shown: str | None, choice: str) -> tuple[bool, str]:
    """Does what the dropdown displays mean the option we clicked? (matched, rule). Strict on purpose:
    exact after normalizing case, spacing and dash/apostrophe style; or a phone dial code ("+1") that appears as a whole token in the chosen
    option ("United States +1"). A placeholder ("Select...") or anything else is a mismatch."""
    if shown is None:
        return True, "no-display"                          # the widget shows no readable value: nothing to compare (old behaviour)
    s, c = _norm_choice(shown), _norm_choice(choice)
    if not s or PLACEHOLDER_SHOWN.match(s):
        return False, "placeholder"
    if s == c:
        return True, "exact"
    if DIAL.match(s) and s in re.findall(r"\+\d{1,4}\b", c):
        return True, "dial-code"
    return False, "different"


def _combo_shows(page, el, choice: str, strict: bool = False) -> bool:
    """After clicking an option, confirm the dropdown now displays it (see shown_matches). The outcome rule, never the value, is kept for diagnostics.
    `strict` (owner-approved self-identification): a widget whose value cannot be read back, or that vanished, does NOT count as set."""
    try:
        page.wait_for_timeout(150)
        shown = el.evaluate(SHOWN_JS, timeout=2000)
    except Exception:  # noqa: BLE001 - cannot read it back (e.g. the widget disappeared)
        _note(page, "unreadable")
        return not strict
    if shown is None and strict:
        _note(page, "unreadable")
        return False
    ok, rule = shown_matches(shown, choice)
    _note(page, rule, shown if ok else None)
    return ok


def _note(page, rule: str, shown: str | None = None) -> None:
    """Keep the read-back rule for diagnostics and, in memory only, what the widget displayed (for the end-of-fill re-check; never stored)."""
    try:
        page._jobai_readback = rule
        page._jobai_shown = shown
    except Exception:  # noqa: BLE001 - diagnostics must never break filling
        pass


# Marks the visible options that belong to THIS dropdown (data-jobai-opt) and returns how many. The menu the input names (aria-controls /
# aria-owns) wins; otherwise an option belongs to it unless the nearest container holding any dropdown is another question's field
# (e.g. the Hispanic/Latino menu while the race box is being filled). Menus rendered at the page root still count.
OWN_OPTIONS_JS = """e => {
  const BOX = '[role="combobox"], [aria-haspopup="listbox"], select';
  const doc = e.ownerDocument;
  doc.querySelectorAll('[data-jobai-opt]').forEach(o => o.removeAttribute('data-jobai-opt'));
  const vis = o => !!(o.offsetWidth || o.offsetHeight || o.getClientRects().length);
  const ids = ((e.getAttribute('aria-controls') || '') + ' ' + (e.getAttribute('aria-owns') || '')).split(/\\s+/).filter(Boolean);
  const named = ids.map(i => doc.getElementById(i)).filter(Boolean);
  let pool = [];
  if (named.length) named.forEach(b => pool.push(...b.querySelectorAll('[role="option"]')));
  else pool = [...doc.querySelectorAll('[role="option"]')].filter(o => { let a = o.parentElement;
    while (a && !a.querySelector(BOX)) a = a.parentElement; return !a || a.contains(e); });
  let n = 0; for (const o of pool) if (vis(o)) { o.setAttribute('data-jobai-opt', '1'); n++; }
  return n; }"""
FOCUSED_JS = "e => { const a = e.ownerDocument.activeElement; return !!a && (a === e || e.contains(a)); }"


def _own_options(page, el, wait_ms: int = 0) -> int:
    """How many visible options belong to this dropdown, polling up to `wait_ms` for a menu that opens late."""
    waited = 0
    while True:
        try:
            n = int(el.evaluate(OWN_OPTIONS_JS, timeout=2000) or 0)
        except Exception:  # noqa: BLE001 - the widget went away
            n = 0
        if n or waited >= wait_ms:
            return n
        page.wait_for_timeout(150); waited += 150


def _focused(el) -> bool:
    """Keyboard input reaches this dropdown only. Typing goes wherever focus is, so it must be here (it was once in another question's box)."""
    try:
        if el.evaluate(FOCUSED_JS, timeout=2000):
            return True
        el.focus(timeout=2000)
        return bool(el.evaluate(FOCUSED_JS, timeout=2000))
    except Exception:  # noqa: BLE001
        return False


def _click_own(page, el, opts, choice: str) -> bool:
    """Click this dropdown's option `choice`. A typeahead may rebuild its list between reading and clicking (late network results), so the
    options are marked again right before each try."""
    for _ in range(3):
        if _own_options(page, el):
            o = opts.filter(has_text=choice.splitlines()[0]).first
            try:
                if o.count():
                    o.click(timeout=2000)
                    return True
            except Exception:  # noqa: BLE001 - the list re-rendered under the click: mark and try again
                pass
        page.wait_for_timeout(300)
    return False


def _fill_combobox(page: Page, h: int, terms: list[str], strict: bool = False) -> bool:
    """Static lists: open the menu and pick the best option OF THIS DROPDOWN. Long or searchable lists: type progressively shorter terms into
    this dropdown (only while it has focus) until its options appear. The choice is read back where the widget shows it."""
    el = page.locator(f'[data-jobai="{h}"]')
    _kb(page).press("Escape")                       # close any other open menu first
    el.click(timeout=4000)                          # a disabled dropdown (waiting on an earlier answer) fails fast; a later pass retries it
    opts = page.locator('[data-jobai-opt="1"]')
    page.wait_for_timeout(350)
    n = _own_options(page, el, 1200)                # a menu that loads late gets a moment before falling back to typing
    labels = [t.strip() for t in opts.all_inner_texts()] if n else []
    if 0 < len(labels) <= 120:                           # a complete list is showing: choose from it directly
        choice = next((c for t in terms if (c := pick_option(labels, t))), None) or fuzzy_option(labels, terms)
        if choice and _click_own(page, el, opts, choice):               # rich options ("School / country / domain") match on their first line
            return _combo_shows(page, el, choice, strict)
    variants: list[str] = []
    for t in terms:
        words = t.split()
        for v in (t, " ".join(words[:2]), words[0] if words else ""):
            if v and v not in variants:
                variants.append(v)
    for term in variants:
        if not _focused(el):                        # never type into whatever else holds focus
            _kb(page).press("Escape")
            return False
        _kb(page).press("ControlOrMeta+A"); _kb(page).press("Backspace")
        _kb(page).type(term[:30], delay=25)
        if not _own_options(page, el, 2500):
            continue
        labels = [t.strip() for t in opts.all_inner_texts()]
        choice = next((c for t in terms if (c := pick_option(labels, t))), None) or fuzzy_option(labels, terms)
        if choice and _click_own(page, el, opts, choice):     # (a lone suggestion is NOT taken blindly: it may be a different school or city)
            return _combo_shows(page, el, choice, strict)
    if _focused(el):
        _kb(page).press("ControlOrMeta+A"); _kb(page).press("Backspace")      # leave nothing typed: a blur must not auto-pick a look-alike
    _kb(page).press("Escape")
    return False


def _peek_options(scope, h: int) -> list[str]:
    """Open a custom dropdown just far enough to read its choices (Greenhouse-style comboboxes expose none until opened),
    then close it. Typeahead lists that show nothing until you type, and very long lists, return []."""
    try:
        _kb(scope).press("Escape")
        el = scope.locator(f'[data-jobai="{h}"]')
        el.click(timeout=2500)
        scope.wait_for_timeout(350)
        n = _own_options(scope, el, 450)                 # only this dropdown's own choices, never another question's open menu
        labels = [t.strip() for t in scope.locator('[data-jobai-opt="1"]').all_inner_texts() if t.strip()] if n else []
        _kb(scope).press("Escape")
        return labels if 0 < len(labels) <= 80 else []
    except Exception:  # noqa: BLE001 - a dropdown that will not open is left to the old typeahead path
        return []


def _type_like_a_person(page, loc, value: str) -> None:
    loc.click(force=True, timeout=3000)
    _kb(page).press("ControlOrMeta+A")
    _kb(page).type(value, delay=20)
    _kb(page).press("Tab")                                  # blur: date pickers and masked inputs commit on blur


def _date_like(loc) -> bool:
    try:
        return bool(loc.evaluate("e => /date/i.test((e.placeholder || '') + ' ' + (e.className || '') + ' ' + (e.getAttribute('aria-label') || '') + ' ' + (e.name || ''))"))
    except Exception:  # noqa: BLE001
        return False


def _pressed_or_checked(loc) -> bool:
    try:
        return bool(loc.evaluate("e => e.checked === true || e.getAttribute('aria-pressed') === 'true' || e.getAttribute('aria-checked') === 'true'"))
    except Exception:  # noqa: BLE001
        return False


def _choose(page, loc, want: bool = True) -> bool:
    """Select a radio, checkbox or toggle button and CONFIRM the page registered it. Styled controls hide the real input, so a
    forced check can flip the DOM property without the page noticing; each fallback is tried and read back."""
    if _pressed_or_checked(loc) == want:
        return True
    attempts = (lambda: loc.set_checked(want, force=True, timeout=2500),
                lambda: loc.evaluate("e => (e.id && document.querySelector(`label[for=\"${CSS.escape(e.id)}\"]`) || e.closest('label') || e.parentElement || e).click()"),
                lambda: loc.click(force=True, timeout=2500),
                lambda: loc.evaluate("e => (e.parentElement || e).click()"))
    for attempt in attempts:
        try:
            attempt()
            page.wait_for_timeout(150)
        except Exception:  # noqa: BLE001 - try the next way to reach it
            continue
        if _pressed_or_checked(loc) == want:
            return True
    return False


STRICT_READBACK = {"owner-approved-self-id"}         # dropdown answers that count as set only when the widget visibly shows them


def _set_field(page: Page, f: dict, ans: Answer, resume: str | None) -> bool:
    """Set one field and read it back. False means the page did not take the value, so the caller treats it as unfilled."""
    h, t = f["h"], f["type"]
    loc = page.locator(f'[data-jobai="{h}"]')
    try:
        if t == "text" or t == "textarea":
            value = str(ans.value)
            if t == "text" and _date_like(loc):
                _type_like_a_person(page, loc, value)
            else:
                try:
                    loc.fill(value, timeout=4000)
                except Exception:  # noqa: BLE001 - masked / widget inputs: type it like a person would
                    _type_like_a_person(page, loc, value)
            if not loc.input_value().strip():                # the page discarded it (React-controlled or date input): type it instead
                _type_like_a_person(page, loc, value)
                if ans.rule != "owner-approved-essay":
                    return bool(loc.input_value().strip())
            if ans.rule == "owner-approved-essay":           # owner-approved text must land word for word, or the field counts as unfilled
                return _same_text(loc.input_value(), value)
        elif t == "select":
            loc.select_option(label=str(ans.value))
        elif t == "radio":
            idx = f["options"].index(ans.value)
            return _choose(page, page.locator(f'[data-jobai="{f["handles"][idx]}"]'))
        elif t == "checkbox":
            return _choose(page, loc, bool(ans.value))
        elif t == "combobox":
            return _fill_combobox(page, h, [str(ans.value), *ans.alts] if not ans.alts else [ans.alts[0], str(ans.value), *ans.alts[1:]],
                                  strict=ans.rule in STRICT_READBACK)
        elif t == "file" and resume:
            return _upload(page, loc, resume)
        return True
    except Exception:  # noqa: BLE001 - any widget quirk -> treat as unfilled, caller decides
        return False


# What the file box holds after the upload: name and size of each chosen file. Read-only.
FILES_JS = "e => e.files ? [...e.files].map(f => ({name: f.name, size: f.size})) : null"


def upload_ok(path, got) -> tuple[bool, str]:
    """Upload integrity: is the file about to go out a real, non-empty document, and does the box now hold exactly that file?
    `got` is FILES_JS's read-back. (ok, rule). A widget that takes the file and clears its own box (the upload already went to the
    server) reads back empty: that counts, as before, under the rule 'consumed'. A box holding a DIFFERENT file, or a size that does not
    match, never counts."""
    from pathlib import Path
    p = Path(path)
    try:
        size = p.stat().st_size
        head = p.read_bytes()[:4] if p.suffix.lower() == ".pdf" else b""
    except OSError:
        return False, "missing"
    if size == 0:
        return False, "empty"
    if p.suffix.lower() == ".pdf" and head != b"%PDF":
        return False, "not-a-pdf"
    if got is None or got == []:
        return True, "consumed"
    if len(got) == 1 and got[0].get("name") == p.name and int(got[0].get("size") or -1) == size:
        return True, "exact"
    return False, "different"


def _upload(page, loc, path) -> bool:
    """Attach one file, then read the box back (see upload_ok). The rule is kept for diagnostics."""
    ok, rule = upload_ok(path, [])
    if not ok:                                              # never send a missing, empty or broken file
        _note(page, "upload-" + rule)
        return False
    loc.set_input_files(path)
    try:
        got = loc.evaluate(FILES_JS, timeout=2000)
    except Exception:  # noqa: BLE001 - the widget replaced its box after taking the file
        got = None
    ok, rule = upload_ok(path, got)
    _note(page, "upload-" + rule)
    return ok

