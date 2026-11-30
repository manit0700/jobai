"""The form-level fill loop: walk every field of the page (several passes for conditional fields) and record each question and answer.

Also detects the tick-box groups that count as one question ('how did you hear about us', office-city lists). Split out of applier.py without
behaviour changes; applier re-exports every name.
"""
from __future__ import annotations

import re
from pathlib import Path

from playwright.sync_api import Page

from . import formdiag as fd
from .answers import Answer, norm_q, resolve
from .applier_fields import SHOWN_JS, _norm_choice, _peek_options, _set_field
from .formjs import EXTRACT_JS


# Uploads that must never get the cover letter: they ask for something specific we do not have.
NOT_COVER = re.compile(r"transcript|unofficial|reference|certificat|passport|\bid\b|licen[sc]e|work permit|salary history|photo", re.I)


SOURCE_BOX = re.compile(r"^(linkedin|indeed|ziprecruiter|glassdoor|conference|news article|builtin|built in|youtube|company website|career fair( ?/ ?event)?|"
                        r"instagram|facebook|x \(formerly twitter\)|twitter|threads|referral( ?/ ?friend)?|friend|job board|search engine|google|podcast|"
                        r"tiktok|reddit|handshake|school|university|social media|other)\*?$", re.I)
SOURCE_PREF = ("linkedin", "job board", "company website", "search engine", "other")


def source_group(fields: list[dict]) -> tuple[int | None, list[int]]:
    """A 'how did you hear about us' tick-box list: each box is flagged required, but ticking ONE satisfies it.
    Returns (handle to tick, handles of every box in the list). LinkedIn is where the posting was found."""
    boxes = [f for f in fields if f["type"] == "checkbox" and SOURCE_BOX.match((f["label"] or "").strip())]
    if len(boxes) < 3:
        return None, []
    secs = {f.get("sec") for f in boxes if f.get("sec")}
    if len(secs) == 1:                                    # the rest of the same list ("Xing", "Stepstone", "<employer> employee...") belongs to it too
        sec = next(iter(secs))
        boxes = boxes + [f for f in fields if f["type"] == "checkbox" and f.get("sec") == sec and f not in boxes
                         and not re.search(r"consent|agree|privacy|terms|sms|text message|marketing", f["label"] or "", re.I)]
    for pref in SOURCE_PREF[:-1]:
        for f in boxes:
            if (f["label"] or "").strip().lower().rstrip("*") == pref:
                return f["h"], [b["h"] for b in boxes]
    return None, [b["h"] for b in boxes]


CITY_BOX = re.compile(r"^[A-Z][A-Za-z.'\- ]+,\s*[A-Z]{2}\*?$")


def _file_sha(path) -> str:
    """Hash of the file the form is about to receive, so QA can prove it is the tailored resume and not some other PDF."""
    import hashlib
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def city_group(fields: list[dict], profile: dict) -> tuple[int | None, list[int]]:
    """A list of office-city tick-boxes ("Stamford, CT", "Miami, FL"...) where each box is flagged required but ticking one satisfies it.
    The owner's chosen city (a remembered 'Yes' for that city) is ticked and the rest are left empty. With no choice saved, nothing is ticked
    and the boxes are reported as waiting for them. Returns (handle to tick, handles of every box in the list)."""
    boxes = [f for f in fields if f["type"] == "checkbox" and CITY_BOX.match((f["label"] or "").strip())]
    if len(boxes) < 3:
        return None, []
    mem = profile.get("_memory") or {}
    pick = next((f["h"] for f in boxes if str(mem.get(norm_q(f["label"]), "")).strip().lower().startswith(("yes", "true", "checked", "1"))), None)
    return pick, [b["h"] for b in boxes]


def _upload_rule(scope) -> str:
    """The read-back rule the last upload left (applier_fields.upload_ok: exact, consumed, different, missing, empty, not-a-pdf)."""
    rule = str(getattr(scope, "_jobai_readback", "") or "")
    return rule[len("upload-"):] if rule.startswith("upload-") else ""


def _field_key(f: dict) -> str:
    """The field's stable identity for this page visit (formjs `key`); the per-pass handle only when an older extractor gave none."""
    return str(f.get("key") or f"h{f['h']}")


def fill_form(page: Page, profile: dict, resume: str, assist=None, cover: str | None = None, frame=None) -> tuple[int, list[str], list[str]]:
    """Fill what we can. Returns (filled_count, unanswered_required, unanswered_optional)."""
    filled, hold_req, hold_opt = 0, [], []
    done: set = set()                                     # stable field keys (formjs data-jobai-key), NOT the per-pass handles, which shift when a field appears
    pending: dict = {}                                    # optional dropdowns deferred to a later pass: recorded at the end if never taken
    K = _field_key
    scope = frame or page                                 # the frame that holds the form (an iframe-embedded form, or the page itself)
    qa: list[dict] = getattr(page, "_jobai_qa", None) or []
    page._jobai_qa = qa                                   # read back by apply_batch; multi-step forms keep adding to it

    cur = {"pass": 0}

    shown_at: dict = {}                                   # combobox key -> what it displayed when set (memory only): re-checked after the last pass

    def rec(f, value, source, status, **extra):
        rb = getattr(scope, "_jobai_readback", None) if f.get("type") == "combobox" else None
        shown = getattr(scope, "_jobai_shown", None) if f.get("type") == "combobox" else None
        try:
            scope._jobai_readback = None
            scope._jobai_shown = None
        except Exception:  # noqa: BLE001 - a frame object that takes no attributes: nothing to clear
            pass
        if status == "filled" and shown is not None:
            shown_at[K(f)] = shown
        qa.append({"question": (f.get("label") or f.get("name") or "")[:200], "type": f["type"], "required": bool(f["required"]),
                   "answer": str(value)[:1500], "source": source, "status": status, "pass": cur["pass"], "key": K(f),
                   **({"readback": rb} if rb else {}), **extra})
    for _pass in range(3):                       # extra passes pick up conditional fields that appear
        cur["pass"] = _pass
        fields = scope.evaluate(EXTRACT_JS)
        hk = {f["h"]: K(f) for f in fields}
        progressed = False
        pick, group = source_group(fields)
        if group and not any(hk.get(h) in done for h in group):
            for f in fields:
                if f["h"] in group:
                    if f["h"] == pick and _set_field(scope, f, Answer(True, "how-heard"), resume):
                        filled += 1; progressed = True
                        rec(f, "checked", "how-heard", "filled")
                    else:
                        rec(f, "left unchecked", "how-heard", "skipped" if f["h"] != pick else "could not set")
                    done.add(K(f))
        cpick, cgroup = city_group(fields, profile)
        if cgroup and cpick is not None and not any(hk.get(h) in done for h in cgroup):      # the owner's chosen office city: tick it, leave the others empty
            for f in fields:
                if f["h"] in cgroup:
                    if f["h"] == cpick and _set_field(scope, f, Answer(True, "owner-location"), resume):
                        filled += 1; progressed = True
                        rec(f, "checked", "owner-location", "filled")
                    else:
                        rec(f, "left unchecked", "owner-location", "skipped" if f["h"] != cpick else "could not set")
                    done.add(K(f))
        for f in fields:
            if K(f) in done:
                continue
            label = f["label"] or f["name"]
            if f["type"] == "file":
                files = [x for x in fields if x["type"] == "file"]
                text = f"{f['label']} {f['name']} {f.get('ctx', '')}"
                labeled = [x for x in files if re.search(r"resume|\bcv\b|curriculum", f"{x['label']} {x['name']} {x.get('ctx', '')}", re.I)]
                if re.search(r"cover letter|transcript|portfolio|writing sample", text, re.I) and not re.search(r"resume|\bcv\b", text, re.I):
                    is_resume = False
                elif labeled:
                    is_resume = f is labeled[0]
                else:
                    is_resume = f is files[0]               # resume is conventionally the first upload
                if is_resume:
                    if _set_field(scope, f, Answer(resume, "resume"), resume):
                        filled += 1; done.add(K(f)); progressed = True
                        rec(f, "(tailored resume PDF uploaded)", "resume", "filled", file_sha256=_file_sha(resume), file_name=Path(resume).name,
                            upload=_upload_rule(scope))
                    else:                                    # upload integrity: a resume that was not attached, or not the right file, holds the form
                        rec(f, "", "resume", "could not set", file_name=Path(resume).name if resume else "", upload=_upload_rule(scope))
                        (hold_req if f["required"] else hold_opt).append(f"{label} (could not set)"); done.add(K(f))
                    continue
                if cover and not NOT_COVER.search(text):         # every other upload slot gets the cover letter PDF
                    if _set_field(scope, f, Answer(cover, "cover-letter"), cover):
                        filled += 1; done.add(K(f)); progressed = True
                        rec(f, "(cover letter PDF uploaded)", "cover-letter", "filled", file_sha256=_file_sha(cover), file_name=Path(cover).name,
                            upload=_upload_rule(scope))
                        continue
                rec(f, "", "none", "held" if f["required"] else "skipped")
                (hold_req if f["required"] else hold_opt).append(label)
                done.add(K(f)); continue
            if f.get("value"):                    # already prefilled (e.g. by the ATS resume parser): overwrite below
                pass
            ans = None
            if f["type"] == "combobox" and not f.get("options"):
                opts = _peek_options(scope, f["h"])            # option-based rules (marketing, EEO, bands) can only fire once the choices are known
                if opts:
                    f = {**f, "options": opts}                 # the assistant needs the real options too: it may only answer with one of them
                    ans = resolve(f, profile)
            if ans is None:
                ans = resolve(f, profile)
            if ans is None and f["required"] and assist is not None and not fd.COND_Q.match(label or ""):     # let the model try required questions only (never 'If "X" was selected...' ones: it answers N/A)
                ans = assist(f)
            later = f["type"] == "combobox" and not f["required"] and _pass < 2      # an optional dropdown may be disabled until an earlier answer
            if later and ans is None and not f.get("options"):                     # (e.g. race after Hispanic/Latino): try it again on the next pass
                pending[K(f)] = (f, None); continue
            if f["type"] == "combobox" and ans is None:
                rec(f, "", "none", "held" if f["required"] else "skipped")
                (hold_req if f["required"] else hold_opt).append(label); done.add(K(f)); continue
            if ans is None or ans.value in (None, ""):
                if f["type"] == "checkbox" and not f["required"]:
                    done.add(K(f)); continue
                req = f["required"] and not fd.COND_Q.match(label or "")       # 'If "X" was selected, please explain...' applies only to a choice we did not make
                rec(f, "", "none", "held" if req else "skipped")
                (hold_req if req else hold_opt).append(label); done.add(K(f)); continue
            if _set_field(scope, f, ans, resume):
                filled += 1; done.add(K(f)); progressed = True
                rec(f, ("checked" if ans.value else "left unchecked") if f["type"] == "checkbox" else ans.value, ans.rule, "filled", **({"auth": ans.auth} if getattr(ans, "auth", None) else {}))
            elif later:
                pending[K(f)] = (f, ans); continue                               # not taken yet: the next pass tries again, then records it
            else:
                rec(f, ans.value, ans.rule, "could not set", **({"auth": ans.auth} if getattr(ans, "auth", None) else {}))
                (hold_req if f["required"] else hold_opt).append(f"{label} (could not set)"); done.add(K(f))
        if not progressed:
            break
        scope.wait_for_timeout(400)
    for k, then in shown_at.items():                     # a later answer must not have changed an earlier one (it once turned Hispanic/Latino "No" into "Decline")
        if not k.startswith("k"):
            continue
        try:
            loc = scope.locator(f'[data-jobai-key="{k}"]')
            now = loc.first.evaluate(SHOWN_JS, timeout=2000) if loc.count() else None
        except Exception:  # noqa: BLE001 - unreadable now counts as gone
            now = None
        if now is not None and _norm_choice(now) == _norm_choice(then):
            continue
        row = next((r for r in reversed(qa) if r.get("key") == k and r.get("status") == "filled"), None)
        if row is None:
            continue
        row["status"], row["readback"] = "changed after it was set", ("gone" if now is None else "changed")
        filled -= 1
        hold_req.append(f"{row['question']} (changed after it was set)")      # held for the owner, whatever the field's required flag
    for k, (f, ans) in pending.items():                   # deferred and never taken: report them like any other unfilled optional field
        if k in done:
            continue
        label = f["label"] or f["name"]
        if ans is None:
            rec(f, "", "none", "skipped"); hold_opt.append(label)
        else:
            rec(f, ans.value, ans.rule, "could not set"); hold_opt.append(f"{label} (could not set)")
    return filled, hold_req, hold_opt
