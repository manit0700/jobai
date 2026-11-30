"""Resume Agent, Phase 3: read a job description as a list of REQUIREMENTS, not a bag of words.

Each requirement is one technology (Python, PostgreSQL ...) or one concept (REST APIs, CI/CD, retrieval-augmented generation ...), with how strongly the
posting asks for it:

  required        under a requirements / qualifications heading, or the title, or phrased as a must
  responsibility  something the person will do (under a responsibilities heading)
  preferred       under a nice-to-have heading or phrased as a plus
  mentioned       named somewhere else in the posting

Concepts are matched through a vocabulary of the ways postings say the same thing ("RAG", "retrieval-augmented generation", "vector search"), so
"semantic" matching does not depend on one spelling. Nothing here decides what the applicant has: that is `evidence_map`. Pure functions, no I/O."""
from __future__ import annotations

import re
from dataclasses import dataclass

from . import bank
from .filters import MY_SKILLS, OTHER_SKILLS, _present, _skill_in

WEIGHT = {"required": 1.0, "responsibility": 0.7, "preferred": 0.5, "mentioned": 0.4}
_RANK = {"mentioned": 0, "preferred": 1, "responsibility": 2, "required": 3}

# Technologies that are really concepts (they have their own entry below), so they are not counted twice.
TECH_AS_CONCEPT = {"rest", "api", "apis", "llm", "llms", "rag", "retrieval", "vector", "embeddings", "prompt engineering", "agents", "multi-agent",
                   "generative ai", "testing", "debugging", "oop", "data structures", "algorithms", "microservices", "agile", "ci/cd", "git", "github",
                   "cnn", "openai"}
TECH_CANON = {"postgres": "postgresql", "node": "node.js", "unix": "linux", "golang": "go"}
EXTRA_TECH = {"grpc", "rabbitmq", "celery", "nosql", "redshift", "bigquery", "databricks", "cassandra", "neo4j", "pinecone", "hugging face",
              "huggingface", "mlflow", "langgraph", "llamaindex", "fastify", "nestjs", "rails", "laravel", "flink", "hive", "oracle", "s3", "ec2"}

# concept key -> (label, regex). Order does not matter.
CONCEPTS: dict[str, tuple[str, str]] = {
    "rest_api": ("REST APIs", r"\brest(ful)?\b|\bapis\b|\bapis?\b[^.\n]{0,25}\b(design|development|services?|endpoints?)\b|\b(build|design|develop)\w*\s+(\w+\s+){0,2}apis?\b|\bweb services?\b|\bendpoints?\b"),
    "microservices": ("microservices", r"\bmicro-?services?\b|\bservice-oriented\b|\bservice architecture"),
    "backend": ("backend services", r"\bback-?end\b|\bserver-?side\b"),
    "frontend": ("front-end / UI", r"\bfront-?end\b|\buser interfaces?\b|\bui\b|\bresponsive (design|web)\b|\bweb (application|app|ui)s?\b"),
    "full_stack": ("full-stack development", r"\bfull[- ]?stack\b|\bend[- ]to[- ]end (application|feature|development)s?\b"),
    "relational_db": ("relational databases / SQL", r"\brelational databases?\b|\bsql\b|\bdatabase (design|schema|modell?ing)\b|\bdata modell?ing\b|\bschema design\b|\bqueries\b"),
    "testing": ("automated testing", r"\bunit tests?\b|\bintegration tests?\b|\btest[- ]driven\b|\btdd\b|\bautomated tests?\b|\btest automation\b|\btesting frameworks?\b|\bcode coverage\b|\bquality assurance\b|\bwrit(e|ing) tests\b|\b(?:software |unit |integration )?testing\b|\bwell[- ]tested\b|\btest(?:ing)? (?:&|&amp;|and) releas\w+\b"),
    "ci_cd": ("CI/CD", r"\bci/cd\b|\bci\b|\bcontinuous (integration|delivery|deployment)\b|\b(build|deployment|release) pipelines?\b"),
    "containers": ("containers", r"\bcontainer(s|ized|ization|isation)?\b|\bdocker\b|\bkubernetes\b|\bk8s\b"),
    "cloud": ("cloud platforms", r"\bcloud\b|\baws\b|\bazure\b|\bgcp\b|\bgoogle cloud\b"),
    "llm": ("large language models", r"\blarge language models?\b|\bllms?\b|\bgenerative ai\b|\bgenai\b|\bfoundation models?\b|\bprompt (engineering|design)\b|\bgpt\b|\bopenai\b"),
    "rag": ("retrieval-augmented generation / vector search", r"\bretrieval[- ]augmented\b|\brag\b|\bvector (search|databases?|stores?|db)\b|\bembeddings?\b|\bsemantic search\b|\bfaiss\b|\bpgvector\b"),
    "agents": ("AI agents", r"\b(ai|llm|autonomous|multi-?agent|intelligent)\s+agents?\b|\bagentic\b|\bagent frameworks?\b|\bfunction calling\b|\btool use\b|\blangchain\b|\blanggraph\b|\bagent (?:apis?|harness(?:es)?|workflows?|orchestration|frameworks?|systems?)\b"),
    "ml": ("machine learning", r"\bmachine learning\b|\bml (models?|pipelines?|engineer)\b|\bdeep learning\b|\bneural networks?\b|\bmodel (training|evaluation|development)\b|\btrain(ing)? models?\b|\btensorflow\b|\bpytorch\b|\bscikit-learn\b"),
    "vision": ("computer vision", r"\bcomputer vision\b|\bimage (classification|recognition|processing)\b|\bcnns?\b|\bopencv\b"),
    "nlp": ("natural language processing", r"\bnatural language processing\b|\bnlp\b|\btext (classification|processing|analysis)\b|\blanguage models?\b"),
    "data_pipelines": ("data pipelines / ETL", r"\bdata pipelines?\b|\betl\b|\belt\b|\bdata (ingestion|processing|transformation|integration)\b|\bbatch processing\b|\bdata warehous\w+\b"),
    "analytics": ("analytics and reporting", r"\banalytics\b|\bdashboards?\b|\breporting\b|\bdata visuali[sz]ation\b|\bbi tools?\b"),
    "observability": ("observability", r"\bobservability\b|\bmonitoring\b|\blogging\b|\btracing\b|\btelemetry\b|\balerting\b"),
    "security": ("security and authentication", r"\bauthentication\b|\bauthori[sz]ation\b|\boauth\b|\bsecure coding\b|\bsecurity best practices\b|\baccess control\b"),
    "integration": ("third-party API integration", r"\bthird[- ]party (apis?|integrations?|services)\b|\bapi integrations?\b|\bintegrat(e|ing|ion) (with )?(external|third|vendor|existing)\b"),
    "debugging": ("debugging and troubleshooting", r"\bdebug\w*\b|\btroubleshoot\w*\b|\broot cause\b"),
    "distributed": ("distributed systems and scale", r"\bdistributed systems?\b|\bscalab\w+\b|\bhigh[- ]availability\b|\blow[- ]latency\b|\bconcurren\w+\b|\bmultithread\w*\b|\bhigh[- ]throughput\b"),
    "version_control": ("version control and code review", r"\bversion control\b|\bgit\b|\bgithub\b|\bgitlab\b|\bcode reviews?\b|\bpull requests?\b"),
    "agile": ("agile development", r"\bagile\b|\bscrum\b|\bsprints?\b"),
    "mobile": ("mobile development", r"\bmobile (apps?|development)\b|\bios\b|\bandroid\b|\bflutter\b"),
    "dsa": ("data structures and algorithms", r"\bdata structures?\b|\balgorithms?\b|\b(?:strong )?(?:coding|programming) skills\b|\bcoding (?:interviews?|challenges?|fundamentals)\b"),
    "documentation": ("technical documentation", r"\b(?:technical |writ(?:e|ing) )?documentation\b|\bdocument(?:ing)? (?:code|apis?|systems|designs?|decisions|assumptions|logic|processes|requirements|business rules)\b"),
    "data_quality": ("data validation and quality", r"\bdata (?:validation|quality)\b|\bvalidation checks?\b|\bvalidat(?:e|es|ing) (?:the )?(?:data|inputs?|outputs?|records|logs|results)\b|\btesting,? (?:and )?validation\b"),
    "orm": ("ORMs and database integration", r"\borms?\b|\bobject[- ]relational mapp\w+|\bprisma\b|\bsqlalchemy\b"),
    "dev_tools": ("developer tools", r"\bdeveloper (?:tools|tooling|experience|platforms?)\b|\bsdks?\b|\bcli tools?\b"),
    "oop": ("object-oriented design", r"\bobject[- ]oriented\b|\boop\b|\bdesign patterns?\b"),
}

_HEAD_REQ = r"requirements?|qualifications?|what you(?:'|’)?ll need|what you need|you need|what you(?:'|’)?ll bring|what we(?:'|’)?re looking for|must[- ]haves?|minimum|you have|you bring|who you are|basic qualifications|required skills|skills (?:and|&) experience|what you bring|about you(?:rself)?"
_HEAD_PREF = r"preferred|nice[- ]to[- ]haves?|bonus|pluses|desirable|ideal(?:ly)?|extra credit|additional (?:skills|qualifications)"
_HEAD_RESP = r"responsibilit\w+|what you(?:'|’)?ll do|what you will do|the role|your impact|day[- ]to[- ]day|duties|in this role|you will|about (?:the|this) (?:role|job|position|opportunity)"
# checked before 'skip', so "About you" opens requirements and "About the role" responsibilities instead of being dropped as company boilerplate
_HEAD_SKIP = r"about (?:us|the company|the team|\w+)|benefits|perks|compensation|salary|pay range|equal opportunity|eeo|who we are|our mission|why join|how to apply|our values|life at|privacy"
_HEADS = [("preferred", _HEAD_PREF), ("required", _HEAD_REQ), ("responsibility", _HEAD_RESP), ("skip", _HEAD_SKIP)]    # preferred first: "Preferred qualifications" is not "qualifications"
_PLUS = re.compile(r"\b(is|are)\s+(a\s+)?(big\s+|huge\s+)?(plus|bonus|advantage)\b|\bnice to have\b|\bpreferred\b|\bbonus points?\b|\bfamiliarity with\b|\bexposure to\b|\bis a plus\b|\ba plus\b", re.I)
_MUST = re.compile(r"\b(required|must have|must be|proficien\w+|strong (knowledge|experience|understanding|command)|solid (knowledge|understanding)|hands-on experience|experience (with|in|using))\b", re.I)


@dataclass
class Req:
    key: str                       # canonical id: "python", "rest_api"
    label: str                     # how to show it
    kind: str                      # "tech" | "concept"
    level: str                     # required | responsibility | preferred | mentioned
    snippet: str = ""              # the posting text it came from

    @property
    def weight(self) -> float:
        return WEIGHT[self.level]


def _heading(line: str) -> str | None:
    """The section a short heading line opens ('required', 'preferred', 'responsibility', 'skip'), else None."""
    t = line.strip().strip("•*-–:#").strip()
    if not t or len(t) > 70 or t.count(" ") > 9:
        return None
    if not (line.rstrip().endswith(":") or t.isupper() or re.match(r"^[A-Z][\w ,&'’/-]+$", t) and len(t.split()) <= 6):
        return None
    for name, rx in _HEADS:
        if re.search(rf"^(?:{rx})\b", t, re.I) or re.search(rf"\b(?:{rx})\s*:?$", t, re.I):
            return name
    return "mentioned" if line.rstrip().endswith(":") and len(t.split()) <= 6 else None        # some other heading: the old section is over


_REQ_LINE = re.compile(r"\b\d+\+?\s*(?:years?|yrs)\b|\bexperience (?:with|in|using)\b|\b(?:bachelor|master)'?s?\b|\bdegree\b|\bproficien\w+|\bknowledge of\b|\bfamiliarity with\b|\b(?:skills?|background|grounding) (?:in|with)\b", re.I)
_BOILERPLATE = re.compile(r"\$\s?\d|\bsalary\b|\bbenefits?\b|\bequal (?:employment )?opportunity\b|\b401\(?k\)?|\bpaid time off\b|\binsurance\b|\bequity\b", re.I)


def sections(text: str) -> list[tuple[str, str]]:
    """[(section, line)] for every non-empty line; a line under no heading is 'mentioned'. Lines under a skipped heading (about us, benefits) are dropped,
    but a skipped block ends at the first line that reads like a requirement (years of experience, experience with, a degree, proficiency): postings often
    list their qualifications straight after an "About the team" paragraph without a heading of their own."""
    out, cur = [], "mentioned"
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if (h := _heading(line)) is not None:
            cur = h
            continue
        if cur == "skip" and _REQ_LINE.search(line) and not _BOILERPLATE.search(line):
            cur = "required"
        if cur != "skip":
            out.append((cur, line.lstrip("•*-– ").strip()))
    return out


_EVERYDAY = {"go", "spark", "ruby", "lambda", "rust"}
_LISTED_EVERYDAY = {"react", "express", "swift", "dart", "node", "spark", "ruby", "rust"}
_CUE = re.compile(r"\b(experience|familiarity|knowledge|proficien\w+|exposure|expertise|skills?|background|working knowledge)\s+(with|in|of|using)\b|[,/]\s*\w+[^.\n]{0,30}[,/]", re.I)


def _name_rx(name: str) -> re.Pattern:
    """A skill name as a whole term: 'Java' never matches 'JavaScript', 'C++' and '.NET' keep their symbols, and spaces or hyphens inside a name are interchangeable."""
    parts = [re.escape(p) for p in re.split(r"[\s-]+", name.strip()) if p]
    plural = "s?" if name.strip()[-1:].isalpha() else ""                       # "Jupyter notebooks" names "Jupyter Notebook"
    return re.compile(r"(?<![\w+#.])" + r"[\s-]+".join(parts) + plural + r"(?![\w+#]|\.\w)", re.I)


def _bank_vocab() -> dict[str, list[re.Pattern]]:
    """Every entry of the verified skill bank that the skill lists and concepts above do not already cover: key -> the patterns that name it.
    'Name (ABBR)' gives both forms, 'Unix/Linux' each half, and the bank's own aliases are included. Entries a concept already stands for are left to it."""
    out: dict[str, list[re.Pattern]] = {}
    for _, items in bank.SKILL_GROUPS:
        for it in items:
            m = re.match(r"^(.*?)\s*\(([^)]+)\)\s*$", it)
            main = (m.group(1) if m else it).strip()
            key = main.lower()
            if key in MY_SKILLS or key in OTHER_SKILLS or key in TECH_AS_CONCEPT or any(re.search(rx, it, re.I) for _, rx in CONCEPTS.values()):
                continue
            names = {main, *(bank.ALIASES.get(it, []))} | ({m.group(2)} if m else set()) | (set(main.split("/")) if "/" in main else set())
            names = {n.strip() for n in names if len(n.strip()) >= 3}          # one- and two-letter names are handled with their own context rules elsewhere
            known = MY_SKILLS | OTHER_SKILLS | EXTRA_TECH | set(TECH_CANON) | set(TECH_CANON.values())
            core = {re.sub(r"\s+(?:orm|db|database|framework|library|sdk|api)$", "", n.lower()) for n in names}
            if any(n.lower() in known for n in names) or core & known:
                continue                                                    # already recognised under its own name ("Unix/Linux" is 'linux', "Prisma ORM" is 'prisma')
            if names:
                out[key] = [_name_rx(n) for n in sorted(names, key=len, reverse=True)]
    return out


_BANK_VOCAB = _bank_vocab()


def _techs(text: str) -> set[str]:
    found = {s for s in (MY_SKILLS | OTHER_SKILLS) if s not in TECH_AS_CONCEPT and _skill_in(s, text)}
    if _CUE.search(text):                  # "Experience with Spark" / "Spark, Snowflake or dbt": the capitalised word is the technology here, not the everyday word
        found |= {s for s in _EVERYDAY if (MY_SKILLS | OTHER_SKILLS) & {s} and re.search(rf"\b{s.capitalize()}\b", text) and s not in TECH_AS_CONCEPT}
    found |= {s for s in EXTRA_TECH if _present(s, text)}
    found |= {k for k, pats in _BANK_VOCAB.items() if any(p.search(text) for p in pats)}      # the rest of the owner's verified skill bank, by whole-term match
    if found:                              # "frameworks such as angular and react": a lower-case everyday-word skill counts when it sits in a list beside another technology
        found |= {s for s in _LISTED_EVERYDAY & (MY_SKILLS | OTHER_SKILLS) if s not in found and s not in TECH_AS_CONCEPT
                  and re.search(rf"(?:\b(?:such as|like|including|and|or)\s+|[,/]\s*){re.escape(s)}\b(?!\s+(?:to|quickly|fast|immediately))", text, re.I)}
    return {TECH_CANON.get(s, s) for s in found}


def concepts_in(text: str) -> set[str]:
    return {k for k, (_, rx) in CONCEPTS.items() if re.search(rx, text, re.I)}


def terms_in(text: str) -> set[tuple[str, str]]:
    """Every (kind, key) the text names. Used on a JD line and, the same way, on the applicant's own evidence."""
    return {("tech", t) for t in _techs(text)} | {("concept", c) for c in concepts_in(text)}


_SHOW = {"aws": "AWS", "gcp": "GCP", "sql": "SQL", "nosql": "NoSQL", "grpc": "gRPC", "dbt": "dbt", "mlops": "MLOps", "rabbitmq": "RabbitMQ", "mongodb": "MongoDB",
         "graphql": "GraphQL", "postgresql": "PostgreSQL", "mysql": "MySQL", "sqlite": "SQLite", "javascript": "JavaScript", "typescript": "TypeScript", "c#": "C#",
         "c++": "C++", ".net": ".NET", "node.js": "Node.js", "next.js": "Next.js", "bigquery": "BigQuery", "ios": "iOS", "html": "HTML", "css": "CSS", "ec2": "EC2", "s3": "S3"}
_BANK_NAMES = {i.lower(): i for _, items in bank.SKILL_GROUPS for i in items if "(" not in i} | \
              {re.sub(r"\s*\(.*\)\s*$", "", i).lower(): re.sub(r"\s*\(.*\)\s*$", "", i) for _, items in bank.SKILL_GROUPS for i in items if "(" in i}


def label_for(kind: str, key: str) -> str:
    if kind == "concept":
        return CONCEPTS[key][0]
    return _SHOW.get(key) or _BANK_NAMES.get(key) or (key.upper() if len(key) <= 3 else key.capitalize())


def parse(title: str, description: str) -> list[Req]:
    """The posting's requirements, strongest level kept per term, ordered required first."""
    best: dict[tuple[str, str], Req] = {}

    def add(kind: str, key: str, level: str, snippet: str) -> None:
        cur = best.get((kind, key))
        if cur is None or _RANK[level] > _RANK[cur.level]:
            best[(kind, key)] = Req(key, label_for(kind, key), kind, level, snippet[:160])

    for kind, key in terms_in(title or ""):
        add(kind, key, "required", f"title: {title}")
    for section, line in sections(description or ""):
        level = {"required": "required", "preferred": "preferred", "responsibility": "responsibility"}.get(section, "mentioned")
        if _PLUS.search(line):
            level = "preferred"
        elif level == "mentioned" and _MUST.search(line):
            level = "required"
        for kind, key in terms_in(line):
            add(kind, key, level, line)
    return sorted(best.values(), key=lambda r: (-_RANK[r.level], r.kind, r.key))
