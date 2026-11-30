"""Per-job resume tailoring. Deterministic and nearly free: select and order
content from the truthful bank, render the applicant's LaTeX template, compile with
tectonic, then gate on page fit and ATS parse checks."""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import time
from functools import lru_cache
from pathlib import Path

from . import bank, evidence_map, jdparse, profile as _profile, resume_check, resume_score
from .config import Config
from .filters import MY_SKILLS, OTHER_SKILLS, _present, _skill_in
from .resume_check import ResumeInvalid  # noqa: F401 - re-exported: callers catch it with any other build failure

TEMPLATE = _profile.data_file("resume_template")     # the profile folder's master_resume.tex, else the bundled one
ENGINE_VERSION = "2026-11-22.1"          # bump when the selection, rendering or checking logic changes
MAX_BUILD_SECONDS = 300                  # one resume's whole build (up to ~10 compiles); a stuck compiler must not stall the batch
OLD_EMAIL = _profile.current().get("resume.template_email")     # the email written in the template, replaced by the configured one
_fit_cache: dict[str, int] = {}          # track -> skills-group count that filled the page last time

SECTION_BANNER = "% ====================\n% {}\n% ====================\n\n"


def esc(s: str) -> str:
    for a, b in (("\\", r"\textbackslash{}"), ("&", r"\&"), ("%", r"\%"), ("$", r"\$"),
                 ("#", r"\#"), ("_", r"\_")):
        s = s.replace(a, b)
    # Break ff/fi/fl ligatures: ATS text extraction turns them into U+FB00-FB02 and mangles words.
    # (`{}` does NOT break them under XeTeX; a zero kern does and extracts as clean text.)
    for lig in ("ff", "fi", "fl"):
        s = s.replace(lig, lig[0] + r"\kern0pt " + lig[1])
    return s


def detect_track(title: str, desc: str) -> str:
    t, d = title.lower(), desc.lower()

    def count(text: str, phrase: str) -> int:
        return len(re.findall(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])", text))

    best, best_score = "SWE", 0
    for track, kws in bank.TRACK_KEYWORDS.items():
        if track == "SWE":
            continue
        score = sum(3 * count(t, k) + count(d, k) for k in kws.split(","))
        if score > best_score:
            best, best_score = track, score
    return best


def _words(s: str) -> set[str]:
    return set(re.findall(r"[a-z][a-z0-9.+#-]+", s.lower()))


def pick_bullets(project_key: str, jd_words: set[str]) -> list[str]:
    bullets = bank.PROJECTS[project_key]["bullets"]
    if len(bullets) <= 3:
        return [b for b, _ in bullets]
    scored = sorted(range(len(bullets)),
                    key=lambda i: (-len(jd_words & _words(bullets[i][0] + " " + bullets[i][1])), i))
    keep = sorted(scored[:3])                              # keep the bank's narrative order
    return [bullets[i][0] for i in keep]


# --- evidence-driven selection (Resume Agent phases 2-4) -------------------------------------------------------------------------------
PRIOR = 0.75          # a track's usual project wins over another one unless the other supports clearly more of THIS posting's requirements


def _pick_for(key: str, jd_words: set[str], matches: list, covered: set) -> tuple[list[int], float, set]:
    """Up to three bullets of one project, chosen one at a time by how much NEW posting weight each supports; ties fall back to the total weight a bullet supports (even if
    another bullet already covered it), then to the old tag overlap, then to the bank's order. Returns (bullet indexes in the bank's narrative order, total gain, requirements now covered)."""
    bullets = bank.PROJECTS[key]["bullets"]
    cov, pool, chosen, total = set(covered), list(range(len(bullets))), [], 0.0
    for _ in range(min(3, len(pool))):
        best = max(pool, key=lambda i: (evidence_map.bullet_gain(bullets[i][0], matches, cov), evidence_map.bullet_gain(bullets[i][0], matches, set()),
                                         len(jd_words & _words(bullets[i][0] + " " + bullets[i][1])), -i))
        total += evidence_map.bullet_gain(bullets[best][0], matches, cov)
        cov |= evidence_map.covered_by(bullets[best][0], matches)
        chosen.append(best); pool.remove(best)
    return sorted(chosen), total, cov


@lru_cache(maxsize=256)
def plan_selection(track: str, title: str, jd_text: str) -> dict:
    """Which projects and bullets this posting should see. Only bank content is ever chosen; nothing is written. With no usable requirements it
    reproduces the track's usual projects in their usual order."""
    matches = evidence_map.map_requirements(jdparse.parse(title, jd_text))
    jd_words = _words(jd_text + " " + title)
    defaults = bank.TRACK_PROJECTS[track]
    keys, picks, covered = [], {}, set()
    for _ in range(len(defaults)):
        best = None
        for key in bank.PROJECTS:
            if key in keys:
                continue
            idx, gain, cov = _pick_for(key, jd_words, matches, covered)
            score = gain + (PRIOR - 0.001 * defaults.index(key) if key in defaults else 0.0)
            if best is None or score > best[0]:
                best = (score, key, idx, cov)
        _, key, idx, covered = best
        keys.append(key); picks[key] = idx
    return {"projects": keys, "bullets": picks, "matches": matches}


def bullet_text(key: str, i: int, jd_text: str) -> str:
    """A bank bullet, in the posting's spelling of a technology it already names (Postgres / PostgreSQL). Same words, so the same claim."""
    return evidence_map.in_jd_spelling(bank.PROJECTS[key]["bullets"][i][0], jd_text)


def _alias_for(item: str, jd_text: str) -> str:
    """Render the spelling the JD uses (Postgres vs PostgreSQL), else the canonical one."""
    for alias in bank.ALIASES.get(item, []):
        if _present(alias.lower(), jd_text):
            return alias if alias.lower() != item.lower() else item
    return item


def _item_in_jd(item: str, jd_text: str) -> bool:
    names = {item, *bank.ALIASES.get(item, [])}
    base = re.sub(r"\s*\(.*?\)", "", item)
    names.add(base)
    return any(_present(n.lower(), jd_text) for n in names if n)


TRACK_GROUP_BIAS = {
    "AI": "AI / Generative AI", "ML": "Machine Learning / Data", "Data": "Databases",
    "Backend": "Backend / APIs", "Full Stack": "Frontend / Mobile", "SWE": "Software Engineering",
}


def build_skill_lines(track: str, jd_text: str) -> list[tuple[str, str, int]]:
    """Return [(group, rendered items, jd_hits)] ordered by relevance (Languages stays first)."""
    jd = jd_text.lower()
    groups = []
    for name, items in bank.SKILL_GROUPS:
        hits = [i for i in items if _item_in_jd(i, jd)]
        rest = [i for i in items if i not in hits]
        ordered = [_alias_for(i, jd) for i in hits + rest]
        bias = 3 if name == TRACK_GROUP_BIAS.get(track) else 0
        groups.append((name, ", ".join(ordered), len(hits), 2 * len(hits) + bias))
    langs, others = groups[0], groups[1:]
    others.sort(key=lambda g: -g[3])
    return [(n, s, h) for n, s, h, _ in [langs] + others]


def render_tex(track: str, title: str, jd_text: str, n_groups: int, cfg: Config, extra: list[str] | None = None) -> str:
    src = TEMPLATE.read_text(encoding="utf-8")
    head = src[: src.index("% ====================\n% SUMMARY")]
    edu = src[src.index("% ====================\n% EDUCATION"): src.index("% ====================\n% TECHNICAL SKILLS")]
    if OLD_EMAIL:
        head = head.replace(OLD_EMAIL, cfg.applicant_email)
    # Never hyphenate: a word split across lines ("Type-" / "Script") reaches an ATS as two fragments and misses the keyword.
    head = head.replace("\\begin{document}", "\\hyphenpenalty=10000 \\exhyphenpenalty=10000 \\emergencystretch=3em\n\\begin{document}", 1)

    out = [head, SECTION_BANNER.format("SUMMARY"), "\\section{Summary}\n\n", esc(bank.SUMMARIES[track]), "\n\n", edu]

    out += [SECTION_BANNER.format("TECHNICAL SKILLS"), "\\section{Technical Skills}\n\n"]
    for name, items, _ in build_skill_lines(track, jd_text)[:n_groups]:
        out.append(f"\\textbf{{{esc(name)}:}}\n{esc(items)}\n\n")
    if extra:                                    # keywords from the JD that they really have (their own skill list) but the page omitted
        out.append(f"\\textbf{{Also familiar with:}}\n{esc(', '.join(extra))}\n\n")

    out += [SECTION_BANNER.format("PROJECTS"), "\\section{Projects}\n\n"]
    sel = plan_selection(track, title, jd_text)
    for key in sel["projects"]:
        p = bank.PROJECTS[key]
        name = p.get("title_ai", p["title"]) if track == "AI" else p["title"]
        out.append(f"\\resumeProject\n{{{esc(name)}}}\n{{{esc(p['date'])}}}\n\\begin{{itemize}}\n\n")
        for i in sel["bullets"][key]:
            out.append(f"    \\item {esc(bullet_text(key, i, jd_text))}\n\n")
        out.append("\\end{itemize}\n\\vspace{4pt}\n\n")           # bullets stay with their own heading

    out += [SECTION_BANNER.format("EXPERIENCE"), "\\section{Experience}\n\n"]
    for e in bank.EXPERIENCE:
        out.append(f"\\resumeSubheading\n{{{esc(e['org'])}}}\n{{{esc(e['dates'])}}}\n{{{esc(e['role'])}}}\n{{}}\n\\begin{{itemize}}\n\n")
        for b in e["bullets"]:
            out.append(f"    \\item {esc(b)}\n\n")
        out.append("\\end{itemize}\n\\vspace{4pt}\n\n")
    out.append("\\end{document}\n")
    return "".join(out)


# --- compile + measure ----------------------------------------------------

def compile_tex(tex_path: Path, timeout: float = 180) -> Path:
    if not shutil.which("tectonic"):
        raise RuntimeError("tectonic is not installed; the resume cannot be built")
    r = subprocess.run(["tectonic", "-o", str(tex_path.parent), str(tex_path)], capture_output=True, text=True, timeout=max(5.0, timeout), encoding="utf-8", errors="replace")
    pdf = tex_path.with_suffix(".pdf")
    if r.returncode != 0 or not pdf.exists():
        raise RuntimeError(f"tectonic failed: {r.stderr[-400:]}")
    return pdf


def _poppler(tool: str) -> str:
    """pdfinfo / pdftotext (poppler) check page fit and ATS parsing. Without them a build cannot be checked, so it stops with a clear reason."""
    if not shutil.which(tool):
        raise RuntimeError(f"{tool} (poppler) is not installed; tailored resumes cannot be checked for page fit and ATS parsing. Run: jobai doctor")
    return tool


def measure(pdf: Path) -> tuple[int, float]:
    info = subprocess.run([_poppler("pdfinfo"), str(pdf)], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
    pages = int(re.search(r"Pages:\s+(\d+)", info).group(1))
    bbox = subprocess.run([_poppler("pdftotext"), "-bbox", str(pdf), "-"], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
    ys = [float(y) for y in re.findall(r'yMax="([0-9.]+)"', bbox)]
    return pages, (max(ys) if ys else 0.0)


def wanted_skills(jd_text: str) -> list[str]:
    """The owner's own skills the posting names, as skills ("the rest of the team" is not REST, "express interest" is not Express)."""
    return sorted(s for s in MY_SKILLS if _skill_in(s, jd_text))


def version_record(track: str, n_groups: int, jd_text: str, edits: dict, title: str = "") -> dict:
    """What produced this resume: engine, bank and template versions, the posting it was tailored to, the exact bullets used, and (Resume Agent
    phase 8) the plain features of the match, so the owner can later see which differences go with replies. `tailor` adds the job and file binding."""
    sel = plan_selection(track, title, jd_text)
    summ = evidence_map.summarize(sel["matches"])
    return {"engine": ENGINE_VERSION, "bank": bank.fingerprint(), "template": hashlib.sha256(TEMPLATE.read_bytes()).hexdigest()[:16],
            "jd_sha": hashlib.sha256(jd_text.encode()).hexdigest()[:12], "track": track, "skill_groups": n_groups,
            "projects": list(sel["projects"]), "bullets": [b for p in edits.get("projects", []) for b in p["bullets"]],
            "features": {lvl: {k: summ[lvl][k] for k in ("n", "direct", "transferable", "unsupported", "score")} for lvl in ("required", "responsibility", "preferred")},
            "default_projects": sorted(sel["projects"]) == sorted(bank.TRACK_PROJECTS[track]),
            "built_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}


APPLICANT_NAME = _profile.signature()["name"] or ""            # profile.yml signature.name (else identity.full_name)
FILE_STEM = _profile.current().get("resume.file_stem") or re.sub(r"[^A-Za-z0-9]+", "_", APPLICANT_NAME).strip("_") or "Resume"
HEADINGS = ("summary", "education", "technical skills", "projects", "experience")
MIN_ATS = 85           # a resume below this keyword coverage is never sent
FILL_MIN_Y = 727.0     # letter page text area ends ~752pt; within ~2 lines counts as full


def ats_report(pdf: Path, jd_text: str, cfg: Config) -> dict:
    """Parse the PDF the way an ATS would and score keyword coverage."""
    text = subprocess.run([_poppler("pdftotext"), "-layout", str(pdf), "-"], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
    low = text.lower()
    problems = []
    for h in HEADINGS:
        if h not in low:
            problems.append(f"missing heading '{h}'")
    lines = [ln.strip().lower() for ln in text.splitlines()]
    at = [lines.index(h) if h in lines else -1 for h in HEADINGS]          # a heading is a line of its own, not a word inside the summary
    if -1 in at:
        problems += [f"heading '{h}' is not on a line of its own" for h, a in zip(HEADINGS, at) if a < 0 and h in low]
    elif at != sorted(at):
        problems.append("section headings come out of order in the extracted text")
    if not APPLICANT_NAME or APPLICANT_NAME.lower() not in low:          # no name in the profile fails closed
        problems.append("applicant name not parseable")
    if bad := re.findall(r"\b\d{1,2}/\d{4}\b|\b\d{4}-\d{2}\b|\b(?:January|February|March|April|June|July|August|September|October|November|December) \d{4}\b", text):
        problems.append(f"dates are not in one format ('{bad[0]}'; the resume uses 'Mon YYYY')")
    if len(re.sub(r"\s+", "", text)) < 1200:
        problems.append("too little text extracted from the PDF (broken or image-only)")
    if not cfg.applicant_email or cfg.applicant_email.lower() not in low:      # an empty email is always 'in' a string: fail closed
        problems.append("email not parseable")
    if not re.search(r"\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}", text):
        problems.append("phone not parseable")
    if re.search(r"[\ufb00-\ufb06\ue000-\uf8ff\ufffd]", text):
        problems.append("ligature/private-use glyphs break text extraction")
    pages, ymax = measure(pdf)
    if pages != 1:
        problems.append(f"{pages} pages")

    wanted = wanted_skills(jd_text)
    def has(skill: str) -> bool:
        alts = {skill, *(a.lower() for a in bank.ALIASES.get(skill, []))}
        syn = {"postgres": ["postgresql"], "postgresql": ["postgres"], "node": ["node.js"], "llm": ["llms"],
               "apis": ["api", "rest apis"], "api": ["apis", "rest apis"], "rest": ["rest apis"], "cnn": ["cnns"],
               "agents": ["multi-agent"], "retrieval": ["rag", "retrieval-augmented"], "vector": ["vector search"],
               "embeddings": ["vector search"], "openai": ["gpt-4o"], "unix": ["unix/linux"], "linux": ["unix/linux"],
               "ci/cd": ["github actions", "ci"], "oop": ["oop"], "rag": ["retrieval-augmented"]}
        return any(_present(a, low) for a in alts | set(syn.get(skill, [])))
    covered = [s for s in wanted if has(s)]
    missing = [s for s in wanted if s not in covered]
    pct = round(100 * len(covered) / len(wanted)) if wanted else 100
    return {"pages": pages, "ymax": round(ymax, 1), "problems": problems, "coverage": pct,
            "covered": covered, "missing": missing, "ok": not problems}


def describe_edits(track: str, title: str, jd_text: str, n_groups: int, report: dict) -> dict:
    """Plain-data record of what was changed versus the master resume, for the dashboard."""
    jd = jd_text.lower()
    master_order = [g for g, _ in bank.SKILL_GROUPS]
    lines = build_skill_lines(track, jd_text)[:n_groups]
    skills = []
    for name, items, _ in lines:
        parts = items.split(", ")
        base = dict(bank.SKILL_GROUPS)[name]
        skills.append({"group": name, "items": parts,
                       "matched_jd": [i for i in base if _item_in_jd(i, jd)]})
    projects = []
    sel = plan_selection(track, title, jd_text)
    for key in sel["projects"]:
        pr, shown = bank.PROJECTS[key], sel["bullets"][key]
        projects.append({"name": pr["title_ai"] if track == "AI" and "title_ai" in pr else pr["title"],
                         "bullets": [bullet_text(key, i, jd_text) for i in shown],
                         "left_out": [b for i, (b, _) in enumerate(pr["bullets"]) if i not in shown]})
    return {"track": track, "summary": bank.SUMMARIES[track], "projects": projects, "skills": skills,
            "skill_lines_reordered": [g for g, _, _ in lines] != master_order[:len(lines)],
            "skills_lines_shown": len(lines), "mirrored": report.get("covered", []),
            "not_claimed": report.get("missing", []), "coverage": report.get("coverage")}


def sha256_file(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def safe_name(s: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_")
    return s[:60]


def file_title(s: str, limit: int = 90) -> str:
    """A job title made safe to use inside a file name, keeping it readable ("Software Engineer, New Grad")."""
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", s or "")
    return re.sub(r"\s+", " ", s).strip(" .-")[:limit].strip() or "Role"


def _nice_copy(pdf: Path, name: str) -> Path:
    """The PDF the employer sees is named for the applicant and the role, not our internal id."""
    import shutil
    dest = pdf.with_name(file_title(name, 120) + ".pdf")
    if dest != pdf:
        shutil.copyfile(pdf, dest)
    return dest


def tailor(job: dict, cfg: Config, workdir: Path | None = None) -> dict:
    """Build a tailored one-page resume for `job`. Returns paths + ATS report."""
    title, desc = job.get("title", ""), job.get("description", "")
    jd_text = f"{title}\n{desc}"
    track = detect_track(title, desc)
    base = Path(workdir or cfg.data_dir) / "resumes" / job["id"]
    base.mkdir(parents=True, exist_ok=True)
    stem = f"{FILE_STEM}_{safe_name(job.get('company', 'Company'))}_{safe_name(title)}"
    tex_path = base / f"{stem}.tex"
    deadline = time.monotonic() + MAX_BUILD_SECONDS

    def render(n: int, extra: list[str]) -> Path:
        """Render, prove it contains only approved content, then compile within the build's time budget."""
        left = deadline - time.monotonic()
        if left <= 0:
            raise RuntimeError(f"resume build exceeded its {MAX_BUILD_SECONDS}s time budget")
        tex = render_tex(track, title, jd_text, n, cfg, extra)
        resume_check.assert_valid(tex, track, extra)                          # an invented or altered claim stops here, before any PDF exists
        tex_path.write_text(tex, encoding="utf-8")
        return compile_tex(tex_path, timeout=min(180, left))

    def build(extra: list[str]):
        n = min(max(_fit_cache.get(track, 6), 3), len(bank.SKILL_GROUPS))
        tried: dict[int, tuple[int, float]] = {}
        pdf = None
        for _ in range(len(bank.SKILL_GROUPS) + 1):
            pdf = render(n, extra)
            pages, ymax = measure(pdf)
            tried[n] = (pages, ymax)
            if pages > 1 and n > 3:
                n -= 1; continue
            if pages == 1 and ymax < FILL_MIN_Y and n < len(bank.SKILL_GROUPS) and (n + 1) not in tried:
                n += 1; continue
            if pages == 1 and ymax >= FILL_MIN_Y or n in (3, len(bank.SKILL_GROUPS)) or (n + 1) in tried:
                break
        if tried[n][0] > 1:                      # overshot to 2 pages on the last step: fall back to the last 1-page count
            ok = [k for k, v in tried.items() if v[0] == 1]
            if ok:
                n = max(ok)
                pdf = render(n, extra)
        return pdf, n

    pdf, n = build([])
    report = ats_report(pdf, jd_text, cfg)
    if report["missing"] and report["coverage"] < 100:        # list their own skills the JD names but the page left out
        pdf2, n2 = build(list(report["missing"]))
        report2 = ats_report(pdf2, jd_text, cfg)
        if report2["pages"] == 1 and report2["coverage"] >= report["coverage"]:
            pdf, n, report = pdf2, n2, report2
        else:
            pdf, n = build([])                                       # the extra line did not help: restore the plain build
    _fit_cache[track] = n
    if report["coverage"] < MIN_ATS:
        report["problems"].append(f"ATS keyword coverage {report['coverage']}% is below the {MIN_ATS}% bar")
        report["ok"] = False
    pdf = _nice_copy(pdf, f"{APPLICANT_NAME} - {title}" if APPLICANT_NAME else f"Resume - {title}")
    projects = [bank.PROJECTS[k]["title"].split(" --")[0] for k in plan_selection(track, title, jd_text)["projects"]]
    edits = describe_edits(track, title, jd_text, n, report)
    sel = plan_selection(track, title, jd_text)
    version = version_record(track, n, jd_text, edits, title)
    version.update(job_id=job.get("id", ""), company=job.get("company", ""), pdf_name=Path(pdf).name, pdf_sha256=sha256_file(pdf))     # what the gate later checks the upload against
    shown = [b for p in edits["projects"] for b in p["bullets"]] + [b for e in bank.EXPERIENCE for b in e["bullets"]]
    requirements = [{"term": m.req.label, "kind": m.req.kind, "level": m.req.level, "status": m.status, "note": m.note} for m in sel["matches"]]
    sc = resume_score.score(sel["matches"], shown, report)
    version["score"] = sc["overall"]                                  # recorded with the version so replies can later be compared across score bands
    return {"track": track, "pdf": str(pdf), "tex": str(tex_path), "skill_groups": n, "projects": projects, "edits": edits, "version": version,
            "requirements": requirements, "score": sc, **report}
