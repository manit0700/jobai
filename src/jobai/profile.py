"""The applicant's own facts, loaded from files the applicant writes (one installation = one person).

Where the files live (profile_dir): $JOBAI_PROFILE_DIR if set; else $JOBAI_HOME/profile/ when it holds a profile.yml; else $JOBAI_HOME itself, where
`jobai init` (onboard.py) writes profile.yml. $JOBAI_HOME defaults to ~/.jobai.
  profile.yml  who the applicant is. Onboard's schema is the canonical one (status, identity, skills, education, confirmed_fields,
               work_authorization, self_id, ask_each_time, preferences, resume); this module adds address, current_role, standing_answers,
               signature, intro, kb_sources, employment_history and reply_drafts, and extra keys inside work_authorization, self_id,
               preferences and resume (see examples/). `skills` is also the match-scoring skill list (filters.MY_SKILLS) and
               preferences.graduating_class the graduating-class filter (filters.OLD_CLASS); both are optional.
  bank.yml     what the resume and messages may say: summaries, skill groups, projects, experience, track mappings,
               capability and fit notes, interview-prep blurbs, outreach and follow-up lines
Per-user data files (resume template, immigration owner rules, unresolved pilot list, evidence manifest) are looked up in the same folder first
and fall back to the copies bundled in src/jobai/data/ (wave C removes the bundled personal copies from the public export).

SAFETY: work authorization, sponsorship, citizenship, visa, CPT/OPT/EAD and self-identification values NEVER get a default. A value that is
missing, empty, "decline_to_answer", "ask_each_time", or listed in ask_each_time reads as None, and the answer and eligibility code then
holds the question for the owner. A yes/no field holding anything but a clear yes or no also reads as None. Nothing falls back to anyone
else's facts. Nothing here writes anywhere except export_current(dest_dir), which writes only where it is told and never overwrites."""
from __future__ import annotations

import os
import re
import shutil
from datetime import date
from pathlib import Path

import yaml

SCHEMA_VERSION = 1
PROFILE_FILE, BANK_FILE = "profile.yml", "bank.yml"
ASK, DECLINE = "ask_each_time", "decline_to_answer"          # onboard.py's markers: both mean "hold the question for me"
BUNDLED_DATA = Path(__file__).parent / "data"
DATA_FILES = {"resume_template": "master_resume.tex", "immigration_owner_rules": "immigration_owner_rules.json",
              "pilot_unresolved": "pilot_unresolved.json", "evidence_manifest": "evidence_manifest.json"}
DEV_FIXTURE = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "profile_dev"     # private: absent from a public export

# build_profile keys that must never be defaulted (work authorization and self-ID). A missing one stays None and the question is held.
WORK_AUTH_FIELDS = ("authorized_to_work_us", "requires_sponsorship", "us_citizen", "us_person", "clearance", "citizenship_country", "citizenship_text",
                    "has_ead", "cpt_opt_authorized", "sponsorship_needed_now", "opt_eligible_to_apply", "cpt_opt_applied", "authorized_at_future_start")
SELF_ID_FIELDS = ("gender", "hispanic", "transgender", "disability", "veteran")
# eligibility.EMPLOYMENT_FACTS keys and immigration.DEFAULT_FACTS keys: the key set is fixed by the code, the values come only from profile.yml
EMPLOYMENT_FACT_KEYS = ("citizenship", "us_immigration_status", "ead", "cpt", "opt", "opt_plan", "opt_eligible_to_apply", "cpt_opt_applications_filed",
                        "sponsorship_needed_now", "authorization_for_a_start_after_graduation", "current_unrestricted_us_work_authorization",
                        "future_sponsorship", "owner_verified_on")
# older spellings of EMPLOYMENT_FACT_KEYS, still read from an existing profile.yml (the new key wins when both are present)
EMPLOYMENT_FACT_ALIASES = {"authorization_for_a_start_after_may_2027": "authorization_for_a_start_after_graduation"}
IMMIGRATION_FACT_KEYS = ("citizenship_countries", "immigration_status", "permanent_resident", "cpt_status", "cpt_application_status", "cpt_start", "cpt_end",
                         "opt_status", "opt_application_status", "current_offcampus_employment_authorization", "employment_authorization_plan",
                         "opt_ead_start", "opt_ead_end", "ead_held", "stem_opt_status", "stem_opt_ead_start", "stem_opt_ead_end", "stem_opt_eligible",
                         "opt_eligible_to_apply", "cpt_opt_applications_filed", "expected_graduation", "sponsorship_needed_now", "sponsorship_needed_future",
                         "sponsorship_type_future", "sponsorship_plan", "willing_to_relocate", "relocation_scope", "preferred_locations")
_MAPPINGS = ("identity", "address", "current_role", "preferences", "standing_answers", "signature", "intro", "resume", "work_authorization", "self_id",
             "kb_sources", "employment_history", "reply_drafts")
_LISTS = ("skills", "confirmed_fields", "ask_each_time")
_US = re.compile(r"^\s*(the\s+)?(u\.?s\.?a?\.?|united states( of america)?)\s*$", re.I)


class ProfileError(ValueError):
    """profile.yml or bank.yml is not in the expected shape."""


def jobai_home() -> Path:
    """The installation's home folder. Swap for jobai.home.jobai_home() once that lands (same rule: $JOBAI_HOME, else ~/.jobai)."""
    return Path(os.environ.get("JOBAI_HOME") or Path.home() / ".jobai").expanduser()


def profile_dir() -> Path:
    if os.environ.get("JOBAI_PROFILE_DIR"):
        return Path(os.environ["JOBAI_PROFILE_DIR"]).expanduser()
    home = jobai_home()
    return home / "profile" if (home / "profile" / PROFILE_FILE).exists() else home


def data_file(kind: str) -> Path:
    """A per-user data file: the applicant's own copy in the profile folder, else the bundled one."""
    name = DATA_FILES[kind]
    own = profile_dir() / name
    return own if own.exists() else BUNDLED_DATA / name


def _read_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise ProfileError(f"{path}: not valid YAML ({e})") from e
    if not isinstance(data, dict):
        raise ProfileError(f"{path}: the top level must be a mapping")
    v = data.get("schema_version", SCHEMA_VERSION)          # onboard's draft has no schema_version: it is version 1
    if v != SCHEMA_VERSION:
        raise ProfileError(f"{path}: schema_version {v!r} is not supported (expected {SCHEMA_VERSION})")
    return data


def _validate_profile(data: dict, path: Path) -> dict:
    for s in _MAPPINGS:
        if data.get(s) is not None and not isinstance(data[s], dict):
            raise ProfileError(f"{path}: section {s!r} must be a mapping")
    for s in _LISTS:
        if data.get(s) is not None and not isinstance(data[s], list):
            raise ProfileError(f"{path}: {s!r} must be a list")
    edu = data.get("education")
    if edu is not None and not isinstance(edu, list):
        raise ProfileError(f"{path}: 'education' must be a list (entries are mappings, or plain text lines from the resume import)")
    return data


def _held(v) -> bool:
    return v is None or (isinstance(v, str) and (v.strip() == "" or v.strip().lower() in (ASK, DECLINE)))


class Profile:
    """One applicant's profile.yml + bank.yml. Read-only."""

    def __init__(self, directory: Path | str | None):
        self.dir = Path(directory) if directory else None
        self.data = _validate_profile(_read_yaml(self.dir / PROFILE_FILE), self.dir / PROFILE_FILE) if self.dir else {}
        self.bank = _read_yaml(self.dir / BANK_FILE) if self.dir else {}
        self.ask_each_time = {str(x) for x in (self.data.get("ask_each_time") or [])}

    def get(self, dotted: str, default=None):
        """A value by dotted path. Missing, empty, declined, or ask-each-time values all read as `default` (the question is held)."""
        if dotted in self.ask_each_time or any(dotted.startswith(a + ".") for a in self.ask_each_time):
            return default
        cur = self.data
        for part in dotted.split("."):
            if not isinstance(cur, dict) or _held(cur.get(part)):
                return default
            cur = cur[part]
        return cur

    def section(self, name: str) -> dict:
        v = self.data.get(name)
        return v if isinstance(v, dict) else {}

    def education(self) -> dict:
        """The primary degree: the first mapping in `education` (plain text lines from a resume import are not parsed, never guessed)."""
        return next((e for e in (self.data.get("education") or []) if isinstance(e, dict)), {})

    def edu(self, key: str):
        v = self.education().get(key)
        return None if _held(v) or "education." + key in self.ask_each_time else v

    def bank_get(self, dotted: str, default=None):
        cur = self.bank
        for part in dotted.split("."):
            if not isinstance(cur, dict) or cur.get(part) is None:
                return default
            cur = cur[part]
        return cur


_CACHE: dict[str, Profile] = {}


def load(directory: Path | str | None = None) -> Profile:
    d = Path(directory) if directory else profile_dir()
    key = str(d.resolve()) if d.exists() else str(d)
    if key not in _CACHE:
        _CACHE[key] = Profile(d)
    return _CACHE[key]


def current() -> Profile:
    return load(profile_dir())


def reset() -> None:
    """Forget loaded profiles (after editing the files, or in tests that switch JOBAI_PROFILE_DIR)."""
    _CACHE.clear()


# --- small value helpers ---------------------------------------------------------------------------------------------------------------------
def yes_no(v):
    """'Yes', 'No' or None. YAML turns an unquoted yes/no into a bool and onboard writes 'yes'/'no'; anything that is not a clear yes or no
    (empty, declined, ask each time, free text) is None, so the question is held. Never a default."""
    if isinstance(v, bool):
        return "Yes" if v else "No"
    t = str(v).strip().lower() if v is not None else ""
    return "Yes" if t in ("yes", "y", "true") else "No" if t in ("no", "n", "false") else None


def _s(v):
    if isinstance(v, bool):
        return "Yes" if v else "No"
    return None if _held(v) else str(v)


def _ym(v):
    if isinstance(v, (list, tuple)) and len(v) == 2:
        return (int(v[0]), int(v[1]))
    if isinstance(v, str) and (m := re.fullmatch(r"\s*(\d{4})-(\d{1,2})\s*", v)):
        return (int(m.group(1)), int(m.group(2)))
    return None


def _lst(v) -> list[str]:
    return [str(x) for x in v] if isinstance(v, list) else []


# --- views the modules use -------------------------------------------------------------------------------------------------------------------
def _requires_sponsorship(P: Profile):
    """'now or in the future': Yes if either is Yes, No only if both are No, otherwise unknown (held)."""
    now, fut = yes_no(P.get("work_authorization.requires_sponsorship_now")), yes_no(P.get("work_authorization.requires_sponsorship_future"))
    if "Yes" in (now, fut):
        return "Yes"
    return "No" if (now, fut) == ("No", "No") else None


def eligibility_needs(prof: Profile | None = None) -> dict:
    """What the job filters may assume about the applicant. A value is True only when profile.yml says so plainly; anything unknown counts as
    the restrictive case (needs sponsorship, not a U.S. citizen, not a U.S. person, no clearance), so a blank profile filters as cautiously
    as a student visa holder's would. us_citizen follows the profile question 'U.S. citizen or permanent resident?'."""
    P = prof or current()
    wa = lambda k: yes_no(P.get(f"work_authorization.{k}"))          # noqa: E731
    citizen = wa("us_citizen") == "Yes"
    return {"needs_sponsorship": _requires_sponsorship(P) != "No", "us_citizen": citizen,
            "us_person": citizen or wa("us_person") == "Yes", "clearance": wa("clearance") == "Yes"}


def _authorized_us(P: Profile):
    """work_authorization.authorized_to_work counts for the United States only when work_country is the United States."""
    country = P.get("work_authorization.work_country")
    return yes_no(P.get("work_authorization.authorized_to_work")) if isinstance(country, str) and _US.match(country) else None


def answer_profile(prof: Profile | None = None) -> dict:
    """The fields answers.build_profile has always had (same keys, same order). Email comes from the config, not from here."""
    P = prof or current()
    g = P.get
    phone = _s(g("identity.phone"))
    digits = _s(g("identity.phone_digits")) or (re.sub(r"\D", "", phone) if phone else None)
    full = _s(g("identity.name")) or (" ".join(x for x in (_s(g("identity.first_name")), _s(g("identity.last_name"))) if x) or None)
    return {
        "first_name": _s(g("identity.first_name")), "last_name": _s(g("identity.last_name")), "full_name": full,
        "phone": phone, "phone_digits": digits, "phone_country_code": _s(g("identity.phone_country_code")),
        "city": _s(g("address.city")), "state": _s(g("address.state")), "state_name": _s(g("address.state_name")), "country": _s(g("address.country")),
        "location": _s(g("identity.location")),
        "linkedin": _s(g("identity.linkedin")), "github": _s(g("identity.github")), "website": _s(g("identity.website")),
        "leetcode": _s(g("identity.leetcode")),
        "school": _s(P.edu("school")), "degree": _s(P.edu("degree")), "major": _s(P.edu("major")), "grad_date": _s(P.edu("grad_date")),
        "grad_year": _s(P.edu("grad_year")),
        "current_company": _s(g("current_role.company")), "current_title": _s(g("current_role.title")),
        "years_experience": _s(g("preferences.years_experience")), "preferred_language": _s(g("preferences.preferred_language")),
        "authorized_to_work_us": _authorized_us(P), "requires_sponsorship": _requires_sponsorship(P),
        "willing_to_relocate": yes_no(g("preferences.willing_to_relocate")), "open_to_remote": yes_no(g("preferences.open_to_remote")),
        "is_18_or_older": yes_no(g("preferences.is_18_or_older")), "previously_employed_here": yes_no(g("preferences.previously_employed_here")),
        "start_date": _s(g("preferences.start_date")), "salary_expectation": _s(g("preferences.salary_expectation")),
        "how_heard": _s(g("preferences.how_heard")),
        "gpa": _s(P.edu("gpa")), "zip": _s(g("address.zip")), "county": _s(g("address.county")),
        "legal_name": _s(g("identity.legal_name")), "middle_name": _s(g("identity.middle_name")), "middle_initial": _s(g("identity.middle_initial")),
        "edu_start": _ym(P.edu("start")), "edu_end": _ym(P.edu("end")),
        "gender": _s(g("self_id.gender")), "hispanic": _s(g("self_id.hispanic_latino")), "transgender": _s(g("self_id.transgender")),
        "disability": _s(g("self_id.disability")), "veteran": _s(g("self_id.veteran")),
        "has_offers": yes_no(g("preferences.has_offers")), "finra": yes_no(g("preferences.finra")),
        "us_citizen": yes_no(g("work_authorization.us_citizen")), "clearance": yes_no(g("work_authorization.clearance")),
        "us_person": yes_no(g("work_authorization.us_person")),
        "citizenship_text": _s(g("work_authorization.visa_status")), "citizenship_country": _s(g("work_authorization.citizenship_country")),
        "authorized_consents": [],
    }


def rule_facts(prof: Profile | None = None) -> dict:
    """Values the answer rules need beyond build_profile. Work-authorization ones are None when profile.yml lacks them."""
    P = prof or current()
    wa = lambda k: yes_no(P.get(f"work_authorization.{k}"))          # noqa: E731
    state_alts = [x for x in (_s(P.get("address.state_name")), _s(P.get("address.state"))) if x]
    standing = {}
    for k in P.section("standing_answers"):
        v = P.get(f"standing_answers.{k}")
        standing[k] = (_s(v) if k == "travel" else _lst(v) if k == "knows_nobody_at" else yes_no(v))     # knows_nobody_at: companies, not Yes/No
    return {
        "has_ead": wa("has_ead"), "cpt_opt_authorized": wa("cpt_opt_authorized"), "sponsorship_needed_now": wa("requires_sponsorship_now"),
        "opt_eligible_to_apply": wa("opt_eligible_to_apply"), "cpt_opt_applied": wa("cpt_opt_applied"), "authorized_at_future_start": wa("authorized_at_future_start"),
        "visa_status_options": _lst(P.get("work_authorization.visa_status_options")), "visa_status_alts": tuple(_lst(P.get("work_authorization.visa_status_alts"))),
        "home_area_patterns": _lst(P.get("address.home_area_patterns")),
        "school_patterns": _lst(P.edu("school_patterns")),
        "school_aliases": tuple(_lst(P.edu("school_aliases"))), "school_short": _s(P.edu("school_short")), "degree_aliases": tuple(_lst(P.edu("degree_aliases"))),
        "major_aliases": tuple(_lst(P.edu("major_aliases"))),
        "city_alts": _city_alts(P), "state_alts": tuple(state_alts),
        "job_start": _ym(P.get("current_role.start")),
        "standing": standing,
    }


def _city_alts(P: Profile) -> tuple:
    """City spellings, most specific first: a location typeahead lists 'Springfield, Illinois, United States' next to look-alikes such as
    'Springfield Metro Area', and only an exact match on the full spelling is safe. The bare city comes last."""
    city, sname, st, country = (_s(P.get(f"address.{k}")) for k in ("city", "state_name", "state", "country"))
    if not city:
        return ()
    alts = [", ".join(x for x in (city, sname, country) if x) if sname and country else None,
            f"{city}, {sname}" if sname else None, f"{city}, {st}" if st else None, city]
    out: list[str] = []
    for a in alts:
        if a and a not in out:
            out.append(a)
    return tuple(out)


def employment_facts(prof: Profile | None = None) -> dict:
    """eligibility.EMPLOYMENT_FACTS: every key present, None where profile.yml says nothing."""
    src = dict((prof or current()).get("work_authorization.employment_facts", {}) or {})
    for old, new in EMPLOYMENT_FACT_ALIASES.items():
        if old in src:
            v = src.pop(old)
            src.setdefault(new, v)                       # the old dated key is accepted, under its generic name
    return {k: (None if _held(src.get(k)) else src.get(k)) for k in EMPLOYMENT_FACT_KEYS} | \
        {k: v for k, v in src.items() if k not in EMPLOYMENT_FACT_KEYS and not _held(v)}


def immigration_facts(prof: Profile | None = None) -> dict:
    """immigration.DEFAULT_FACTS: every key present; one profile.yml does not state is UNKNOWN with no value, so the engine holds it."""
    P = prof or current()
    src = P.get("work_authorization.immigration_facts", {}) or {}
    out = {}
    for k in IMMIGRATION_FACT_KEYS:
        f = src.get(k)
        if isinstance(f, dict) and "value" in f and not (isinstance(f["value"], str) and _held(f["value"])) and f"work_authorization.immigration_facts.{k}" not in P.ask_each_time:
            out[k] = {"value": f.get("value"), "status": str(f.get("status") or "unknown"), "source": "" if f.get("source") is None else str(f["source"]),
                      "docs": list(f.get("docs") or []), "verified_at": _s(f.get("verified_at"))}
        else:
            out[k] = {"value": None, "status": "unknown", "source": "not stated in profile.yml: the agent asks the owner", "docs": [], "verified_at": None}
    return out


def immigration_history(prof: Profile | None = None) -> tuple[int, list]:
    P = prof or current()
    hist = P.get("work_authorization.immigration_history")
    if isinstance(hist, list) and hist:
        return int(P.get("work_authorization.immigration_version", len(hist))), hist
    return 1, [{"version": 1, "at": None, "by": "seed", "docs": [],
                "changes": ["seeded from profile.yml; every fact it does not state is unknown, so those immigration questions are held for the owner"]}]


def signature(prof: Profile | None = None) -> dict:
    P = prof or current()
    ap = answer_profile(P)
    return {"name": _s(P.get("signature.name")) or ap["full_name"], "short": _s(P.get("signature.short")) or ap["first_name"],
            "contact_line": _s(P.get("signature.contact_line"))}


def intro(key: str, prof: Profile | None = None) -> str | None:
    return _s((prof or current()).get(f"intro.{key}"))


def match_skills(prof: Profile | None = None) -> set[str]:
    """The skills match scoring counts as the applicant's (filters.MY_SKILLS): profile.yml `skills`, lowercased. Empty = no skill-based boost."""
    P = prof or current()
    return {str(x).strip().lower() for x in (P.data.get("skills") or []) if not _held(x) and str(x).strip()}


def graduating_class(prof: Profile | None = None) -> int | None:
    """preferences.graduating_class: the year the applicant graduates. Postings aimed at an earlier class are skipped. None = no such filter."""
    P = prof or current()
    v = P.get("preferences.graduating_class")
    if v is None:
        return None
    try:
        y = int(str(v).strip())
    except ValueError:
        y = 0
    if not 1950 <= y <= 2100:
        raise ProfileError(f"profile.yml preferences.graduating_class: {v!r} is not a year like 2027")
    return y


def employer_patterns(prof: Profile | None = None) -> list[str]:
    """Regex fragments (lowercase text) naming the applicant's own employers and roles: employment_history.patterns, plus the current company
    and title as literal text. A question naming one of them is held for the owner, never answered "never worked there"."""
    P = prof or current()
    out = _lst(P.get("employment_history.patterns"))
    for rx in out:
        try:
            re.compile(rx)
        except re.error as e:
            raise ProfileError(f"profile.yml employment_history.patterns: {rx!r} is not a valid regular expression ({e})") from e
    out += [re.escape(v.lower()) for v in (_s(P.get("current_role.company")), _s(P.get("current_role.title"))) if v]
    return out


def reply_drafts(prof: Profile | None = None) -> dict:
    """What the recruiter-reply drafts may say about the applicant. Missing values are left out of the draft, never filled in."""
    P = prof or current()
    ap = answer_profile(P)
    return {"name": signature(P)["name"], "phone": ap["phone"], "time_zone": _s(P.get("reply_drafts.time_zone")),
            "interview_context": _s(P.get("reply_drafts.interview_context"))}


def skill_since(prof: Profile | None = None) -> dict:
    out = {}
    for k, v in ((prof or current()).bank_get("skill_since", {}) or {}).items():
        try:
            out[str(k)] = v if isinstance(v, date) else date.fromisoformat(str(v))
        except ValueError as e:
            raise ProfileError(f"bank.yml skill_since.{k}: {v!r} is not a YYYY-MM-DD date") from e
    return out


# --- export of the developer's current values ------------------------------------------------------------------------------------------------
def export_current(dest_dir: Path | str, include_data: bool = True, overwrite: bool = False) -> list[str]:
    """Write the values that were hard-coded in the modules (kept in the private fixture tests/fixtures/profile_dev) to dest_dir/profile.yml and
    bank.yml, plus the per-user data files when include_data. Refuses to overwrite an existing file unless overwrite=True. Returns the paths written."""
    if not (DEV_FIXTURE / PROFILE_FILE).exists():
        raise FileNotFoundError(f"the developer fixture is not in this installation ({DEV_FIXTURE})")
    dest = Path(dest_dir).expanduser()
    pairs = [(DEV_FIXTURE / PROFILE_FILE, dest / PROFILE_FILE), (DEV_FIXTURE / BANK_FILE, dest / BANK_FILE)]
    if include_data:
        pairs += [(BUNDLED_DATA / n, dest / n) for n in DATA_FILES.values()]
    clash = [str(d) for _, d in pairs if d.exists()]
    if clash and not overwrite:
        raise FileExistsError(f"refusing to overwrite: {', '.join(clash)}")
    dest.mkdir(parents=True, exist_ok=True)
    out = []
    for src, d in pairs:
        if src.suffix == ".yml":
            body = "".join(ln for ln in src.read_text(encoding="utf-8").splitlines(keepends=True) if not ln.startswith(("# PRIVATE developer fixture", "# Tests load it")))
            d.write_text("# Exported by jobai.profile.export_current from the values that were hard-coded in the code. Edit freely.\n" + body, encoding="utf-8")
        else:
            shutil.copyfile(src, d)
        os.chmod(d, 0o600)
        out.append(str(d))
    return out
