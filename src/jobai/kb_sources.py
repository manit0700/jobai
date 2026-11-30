"""Build step (run on the owner's Mac): gather every source about the applicant, rank them by how current they are, find where they disagree,
and write the static files the cloud assistant loads (ref/kb_facts.json, ref/kb_reconciliation.json). Nothing here runs in the cloud and
nothing here invents a fact: a source that cannot be read is listed as missing, and an older source never silently overrides a newer one.

Status of a source: current (newest master), historical (older resumes, the Sep master copy, the 2024 transcript, cover letters), approved
(answers saved earlier, provenance unknown), github (public repository data). Historical sources are evidence of what was true THEN."""
from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime
from pathlib import Path

import httpx

REF = Path(__file__).resolve().parents[2] / "ref"


def _sources_from_profile(prof=None) -> tuple[list, list, str | None]:
    """(sources, project_dirs, github_user) from profile.yml kb_sources. Nothing is assumed: no profile entry, no source."""
    from . import profile as _profile
    kb = (prof or _profile.current()).section("kb_sources")
    src = [(str(e["name"]), Path(str(e["path"])).expanduser(), str(e.get("status") or "historical")) for e in (kb.get("sources") or []) if e.get("name") and e.get("path")]
    for g in kb.get("pdf_globs") or []:
        d = Path(str(g.get("dir") or "")).expanduser()
        if not g.get("dir") or not d.is_dir():
            continue
        src += [(f"{g.get('prefix', '')}{p.name}", p, str(g.get("status") or "historical")) for p in sorted(d.glob(str(g.get("pattern") or "*.pdf")))
                if not (g.get("exclude") and str(g["exclude"]) in p.name)]
    dirs = [Path(str(d)).expanduser() for d in (kb.get("project_dirs") or [])]
    return src, dirs, (str(kb["github_user"]) if kb.get("github_user") else None)


SOURCES, PROJECT_DIRS, GITHUB_USER = _sources_from_profile()


def _label(key: str, default: str) -> str:
    from . import profile as _profile
    return str(_profile.current().get(f"kb_sources.{key}") or default)


def _tilde(p: str) -> str:
    h = str(Path.home())
    return "~" + p[len(h):] if p.startswith(h) else p


def read_text(path: Path) -> str:
    if path.suffix == ".pdf":
        return subprocess.run(["pdftotext", "-layout", str(path), "-"], capture_output=True, text=True, timeout=60, encoding="utf-8", errors="replace").stdout
    return path.read_text(errors="ignore", encoding="utf-8")


# Numbers a resume or project document claims, compared across sources under a generic name. profile.yml kb_sources.claim_keys may rename them
# (e.g. {routes: myproject_routes}) so the reconciliation names the project they belong to.
NUMBER_CLAIMS = ((r"(\d[\d,]*)\+?\s+(?:incremental )?versions", "versions"), (r"(\d[\d,]*)\+?\s+(?:backend )?services", "services"),
                 (r"(\d[\d,]*)\+?\s+(?:API )?(?:routes|endpoints)", "routes"), (r"~?roughly\s+(\d+)\s+API routes|~(\d+)\s+API routes", "routes"))


def _claim_keys() -> dict:
    from . import profile as _profile
    keys = _profile.current().get("kb_sources.claim_keys") or {}
    return {str(k): str(v) for k, v in keys.items() if v} if isinstance(keys, dict) else {}


def _employers() -> list[str]:
    """The job titles whose mention a document is checked for: profile.yml kb_sources.employers, else the roles in bank.yml experience and the
    current role in profile.yml ('Peer Tutor, Learning Center' is looked for as 'Peer Tutor'). Nothing configured, nothing looked for."""
    from . import profile as _profile
    P = _profile.current()
    listed = P.get("kb_sources.employers")
    if listed:
        return [str(x) for x in listed if str(x).strip()]
    roles = [str(e.get("role") or "") for e in (P.bank.get("experience") or []) if isinstance(e, dict)] + [str(P.get("current_role.title") or "")]
    return list(dict.fromkeys(r.split(",")[0].strip() for r in roles if r.strip()))


def extract(text: str) -> dict:
    """The comparable claims in one document."""
    out: dict = {}
    if m := re.search(r"Expected\s+(?:graduation\s+)?((?:May|Dec\w*|Aug\w*)?\s*20\d\d)|Bachelor of Science[^\n]{0,60}?\b(20\d\d)\b", text):
        out["graduation"] = re.search(r"20\d\d", m.group(1) or m.group(2)).group(0)          # the year: "May 2027" and "2027" are the same claim
    cum = re.findall(r"\bcum(?:ulative)? GPA:?\s+([0-4]\.\d{1,3})", text, re.I)
    out["gpa_mentions"] = cum[-1:] if cum else sorted(set(re.findall(r"\bGPA:?\s+([0-4]\.\d{1,3})", text, re.I)))      # a transcript: only its final cumulative line
    nums, names = {}, _claim_keys()
    for pat, key in NUMBER_CLAIMS:
        if m := re.search(pat, text, re.I):
            nums.setdefault(names.get(key, key), next(g for g in m.groups() if g))
    out["numbers"] = nums
    out["employers"] = sorted({e for e in _employers() if e.lower() in text.lower()})
    out["internship_held"] = bool(re.search(r"\b(worked|interned|served)\b.{0,40}\bintern(ship)?\b|\bSoftware (Engineering )?Intern,? ", text))
    return out


def reconcile(docs: list[dict]) -> dict:
    """Group each claim across sources and flag disagreement; the newest current source is named but nothing is overwritten."""
    fields: dict[str, dict[str, list[str]]] = {}
    for d in docs:
        c = d.get("claims") or {}
        if c.get("graduation"):
            fields.setdefault("graduation", {}).setdefault(c["graduation"], []).append(d["name"])
        for g in c.get("gpa_mentions", []):
            fields.setdefault("gpa", {}).setdefault(g, []).append(d["name"])
        for k, v in (c.get("numbers") or {}).items():
            fields.setdefault(k, {}).setdefault(v, []).append(d["name"])
        fields.setdefault("internship_held", {}).setdefault(str(c.get("internship_held", False)), []).append(d["name"])
    contradictions = []
    for f, vals in fields.items():
        if len(vals) > 1:
            cur = {v: [n for n in ns if next((x["status"] for x in docs if x["name"] == n), "") == "current"] for v, ns in vals.items()}
            winner = next((v for v, ns in cur.items() if ns), None)
            from . import profile as _profile
            note = (_profile.current().get("kb_sources.reconcile_notes") or {}).get(f)          # the owner's explanation of a known disagreement
            contradictions.append({"field": f, "values": vals, "newest_current_source_says": winner, "note": note,
                                   "resolution": "use the value from the newest current source; the others are historical evidence" if winner else "no current source: escalate"})
    return {"fields": fields, "contradictions": contradictions}


def md_facts(text: str) -> list[dict]:
    facts, section, n = [], "header", 0
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#"):
            section, n = re.sub(r"[^a-z0-9]+", "-", s.lstrip("# ").lower()).strip("-")[:30], 0
            continue
        if not s or s in ("---",) or s.startswith(("How to tailor", "1.", "2.", "3.", "4.", "5.")):
            continue
        n += 1
        unverified = "verify" in s.lower()
        body = re.sub(r"^[-*]\s*(\[[^\]]*\]\s*)?", "", s).replace("← verify wording", "").strip()
        if len(body) > 25:
            facts.append({"id": f"md.{section}.{n}", "text": body, "tier": "resume", "source": _label("master_md_label", "master_resume.md (newest master)"),
                          "status": "unverified_wording" if unverified else "current", "tags": [section]})
    return facts


def github_facts(client: httpx.Client) -> list[dict]:
    out = []
    if not GITHUB_USER:
        return out                                             # no GitHub user in profile.yml: nothing is fetched
    repos = client.get(f"https://api.github.com/users/{GITHUB_USER}/repos?per_page=100").json()
    for r in repos if isinstance(repos, list) else []:
        if r.get("fork"):
            continue
        txt = ""
        try:
            rd = client.get(f"https://api.github.com/repos/{GITHUB_USER}/{r['name']}/readme", headers={"Accept": "application/vnd.github.raw"})
            txt = rd.text[:1500] if rd.status_code == 200 else ""
        except httpx.HTTPError:
            pass
        readme = re.sub(r"\s+", " ", txt)[:900]               # outside the f-string: a backslash there is a SyntaxError before Python 3.12
        out.append({"id": f"gh.{r['name']}", "text": f"GitHub repository {r['name']} ({r.get('language') or 'n/a'}, pushed {r['pushed_at'][:10]}): "
                    f"{(r.get('description') or '').strip()} {readme}".strip(), "tier": "github",
                    "source": f"github.com/{GITHUB_USER}/{r['name']} README", "status": "current", "tags": [(r.get("language") or "").lower(), r["name"].lower()]})
    return out


def build(memory: dict | None = None, out_dir: Path | None = None, client: httpx.Client | None = None, sources=SOURCES) -> dict:
    from . import evidence_store
    out_dir = out_dir or evidence_store.ref_dir()               # the evidence directory (outside git), never assumed to be ./ref
    docs, missing = [], []
    for name, path, status in sources:
        if not path.exists():
            missing.append(str(path)); continue
        txt = read_text(path, encoding="utf-8")
        docs.append({"name": name, "path": str(path), "status": status, "modified": datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d"),
                     "claims": extract(txt), "chars": len(txt), "_text": txt})
    for d in PROJECT_DIRS:                                                      # relevant project documentation, if present
        for rd in list(d.glob("README*"))[:1] + list(d.glob("*/README*"))[:2]:
            docs.append({"name": f"project_doc:{rd.parent.name}/{rd.name}", "path": str(rd), "status": "current", "modified": datetime.fromtimestamp(rd.stat().st_mtime).strftime("%Y-%m-%d"),
                         "claims": extract(read_text(rd, encoding="utf-8")), "chars": rd.stat().st_size, "_text": read_text(rd, encoding="utf-8")})
    rec = reconcile(docs)
    facts = []
    master = next((d for d in docs if d["name"] == "master_md"), None)
    if master:
        facts += md_facts(master["_text"])
    old_json = next((d for d in docs if d["name"] == "master_json_sep"), None)
    if old_json:
        for f in json.loads(old_json["_text"]).get("achievements", []):
            facts.append({"id": f"hist.{f['id']}", "text": f["text"], "tier": "historical", "source": "resume-agent/master/resume_facts.json (Sep 19)", "status": "historical", "tags": f.get("tags", [])})
    tr = next((d for d in docs if d["name"] == "transcript_2024"), None)
    if tr:
        m = re.findall(r"Cum GPA:?\s+([0-4]\.\d+)", tr["_text"])
        facts.append({"id": "record.transcript", "text": f"{_label('transcript_label', 'Unofficial transcript')} run {tr['modified']}: undergraduate program active since 01/11/2023; cumulative GPA {m[-1] if m else 'n/a'} as of that date (historical, not current).",
                      "tier": "record", "source": _tilde(tr["path"]), "status": "historical", "tags": ["gpa", "education", "transcript"]})
    for k, v in (memory or {}).items():
        if isinstance(v, str) and not k.startswith("_") and k != "owner_confirmed_wordings":
            facts.append({"id": f"approved.{abs(hash(k)) % 10**8}", "text": f"Previously saved answer: question '{k}' answered '{v[:80]}'", "tier": "approved",
                          "source": "qa_memory (saved earlier; provenance not recorded)", "status": "approved_unverified", "tags": ["approved"]})
    try:
        facts += github_facts(client or httpx.Client(timeout=20, headers={"User-Agent": "jobai-kb-build"}))
    except httpx.HTTPError as e:
        missing.append(f"github: {type(e).__name__}")
    report = {"built_at": datetime.now().isoformat(timespec="seconds"), "sources": [{k: v for k, v in d.items() if not k.startswith("_")} for d in docs],
              "missing": missing, **rec, "fact_counts": {t: sum(1 for f in facts if f["tier"] == t) for t in {f["tier"] for f in facts}}}
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "kb_facts.json").write_text(json.dumps(facts, indent=1), encoding="utf-8")
    (out_dir / "kb_reconciliation.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    return report
