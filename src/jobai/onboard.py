"""`jobai init`: first-run onboarding. Interactive and resumable, or non-interactive with --answers file.yml (for AI assistants and tests).

What it writes, all inside the JobAI home folder (mode 700; files mode 600):
  config.toml      operational settings: applicant email, caps, allowed ATS, AUTO_SUBMIT off, sqlite store, LLM provider, dashboard on 127.0.0.1
  profile.yml      a DRAFT profile: only the facts the user confirmed or typed. Anything not confirmed stays empty.
  resumes/         a copy of the imported resume and its extracted text
  onboarding.json  which sections are done, so an interrupted run continues where it stopped

Rules:
  * Fields proposed from the resume are shown one by one; each is kept only when the user confirms or edits it.
  * Work authorization, sponsorship, visa and self-identification are asked explicitly, with "I'd rather not say" and "ask me each time"
    options. They are NEVER read from the resume. Unanswered means empty, and the engine holds an application that needs them.
  * Nothing is sent anywhere, no approval is recorded and no submission is enabled. The writing policy chosen here is recorded as a request;
    the user applies it with the writing-policy command printed at the end."""
from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from .home import jobai_home
from .maint import load_config_file

ASK, DECLINE = "ask_each_time", "decline_to_answer"
SECTIONS = ("config", "resume", "work_authorization", "self_id", "preferences", "writing_policy", "gmail", "llm")
LLM_PROVIDERS = ("none", "anthropic", "openai", "ollama", "vertex")
RESUME_FIELDS = ("name", "email", "phone", "location", "linkedin", "github", "website")
LIST_FIELDS = ("skills", "education")
LIST_SEP = {"education": ";"}          # an education line has commas of its own ("State University, B.S. Statistics, 2025")
WORK_AUTH = {
    "work_country": "Which country (or countries) are you applying to work in?",
    "authorized_to_work": "Are you legally authorized to work there? (yes/no)",
    "requires_sponsorship_now": "Will you need employer visa sponsorship to start the job? (yes/no)",
    "requires_sponsorship_future": "Will you need visa sponsorship in the future? (yes/no)",
    "visa_status": "Your current status, in your own words (for example citizen, permanent resident, a named visa)",
}
SELF_ID = {"gender": "Gender", "race_ethnicity": "Race / ethnicity", "hispanic_latino": "Hispanic or Latino (yes/no)", "veteran": "Protected veteran status",
           "disability": "Disability status"}
DEFAULT_CONFIG = {"applicant_email": "", "store": "sqlite", "auto_submit": False, "daily_cap": 3, "total_limit": 10, "allowed_ats": ["greenhouse"], "update_check": False}


def known_ats() -> set[str]:
    try:
        from .sourcing import ACCOUNT_ATS, AUTO_ATS, MANUAL_ATS
        return set(AUTO_ATS) | set(ACCOUNT_ATS) | set(MANUAL_ATS)
    except Exception:  # noqa: BLE001 - a missing optional dependency must not break onboarding
        return {"greenhouse", "lever", "ashby", "smartrecruiters", "workable", "jazzhr", "rippling", "jobvite", "pinpoint", "paylocity", "bamboohr",
                "breezy", "recruitee", "teamtailor", "workday", "icims", "oracle", "successfactors", "taleo"}


def writing_categories() -> tuple[str, ...]:
    from .writing_policy import CATEGORIES
    return CATEGORIES


# --- files ------------------------------------------------------------------------------------------------------------------------------------------
def _private_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    return json.dumps("" if v is None else str(v), ensure_ascii=False)        # a JSON string is a valid TOML basic string


def dump_toml(d: dict) -> str:
    lines = ["# JobAI configuration, written by `jobai init`. Secrets never go in this file.", ""]
    lines += [f"{k} = {_toml_value(v)}" for k, v in d.items() if not isinstance(v, dict)]
    for k, v in d.items():
        if isinstance(v, dict):
            lines += ["", f"[{k}]"] + [f"{kk} = {_toml_value(vv)}" for kk, vv in v.items()]
    return "\n".join(lines) + "\n"


def ensure_home(home: Path) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(home, 0o700)
    return home


# --- resume import ----------------------------------------------------------------------------------------------------------------------------------
def extract_text(path: Path) -> tuple[str, str]:
    """(text, problem). PDF via pdftotext (or pypdf if installed), DOCX by reading its XML, TeX with commands stripped, anything else as text."""
    suf = path.suffix.lower()
    try:
        if suf == ".pdf":
            if shutil.which("pdftotext"):
                r = subprocess.run(["pdftotext", "-layout", str(path), "-"], capture_output=True, text=True, timeout=60, encoding="utf-8", errors="replace")
                return (r.stdout, "") if r.returncode == 0 else ("", "pdftotext could not read the PDF")
            try:
                from pypdf import PdfReader
                return "\n".join(p.extract_text() or "" for p in PdfReader(str(path)).pages), ""
            except ImportError:
                return "", "pdftotext is not installed, so the PDF text could not be read; you can type the fields instead"
        if suf == ".docx":
            with zipfile.ZipFile(path) as z:
                xml = z.read("word/document.xml").decode("utf-8", "replace")
            xml = re.sub(r"</w:p>|<w:br/>", "\n", xml)
            return html.unescape(re.sub(r"<[^>]+>", "", xml)), ""
        text = path.read_text(encoding="utf-8", errors="replace")
        if suf == ".tex":
            text = re.sub(r"(?<!\\)%.*", "", text)
            text = re.sub(r"\\(?:href)\{([^}]*)\}\{([^}]*)\}", r"\2 \1", text)
            text = re.sub(r"\\[a-zA-Z@]+\*?(\[[^\]]*\])?", " ", text)
            text = re.sub(r"[{}]", " ", text).replace("\\\\", "\n")
        return text, ""
    except (OSError, zipfile.BadZipFile, KeyError, subprocess.SubprocessError) as e:
        return "", f"could not read {path.name}: {type(e).__name__}"


def propose_fields(text: str) -> dict:
    """Candidate profile fields from resume text. Only contact facts, skills and education lines; never work authorization or self-ID."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    p: dict = {}
    if lines and len(lines[0]) <= 60 and not re.search(r"[@\d|]", lines[0]):
        p["name"] = " ".join(lines[0].split())
    if m := re.search(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", text):
        p["email"] = m.group(0)
    if m := re.search(r"(\+?\(?\d[\d\s().-]{8,}\d)", text):           # keeps the opening parenthesis of "(555) 010-4477"
        p["phone"] = " ".join(m.group(1).split())
    for key, rx in (("linkedin", r"(?:https?://)?(?:www\.)?linkedin\.com/in/[\w-]+/?"), ("github", r"(?:https?://)?(?:www\.)?github\.com/[\w-]+/?")):
        if m := re.search(rx, text, re.I):
            p[key] = m.group(0)
    for i, ln in enumerate(lines):
        if re.fullmatch(r"(technical\s+)?skills:?", ln, re.I) and i + 1 < len(lines):
            p["skills"] = [s.strip() for s in re.split(r"[,;|•]", " ".join(lines[i + 1:i + 4])) if 1 < len(s.strip()) <= 40][:30]
            break
        if m := re.match(r"(?:technical\s+)?skills?\s*[:\-]\s*(.+)", ln, re.I):
            p["skills"] = [s.strip() for s in re.split(r"[,;|•]", m.group(1)) if 1 < len(s.strip()) <= 40][:30]
            break
    edu = [ln for ln in lines if re.search(r"\b(university|college|institute|school of)\b", ln, re.I)][:3]
    if edu:
        p["education"] = edu
    return p


def import_resume(home: Path, src: Path) -> tuple[dict, str, str]:
    """Copy the resume into home/resumes and extract its text. (record, text, problem)."""
    src = Path(src).expanduser()
    if not src.is_file():
        return {}, "", f"{src} is not a file"
    dest = home / "resumes" / src.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(dest.parent, 0o700)
    shutil.copyfile(src, dest)
    os.chmod(dest, 0o600)
    text, problem = extract_text(dest)
    if text and dest.suffix.lower() not in (".txt", ".md"):
        _private_write(dest.with_suffix(dest.suffix + ".txt"), text)
    rec = {"file": f"resumes/{src.name}", "imported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "text_extracted": bool(text)}
    return rec, text, problem


# --- prompting --------------------------------------------------------------------------------------------------------------------------------------
class Prompter:
    def __init__(self, input_fn=input, say=print):
        self.input, self.say = input_fn, say

    def text(self, q: str, default: str = "") -> str:
        a = self.input(f"{q}{f' [{default}]' if default else ''}: ").strip()
        return a or default

    def yesno(self, q: str, default: bool = False) -> bool:
        a = self.input(f"{q} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
        return default if not a else a in ("y", "yes")

    def number(self, q: str, default: int, lo: int, hi: int) -> int:
        while True:
            a = self.text(q, str(default))
            if a.isdigit() and lo <= int(a) <= hi:
                return int(a)
            self.say(f"  enter a whole number from {lo} to {hi}")

    def items(self, q: str, default: list | None = None, sep: str = ",") -> list[str]:
        """A list typed on one line. `sep` is ";" for entries that contain commas themselves (an education line)."""
        a = self.text(q + (" (comma-separated)" if sep == "," else f" (separate entries with '{sep}')"), f"{sep} ".join(default or []))
        return [x.strip() for x in a.split(sep) if x.strip()]

    def sensitive(self, q: str, current=None) -> str | None:
        """An explicit answer, 'decline' (I'd rather not say), 'ask' (ask me each time) or blank (leave empty)."""
        self.say(f"\n{q}")
        a = self.text("  answer, or  d = I'd rather not say,  a = ask me each time,  Enter = leave empty", current or "")
        return {"d": DECLINE, "a": ASK}.get(a.lower(), a) or None


# --- sections ---------------------------------------------------------------------------------------------------------------------------------------
def _validate_config(c: dict) -> dict:
    email = c.get("applicant_email") or ""
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise ValueError(f"applicant_email '{email}' is not an email address")
    for k, hi in (("daily_cap", 10), ("total_limit", 50)):
        v = c.get(k)
        if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= hi:
            raise ValueError(f"{k} must be a whole number from 1 to {hi}")
    ats = [str(a).strip().lower() for a in (c.get("allowed_ats") or [])]
    if not ats or set(ats) - known_ats():
        raise ValueError(f"allowed_ats must be a non-empty list of known ATS names (unknown: {sorted(set(ats) - known_ats())})")
    c["allowed_ats"] = list(dict.fromkeys(ats))
    return c


def section_config(conf: dict, home: Path, ans: dict | None, ui: Prompter | None) -> None:
    base = {**DEFAULT_CONFIG, **{k: v for k, v in conf.items() if not isinstance(v, dict)}}
    if ans is not None:
        lim = ans.get("limits") or {}
        base.update(applicant_email=ans.get("applicant_email", base["applicant_email"]), daily_cap=lim.get("daily_cap", base["daily_cap"]),
                    total_limit=lim.get("total_limit", base["total_limit"]), allowed_ats=lim.get("allowed_ats", base["allowed_ats"]))
    else:
        ui.say("\n== Basics ==\nThe applicant email is the address used on application forms (and, if you connect Gmail, the inbox JobAI reads).")
        base["applicant_email"] = ui.text("Applicant email", base["applicant_email"])
        ui.say("Caps limit how many applications can ever be submitted: per day, and in total for the first trial.")
        base["daily_cap"] = ui.number("Daily cap", base["daily_cap"], 1, 10)
        base["total_limit"] = ui.number("Total limit", base["total_limit"], 1, 50)
        base["allowed_ats"] = ui.items("Allowed application platforms (Greenhouse is the best tested)", base["allowed_ats"])
    base["auto_submit"] = False                                                   # never turned on here, whatever the answers say
    base["store"] = "sqlite"
    base.setdefault("sqlite_path", str(home / "jobai.sqlite"))
    base.setdefault("data_dir", str(home / "data"))
    sub = {k: v for k, v in conf.items() if isinstance(v, dict)}                # later sections' tables are kept
    conf.clear()
    conf.update(_validate_config(base))
    conf.update(sub)


def section_resume(prof: dict, home: Path, ans: dict | None, ui: Prompter | None) -> None:
    ident = prof.setdefault("identity", {k: "" for k in RESUME_FIELDS})
    src = (ans or {}).get("resume") if ans is not None else ui.text("\n== Resume ==\nPath to your resume (PDF, DOCX, TeX or text; Enter to skip)")
    proposed: dict = {}
    if src:
        rec, text, problem = import_resume(home, Path(src))
        if problem:
            (ui.say if ui else print)(f"  note: {problem}")
        if rec:
            prof["resume"] = rec
        proposed = propose_fields(text) if text else {}
    confirmed = set(prof.get("confirmed_fields") or [])
    if ans is not None:
        accept = set(ans.get("confirm_resume_fields") or [])
        explicit = ans.get("profile") or {}
        for f in RESUME_FIELDS + LIST_FIELDS:
            if f in explicit:
                val = explicit[f]
            elif f in accept and f in proposed:
                val = proposed[f]
            else:
                continue
            (prof.__setitem__(f, list(val or [])) if f in LIST_FIELDS else ident.__setitem__(f, str(val or "")))
            confirmed.add(f)
    else:
        if proposed:
            ui.say("Each field below was read from your resume. Confirm it (y), edit it (e), or leave it empty (n). Nothing unconfirmed is kept.")
        else:
            ui.say("Nothing could be read from a resume, so type each field yourself (Enter leaves it empty).")
        for f in RESUME_FIELDS + LIST_FIELDS:
            cur = prof.get(f) if f in LIST_FIELDS else ident.get(f)
            guess = proposed.get(f)
            sep = LIST_SEP.get(f, ",")
            shown = f"{sep} ".join(guess) if isinstance(guess, list) else guess
            if guess:
                a = ui.text(f"  {f}: {shown}   (y/e/n)", "n").lower()
                if a == "y":
                    val = guess
                elif a == "e":
                    val = ui.items(f"  {f}", guess, sep) if f in LIST_FIELDS else ui.text(f"  {f}", shown)
                else:
                    val = [] if f in LIST_FIELDS else ""
            else:
                val = ui.items(f"  {f}", cur, sep) if f in LIST_FIELDS else ui.text(f"  {f} (Enter to leave empty)", cur or "")
            (prof.__setitem__(f, list(val)) if f in LIST_FIELDS else ident.__setitem__(f, val))
            (confirmed.add(f) if val else confirmed.discard(f))
    prof.setdefault("skills", [])
    prof.setdefault("education", [])
    prof["confirmed_fields"] = sorted(confirmed)


def _sensitive_section(prof: dict, key: str, questions: dict, ans: dict | None, ui: Prompter | None, intro: str) -> None:
    cur = prof.setdefault(key, {k: None for k in questions})
    ask = set(prof.get("ask_each_time") or [])
    given = (ans or {}).get(key) or {}
    if ui is not None:
        ui.say(intro)
    for k, q in questions.items():
        if ans is not None:
            v = given.get(k)
            v = None if v in (None, "") else ({"ask": ASK, "decline": DECLINE}.get(str(v).lower(), v))
        else:
            v = ui.sensitive(q, cur.get(k) if cur.get(k) not in (None, ASK) else None)
        if isinstance(v, bool):
            v = "yes" if v else "no"
        if v == ASK:
            cur[k] = None
            ask.add(f"{key}.{k}")
        else:
            cur[k] = v
            ask.discard(f"{key}.{k}")
    prof["ask_each_time"] = sorted(ask)


def section_work_authorization(prof, home, ans, ui) -> None:
    _sensitive_section(prof, "work_authorization", WORK_AUTH, ans, ui,
                       "\n== Work authorization ==\nThese are never guessed from your resume. Applications that ask a question you leave empty, or mark "
                       "'ask me each time', are held for you to answer.")


def section_self_id(prof, home, ans, ui) -> None:
    _sensitive_section(prof, "self_id", SELF_ID, ans, ui,
                       "\n== Voluntary self-identification (optional) ==\nThese are voluntary. Today's engine still answers them only after you approve "
                       "the choices for each job, so what you enter here is your stated preference.")


def section_preferences(prof, home, ans, ui) -> None:
    cur = prof.setdefault("preferences", {"titles": [], "locations": [], "remote": "any", "seniority": [], "salary_floor": None,
                                          "excluded_companies": [], "excluded_hosts": []})
    if ans is not None:
        cur.update({k: v for k, v in (ans.get("preferences") or {}).items() if k in cur})
    else:
        ui.say("\n== Job preferences ==")
        cur["titles"] = ui.items("Job titles to look for", cur["titles"])
        cur["locations"] = ui.items("Locations", cur["locations"])
        cur["remote"] = ui.text("Remote: any / remote / hybrid / onsite", cur["remote"]).lower()
        cur["seniority"] = ui.items("Seniority levels (for example intern, entry, mid, senior)", cur["seniority"])
        s = ui.text("Salary floor (a number, Enter for none)", str(cur["salary_floor"] or ""))
        cur["salary_floor"] = int(s) if s.isdigit() else None
        cur["excluded_companies"] = ui.items("Companies never to apply to", cur["excluded_companies"])
        cur["excluded_hosts"] = ui.items("Job-site hosts never to use", cur["excluded_hosts"])
    if cur.get("remote") not in ("any", "remote", "hybrid", "onsite"):
        raise ValueError("preferences.remote must be any, remote, hybrid or onsite")
    sf = cur.get("salary_floor")
    if sf is not None and (isinstance(sf, bool) or not isinstance(sf, int) or sf < 0):
        raise ValueError("preferences.salary_floor must be a positive whole number or empty")


def section_writing_policy(conf, ans, ui) -> None:
    cats = writing_categories()
    auto: list[str] = []
    mw = 200
    if ans is not None:
        wp = ans.get("writing_policy", "hold")
        if isinstance(wp, dict):
            auto, mw = list(wp.get("auto") or []), int(wp.get("max_words", 200))
    else:
        ui.say("\n== Writing policy ==\nJobAI can draft long answers (cover letters, 'why this company', career goals, other text boxes). By default every "
               f"generated text is HELD for your approval before it is submitted. Categories: {', '.join(cats)}.")
        if ui.yesno("Allow some categories to be used without a per-job approval?", False):
            auto = ui.items("Categories to allow", [])
            mw = ui.number("Maximum words for such answers", 150, 20, 400)
    bad = [c for c in auto if c not in cats]
    if bad:
        raise ValueError(f"unknown writing categories {bad}; allowed {cats}")
    if not 20 <= mw <= 400:
        raise ValueError("writing_policy.max_words must be from 20 to 400")
    conf["writing_policy"] = {"requested_auto": auto, "max_words": mw, "applied": False}


def section_gmail(conf, ans, ui) -> None:
    if ans is not None:
        want = bool((ans.get("gmail") or {}).get("enabled", False))
    else:
        ui.say("\n== Gmail (optional) ==\nConnecting Gmail lets JobAI find confirmation emails and recruiter replies. You create your own Google OAuth client; "
               "see docs/gmail.md.")
        want = ui.yesno("Do you plan to connect Gmail?", False)
    conf["gmail"] = {"enabled": want}


def section_llm(conf, ans, ui) -> None:
    if ans is not None:
        prov = str((ans.get("llm") or {}).get("provider", "none")).lower()
    else:
        ui.say("\n== Language model (optional) ==\nWithout one (provider none) JobAI uses deterministic rules only. API keys are never stored in config.toml.")
        prov = ui.text(f"Provider: {' / '.join(LLM_PROVIDERS)}", (conf.get("llm") or {}).get("provider", "none")).lower()
    if prov not in LLM_PROVIDERS:
        raise ValueError(f"llm.provider must be one of {LLM_PROVIDERS}")
    conf["llm"] = {"provider": prov}


# --- driver -----------------------------------------------------------------------------------------------------------------------------------------
def _load_state(home: Path) -> dict:
    try:
        return json.loads((home / "onboarding.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"done": []}


def _load_profile(home: Path) -> dict:
    p = home / "profile.yml"
    if not p.exists():
        return {}
    import yaml
    return yaml.safe_load(p.read_text(encoding="utf-8")) or {}


def _save(home: Path, conf: dict, prof: dict, state: dict) -> None:
    import yaml
    conf.setdefault("dashboard", {"host": "127.0.0.1", "port": 8080})
    _private_write(home / "config.toml", dump_toml(conf))
    prof["status"] = "draft"
    prof["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    _private_write(home / "profile.yml", "# JobAI profile (draft). Only facts you confirmed are here; edit freely.\n" + yaml.safe_dump(prof, sort_keys=False, allow_unicode=True))
    _private_write(home / "onboarding.json", json.dumps(state, indent=1))


def load_answers(path: Path) -> dict:
    text = Path(path).read_text(encoding="utf-8")
    if Path(path).suffix.lower() == ".json":
        d = json.loads(text)
    else:
        import yaml
        d = yaml.safe_load(text)
    if not isinstance(d, dict):
        raise ValueError("the answers file must be a mapping")
    return d


def run(home: Path | None = None, answers: dict | None = None, restart: bool = False, input_fn=input, say=print) -> dict:
    """Run (or continue) onboarding. Returns {"home", "config", "profile", "done"}. Raises ValueError for invalid answers."""
    home = ensure_home(Path(home or jobai_home()))
    state = {"done": []} if restart else _load_state(home)
    conf = {} if restart else load_config_file(home)[0]
    prof = {} if restart else _load_profile(home)
    ui = None if answers is not None else Prompter(input_fn, say)
    if ui and state["done"] and len(state["done"]) < len(SECTIONS) and not ui.yesno(f"Continue the setup you started ({len(state['done'])} of {len(SECTIONS)} sections done)?", True):
        state = {"done": []}
    if ui and len(state["done"]) == len(SECTIONS):
        if not ui.yesno("Setup is complete. Review every section again (current answers are the defaults)?", False):
            return {"home": home, "config": conf, "profile": prof, "done": state["done"]}
        state = {"done": []}
    if answers is not None:
        state = {"done": []}                                                       # an answers file is applied whole
    steps = {"config": lambda: section_config(conf, home, answers, ui), "resume": lambda: section_resume(prof, home, answers, ui),
             "work_authorization": lambda: section_work_authorization(prof, home, answers, ui), "self_id": lambda: section_self_id(prof, home, answers, ui),
             "preferences": lambda: section_preferences(prof, home, answers, ui), "writing_policy": lambda: section_writing_policy(conf, answers, ui),
             "gmail": lambda: section_gmail(conf, answers, ui), "llm": lambda: section_llm(conf, answers, ui)}
    for name in SECTIONS:
        if name in state["done"]:
            continue
        steps[name]()
        state["done"].append(name)
        _save(home, conf, prof, state)                                             # after every section, so an interrupted run resumes here
    try:
        import jobai.profile as _p  # noqa: F401 - validated by the profile module when this version has it
    except ImportError:
        say("note: this version has no profile loader yet; profile.yml was written and `jobai doctor` checks it directly")
    say(summary(home, conf, prof))
    return {"home": home, "config": conf, "profile": prof, "done": state["done"]}


SKILLS_EMPTY_WARNING = ("  WARNING: your profile lists no skills. Every job is scored on the skills in profile.yml, so with none every job scores 0 "
                        "and NONE will be selected. Add them under `skills:` in profile.yml (or rerun: jobai init --restart and confirm the skills line).")


def _skill_list(prof: dict) -> list[str]:
    s = (prof or {}).get("skills")
    return [str(x).strip() for x in s if str(x).strip()] if isinstance(s, list) else []


def summary(home: Path, conf: dict, prof: dict) -> str:
    ident = prof.get("identity") or {}
    wa = prof.get("work_authorization") or {}
    wp = conf.get("writing_policy") or {}
    empty_wa = [k for k, v in wa.items() if v in (None, "")]
    lines = [f"\nJobAI is set up in {home}",
             f"  applicant email   {conf.get('applicant_email') or '(empty: set it before applying)'}",
             f"  caps              {conf.get('daily_cap')} per day, {conf.get('total_limit')} in total; platforms {', '.join(conf.get('allowed_ats') or [])}",
             f"  profile           draft; confirmed: {', '.join(prof.get('confirmed_fields') or []) or 'nothing yet'}",
             f"  name / phone      {ident.get('name') or '(empty)'} / {ident.get('phone') or '(empty)'}",
             f"  work authorization {'complete' if not empty_wa else 'empty: ' + ', '.join(empty_wa) + ' (applications asking these are held)'}",
             "  writing policy    hold everything" + (f" (you asked to allow {', '.join(wp['requested_auto'])}; not applied yet)" if wp.get("requested_auto") else ""),
             f"  Gmail             {'planned: follow docs/gmail.md' if (conf.get('gmail') or {}).get('enabled') else 'not connected'}",
             f"  language model    {(conf.get('llm') or {}).get('provider', 'none')}",
             "",
             "Real submissions are OFF. AUTO_SUBMIT is false, so apply runs fill forms and stop before Submit (dry runs).",
             "Nothing is submitted until YOU choose one of these explicitly:",
             "  * one application at a time:  jobai local-submit-approve --id=<job id> --by='<you, where>'  then  jobai local-submit --id=<job id>",
             "    (needs production paused, a clean local-prepare with QA PASS, and expires after 2 hours)",
             "  * scheduled runs: set auto_submit = true / AUTO_SUBMIT=true yourself, and start a pilot from the dashboard to keep the caps above",
             "Next: jobai doctor   then   jobai serve   (dashboard on http://127.0.0.1:8080)"]
    if wp.get("requested_auto"):
        lines.insert(-1, f"To apply your writing policy: jobai writing-policy approve --auto={','.join(wp['requested_auto'])} --max-words={wp.get('max_words', 200)} --by='<you>, terminal'")
    if (conf.get("gmail") or {}).get("enabled"):
        lines.insert(-1, "To connect Gmail: follow docs/gmail.md (python scripts/gmail_auth.py --local <client_secret.json>; "
                         f"the token goes to {home / 'secrets' / 'gmail_token.json'}, mode 600)")
    if not _skill_list(prof):
        lines += ["", SKILLS_EMPTY_WARNING.strip()]                  # last, so it is the line the user sees when init ends
    return "\n".join(lines)
