"""
Checks a tailored CV or cover letter before it goes out, against the candidate's own data and
the job ad. Deterministic, no model calls, so it can run on every edit:

- keywords: the ad's technical terms, split into those the document has, those the candidate has
  but the document leaves out (worth adding), and real gaps (never add those);
- facts: numbers, technologies, employers and project names in the document that the
  candidate's data doesn't contain, so they may have been invented;
- style: words recruiters read as machine-written;
- ats: the rendered PDF read back as plain text, the way an applicant tracking system reads it.
"""
from __future__ import annotations

import io
import logging
import re

logger = logging.getLogger(__name__)

# ── Vocabulary ────────────────────────────────────────────────────────────────────────────────
# Canonical name → extra spellings. Matching is case-insensitive and on word boundaries, except
# for the names in _CASE_SENSITIVE, which are also ordinary English words ("go", "swift", "spark").

_TERMS: dict[str, tuple[str, ...]] = {
    # Languages
    "Python": (), "Java": (), "JavaScript": ("JS",), "TypeScript": ("TS",), "C++": ("cpp",), "C#": ("csharp",),
    "Go": ("Golang",), "Rust": (), "Ruby": (), "PHP": (), "Kotlin": (), "Swift": (), "Scala": (), "R": (),
    "MATLAB": (), "SQL": (), "Bash": ("shell scripting",), "Haskell": (), "Elixir": (), "Dart": (), "Julia": (),
    # Web
    "React": ("React.js", "ReactJS"), "Next.js": ("NextJS",), "Vue": ("Vue.js", "VueJS"), "Angular": (),
    "Svelte": (), "Node.js": ("NodeJS", "Node"), "Express.js": ("ExpressJS",), "Django": (), "Flask": (),
    "FastAPI": (), "Spring Boot": ("Spring Framework",), "Ruby on Rails": ("Rails",), ".NET": ("dotnet", "ASP.NET"),
    "GraphQL": (), "REST": ("RESTful", "REST API", "REST APIs"), "HTML": ("HTML5",), "CSS": ("CSS3",),
    "Tailwind CSS": ("Tailwind",), "Redux": (), "WebSockets": ("WebSocket",),
    # Data
    "PostgreSQL": ("Postgres",), "MySQL": (), "SQLite": (), "MongoDB": ("Mongo",), "Redis": (),
    "Elasticsearch": (), "DynamoDB": (), "Snowflake": (), "BigQuery": (), "Redshift": (), "Kafka": (),
    "Spark": ("PySpark", "Apache Spark"), "Hadoop": (), "Airflow": ("Apache Airflow",), "dbt": (),
    "pandas": (), "NumPy": (), "Databricks": (), "Tableau": (), "Power BI": ("PowerBI",), "Excel": (),
    "Looker": (), "ETL": ("ELT",), "data pipelines": ("data pipeline",), "data modelling": ("data modeling",),
    "data warehousing": ("data warehouse",), "statistics": ("statistical",),
    # ML / AI
    "PyTorch": (), "TensorFlow": (), "Keras": (), "scikit-learn": ("sklearn", "scikit learn"), "XGBoost": (),
    "LightGBM": (), "Hugging Face": ("HuggingFace",), "LangChain": (), "LlamaIndex": (), "OpenCV": (),
    "spaCy": (), "NLTK": (), "JAX": (), "MLflow": (), "machine learning": ("ML",), "deep learning": (),
    "NLP": ("natural language processing",), "computer vision": (), "LLMs": ("LLM", "large language models",
    "large language model"), "RAG": ("retrieval-augmented generation", "retrieval augmented generation"),
    "reinforcement learning": (), "embeddings": ("embedding",),
    # Cloud / DevOps
    "AWS": ("Amazon Web Services",), "Azure": ("Microsoft Azure",), "GCP": ("Google Cloud", "Google Cloud Platform"),
    "Docker": (), "Kubernetes": ("k8s",), "Terraform": (), "Ansible": (), "Jenkins": (),
    "GitHub Actions": (), "GitLab CI": (), "CI/CD": ("CI CD", "CI", "continuous integration", "continuous delivery"),
    "Linux": (), "Nginx": (), "serverless": (), "Prometheus": (), "Grafana": (), "Datadog": (),
    "microservices": ("microservice",), "distributed systems": (),
    # Testing / tools / practice
    "pytest": (), "Jest": (), "Playwright": (), "Cypress": (), "Selenium": (), "JUnit": (),
    "unit testing": ("unit tests",), "TDD": ("test-driven development",), "Git": (), "Jira": (),
    "Figma": (), "Agile": (), "Scrum": (), "system design": (), "data structures": (), "algorithms": (),
    "OOP": ("object-oriented programming", "object oriented programming"), "API design": (),
}

# Ordinary words as well as technology names: matched only with this exact capitalisation.
_CASE_SENSITIVE = {"Go", "Swift", "Spark", "R", "Rust", "Ruby", "Dart", "Julia", "Excel", "Node", "Rails",
                   "Agile", "Scrum", "React", "Angular", "Flask", "Jest", "Looker", "Snowflake", "JS", "TS",
                   "ML", "CI", "REST", "RESTful", "Redux", "Elixir", "Scala", "Kotlin"}


# Practices and fields rather than tools: they count as the ad's keywords, but naming one isn't a
# factual claim the persona has to back word for word ("data pipelines" for a project that loads data).
_CONCEPTS = {"data pipelines", "data modelling", "data warehousing", "statistics", "machine learning",
             "deep learning", "computer vision", "reinforcement learning", "NLP", "embeddings", "microservices",
             "distributed systems", "unit testing", "TDD", "system design", "data structures", "algorithms",
             "OOP", "API design", "Agile", "Scrum", "serverless", "ETL", "REST"}


# Work an ad names with a set phrase, and how a CV can describe that work without saying it ("a 10-table star schema").
# Some employers search CVs for the exact words, so an entry that shows the work should say the phrase too. Only a
# hint that it might: whoever rewrites the entry decides whether the work really is that.
_PHRASES = {
    "API design": re.compile(r"\bAPIs?\b|\bendpoints?\b"),
    "data modelling": re.compile(r"\bschemas?\b|\bdata models?\b", re.I),
    "data pipelines": re.compile(r"\bpipelines?\b|\bingest\w*|\bimporters?\b", re.I),
}


def _pattern(name: str) -> str:
    # \b doesn't work next to symbols (C++, C#, .NET, CI/CD), so look for non-word-ish neighbours.
    body = re.escape(name).replace(r"\ ", r"[\s-]+")
    return rf"(?<![\w.+#/]){body}(?![\w+#]|\.\w)"


def _compile():
    out = []
    for canon, aliases in _TERMS.items():
        for spelling in (canon, *aliases):
            flags = 0 if spelling in _CASE_SENSITIVE else re.IGNORECASE
            extra = ""
            if spelling == "R":
                extra = r"(?![&'’])"           # R&D, R's
            if spelling == "Go":
                extra = r"(?!-)"               # go-to-market, Go-live
            out.append((canon, re.compile(_pattern(spelling) + extra, flags)))
    return out


_MATCHERS = _compile()


def terms_in(text: str) -> set[str]:
    """Canonical technical terms that appear in the text."""
    found = set()
    if not text:
        return found
    for canon, rx in _MATCHERS:
        if canon not in found and rx.search(text):
            found.add(canon)
    return found


# ── Numbers ───────────────────────────────────────────────────────────────────────────────────

_NUMBER_RE = re.compile(
    r"(?<![\w.,:/\-–—])([£$€])?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?"
    r"(\s?(?:%|percent|per cent|x|×|k|K|m|M|bn|million|billion|thousand)|\+)?(?![\w])"
)
_MULTIPLIER = {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6, "bn": 1e9, "billion": 1e9}


def numbers_in(text: str) -> list[tuple[str, float]]:
    """(as written, value) for each number in the text, leaving out years and calendar dates."""
    out = []
    text = text or ""
    for m in _NUMBER_RE.finditer(text):
        if re.match(r"/\d", text[m.end():m.end() + 2]):
            continue                                   # the month of a date like 06/2024
        whole = m.group(2).replace(",", "")
        value = float(f"{whole}.{m.group(3)}" if m.group(3) else whole)
        suffix = (m.group(4) or "").strip().lower()
        value *= _MULTIPLIER.get(suffix, 1)
        if not m.group(3) and not suffix and "," not in m.group(2) and 1950 <= value <= 2099 and len(whole) == 4:
            continue                                   # a year
        out.append((m.group(0).strip(), value))
    return out


def _same_number(a: float, b: float) -> bool:
    return abs(a - b) <= max(1e-9, abs(b) * 1e-6)


# ── The candidate's own data ──────────────────────────────────────────────────────────────────

def _flatten(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _flatten(v)]
    if isinstance(value, (list, tuple)):
        return [s for v in value for s in _flatten(v)]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return [str(value)]
    return []


def persona_text(persona: dict) -> str:
    """Everything the candidate has told us about their work: the source a document may draw on.
    Contact details, credentials and equality data are left out; they're never claims."""
    parts = [persona.get("summary", ""), persona.get("custom_directives", "")]
    for key in ("history", "education", "projects", "certifications", "research", "achievements", "story_bank", "skills"):
        parts += _flatten(persona.get(key) or [])
    parts += _flatten(persona.get("screening") or {})
    return "\n".join(p for p in parts if p)


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).strip()


# ── Document text, field by field ─────────────────────────────────────────────────────────────

def _cv_fields(cv: dict) -> list[tuple[str, str, str]]:
    """(field id, human label, text) for every free-text field of a CV."""
    fields = [("summary", "Summary", cv.get("summary") or ""), ("headline", "Headline", cv.get("headline") or "")]
    for i, r in enumerate(cv.get("experience") or []):
        where = " at ".join(x for x in (r.get("title"), r.get("employer")) if x) or f"role {i + 1}"
        for j, b in enumerate(r.get("bullets") or []):
            fields.append((f"experience.{i}.bullets.{j}", f"Experience: {where}", b or ""))
    for i, p in enumerate(cv.get("projects") or []):
        name = p.get("name") or f"project {i + 1}"
        fields.append((f"projects.{i}.description", f"Project: {name}", p.get("description") or ""))
        fields.append((f"projects.{i}.tech", f"Project: {name} (technologies)", ", ".join(p.get("tech") or [])))
    for i, r in enumerate(cv.get("research") or []):
        fields.append((f"research.{i}.text", f"Research: {r.get('title') or f'paper {i + 1}'}", r.get("text") or ""))
    for i, a in enumerate(cv.get("achievements") or []):
        fields.append((f"achievements.{i}.text", "Competitions & open source", a.get("text") or ""))
    for i, r in enumerate(cv.get("activities") or []):
        for j, b in enumerate(r.get("bullets") or []):
            fields.append((f"activities.{i}.bullets.{j}", f"Activity: {r.get('title') or i + 1}", b or ""))
    return [f for f in fields if f[2].strip()]


def _letter_fields(letter: dict) -> list[tuple[str, str, str]]:
    return [(f"paragraphs.{i}", f"Paragraph {i + 1}", p) for i, p in enumerate(letter.get("paragraphs") or [])
            if (p or "").strip()]


def document_text(doc_type: str, doc: dict) -> str:
    """All the words in the document, including the skills section and names."""
    if doc_type == "cover_letter":
        return "\n".join(_flatten([doc.get("paragraphs"), doc.get("job_title"), doc.get("headline")]))
    return "\n".join(_flatten([doc.get(k) for k in ("summary", "headline", "skills", "experience",
                                                     "projects", "education", "certifications", "research",
                                                     "achievements", "activities")]))


# ── Style ─────────────────────────────────────────────────────────────────────────────────────

BANNED_WORDS = ("delve", "testament", "tapestry", "landscape", "foster", "underscore", "beacon", "synergy",
                "pivotal", "intricate", "unleash", "elevate", "seamless", "robust", "leverage", "spearhead",
                "cutting-edge", "passionate", "results-driven", "detail-oriented", "highly motivated")
_BANNED_RE = re.compile(r"\b(" + "|".join(re.escape(w) for w in BANNED_WORDS) + r")\w*", re.IGNORECASE)


# ── Abbreviations ──────────────────────────────────────────────────────────────────
# The user's rule: abbreviations only, never the full name, nor both side by side. The full names worth replacing
# wherever they turn up; any other is replaced only when its abbreviation follows it in brackets.

_SHORT_FORMS = tuple((re.compile(rf"\b(?:{full}){'(s)?' if plural else '()'}\b(?: \({re.escape(short)}s?\))?", re.I), short) for full, short, plural in (
    (r"continuous integration(?: and|,|/| ?&) ?(?:continuous )?(?:delivery|deployment)", "CI/CD", False),
    (r"continuous integration", "CI", False),
    (r"artificial intelligence", "AI", False),
    (r"explainable (?:AI|artificial intelligence)(?= \(XAI\))", "XAI", False),
    (r"machine learning", "ML", False),
    (r"natural language processing", "NLP", False),
    (r"large language model", "LLM", True),
    (r"application programming interface", "API", True),
    (r"model context protocol", "MCP", False),
    (r"user experience", "UX", False),
    (r"non-player character", "NPC", True),
    (r"server-side request forgery", "SSRF", False),
    (r"gradient-weighted class activation mapping", "Grad-CAM", False),
    (r"(?:area under the )?receiver operating characteristic(?: area under the)? curve(?= \(ROC-AUC\))", "ROC-AUC", False),
    (r"area under the precision-recall curve(?= \(AUC-PR\))", "AUC-PR", False),
    (r"(?:(?:fourth|4th)-order )?Runge[-–]Kutta(?= \(RK4\))", "RK4", False),
))
_IN_BRACKETS = re.compile(r" \(([A-Z][A-Za-z0-9/&-]{1,9})\)")
_SMALL_WORDS = {"of", "and", "the", "for", "in", "on", "over", "to", "a", "an", "with", "by"}
# Said as a word, or starting with a consonant sound, so "a" goes before them.
_SAID_AS_WORDS = ("SQL", "SKU", "RAG", "REST", "SaaS", "RAM", "ROC", "LoRA", "SHAP", "LIME", "NASA", "SOLID", "MATLAB")


def _full_name_before(text: str, short: str) -> int | None:
    """Where the full name that `short` stands for starts, when `text` ends with it: each of its letters begins a word."""
    plain = short[:-1] if short.endswith("s") and short[:-1].isupper() else short
    letters = [c.lower() for c in plain if c.isalpha()]
    words = list(re.finditer(r"[A-Za-z][\w'’]*", re.split(r"[.,;:()]", text)[-1]))
    base = len(text) - len(re.split(r"[.,;:()]", text)[-1])
    if len(letters) < 2:
        return None
    for w in reversed(words):
        if letters and w[0][0].lower() == letters[-1]:
            letters.pop()
            if not letters:
                return base + w.start()
        elif w[0].lower() not in _SMALL_WORDS:
            return None
    return None


def abbreviate(text: str, names: bool = False) -> str:
    """The text with technical terms as their abbreviation alone. "Machine Learning" in capitals is left in prose, where
    it's part of a title or a module's name; `names` is for a list of skills, where it's the skill."""
    if not text:
        return text

    def put(m: re.Match, short: str) -> str:
        words = [w for w in re.split(r"[\s/&-]+", re.sub(r"\(.*", "", m[0])) if w and w.lower() not in _SMALL_WORDS]
        if not names and "(" not in m[0] and all(w[0].isupper() for w in words):
            return m[0]
        return "\0" + short + (m[1] or "")
    for rx, short in _SHORT_FORMS:
        text = rx.sub(lambda m, short=short: put(m, short), text)
    done = 0
    while m := _IN_BRACKETS.search(text, done):
        at = _full_name_before(text[:m.start()], m[1])
        done = m.end()
        if at is not None:
            many = m[1].isupper() and m[1][-1] != "S" and re.search(r"[^s]s$", text[:m.start()])
            text = text[:at] + "\0" + m[1] + ("s" if many else "") + text[m.end():]
            done = at + 1

    def article(m: re.Match) -> str:
        vowel = m[2][0] in "AEFHILMNORSX" and not m[2].startswith(_SAID_AS_WORDS)
        return ("An" if m[1][0] == "A" else "an") + " " + m[2] if vowel else m[1][0] + " " + m[2]
    return re.sub(r"\b([Aa]n?) \0(\S+)", article, text).replace("\0", "")


def abbreviate_cv(cv: dict) -> dict:
    """The CV with abbreviations only. Names stay as they are: employers, projects, degrees, certificates, and a job title
    unless it gives both forms."""
    out = {**cv}
    for key in ("summary", "headline"):
        if cv.get(key):
            out[key] = abbreviate(cv[key])
    if cv.get("experience"):
        out["experience"] = [{**r, "title": abbreviate(r.get("title") or ""), "bullets": [abbreviate(b) for b in r.get("bullets") or []]}
                             for r in cv["experience"]]
    if cv.get("activities"):
        out["activities"] = [{**r, "bullets": [abbreviate(b) for b in r.get("bullets") or []]} for r in cv["activities"]]
    if cv.get("projects"):
        out["projects"] = [{**p, "description": abbreviate(p.get("description") or ""),
                            "tech": [abbreviate(t, names=True) for t in p.get("tech") or []]} for p in cv["projects"]]
    if cv.get("skills"):
        out["skills"] = [{**g, "category": abbreviate(g.get("category") or "", names=True),
                          "items": list(dict.fromkeys(abbreviate(s, names=True) for s in g.get("items") or []))}
                         for g in cv["skills"]]
    return out


# ── The checks ────────────────────────────────────────────────────────────────────────────────

def check_keywords(doc_type: str, doc: dict, persona: dict, job: dict) -> dict:
    ad = terms_in(f"{job.get('title', '')}\n{job.get('description', '')}")
    have_doc = terms_in(document_text(doc_type, doc))
    have_persona = terms_in(persona_text(persona))
    matched = sorted(ad & have_doc, key=str.lower)
    missing_have = sorted((ad - have_doc) & have_persona, key=str.lower)
    gaps = sorted(ad - have_doc - have_persona, key=str.lower)
    in_reach = len(matched) + len(missing_have)
    return {
        "matched": matched,
        "missing_have": missing_have,
        "gaps": gaps,
        "in_ad": len(ad),
        # The share of the ad's terms the candidate has that the document shows.
        "score": round(100 * len(matched) / in_reach) if in_reach else None,
    }


def ad_phrases(job: dict) -> list[str]:
    """The set phrases (_PHRASES) the ad uses."""
    ad = terms_in(f"{job.get('title', '')}\n{job.get('description', '')}")
    return [p for p in _PHRASES if p in ad]


def check_phrases(cv: dict, job: dict) -> list[dict]:
    """The ad's set phrases the CV never says, though a role or project on it seems to describe that work."""
    said = terms_in(document_text("cv", cv))
    fields = [f for f in _cv_fields(cv) if f[0].endswith(".description") or ".bullets." in f[0]]
    out = []
    for phrase in ad_phrases(job):
        shown = [f for f in fields if _PHRASES[phrase].search(f[2])] if phrase not in said else []
        if shown:
            # The label quotes the entry, because a role's bullets all share one name.
            out.append({"kind": "phrase", "field": shown[0][0], "fields": [f[0] for f in shown],
                        "label": " or ".join(f"{label} (“{' '.join(text.split()[:8])}…”)" for _, label, text in shown),
                        "value": phrase, "message": f"the ad asks for “{phrase}” and this may show it without saying so"})
    return out


def check_facts(doc_type: str, doc: dict, persona: dict, job: dict, extra_source: str = "") -> list[dict]:
    """Claims the candidate's data doesn't support. Each finding names the field and the text.
    `extra_source` is other material the document may quote, such as research on the company."""
    source = persona_text(persona)
    if doc_type == "cover_letter":
        source += f"\n{doc.get('reason') or ''}"     # why they want this job, in the candidate's own words
    source_numbers = [v for _, v in numbers_in(source)]
    # A letter may also quote the ad (its team size, its founding year…); a CV shouldn't need to.
    if doc_type == "cover_letter":
        source_numbers += [v for _, v in numbers_in(job.get("description", ""))]
        source_numbers += [v for _, v in numbers_in(extra_source)]
    source_terms = terms_in(source)
    where = "your persona or the ad" if doc_type == "cover_letter" else "your persona"
    findings: list[dict] = []
    fields = _letter_fields(doc) if doc_type == "cover_letter" else _cv_fields(doc)
    ad_terms = terms_in(f"{job.get('title', '')}\n{job.get('description', '')}")
    for field, label, text in fields:
        for written, value in numbers_in(text):
            if not any(_same_number(value, v) for v in source_numbers):
                findings.append({"kind": "number", "field": field, "label": label, "value": written,
                                 "message": f"“{written}” isn't in {where}"})
        for term in sorted(terms_in(text) - source_terms - _CONCEPTS):
            # Naming the employer's own stack in a letter ("your Kafka platform") isn't a claim.
            if doc_type == "cover_letter" and term in ad_terms:
                continue
            findings.append({"kind": "technology", "field": field, "label": label, "value": term,
                             "message": f"{term} isn't in your persona"})
    if doc_type != "cover_letter":
        employers = {_norm(r.get("employer", "")) for r in persona.get("history") or []}
        for section, i, r in ((s, i, r) for s in ("experience", "activities") for i, r in enumerate(doc.get(s) or [])):
            if r.get("employer") and _norm(r["employer"]) not in employers:
                findings.append({"kind": "employer", "field": f"{section}.{i}.employer", "label": section.capitalize(),
                                 "value": r["employer"], "message": f"{r['employer']} isn't an employer in your persona"})
        projects = {_norm(p.get("name", "")) for p in persona.get("projects") or []}
        for i, p in enumerate(doc.get("projects") or []):
            name = _norm(p.get("name", ""))
            if name and name not in projects and not any(name in q or q in name for q in projects if q):
                findings.append({"kind": "project", "field": f"projects.{i}.name", "label": "Projects",
                                 "value": p.get("name"), "message": f"“{p.get('name')}” isn't a project in your persona"})
    return findings


# How a profile says work was shared, or was an exercise somebody set, what a CV entry can say to match, and the
# sentence that says it for a CV that doesn't. The CV's words are kept narrow: "for game teams" credits nobody.
_TEAM = r"(?:team|group|pair)"
_CREDITS: tuple[tuple[str, re.Pattern, re.Pattern, str], ...] = (
    ("shared work",
     re.compile(rf"\b(?:teammates?|{_TEAM} (?:entry|project|effort)|{_TEAM} of (?:\d+|two|three|four|five|six)|"
                rf"(?:built|made|developed|created|written|entered|worked)(?: \w+)? (?:as|with|in|by) (?:an? |my |our )"
                rf"(?:\w+ )?(?:{_TEAM}|partner|friend|classmate|colleague))\b", re.I),
     re.compile(rf"\b(?:teammates?|{_TEAM} (?:entry|project|effort|submission|build)|{_TEAM}['’]s|{_TEAM} of (?:\d+|\w+)|"
                rf"(?:as|with|in|by|for) (?:an? |the )(?:[\w-]+ ){{0,2}}{_TEAM}|{_TEAM}[- ]built|"
                r"co-?(?:built|created|developed|authored|wrote)|jointly|"
                r"with (?:an?|one|two|three) (?:\w+ )?(?:partner|friend|classmate|colleague|developer|engineer)s?)\b", re.I),
     "Built as part of a team."),
    ("a set brief",
     re.compile(r"\b(?:mentor|tutor|employer)-(?:\w+ )?(?:constructed|set|led|written)? ?(?:\w+ )?brief\b|"
                r"\b(?:simulated|fictional|practice|training) (?:\w+ )?(?:brief|client|project)\b", re.I),
     re.compile(r"\b(?:mentor|tutor)(?:s|['’]s)?\b|\b(?:simulated|fictional|practice|training|set) (?:[\w-]+ ){0,3}"
                r"(?:brief|client|project)\b", re.I),
     "The brief was set by mentors, not a live client."),
)


def _short_name(name: str) -> str:
    """'Atlas: Route Planner · Hackathon 2026' -> 'Atlas'; 'Northgate (via a scheme)' -> 'Northgate'."""
    return re.split(r"[:·(]", name or "")[0].strip()


def credits_due(persona: dict) -> list[tuple[str, str, str]]:
    """(section, name, kind) of the profile's projects and roles that were shared work or a set brief, from the
    candidate's rules (a sentence naming one) and from the entry's own text."""
    rules = re.split(r"(?<=[.;!])\s+|\n+", persona.get("custom_directives") or "")
    out = []
    for section, key, entries in (("projects", "name", persona.get("projects")), ("experience", "employer", persona.get("history"))):
        for entry in entries or []:
            name = _short_name(entry.get(key, "")) if isinstance(entry, dict) else ""
            if len(name) < 3:
                continue
            named = re.compile(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", re.I)
            text = [r for r in rules if named.search(r)]
            if section == "projects":   # a role is done among colleagues anyway, so its own text says nothing here
                text += _flatten([entry.get(k) for k in ("name", "summary", "problem_solved", "outcomes")])
            out += [(section, name, kind) for kind, says, _, _ in _CREDITS if any(says.search(t) for t in text)]
    return out


def check_credit(cv: dict, persona: dict) -> list[dict]:
    """CV entries that don't say the work was shared, or was a set brief, when the profile says it was."""
    due = credits_due(persona)
    out = []
    for section, key, label in (("projects", "name", "Project"), ("experience", "employer", "Experience")):
        for i, entry in enumerate(cv.get(section) or []):
            shown = _short_name(entry.get(key, ""))
            text = "\n".join([entry.get("name") or "", entry.get("description") or "", *(entry.get("bullets") or [])])
            for kind, _, said, sentence in _CREDITS:
                if any(s == section and k == kind and _norm(n) == _norm(shown) for s, n, k in due) and not said.search(text):
                    field = f"{section}.{i}." + ("description" if section == "projects" else "bullets.0")
                    out.append({"kind": "credit", "field": field, "label": f"{label}: {shown}",
                                "value": f"{shown}: {kind}", "credit": sentence,
                                "message": f"it doesn't say {shown} was {kind}"})
    return out


# Not "Product Owner" or "Assistant to the Founder".
_OWN_TITLE = re.compile(r"^\W*(?:(?:solo|sole|co)[- ]?)?founder\b|[,&/]\s*(?:co-?)?founder\b|\b(?:business|company)[- ]owner\b|"
                        r"\bowner[- ](?:operator|manager)\b|\bself[- ]employed\b", re.I)
_OWN_ROLE = re.compile(r"(?:^|[.;!]\s+)(?:(?:solo|sole|co)[- ]?)?found(?:er|ed)\b", re.I)   # not "reported to the founder"
_SAYS_OWN = re.compile(r"\b(?:co-?)?found(?:er|ed)\b|\bself[- ](?:founded|employed|started)\b|"
                       r"\bown (?:[\w-]+ ){0,3}(?:company|business|start-?up|product|platform|venture|service|saas)\b", re.I)


def own_companies(persona: dict) -> list[str]:
    """The employers in the profile's history that the candidate founded, by short name."""
    return [name for e in persona.get("history") or [] if isinstance(e, dict)
            if (name := _short_name(e.get("employer", "")))
            and (_OWN_TITLE.search(e.get("title") or "") or _OWN_ROLE.search((e.get("summary") or "").strip()))]


def check_founder(cv: dict, persona: dict) -> list[dict]:
    """
    A candidate's own company belongs in the CV's experience, said once and plainly, and not in its summary: in the
    best study there is, former founders heard back from employers less often, over doubts about fit and commitment.
    A bare job title there would suggest somebody else employed them.
    """
    own = {_norm(n) for n in own_companies(persona)}
    if not own:
        return []
    out = []
    said = _SAYS_OWN.search(cv.get("summary") or "")
    if said:
        out.append({"kind": "founder", "field": "summary", "label": "Summary", "value": "summary",
                    "message": f"it calls the candidate a founder (“{said.group(0)}”)"})
    for i, role in enumerate(cv.get("experience") or []):
        name = _short_name(role.get("employer", ""))
        if _norm(name) in own and not _SAYS_OWN.search("\n".join([role.get("title") or "", *(role.get("bullets") or [])])):
            out.append({"kind": "own_company", "field": f"experience.{i}.bullets.0", "label": f"Experience: {name}",
                        "value": name, "credit": f"{name} is a self-founded company.",
                        "message": f"it doesn't say {name} is the candidate's own company"})
    return out


def check_summary(cv: dict) -> list[dict]:
    """A CV summary longer than the page has room for."""
    from . import doc_render
    n = len((cv.get("summary") or "").strip())
    if n <= doc_render.SUMMARY_CHARS:
        return []
    return [{"kind": "length", "field": "summary", "label": "Summary", "value": "summary",
             "message": f"it is {n} characters, over the {doc_render.SUMMARY_CHARS} it should be"}]


def check_off_projects(doc_type: str, doc: dict, names: list[str]) -> list[dict]:
    """A document that still names a project the candidate turned off for CVs and letters (by its short name)."""
    fields = _letter_fields(doc) if doc_type == "cover_letter" else _cv_fields(doc)
    if doc_type != "cover_letter":
        fields += [(f"projects.{i}.name", "Projects", p.get("name") or "") for i, p in enumerate(doc.get("projects") or [])]
    out = []
    for name in names:
        pattern = re.compile(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", re.I)
        for field, label, text in fields:
            if pattern.search(text or ""):
                out.append({"kind": "project_off", "field": field, "label": label, "value": name,
                            "message": f"it names {name}, a project the candidate keeps off CVs and cover letters"})
    return out


def check_style(doc_type: str, doc: dict) -> list[dict]:
    fields = _letter_fields(doc) if doc_type == "cover_letter" else _cv_fields(doc)
    out = []
    for field, label, text in fields:
        for m in _BANNED_RE.finditer(text):
            out.append({"kind": "word", "field": field, "label": label, "value": m.group(0),
                        "message": f"“{m.group(0)}” reads as machine-written"})
    return out


# Phrases that turned up in letter after letter, so that they all read alike.
_HARD = r"(?:hard|tough|trick|difficult|challeng)(?:er|est|ier|iest|y|ing)?"
_STOCK_RE = re.compile(
    rf"\b(?:the|my)\s+(?:most\s+)?{_HARD}\s+(?:part|bit|thing|problem|challenge|step|question)\b|"
    r"\b(?:two|both)(?: of these)? projects (?:demonstrate|show|reflect|taught)\w*|"
    r"\bsame (?:habit|discipline|instinct|approach|rigou?r|care|mindset)\b|"
    r"\b(?:habit|discipline|instinct|approach|rigou?r|care|mindset|checks)\s+I(?:['’]d| would| want to)\s+bring\b|"
    r"\b(?:do|doing) (?:that|the) same (?:kind of )?work\b|\b(?:do|doing|on) (?:a )?similar (?:kind of )?(?:work|problems?)\b|\bmade me want to\b|\bthe closest (?:thing|work|project)\b|\bwelcome (?:a|the) (?:conversation|opportunity)\b|\bdraws me to\b|\bdrawn to\b|"
    # Endings that put a question to the team, or offer a talk, out of nowhere.
    r"\bI(?:['’]d| would) (?:like|love|be (?:interested|curious|keen)) to (?:ask|hear|talk (?:about|through))\b|"
    r"\b(?:happy|glad) to talk\b", re.I)


# A lack said out loud. Careers services advise against it, and a letter gives no chance to follow it up.
_GAP_TALK_RE = re.compile(
    r"\bI (?:haven['’]t|have not|have never|don['’]t have|do not have|lack)\b|\bI['’]ve (?:never|not)\b|"
    r"\bI(?:['’]m| am|['’]d be| would be) new to\b|\balthough I (?:lack|have no)\b|"
    r"\bno (?:direct |prior |previous |professional )?experience\b", re.I)


def check_gap_talk(letter: dict) -> list[dict]:
    """Where a cover letter tells the employer what the candidate lacks."""
    return [{"kind": "gap", "field": field, "label": label, "value": m.group(0),
             "message": f"“{m.group(0)}” points out something you lack"}
            for field, label, text in _letter_fields(letter) for m in _GAP_TALK_RE.finditer(text)]


def check_stock(letter: dict) -> list[dict]:
    """Stock phrases in a cover letter. Letters only: "the hardest part" is a fair answer to a form that asks for it."""
    return [{"kind": "stock", "field": field, "label": label, "value": m.group(0),
             "message": f"“{m.group(0)}” is a stock phrase"}
            for field, label, text in _letter_fields(letter) for m in _STOCK_RE.finditer(text)]


_ME_RE = re.compile(r"\b(?:I|I['’]\w+|me|my|we|our)\b")
_WISH_RE = re.compile(r"\bI(?:['’]d| would) like to\b", re.I)
_ECHO_WORDS = 7   # this many words in a row shared with the ad is its wording, not a job title or a team's name


def _says_who(paragraph: str, persona: dict) -> bool:
    """Whether a letter's opening says who is writing: a degree, or an employer or job title of theirs."""
    names = [r.get(k) for r in persona.get("history") or [] for k in ("title", "employer")]
    names += [e.get("institution") for e in persona.get("education") or []]
    text = f" {_norm(paragraph)} "
    return (bool(re.search(r"\b(?:graduate[ds]?|degree|student|studied|studying|(?:BSc|MSc|BA|MA|MEng|BEng|PhD)\b)", paragraph))
            or any(n and f" {_norm(str(n))} " in text for n in names))


def check_letter_ends(letter: dict, persona: dict, job: dict) -> list[dict]:
    """What makes a cover letter's opening or ending read as if anyone, or no one, wrote it: one that starts without
    the candidate in it, no word of who they are, the same wish at both ends, the ad's own wording handed back."""
    fields = _letter_fields(letter)
    if not fields:
        return []
    out = []
    def add(kind, i, value, message):
        out.append({"kind": kind, "field": fields[i][0], "label": fields[i][1], "value": value, "message": message})
    first = fields[0][2]
    sentence = re.split(r"(?<=[.?!])\s+", first.strip())[0]
    if not _ME_RE.search(sentence):
        add("employer_first", 0, sentence, "its first sentence is about the employer and leaves the candidate out")
    # With an opening and an ending of its own, the last paragraph is held to the same.
    ending = re.split(r"(?<=[.?!])\s+", fields[-1][2].strip())[0]
    if len(fields) > 2 and not _ME_RE.search(ending):
        add("employer_first", -1, ending, "it starts by telling the employer about itself and leaves the candidate out")
    if (persona.get("education") or persona.get("history")) and not _says_who(first.replace(job.get("title") or "\0", " "), persona):
        add("who", 0, "who", "it doesn't say who is writing: their degree, or the job they do now")
    if sum(len(_WISH_RE.findall(t)) for _, _, t in fields) > 1:
        add("wish", -1, "I'd like to", "“I'd like to” is in the letter more than once")
    ad = f" {_norm(job.get('description') or '')} "
    for i in dict.fromkeys((0, len(fields) - 1)):
        words = _norm(fields[i][2]).split()
        run = next((" ".join(words[n:n + _ECHO_WORDS]) for n in range(len(words) - _ECHO_WORDS + 1)
                    if f" {' '.join(words[n:n + _ECHO_WORDS])} " in ad), "")
        if run:
            add("echo", i, run, f"“{run}” is the ad's own wording")
    return out


# ── ATS read-back ─────────────────────────────────────────────────────────────────────────────

def _squash(text: str) -> str:
    # PDF text breaks lines and may hyphenate; compare letters and digits only.
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def _spaced(text: str) -> str:
    # Lower case with each run of spaces and line breaks made one space: a word split by a stray space doesn't match.
    return re.sub(r"\s+", " ", (text or "").lower()).strip()


def _has_word(text: str, word: str) -> bool:
    # Whole word, so "aws" isn't found inside "laws" or "java" inside "javascript".
    return re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", text) is not None


def _simple_read(pdf: bytes) -> str | None:
    """The PDF's text as pypdf reads it (it inserts a space wherever letters sit apart), or None without pypdf."""
    try:
        from pypdf import PdfReader
    except ImportError:
        return None
    try:
        return _spaced("\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf)).pages))
    except Exception:
        logger.exception("Simple PDF read-back failed")
        return None


def _cv_entries(data: dict) -> list[tuple[str, list[tuple[str, str, list[str]]]]]:
    """What a CV shows, in page order: (heading's key, [(entry's name, its date, its lines)]) for each section."""
    def role(r):
        return " | ".join(x for x in (r["title"], r["employer"]) if x), r["dates"], r["bullets"]

    schools = [(" | ".join(x for x in (e["degree"], e["institution"]) if x), e["dates"],
                [f"Grade: {e['grade']}"] if e["grade"] else []) for e in data["education"]]
    schools += [(" | ".join(x for x in (c["name"], c["issuer"]) if x), c["year"], []) for c in data["certifications"]]
    shown = {
        "summary": [("", "", [data["summary"]])] if data["summary"] else [],
        "education": schools,
        "experience": [role(r) for r in data["experience"]],
        "projects": [(p["title"], "", [p["description"], *p["tech"]]) for p in data["projects"]],
        "skills": [(g["category"], "", g["items"]) for g in data["skills"]],
        "research": [(r["title"], "", [r["status"], r["text"]]) for r in data["research"]],
        "activities": [role(r) for r in data["activities"]],
    }
    return [(key, shown[key]) for key in data["sections"] if shown[key]]


_HEADINGS = {"summary": "Professional Summary", "education": "Education", "experience": "Experience", "projects": "Projects",
             "skills": "Skills", "research": "Research", "activities": "Activities & Achievements"}


_NEAR = 200     # how far on, in letters, an entry's next line can start: past its date and a short line or two


def misread(data: dict, text: str) -> list[str]:
    """What a parser reading `text` in order would lose or file in the wrong place: a heading, or an entry whose name,
    date or lines don't come after its heading and before the next entry."""
    flat, at, wrong = _squash(text), 0, []
    places: list[tuple[str, int, int, list[str]]] = []      # (what, start, end of its name, its date and lines)
    for key, entries in _cv_entries(data):
        for what, name, inside in [(f"the {_HEADINGS[key]} heading", _HEADINGS[key], []),
                                   *((n or _HEADINGS[key], n, [d, *lines]) for n, d, lines in entries)]:
            found = flat.find(_squash(name), at) if _squash(name) else at
            if found < 0:
                wrong.append(what)
                continue
            at = found + len(_squash(name))
            places.append((what, found, at, [_squash(x) for x in inside if _squash(x)]))
            # The next name is looked for after this entry's own lines, which may say it too. A line that isn't about here
            # is misplaced, and mustn't drag the rest with it.
            for line in places[-1][3]:
                seen = flat.find(line, at)
                if 0 <= seen < at + _NEAR:
                    at = seen + len(line)
    for i, (what, _, start, inside) in enumerate(places):
        end = places[i + 1][1] if i + 1 < len(places) else len(flat)
        if any(line not in flat[start:end] for line in inside):
            wrong.append(what)
    return list(dict.fromkeys(wrong))


def _cut_to_fit(whole: dict, shown: dict) -> list[str]:
    """What the CV has that was left off to keep it to its pages."""
    out = [f"“{x['title']}”" for key in ("research", "projects") for x in whole[key][len(shown[key]):]]
    for key in ("experience", "activities"):
        short = [r["title"] for r, s in zip(whole[key], shown[key]) if len(s["bullets"]) < len(r["bullets"])]
        out += [f"the last bullet of {t}" for t in short]
    if any(p["tech"] and not s["tech"] for p, s in zip(whole["projects"], shown["projects"])):
        out.append("the projects' technologies")
    if any(p["description"] != s["description"] for p, s in zip(whole["projects"], shown["projects"])):
        out.append("part of the project descriptions")
    return out


def check_ats(doc_type: str, doc: dict, template_id: str | None = None) -> dict | None:
    """Render the document to a PDF and read it back as plain text, as an ATS would.
    None where the PDF renderer isn't available."""
    from . import doc_render
    from .cv_parser import extract_text

    weasy = doc_render._weasyprint_html()
    if weasy is None:
        return None
    html, shown = ((doc_render.render_html(doc_type, doc, template_id), None) if doc_type == "cover_letter"
                   else doc_render.fitted_cv(doc, template_id))
    document = weasy(string=html, base_url=doc_render._TEMPLATES_DIR).render()
    pages = len(document.pages)
    pdf = document.write_pdf()
    text = extract_text(pdf)
    flat = _squash(text)
    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str):
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    words = len(text.split())
    add("Text can be read", words >= 40, f"{words} words read from the PDF")
    if doc_type == "cover_letter":
        data = doc_render.build_letter_template_data(doc)
        add("Your name is on it", _squash(data["candidate_name"]) in flat, data["candidate_name"] or "No name")
        missing = [i + 1 for i, p in enumerate(data["paragraphs"]) if _squash(p)[:60] not in flat]
        add("Every paragraph reads back", not missing,
            "All paragraphs found" if not missing else f"Paragraph {', '.join(map(str, missing))} not found")
        add("Fits on one page", pages <= data["page_target"], f"{pages} page{'s' if pages != 1 else ''}")
        return {"pages": pages, "checks": checks}

    data = shown
    if (doc.get("summary") or "").strip():
        whole = _squash(doc_render._depersonalise(doc["summary"]))
        add("Your whole summary is printed", whole in flat,
            "Nothing cut" if whole in flat else "The end of your summary is cut off: shorten it")
    add("Your name is at the top", _squash(data["name"]) in _squash(text[:300]), data["name"] or "No name")
    contact = doc.get("contact") or {}
    for key, label in (("email", "Email"), ("phone", "Phone")):
        if contact.get(key):
            add(f"{label} can be read", _squash(contact[key]) in flat, contact[key])
    headings = re.findall(r"<h2>(.*?)</h2>", html)
    headings = [re.sub(r"&amp;", "&", h) for h in headings]
    # Each heading must come after the one before it (the word "experience" in a summary is no heading).
    at, in_order = 0, True
    for h in headings:
        found = flat.find(_squash(h), at)
        if found < 0:
            in_order = False
            break
        at = found + len(_squash(h))
    add("Standard section headings, in order", in_order, ", ".join(headings) or "No headings")
    skills = [s for g in data["skills"] for s in g["items"]]
    lost = [s for s in skills if _squash(s) and _squash(s) not in flat]
    add("Every skill reads back", not lost, f"{len(skills)} skills" if not lost else f"Not found: {', '.join(lost[:6])}")
    # The read above is forgiving: it ignores spaces, so "A WS" passes for AWS. Many ATSs parse PDFs more simply,
    # and an ATS keyword search wants the word whole, so read the PDF again the way a simple parser does.
    simple = _simple_read(pdf)
    if simple is not None:
        split = [s for s in skills if _spaced(s) and not _has_word(simple, _spaced(s))]
        add("Skills read back whole", not split,
            "Read back whole by a simple PDF parser" if not split else f"Split or lost: {', '.join(split[:6])}")
    # Filed right: each role, project and paper under its own heading, with its own date and lines. Both readers, because
    # a page can look right and still be stored in an order that hands one role's bullets to another.
    lost = {name: misread(data, read) for name, read in (("text", text), ("simple", simple)) if read is not None}
    wrong = list(dict.fromkeys(w for found in lost.values() for w in found))
    count = sum(len(entries) for key, entries in _cv_entries(data) if key not in ("summary", "skills"))
    add("Every entry reads back under its own heading", not wrong,
        f"{count} entries, with their dates and lines" if not wrong else f"Misread: {', '.join(wrong[:4])}")
    cut = _cut_to_fit(doc_render.build_cv_template_data(doc), data)
    add("Nothing cut to fit the page", not cut, "Everything is printed" if not cut else f"Left off: {', '.join(cut[:4])}")
    roles = data["experience"]
    undated = [r["title"] for r in roles if r.get("dates") and _squash(r["dates"]) not in flat]
    add("Role dates read back", not undated, f"{len(roles)} roles" if not undated else f"Missing dates: {', '.join(undated)}")
    target = data["page_target"]
    add(f"Fits on {target} page{'s' if target != 1 else ''}", pages <= target, f"{pages} page{'s' if pages != 1 else ''}")
    return {"pages": pages, "checks": checks}


def check_document(doc_type: str, doc: dict, persona: dict, job: dict | None = None,
                   template_id: str | None = None, ats: bool = True) -> dict:
    job = job or {}
    report = {
        "keywords": check_keywords(doc_type, doc, persona, job),
        "facts": check_facts(doc_type, doc, persona, job) + (check_credit(doc, persona) if doc_type == "cv" else []),
        "style": check_style(doc_type, doc),
        "ats": None,
    }
    if ats:
        try:
            report["ats"] = check_ats(doc_type, doc, template_id)
        except Exception:
            logger.exception("ATS read-back failed (%s)", doc_type)
    return report
