import asyncio
import copy
import json
import logging
import os
import re
import time
import zlib
from contextlib import aclosing
from html.parser import HTMLParser
from typing import AsyncGenerator

from openai import AsyncOpenAI, BadRequestError

from . import azure_config, cv_layout, doc_check, doc_render, project_picks
from .company_names import normalise_company_name as _normalise_company_name
from . import http_client
from . import tracker
from .browser_agent import apply_with_browser

logger = logging.getLogger("windrush.agent")

# ── LLM backend ───────────────────────────────────────────────────────────────
# Switch backends via the LLM_BACKEND env var:
#   LLM_BACKEND=ollama  → local model via Ollama (OpenAI-compat client)
#   LLM_BACKEND=groq    → Groq cloud (OpenAI-compat client)
#   LLM_BACKEND=claude  → Anthropic Claude via the native `anthropic` SDK
#   LLM_BACKEND=azure   → an Azure OpenAI reasoning-model deployment (OpenAI-compat client, v1 surface)
# Embeddings always come from Ollama (nomic-embed-text) regardless of backend.

_BACKEND = os.environ.get("LLM_BACKEND", "ollama").lower()
_IS_CLAUDE = _BACKEND == "claude"

# Request timeout for Azure. The slowest call measured was 21 s (tailored CV at reasoning effort
# 'high'); the margin covers larger personas and the 'xhigh' effort.
_AZURE_TIMEOUT_S = 180.0


def _make_client(backend: str) -> tuple[AsyncOpenAI | None, object | None, str]:
    """(OpenAI-compat client, native Anthropic client, model id) for an LLM_BACKEND value."""
    if backend == "groq":
        # Overridable via GROQ_MODEL. NOTE: reasoning models (e.g. qwen3.x) emit
        # <think>…</think> in content and need think-stripping + higher max_tokens, and
        # smaller-tier models may have low TPM limits that reject full-persona payloads.
        return (
            AsyncOpenAI(api_key=os.environ.get("GROQ_API_KEY", ""), base_url="https://api.groq.com/openai/v1"),
            None,
            os.environ.get("GROQ_MODEL", "meta-llama/llama-4-scout-17b-16e-instruct"),
        )
    if backend == "claude":
        # Native Anthropic SDK (not an OpenAI-compat shim). Sonnet 4.6 by default;
        # override with ANTHROPIC_MODEL. No Groq-style TPM wall on the standard tier.
        import anthropic
        return (
            None,
            anthropic.AsyncAnthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""), timeout=120.0),
            os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-6"),
        )
    if backend == "azure":
        # The versionless v1 surface rather than AsyncAzureOpenAI: the same AsyncOpenAI client and
        # chat.completions call as groq/ollama, and no dated api-version to keep in step with the
        # reasoning parameters. On Azure the `model` is the deployment name.
        cfg = azure_config.load()  # raises at import — i.e. at API startup — if a setting is missing
        return (
            AsyncOpenAI(api_key=cfg.api_key, base_url=cfg.v1_base_url, timeout=_AZURE_TIMEOUT_S),
            None,
            cfg.deployment,
        )
    # Ollama — local Qwen 3.5 4B
    host = os.environ.get("OLLAMA_HOST", "http://ollama:11434")
    return (
        AsyncOpenAI(api_key="ollama", base_url=f"{host}/v1"),  # Ollama ignores the key but requires a value
        None,
        os.environ.get("OLLAMA_MODEL", "qwen3.5:4b"),
    )


client, _anthropic, LLM_MODEL = _make_client(_BACKEND)
_AZURE = azure_config.load() if _BACKEND == "azure" else None
_AZURE_UNSUPPORTED = ("max_tokens", "temperature", "top_p", "frequency_penalty")


def _chat_params(**params) -> dict:
    """
    The chat.completions kwargs for the configured backend, translated from the ones the call sites
    use (max_tokens = the visible-answer budget, optionally temperature). Every per-backend parameter
    difference of the OpenAI-compatible backends lives here; groq/ollama get `params` unchanged.

    Azure (a reasoning model) 400s on max_tokens, top_p, frequency_penalty and any temperature but
    the default, and counts its hidden reasoning against max_completion_tokens — so the budget gets
    reasoning headroom on top, and reasoning_effort is pinned so that headroom holds.
    """
    if _BACKEND != "azure":
        return params
    out = {k: v for k, v in params.items() if k not in _AZURE_UNSUPPORTED}
    if "max_tokens" in params:
        out["max_completion_tokens"] = params["max_tokens"] + _AZURE.reasoning_headroom
    out["reasoning_effort"] = _AZURE.reasoning_effort
    # Every _llm caller wants one JSON object (and every prompt says "JSON", which this mode
    # requires); without it gpt-6-luna returned unparseable JSON for ~1 in 8 roadmaps.
    out["response_format"] = {"type": "json_object"}
    return out


async def _llm(system: str, user: str, max_tokens: int = 2048) -> str:
    """Simple single-turn LLM call for internal tool use (CV parsing, cover letter, roadmap)."""
    if _IS_CLAUDE:
        # Native Anthropic Messages API: system is a top-level param; reply is a list
        # of content blocks (thinking lives in separate blocks, so the text is clean).
        resp = await _anthropic.messages.create(
            model=LLM_MODEL,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        return "".join(b.text for b in resp.content if b.type == "text")
    try:
        resp = await client.chat.completions.create(
            model=LLM_MODEL,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            **_chat_params(max_tokens=max_tokens),
        )
    except BadRequestError as exc:
        # Azure's content filter rejects some inputs outright (e.g. a job ad carrying hidden
        # instructions aimed at AI tools). Answer empty so the caller's fallback runs instead of
        # the feature dying mid-stream.
        if _BACKEND == "azure" and getattr(exc, "code", None) == "content_filter":
            logger.warning("llm: Azure content filter rejected the input (backend=azure)")
            return ""
        raise
    choice = resp.choices[0]
    if choice.finish_reason not in (None, "stop"):
        # 'length' on a reasoning model can mean the hidden reasoning used the whole budget (empty
        # answer); 'content_filter' is Azure blocking the output itself (HTTP 200, no content).
        logger.warning("llm: answer ended with finish_reason=%s (max_tokens=%d, backend=%s)",
                       choice.finish_reason, max_tokens, _BACKEND)
    return choice.message.content or ""


async def _llm_json(system: str, user: str, max_tokens: int = 2048, label: str = "") -> dict | None:
    """
    LLM call that expects a single JSON object back. Strips ```json fences and any
    surrounding prose, then parses. Returns None on unparseable output so callers
    can fall back to a deterministically-built document.

    Logs the parse outcome (tagged with `label`) so we can measure how often the
    bad-JSON fallback path fires in real generations. Fallback cases are logged at
    WARNING (reliably visible); a clean parse at INFO.
    """
    tag = label or "?"
    raw = await _llm(system, user, max_tokens=max_tokens)
    text = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    if not text.startswith("{"):
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            text = text[start:end + 1]
    if not text:
        logger.warning("llm_json[%s]: empty response (raw=%d chars) — fallback", tag, len(raw))
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        logger.warning(
            "llm_json[%s]: JSON decode failed (%s) — fallback | raw=%d chars, head=%r",
            tag, exc, len(raw), raw[:120],
        )
        return None
    if not isinstance(data, dict):
        logger.warning("llm_json[%s]: parsed non-dict %s — fallback", tag, type(data).__name__)
        return None
    logger.info("llm_json[%s]: parsed OK (%d top-level keys)", tag, len(data))
    return data


# Lead-in labels and scaffolding the candidate's verbose portfolio text tends to carry.
_PROJ_HEADER_RE = re.compile(
    r"(?i)^\s*(what problem did you solve(?:\s*&\s*how it works)?\s*\??|"
    r"problem solved\s*:?|problem\s*:|overview\s*:|outcomes?\s*:?)\s*")
_PROJ_FIRST_PERSON_RE = re.compile(
    r"(?i)^i\s+(built|developed|created|implemented|designed|made|wrote|engineered)\b")
# "How it works:" introduces step-by-step scaffolding (numbered lists) we don't want as
# CV prose. (We deliberately do NOT cut on "N)" — it false-matches citation years like "2023)".)
_PROJ_SCAFFOLD_RE = re.compile(r"(?i)\bhow it works\b")


# Of a job ad, for writing a document from. The feed stores up to 8,000 characters, so this only bounds a pasted page.
# The old 2,500 stopped before the requirements of many ads: a third name some of their technologies only after it.
_AD_CHARS = 12000


def _ad_text(job: dict) -> str:
    return (job.get("description") or "")[:_AD_CHARS]


def _strip_markup(text: str) -> str:
    t = re.sub(r"(?i)<br\s*/?>", " ", text or "")
    t = re.sub(r"<[^>]+>", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]


def _project_description(p: dict) -> str:
    """
    Build a clean ~2-sentence CV description from the candidate's verbose project text.
    The persona's 'summary'/'technologies' fields are empty in practice, so the depth
    lives in 'problem_solved' (+ 'outcomes') as portfolio prose with section headers,
    <br> tags and first-person phrasing — we normalise that into CV voice deterministically
    so every project reads with the same depth regardless of the model.
    """
    ps = _PROJ_HEADER_RE.sub("", _strip_markup(p.get("problem_solved", "")))
    ps = _PROJ_FIRST_PERSON_RE.sub(lambda m: m.group(1).capitalize(), ps).strip()
    # Drop step-by-step scaffolding ("How it works", numbered lists) before sentence-splitting.
    ps_core = _PROJ_SCAFFOLD_RE.split(ps)[0].strip()
    sents = _sentences(ps_core)[:2]
    if len(sents) < 2:  # single-sentence problem statement — add the first concrete outcome
        oc = _PROJ_HEADER_RE.sub("", _strip_markup(p.get("outcomes", "")))
        oc_first = next(iter(_sentences(oc) or oc.split("\n")), "").strip()
        if oc_first and oc_first.lower() not in (sents[0].lower() if sents else ""):
            sents.append(oc_first)
    desc = " ".join(s if s[-1:] in ".!?" else s + "." for s in sents[:2])
    return desc or _strip_markup(p.get("summary", ""))


def _project_tech_source(p: dict) -> str:
    """
    Extract the raw 'Technologies' section from a project's prose. The persona's
    'technologies' field is empty, but the full stack is listed inside problem_solved/
    outcomes (e.g. 'Technologies Frontend: Next.js, React Backend: FastAPI ...'). We hand
    this to the model so it can distil clean canonical tech names — the one thing it does
    reliably — rather than guessing from the trimmed description.
    """
    blob = _strip_markup((p.get("problem_solved", "") or "") + "\n" + (p.get("outcomes", "") or ""))
    m = re.search(r"(?i)technolog\w*\s*:?", blob)
    if not m:
        return ""
    seg = blob[m.end(): m.end() + 400].strip()
    return re.split(r"(?i)\bsend message\b", seg)[0].strip()  # drop trailing copy-paste UI junk


def _recency_key(entry: dict) -> tuple[int, int]:
    """Sort key (year, month) for reverse-chronological ordering; current/ongoing first."""
    if entry.get("is_current") or entry.get("is_currently_enrolled"):
        return (9999, 13)
    raw = str(entry.get("end_date") or entry.get("year") or entry.get("start_date") or "")
    if raw.strip().lower() in ("present", "current", "ongoing", "now"):
        return (9999, 13)
    ym = re.search(r"(19|20)\d{2}", raw)
    year = int(ym.group(0)) if ym else 0
    m1 = re.search(r"\b(0?[1-9]|1[0-2])[/-](?:19|20)\d{2}", raw)   # MM/YYYY
    m2 = re.search(r"(?:19|20)\d{2}[-/](0?[1-9]|1[0-2])\b", raw)   # YYYY-MM
    month = int(m1.group(1)) if m1 else (int(m2.group(1)) if m2 else 0)
    return (year, month)


# core_info fields an LLM may see. Everything else — credentials, DOB, email, phone, postal
# address — is identity/contact data the writing and scoring tasks don't need; documents get
# contact details from the persona directly, never from the model.
_LLM_CORE_FIELDS = (
    "first_name", "last_name", "preferred_name", "city", "country",
    "linkedin", "github", "portfolio", "website",
    "visa_status", "visa_type", "visa_expiry", "right_to_work_uk", "require_sponsorship", "require_sponsorship_now",
    "security_clearance",
)


def _llm_persona(persona: dict) -> dict:
    """
    The persona as sent to third-party LLMs: an allowlist of core_info, no diversity / equal-
    opportunities data, and no salary figure. Use this for every prompt that embeds the persona.
    """
    core = persona.get("core_info", {}) or {}
    slim = {k: v for k, v in persona.items() if k not in ("core_info", "diversity", "screening")}
    slim["core_info"] = {k: core[k] for k in _LLM_CORE_FIELDS if k in core}
    screening = {k: v for k, v in (persona.get("screening") or {}).items() if k != "salary_canonical"}
    if screening:
        slim["screening"] = screening
    return slim


def _cert_date(raw: str) -> str:
    """Render the profile's <input type="month"> value ('YYYY-MM') as MM/YYYY; pass anything else through."""
    m = re.fullmatch(r"\s*((?:19|20)\d{2})-(0[1-9]|1[0-2])\s*", raw or "")
    return f"{m.group(2)}/{m.group(1)}" if m else (raw or "").strip()


def _persona_to_cvdoc(persona: dict) -> dict:
    """
    Build a complete CVDoc straight from the persona — used both as the structured
    context handed to the LLM and as the fallback if the model returns bad JSON.
    """
    core = persona.get("core_info", {})
    name = f"{core.get('first_name', '')} {core.get('last_name', '')}".strip()
    contact = {
        "email": core.get("email", ""),
        "phone": core.get("phone", ""),
        "location": _cv_location(core),
        "linkedin": core.get("linkedin", ""),
        "github": core.get("github", ""),
        # core_info has both a 'website' and a 'portfolio' field; either may hold the
        # candidate's personal site, so fall back to portfolio when website is unset.
        "website": core.get("website", "") or core.get("portfolio", ""),
        "orcid": core.get("orcid", ""),
    }
    skills = [
        {"category": c.get("category", "Skills"), "items": c.get("skills", [])}
        for c in persona.get("skills", [])
    ]

    experience, activities = [], []
    for exp in sorted(persona.get("history", []), key=_recency_key, reverse=True):
        end = "Present" if exp.get("is_current") else exp.get("end_date", "")
        bullets: list[str] = []
        ach = exp.get("achievements")
        if isinstance(ach, list):
            bullets.extend([a for a in ach if a])
        elif isinstance(ach, str) and ach.strip():
            bullets.append(ach.strip())
        metrics = exp.get("metrics")
        if metrics:
            bullets.append(metrics if isinstance(metrics, str) else ", ".join(metrics))
        if not bullets and exp.get("summary"):
            bullets.append(exp["summary"])
        (activities if exp.get("is_activity") else experience).append({
            "title": exp.get("title", ""),
            "employer": exp.get("employer", ""),
            "location": exp.get("location", ""),
            "start_date": exp.get("start_date", ""),
            "end_date": end,
            "bullets": bullets,
        })

    education = [
        {"degree": e.get("degree", ""), "institution": e.get("institution", ""),
         "start_date": e.get("start_date", ""), "year": e.get("end_date", "") or e.get("year", ""),
         "grade": e.get("grade", "")}
        for e in sorted(persona.get("education", []), key=_recency_key, reverse=True)
    ]
    projects = []
    for p in persona.get("projects", []):
        projects.append({
            "name": p.get("name", ""),
            "description": _project_description(p),
            "tech": p.get("technologies", []) if isinstance(p.get("technologies"), list) else [],
            "link": p.get("url", ""),
        })
    # Persona certs use issuing_organization / issue_date (models.Certification); the
    # CVDoc uses issuer / year. Older payloads may already carry the CVDoc names.
    certifications = [
        {"name": c.get("name", ""),
         "issuer": c.get("issuing_organization", "") or c.get("issuer", ""),
         "year": _cert_date(c.get("issue_date", "") or c.get("year", ""))}
        for c in persona.get("certifications", [])
    ]
    return {
        "name": name,
        "headline": "",
        "contact": contact,
        "summary": persona.get("summary", ""),
        "skills": skills,
        "experience": experience,
        "education": education,
        "projects": projects,
        "certifications": certifications,
        "activities": activities,
    }


def _lay_out(cv: dict, persona: dict, kind: str, papers: list[dict] | None = None) -> dict:
    """The CV laid out for this kind of job (cv_layout): three projects, three bullets a role, and the profile's papers,
    results and positions of responsibility in the candidate's own words. A paper or result one of its projects already
    tells is left off. `papers` are the profile's, best for this job first."""
    projects = (cv.get("projects") or [])[:cv_layout.MAX_PROJECTS]
    names = [p.get("name", "") for p in projects]
    if papers is None:
        papers = [r for group in cv_layout.papers_for(persona, kind) for r in group]
    papers = [r for r in papers if not any(cv_layout.same_work(r, n) for n in names)][:cv_layout.RESEARCH_SHOWN]
    return {**cv, "layout": kind, "projects": projects,
            "experience": [{**r, "bullets": (r.get("bullets") or [])[:cv_layout.MAX_BULLETS]} for r in cv.get("experience") or []],
            "research": cv_layout.cv_research(papers),
            "achievements": cv_layout.cv_achievements(cv_layout.achievements_for(persona, kind, names)),
            "activities": _persona_to_cvdoc(persona)["activities"]}


def profile_cv(persona: dict) -> dict:
    """The profile as a CV for no job in particular: it keeps its summary, because nothing else says what it is for."""
    persona = documents_persona(persona)
    return {**_lay_out(_persona_to_cvdoc(persona), persona, "software"), "seniority": _seniority(persona)}


def _persona_projects_for_llm(persona: dict) -> list[dict]:
    """
    Rich, model-facing view of each project taken straight from the persona twin: the
    full problem statement, the quantified outcomes (the metrics live here) and the raw
    technologies section. This replaces the thin 2-sentence projection in the tailored-CV
    context so the writer can SELECT by relevance and DESCRIBE with real numbers, rather
    than choosing blind. Empty-named entries are skipped.
    """
    out: list[dict] = []
    for p in persona.get("projects", []) or []:
        name = (p.get("name") or "").strip()
        if not name:
            continue
        techs = p.get("technologies")
        out.append({
            "name": name,
            "problem_solved": _strip_markup(p.get("problem_solved", ""))[:700],
            "outcomes": _strip_markup(p.get("outcomes", ""))[:700],
            "technologies": techs if isinstance(techs, list) else [],
            "tech_source": _project_tech_source(p),
            "link": p.get("url", ""),
        })
    return out


_RELEVANCE_STOP = frozenset({
    "the", "and", "for", "with", "you", "your", "our", "this", "that", "will", "are",
    "from", "have", "has", "an", "to", "of", "in", "on", "as", "is", "be", "or", "we",
    "at", "by", "role", "team", "work", "working", "experience", "skills", "strong",
    "using", "into", "across", "within", "including", "etc", "via", "per", "new", "use",
    "used", "build", "building", "built", "develop", "developed", "developing", "design",
    "designing", "designed", "candidate", "company", "join", "looking", "passionate",
    # Everyday words in nearly every ad, and the job-ad vocabulary itself: these say nothing about fit, and they ranked
    # a project about job hunting (Windrush) first for ads it had nothing to do with.
    "about", "against", "all", "also", "any", "best", "but", "can", "day", "each", "every", "first", "how", "like",
    "may", "more", "next", "not", "one", "out", "over", "own", "part", "set", "since", "such", "than", "their", "them",
    "they", "through", "time", "was", "were", "what", "when", "where", "which", "who", "why", "world", "would",
    "application", "applications", "apply", "based", "benefits", "business", "candidates", "career", "careers",
    "challenges", "committed", "communication", "core", "degree", "development", "directly", "driven", "employer",
    "employers", "end", "engineering", "exposure", "full", "global", "hiring", "hours", "human", "impact", "job", "jobs",
    "learn", "level", "live", "london", "office", "open", "people", "problem", "process", "quality", "real",
    "recruitment", "requirements", "roles", "salary", "search", "sponsorship", "teams", "technical", "value", "years",
})


def _relevance_tokens(text: str) -> set[str]:
    return {
        w for w in re.split(r"[^a-z0-9+#]+", (text or "").lower())
        if len(w) > 2 and w not in _RELEVANCE_STOP
    }


def _rank_projects_by_relevance(job: dict, projects: list[dict]) -> list[dict]:
    """
    Order projects by how well they match THIS job's domain and responsibilities, using
    content-word overlap between the job (title weighted higher) and each project's
    name/problem/outcomes/technologies. Deterministic — no extra LLM call. Stable for
    ties, so equal-scoring projects keep their original order. This combats the model's
    tendency to pick on tech-stack alone and ignore domain fit (e.g. a RegTech role
    should surface a compliance/financial-disclosure project, not a generic web app).
    """
    title_tokens = _relevance_tokens(job.get("title", ""))
    desc_tokens = _relevance_tokens(job.get("description", ""))
    if not (title_tokens or desc_tokens):
        return projects
    scored = []
    for i, p in enumerate(projects):
        blob = " ".join([
            p.get("name", ""), p.get("problem_solved", ""), p.get("outcomes", ""),
            " ".join(p.get("technologies") or []), p.get("tech_source", ""),
        ])
        pt = _relevance_tokens(blob)
        score = 2 * len(title_tokens & pt) + len(desc_tokens & pt)
        scored.append((score, i, p))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [p for _, _, p in scored]


def _project_short_name(name: str) -> str:
    """'Windrush: Autonomous AI Career Advisor · AI London 2026' -> 'Windrush'."""
    return re.split(r"[:·]", name or "")[0].strip()


def documents_persona(persona: dict) -> dict:
    """The persona CVs and cover letters are written from: projects the candidate turned off for documents
    (Project.not_in_documents) left out. They stay in the profile, and still count for job fit and form answers."""
    projects = persona.get("projects") or []
    kept = [p for p in projects if not (isinstance(p, dict) and p.get("not_in_documents"))]
    return persona if len(kept) == len(projects) else {**persona, "projects": kept}


def off_project_names(persona: dict) -> list[str]:
    """Short names of the projects turned off for documents that a CV or letter mustn't name, leaving out a name that
    is also an employer's: a founder's company stays nameable through the role ('RootLayer' and 'Rootlayer Ltd')."""
    employers = [re.sub(r"[^a-z0-9]", "", (r.get("employer") or "").lower()) for r in persona.get("history") or []]
    names = []
    for p in persona.get("projects") or []:
        short = _project_short_name(p.get("name", "")) if isinstance(p, dict) and p.get("not_in_documents") else ""
        key = re.sub(r"[^a-z0-9]", "", short.lower())
        if len(key) >= 3 and not any(e and (key in e or e in key) for e in employers):
            names.append(short)
    return names


def _project_keys(name: str) -> set[str]:
    """A project's full and short names, letters and digits only: 'Windrush: Career Advisor' -> windrushcareeradvisor,
    windrush."""
    return {k for k in (re.sub(r"[^a-z0-9]", "", s.lower()) for s in (name or "", _project_short_name(name))) if len(k) >= 3}


def _drop_off_projects(cv_projects: list, persona: dict) -> list:
    """The CV's projects without any the candidate turned off for documents, matched by full or short name."""
    off = {k for p in persona.get("projects") or [] if isinstance(p, dict) and p.get("not_in_documents")
           for k in _project_keys(p.get("name", ""))}
    return [p for p in cv_projects or [] if not (_project_keys(p.get("name", "")) & off)]


def _only_picked(cv_projects: list, names: list[str], base_projects: list) -> list:
    """The CV's projects held to the ones chosen for the job, in that order: one the model added goes, and one it left
    out comes back with the profile's own description."""
    out = []
    for name in names:
        keys = _project_keys(name)
        mine = next((p for p in cv_projects or [] if _project_keys(p.get("name", "")) & keys), None)
        mine = mine or next((p for p in base_projects or [] if p.get("name") == name), None)
        if mine:
            out.append(mine)
    return out


def _fill_projects(cv_projects: list, names: list[str], base_projects: list) -> list:
    """The CV's projects made up to three, when the profile has them, from `names` in order: a CV never shows fewer
    because the model left one out."""
    def same(a: str, b: str) -> bool:      # the model may word a name its own way: 'Pantry Planner (meal planning)'
        return any(x.startswith(y) or y.startswith(x) for x in _project_keys(a) for y in _project_keys(b))

    out = list(cv_projects or [])
    for name in names:
        if len(out) >= cv_layout.MAX_PROJECTS:
            break
        if not any(same(p.get("name", ""), name) for p in out):
            out += [p for p in base_projects or [] if p.get("name") == name][:1]
    return out


def _drop_employer_projects(cv: dict) -> list:
    """The CV's projects without any that is an employer in its experience too: a candidate's own product is often in
    the profile as both ('RootLayer' and 'Rootlayer Ltd'), and a one-page CV shouldn't spend two entries on it."""
    def key(name: str) -> str:
        short = re.sub(r"\W+(?:ltd|limited|llp|plc|inc|llc)\W*$", "", doc_check._short_name(name), flags=re.I)
        return re.sub(r"[^a-z0-9]", "", short.lower())

    employers = {key(r.get("employer", "")) for r in doc_render.printed_roles(cv) if r.get("bullets")} - {""}
    return [p for p in cv.get("projects") or [] if key(p.get("name", "")) not in employers]


def opening_names_barred_project(letter: dict, persona: dict) -> list[str]:
    """Projects the candidate keeps out of a letter's opening (Project.not_in_opening) that its first paragraph names."""
    first = next(iter(letter.get("paragraphs") or []), "")
    names = [_project_short_name(p.get("name", "")) for p in persona.get("projects") or [] if p.get("not_in_opening")]
    return [n for n in names if n and re.search(rf"\b{re.escape(n)}\b", first, re.I)]


def _letter_findings(letter: dict, persona: dict, job: dict, research: str, hook: str,
                     off_names: list[str] = ()) -> list[dict]:
    """What the letter's one targeted revision has to fix: unbacked claims, machine-sounding words, stock phrases, a gap
    told as a lack, a barred opening, a project the candidate turned off for documents."""
    return (doc_check.check_facts("cover_letter", letter, persona, job, research)
            + doc_check.check_style("cover_letter", letter)
            + doc_check.check_stock(letter)
            + doc_check.check_gap_talk(letter)
            + doc_check.check_letter_ends(letter, persona, job)
            + doc_check.check_off_projects("cover_letter", letter, list(off_names))
            + [{"kind": "opening", "field": "paragraphs.0", "label": "First paragraph", "value": name,
                "message": f"it names {name}, which the candidate keeps out of the opening"
                           + (f": open on {_project_short_name(hook)} instead" if hook else "")}
               for name in opening_names_barred_project(letter, persona)])


# How many skills a tailored CV lists: the candidate's own CV design shows about 30, in 5 rows.
_MIN_CV_SKILLS, _MAX_CV_SKILLS = 20, 30
_CV_SKILLS_CEILING = 40   # a choice a little over the asked-for range is still better than the full list
_MIN_KEPT_SKILLS = 10     # fewer real skills than this left after dropping the rest: use the full list


def _chosen_skills(groups, base: list[dict]) -> list[dict] | None:
    """
    The model's choice of job-relevant skills, keeping only the profile's own skills in the
    profile's spelling: anything it invented, renamed or repeated is dropped, and an unnamed row
    becomes "Other" (rows past doc_render.MAX_SKILL_GROUPS fold when rendered). None when fewer than
    _MIN_KEPT_SKILLS remain, or more than _CV_SKILLS_CEILING: then the profile's full list is used.
    """
    spelling = {str(s).strip().lower(): str(s).strip()
                for g in base for s in (g.get("items") or []) if s and str(s).strip()}
    if not isinstance(groups, list):
        return None
    out, seen = [], set()
    for g in groups:
        if not isinstance(g, dict) or not isinstance(g.get("items"), list):
            continue
        row = []
        for s in g["items"]:
            key = str(s).strip().lower()
            if key in spelling and key not in seen:
                seen.add(key)
                row.append(spelling[key])
        if row:
            out.append({"category": str(g.get("category") or "").strip() or "Other", "items": row})
    return out if _MIN_KEPT_SKILLS <= len(seen) <= _CV_SKILLS_CEILING else None


def _cv_location(core: dict) -> str:
    """'City, Country' for the CV header, as in the candidate's CV ("Bristol, United Kingdom")."""
    city = (core.get("city") or core.get("location") or "").strip()
    country = (core.get("country") or "").strip()
    if not country or country.lower() in city.lower():
        return city
    return f"{city}, {country}" if city else country


def _restore_role_dates(roles: list, base_roles: list) -> list:
    """
    Each role keeps the profile's own dates (the model tends to reformat them): matched by employer
    and title, else by employer alone when the profile has one role there.
    """
    def key(text) -> str:
        return re.sub(r"[^a-z0-9]", "", (text or "").lower())

    out = []
    for role in roles or []:
        same = [b for b in base_roles if key(b.get("employer")) == key(role.get("employer"))]
        match = next((b for b in same if key(b.get("title")) == key(role.get("title"))),
                     same[0] if len(same) == 1 else None)
        if match:
            role = {**role, "start_date": match.get("start_date", ""), "end_date": match.get("end_date", "")}
        out.append(role)
    return out


def _restore_project_depth(cv_projects: list, base_projects: list) -> list:
    """
    Keep the model's tailored project selection AND its now role-specific description
    (grounded in the persona twin's real problem/outcomes, which the model is given).
    We only restore the canonical link from the persona so URLs can't be dropped or
    mangled, and backfill the tech list when the model returned none — identity-safe
    touch-ups, not a wholesale overwrite of the model's tailoring.
    """
    def norm(s: str) -> str:
        return re.sub(r"[^a-z0-9]", "", (s or "").lower())

    by_name = {norm(p.get("name", "")): p for p in (base_projects or []) if p.get("name")}
    out = []
    for p in cv_projects or []:
        key = norm(p.get("name", ""))
        match = by_name.get(key)
        if not match:  # fuzzy: one name is a substring of the other (handles added subtitles)
            for bk, bp in by_name.items():
                if bk and key and (bk in key or key in bk):
                    match = bp
                    break
        if match:
            p = dict(p)
            if match.get("link"):
                p["link"] = match["link"]
            if not p.get("tech") and match.get("tech"):
                p["tech"] = match["tech"]
        out.append(p)
    return out


_MAX_ROW_SKILLS = 8


def _top_up_skills(skills: list[dict], base: list[dict], cv: dict, job: dict) -> tuple[list[dict], list[str]]:
    """
    Add the ad's technical terms that the candidate lists as skills but the tailored CV leaves out,
    each to the row it belongs in (its profile group's, else the row holding most of its group).
    Only the profile's own skills, in its spelling, so nothing is invented. Returns (rows, added).
    """
    ad = doc_check.terms_in(f"{job.get('title', '')}\n{job.get('description', '')}")
    wanted = ad - doc_check.terms_in(doc_check.document_text("cv", {**cv, "skills": skills}))
    if not wanted:
        return skills, []
    rows = [{"category": g.get("category") or "Other", "items": list(g.get("items") or [])} for g in skills]
    have = {str(s).lower() for r in rows for s in r["items"]}
    added: list[str] = []
    for g in base:
        mates = {str(x).lower() for x in g.get("items") or []}
        for s in g.get("items") or []:
            hit = doc_check.terms_in(str(s)) & wanted
            if not hit or str(s).lower() in have:
                continue
            open_rows = [r for r in rows if len(r["items"]) < _MAX_ROW_SKILLS]
            row = next((r for r in open_rows if r["category"].lower() == str(g.get("category") or "").lower()), None)
            if row is None and open_rows:
                best = max(open_rows, key=lambda r: len(mates & {str(x).lower() for x in r["items"]}))
                row = best if mates & {str(x).lower() for x in best["items"]} else None
            if row is None:
                if len(rows) < doc_render.MAX_SKILL_GROUPS:
                    row = {"category": g.get("category") or "Other", "items": []}
                    rows.append(row)
                elif open_rows:
                    row = open_rows[-1]
                else:
                    continue
            row["items"].append(s)
            have.add(str(s).lower())
            wanted -= hit
            added.append(str(s))
    return rows, added


def _finding_keys(findings: list[dict]) -> set[tuple[str, str]]:
    return {(f["kind"], str(f["value"]).lower()) for f in findings}


# How a CV says one of the ad's set phrases (doc_check._PHRASES). Left to itself the model made it the subject ("The API
# design syncs a log"), and turned "Designed" into "Led", or "Designed and built" into "Did".
_PHRASE_RULES = (
    "Keep the verb that work already has and put the phrase beside it ('Designed and built a database, including the data "
    "modelling for…', 'Built the data pipelines that…', 'Built the service, from API design to deployment'). Never swap "
    "'Owned', 'Led', 'Designed' or 'Built' for 'Did', 'Handled' or 'Contributed to', and never write 'led' or 'owned' where "
    "the candidate data doesn't. The phrase names work the candidate did, never what the software is or does ('The API "
    "design syncs…', 'Its data pipelines import…'). Say each phrase once in the whole CV, in the one place that shows it "
    "best, and leave it out if it only fits awkwardly"
)


def _issue_lines(findings: list[dict]) -> str:
    lines = []
    for f in findings:
        fix = {"word": "use plain wording instead",
               "stock": "say plainly what happened or what was done instead, or drop the sentence if it only sums up",
               "gap": "cut it; only where the ad calls that skill essential, say instead what they have used that is close "
                      "and that they'd learn it on the job, with no negative and not in the first or last paragraph",
               "opening": "tell the paragraph's story from that project, using only what the candidate data states",
               "employer_first": "put the candidate in it: start from what they've done or want to do, and keep the fact "
                                 "about the employer only as part of a sentence about them",
               "who": "say it in one clause of a sentence that's already there",
               "wish": "say the one in the last paragraph another way ('I want to')",
               "echo": "say it in the candidate's own everyday words",
               "length": f"rewrite it as 2 sentences of at most {doc_render.SUMMARY_CHARS} characters in all, keeping the "
                         "specialism and the strongest fact",
               "credit": "say so in a few plain words in that entry, keeping the rest",
               "founder": "say what was built or done there instead, naming the product if it helps",
               "as_asked": "rewrite it to the length and the parts the question asks for, keeping the strongest facts",
               "figures": "keep the one or two that matter most and say the rest in words",
               "own_company": "say so once in its first bullet in a few plain words, keeping the rest",
               "phrase": f"where the work described really is that, say “{f['value']}” once, in one of the entries quoted "
                         "here, keeping its other words and about its length; where it isn't, leave it exactly as it is. "
                         f"{_PHRASE_RULES}",
               }.get(f["kind"], "remove it, or replace it with a fact the candidate data states")
        lines.append(f"- {f['label']}: {f['message']} — {fix}")
    return "\n".join(lines)


# How the candidate writes, from what they wrote before AI tools: for the cover letter and for the written answers on a
# form (answers.py), so that the two read as one person.
VOICE = (
    "VOICE: this matters most. The candidate writes the way they'd explain their work to someone across a "
    "table: what they were doing, what happened, and what they did about it, often joined with 'so' or 'but'. "
    "Everyday words ('looked into', 'went with', 'kept apart'), contractions, mostly sentences under 25 words. "
    "The reader may be an engineer, so call a tool or method by its usual name, but say what it was for rather "
    "than listing how it is configured. Sentences lead on from each other; never a run of short unconnected "
    "facts. Tell the fact and stop: never add a sentence saying what it shows, proves or taught, or "
    "what habit, discipline or approach they'd bring. When something didn't work, say so plainly. Never "
    "state a feeling, a motive or a hope the candidate data doesn't state. Full stops and commas, no "
    "semicolons or dashes. British spelling, active voice. "
)


# Goes with every prompt that writes CV text: the rules are in the candidate data as 'candidate_rules'.
_CV_RULES_NOTE = (
    "CANDIDATE'S RULES: 'candidate_rules' in the candidate data, when present, holds the candidate's own rules on what "
    "may be claimed. They outrank every other instruction except the JSON shape. Apply each one that touches something "
    "the CV mentions; never copy a rule out or mention one that doesn't apply. Where a rule gives first-person wording "
    "('our engine', 'I led the testing'), put it in CV style ('the team's engine', 'led the testing'). Work done with "
    "others, or set as an exercise or brief by someone else, says so in a few words in its own entry. "
)


def _own_company_note(persona: dict) -> str:
    """What the prompts that write CV text say of a company the candidate founded; "" when there's none."""
    names = ", ".join(doc_check.own_companies(persona))
    return (f"OWN COMPANY: the candidate founded {names}. Keep that out of the summary: there, never write 'founder', "
            "'founded' or 'own company'; say what was built or done, naming the product if it helps. In the experience "
            "section its first bullet says once, in a few plain words, that it is the candidate's own (such as "
            "'for my own product', with the 'my'), and nowhere else. ") if names else ""


# "for own product", "as an own product", "Shipped own product": CV style leaves out "my", which these can't do without.
_BARE_OWN = re.compile(r"\b(for|of|as|in|on|to|with|from|behind|around|across|into|by|inside|within|\w+ed|built|ran|led) "
                       r"(?:an )?own (?=(?:[\w-]+ ){0,3}(?:company|business|start-?up|product|platform|venture|service|saas)\b)", re.I)


def _say_my_own(cv: dict, persona: dict) -> dict:
    """The CV with "my own product" where a role at the candidate's own company says "own product" alone."""
    own = {doc_check._norm(n) for n in doc_check.own_companies(persona)}
    if not own:
        return cv
    return {**cv, "experience": [
        {**role, "bullets": [_BARE_OWN.sub(r"\1 my own ", b) for b in role.get("bullets") or []]}
        if doc_check._norm(doc_check._short_name(role.get("employer", ""))) in own else role
        for role in cv.get("experience") or []]}


def _cv_findings(cv: dict, persona: dict, job: dict, off_names: list[str] = ()) -> list[dict]:
    """What the CV's one targeted revision has to fix: unbacked claims, shared or set work not credited, a summary too
    long to print, machine-sounding words, a project the candidate turned off for documents, a founder mention in the
    summary, a company of their own the experience doesn't say is theirs, work the ad has a set phrase for that the CV
    describes without it."""
    return (doc_check.check_facts("cv", cv, persona, job) + doc_check.check_credit(cv, persona)
            + doc_check.check_founder(cv, persona) + doc_check.check_summary(cv) + doc_check.check_style("cv", cv)
            + doc_check.check_off_projects("cv", cv, list(off_names)) + doc_check.check_phrases(cv, job))


def _add_credits(cv: dict, persona: dict) -> tuple[dict, int]:
    """The CV with a plain sentence on each entry that still doesn't credit shared or set work, or say a company is the
    candidate's own, and how many it took: the candidate's honesty doesn't depend on the model."""
    findings = doc_check.check_credit(cv, persona) + [f for f in doc_check.check_founder(cv, persona) if f.get("credit")]
    if not findings:
        return cv, 0
    cv = copy.deepcopy(cv)
    for f in findings:
        section, i, *_ = f["field"].split(".")
        entry = cv[section][int(i)]
        if section == "projects":
            entry["description"] = f"{(entry.get('description') or '').strip()} {f['credit']}".strip()
        else:
            entry["bullets"] = [*(entry.get("bullets") or [])]
            if entry["bullets"]:
                entry["bullets"][0] = f"{entry['bullets'][0].strip().rstrip('.')}. {f['credit']}"
            else:
                entry["bullets"] = [f["credit"]]
    return cv, len(findings)


_CV_TEXT_SHAPE = ('{"summary": str, "experience": [{"title", "employer", "bullets": [str]}], '
                  '"projects": [{"name", "description", "tech": [str]}]}')


def _cv_text(cv: dict) -> dict:
    """The CV's free text (what a revision may change), with names to keep each part in place."""
    return {
        "summary": cv.get("summary", ""),
        "experience": [{"title": r.get("title", ""), "employer": r.get("employer", ""), "bullets": r.get("bullets", [])}
                       for r in cv.get("experience") or []],
        "projects": [{"name": p.get("name", ""), "description": p.get("description", ""), "tech": p.get("tech", [])}
                     for p in cv.get("projects") or []],
    }


def _word_count(value) -> int:
    return sum(len(s.split()) for s in doc_check._flatten(value))


# The verbs that say how much of the work was the candidate's, and the ones that claim the most.
_PART_VERBS = re.compile(r"\b(?:owned|led|founded|architected|designed|built|rebuilt|developed|created|implemented)\b", re.I)
_LEAD_VERBS = {"owned", "led", "founded", "architected"}


def _changes_part(before: str, after: str) -> bool:
    """Whether a rewording drops a verb that says what the candidate did, or adds one that claims more."""
    was, now = ({v.lower() for v in _PART_VERBS.findall(t)} for t in (before, after))
    return bool(was - now or (now - was) & _LEAD_VERBS)


def _flagged_only(cv: dict, revised: dict, findings: list[dict]) -> dict:
    """
    The revision with every line no finding names put back as it was: told to fix one entry, the model also reworded
    others ("Owned the engine" became "Handled the engine"). A line changed only to say the ad's phrase is put back too
    when that changed the candidate's part in the work.
    """
    kinds: dict[str, set[str]] = {}
    for f in findings:
        for field in f.get("fields") or [f["field"]]:
            kinds.setdefault(field, set()).add(f["kind"])

    def pick(field: str, before, after):
        why = kinds.get(field)
        if not why or (why == {"phrase"} and _changes_part(str(before), str(after))):
            return before
        return after

    out = copy.deepcopy(revised)
    out["summary"] = pick("summary", cv.get("summary"), revised.get("summary"))
    for i, (was, now) in enumerate(zip(cv.get("experience") or [], out.get("experience") or [])):
        here = {k: v for k, v in kinds.items() if k.startswith(f"experience.{i}.")}
        # A role's credit may go in any of its bullets, and an unknown employer is about all of them.
        if f"experience.{i}.employer" in here or any(v & {"credit", "own_company"} for v in here.values()):
            continue
        before, after = was.get("bullets") or [], now.get("bullets") or []
        if len(before) == len(after):
            now["bullets"] = [pick(f"experience.{i}.bullets.{j}", b, a) for j, (b, a) in enumerate(zip(before, after))]
        elif all(v == {"phrase"} for v in here.values()):   # nothing to take out, so no bullet should have gone
            now["bullets"] = before
    for i, (was, now) in enumerate(zip(cv.get("projects") or [], out.get("projects") or [])):
        if f"projects.{i}.name" not in kinds:
            for key in ("description", "tech"):
                if key in now:
                    now[key] = pick(f"projects.{i}.{key}", was.get(key), now[key])
    return out


async def _revise_cv_text(cv: dict, findings: list[dict], candidate: dict, job: dict, note: str = "") -> dict | None:
    """
    One targeted pass over the CV's free text to fix what the document check flagged: claims the
    candidate data doesn't back, and machine-sounding words. Returns the CV with the revised summary,
    bullets and project text, or None when the reply doesn't keep the CV's shape. Only what was flagged changes.
    """
    data = await _llm_json(
        system=(
            "You check a tailored CV against the candidate's own data. Fix ONLY the listed issues and leave "
            "every other word as it is. A number, technology, employer or project the candidate data doesn't "
            "state must be removed or replaced by one it does state — never invent, estimate or round one. "
            f"Keep each bullet's meaning and length. {_CV_RULES_NOTE}{note}Return ONLY JSON in exactly the shape you were given: "
            f"{_CV_TEXT_SHAPE}, same roles and projects in the same order."
        ),
        user=(f"ISSUES TO FIX:\n{_issue_lines(findings)}\n\nCV TEXT (JSON):\n{json.dumps(_cv_text(cv), ensure_ascii=False)}\n\n"
              f"TARGET JOB: {job.get('title', '')} at {job.get('company', '')}\n\n"
              f"CANDIDATE DATA (JSON):\n{json.dumps(candidate, ensure_ascii=False)}"),
        max_tokens=2048,
        label="revise_cv",
    )
    revised = _merge_cv_text(cv, data)
    return None if revised is None else _flagged_only(cv, revised, findings)


_CV_RUBRIC = (
    "1. RELEVANCE: the ad's three most important requirements are visibly answered in the summary, when the CV has one, "
    "and in the first bullet of the most relevant role or project, in the ad's own words where the candidate data supports "
    "them. 2. EVIDENCE: every bullet is a strong verb + what was built or done + a concrete result or scope that "
    "the candidate data states; no generic claims ('collaborated with cross-functional teams', 'worked on "
    "various projects'). 3. SUMMARY: leave it empty when it is empty; otherwise a specific specialism and domain plus one concrete strength; no cliché "
    "openers or closing filler, no pronouns. 4. PROJECTS: what it does, how it works, and a real result, framed "
    "for this job's domain. 5. ORDER: the most job-relevant bullet comes first in each role; the most relevant "
    "role may carry a third bullet when the data backs one, the others one or two."
)

_LETTER_RUBRIC = (
    "The letter is in the candidate's own plain voice; judge it as that, never make it more formal or reshape it. "
    "1. OPENING (first paragraph): the candidate is in its first sentence; it says once, in a clause, who they are now "
    "(their degree or their job); it says what the project or work is before or as it names it; and it names the "
    "employer and ONE specific part of this job, in a sentence the candidate is also in. Each sentence picks up from "
    "the one before. A fault: a sentence that only describes the employer, praise, the employer's own slogan, a fact so "
    "general that another employer's name could replace theirs, a project's whole story, or a claim that a past project "
    "made them want this job, unless the candidate gave that reason. 2. PROOF (the two middle paragraphs): each tells one thing the candidate built or did "
    "that is close to what the ad asks for: what the problem was, what they did and what came of it. The first is about the work paragraph 1 named: if one changes, so does the "
    "other. Exactly two "
    "proofs, of two different kinds of thing the ad asks for, no detail told twice. 3. GAPS: the letter doesn't bring "
    "up what the candidate lacks. The one exception is a skill the ad calls essential, and then only as one positive "
    "sentence beside the closest thing they have used; never in the first or last paragraph. 4. CLOSE: one or "
    "two short sentences that come back to the work the first paragraph said they want, and nothing the letter hasn't "
    "already mentioned; the thanks are added afterwards. A fault: a new part of the job, the ad's own wording, a "
    "question for the team, an offer to talk something through, more than 30 words, perks or salary. 5. VOICE: first person, everyday "
    "words, mostly short sentences that lead on from each other. A fault: a sentence that explains what the story "
    "shows about the candidate ('both show the same discipline', 'that is the approach I'd bring'), a list of "
    "settings or tools, a feeling or motive the candidate data doesn't state, more than about four figures in the "
    "whole letter, 'I'd like to' more than once in the whole letter, semicolons, clichés."
)

# The ways a letter can open. Each starts from the candidate, because the reader knows their own company and not who is
# writing: openings that described the employer first left the candidate out and read as three unconnected facts. The
# code picks one for each job, because a model left to choose starts every letter the same way; the same job always
# gets the same one, so writing its letter again doesn't change its shape.
_LETTER_OPENINGS = {
    "who": "ORDER: (a) who they are now, then straight on to the closest thing they've built or done; (b) what it does; "
           "(c) how that is like one part of this employer's work, and that they'd like to do it there.",
    "did": "ORDER: (a) start with 'I' and the closest thing they've built or done, told in everyday words; (b) what "
           "it does or how it works, as far as it matters for this job; (c) who they are now and, in the same sentence, "
           "which part of this employer's work is like it and that they'd like to do it.",
    "want": "ORDER: (a) which ONE part of this job they'd like to do, naming the employer, with who they are now in the "
            "same sentence; (b) the closest thing they've built or done, as the reason; (c) what the two have in common.",
    "job": "ORDER: (a) take ONE thing this job involves, as concretely as the ad puts it, and say in the same sentence "
           "that they've done something like it and where; (b) what that project or work is; (c) who they are now, and that they'd like to do this work at "
           "this employer.",
}
_OPENING_RULES = (
    "'Who they are now' is their degree subject and university in one clause if they graduated in the last few years, "
    "else their present job; say it once, with the subject's capital letters, and never add a grade. It always shares its sentence with the work they've done or "
    "the job they want, never with an unrelated fact added to fill it out. Never write a sentence that only describes the "
    "employer: the employer already knows what it does, so an employer fact goes in a sentence the candidate is also in. "
    "Say what a project is, and who it's for, before or as you name it. Each sentence picks up something from the one "
    "before it. Name the work itself, never 'similar work', 'a similar problem' or 'do the same'. "
)

# What its last paragraph says before the candidate's own thanks, which finish it. It comes back to what
# the opening said. An ending that had to name a part of the job the letter hadn't mentioned read as if it came from
# nowhere, and so did a question for the team or an offer to talk something through: the candidate said so of both.
_LETTER_CLOSES = {
    "team": "say what they've been doing this work on so far (their own projects, a small team, a placement: whatever "
            "the letter's two stories were) and, joined to it, that they want to do it next with this employer's team. "
            "Don't start with 'I want'",
    "start": "say that the work the first paragraph named is what they want to start their career doing; if this job isn't "
             "a graduate, junior or entry-level one, say it's what they want to keep doing",
}
_CLOSING_RULES = (
    "one or two short, plain sentences, about 25 words and never over 30. Come back to the work the first paragraph "
    "named, and add NOTHING the letter hasn't already mentioned: no new task, tool or part of the job. Talk about the "
    "work itself rather than saying 'like' or 'the kind of work I did on' a project. Don't use "
    "'I'd like to' here, and don't copy the ad's wording. Say it simply, as a person would: no praise, no jargon, no "
    "promise about results. It is a statement: never a question for the team, never wanting to hear, ask or learn how "
    "the team does something, never an offer to talk something through, never a sum-up of what the stories show. "
    "Every sentence is about the candidate: never tell the employer what its customers or staff need. No "
    "claim about the candidate's past, plans or feelings that the candidate data doesn't state"
)


def _job_number(job: dict) -> int:
    return zlib.crc32(f"{job.get('company', '')}|{job.get('title', '')}".casefold().encode())


def _letter_opening(job: dict) -> str:
    """Which of _LETTER_OPENINGS this job's letter uses."""
    return list(_LETTER_OPENINGS)[_job_number(job) % len(_LETTER_OPENINGS)]


def _letter_close(job: dict) -> str:
    """Which of _LETTER_CLOSES this job's letter uses."""
    return list(_LETTER_CLOSES)[_job_number(job) // len(_LETTER_OPENINGS) % len(_LETTER_CLOSES)]


def _letter_gaps(names, persona: dict) -> list[str]:
    """The skills the model says the ad calls essential and the profile doesn't show, for telling the candidate (the
    letter doesn't). One the profile does name is dropped: the model missed it."""
    known = f" {doc_check._norm(doc_check.persona_text(persona))} "
    out = [str(n).strip() for n in names if isinstance(n, str) and n.strip()] if isinstance(names, list) else []
    return [n for n in dict.fromkeys(out) if len(n) <= 60 and f" {doc_check._norm(n)} " not in known][:4]


# How the candidate ends every letter.
_CLOSING_LINE = "Thank you for your time and consideration. I hope to hear from you soon."
_SIGN_OFF = "Kind regards"


def _with_closing_line(paragraphs: list[str]) -> list[str]:
    """The letter's last paragraph ending on the candidate's closing line, in place of any thanks the model wrote. A
    paragraph of thanks alone joins the one before it: two short lines at the foot of the page read as scraps."""
    *before, last = paragraphs or [""]
    last = re.sub(r"(\s*(?:Thank you|Thanks|I hope|I look forward)\b[^.!]*[.!])+\s*$", "", last.strip())
    if not last and before:
        last = before.pop().strip()
    return [*before, f"{last} {_CLOSING_LINE}".strip()] if paragraphs else paragraphs


async def _critique_cv_text(cv: dict, candidate: dict, job: dict, note: str = "") -> tuple[dict | None, list[str]]:
    """
    A critique-and-revise pass on writing quality: the model reviews the CV text against _CV_RUBRIC
    and the ad, lists what falls short, and rewrites only those parts. Returns (revised CV or None,
    issues found). The caller keeps the revision only if it passes the document check.
    """
    data = await _llm_json(
        system=(
            "You are a demanding recruiter reviewing a tailored CV for one job. Judge the CV text against this "
            f"rubric: {_CV_RUBRIC} "
            "List each real shortfall in 'issues' (short, specific: where and what). Then rewrite ONLY the parts "
            "with an issue in 'revised'; copy everything else exactly. STRICT: use only facts the candidate data "
            "states — never add a number, technology, employer or project it doesn't, and never estimate one. Keep "
            "names, the same roles and projects in the same order, and about the same length (the CV must still "
            f"fit one page). {_CV_RULES_NOTE}{note}If nothing falls short, return an empty 'issues' list. Return ONLY JSON: "
            f'{{"issues": [str], "revised": {_CV_TEXT_SHAPE}}}.'
        ),
        user=(f"TARGET JOB: {job.get('title', '')} at {job.get('company', '')}\n"
              f"JOB DESCRIPTION:\n{_ad_text(job)}\n\n"
              f"CV TEXT (JSON):\n{json.dumps(_cv_text(cv), ensure_ascii=False)}\n\n"
              f"CANDIDATE DATA (JSON):\n{json.dumps(candidate, ensure_ascii=False)}"),
        max_tokens=3000,
        label="critique_cv",
    )
    if not isinstance(data, dict):
        return None, []
    issues = [str(i).strip() for i in data.get("issues") or [] if str(i).strip()]
    if not issues:
        return None, []
    return _merge_cv_text(cv, data.get("revised")), issues


async def _critique_letter_text(letter: dict, persona: dict, job: dict, research: str) -> tuple[dict | None, list[str]]:
    """The cover-letter counterpart of _critique_cv_text, judged against _LETTER_RUBRIC."""
    data = await _llm_json(
        system=(
            "You are a demanding recruiter reviewing a cover letter for one job. Judge it against this rubric: "
            f"{_LETTER_RUBRIC} "
            "List each real shortfall in 'issues' (short, specific: which paragraph and what). Then rewrite ONLY "
            "the paragraphs with an issue; copy the others exactly. Keep the plain wording: never swap an everyday "
            "word for a grander one or add a sentence that sums up. The closing thanks are the candidate's own and not "
            "an issue; nor is saying in the first paragraph that they'd like to do this work. If the candidate gave "
            "their own reason for wanting the job, keep it as they put it. STRICT: use only facts from the candidate "
            "data, the job ad and the company research — never add a number or technology none of them states. "
            "Keep the same number of paragraphs and the same length: a rewrite is never shorter by more than a few words. If nothing falls short, "
            'return an empty \'issues\' list. Return ONLY JSON: {"issues": [str], "paragraphs": [str]}.'
        ),
        user=(f"JOB: {job.get('title', '')} at {job.get('company', '')}\n"
              f"DESCRIPTION: {_ad_text(job)}\n\n"
              f"LETTER (JSON):\n{json.dumps({'paragraphs': letter.get('paragraphs', [])}, ensure_ascii=False)}\n\n"
              f"CANDIDATE PERSONA (JSON): {json.dumps(_llm_persona(persona), ensure_ascii=False)}"
              + (f"\n\nCANDIDATE'S OWN REASON FOR WANTING THIS JOB: {letter['reason']}" if letter.get("reason") else "")
              + (f"\n\nCOMPANY RESEARCH:\n{research}" if research else "")),
        max_tokens=1500,
        label="critique_letter",
    )
    if not isinstance(data, dict):
        return None, []
    issues = [str(i).strip() for i in data.get("issues") or [] if str(i).strip()]
    paragraphs = data.get("paragraphs")
    if not issues:
        return None, []
    if (not isinstance(paragraphs, list) or len(paragraphs) != len(letter.get("paragraphs") or [])
            or not all(isinstance(p, str) and p.strip() for p in paragraphs)):
        return None, issues
    return {**letter, "paragraphs": [p.strip() for p in paragraphs]}, issues


def _merge_cv_text(cv: dict, data) -> dict | None:
    """The CV with a revision's summary, bullets and project text, or None when the revision doesn't
    keep the CV's shape (same roles and projects, in the same order)."""
    if not isinstance(data, dict):
        return None
    text = _cv_text(cv)
    roles, projects = data.get("experience"), data.get("projects")
    if (not isinstance(roles, list) or len(roles) != len(text["experience"])
            or not isinstance(projects, list) or len(projects) != len(text["projects"])):
        return None
    out = copy.deepcopy(cv)
    # A CV written without a summary (cv_layout.wants_summary) doesn't gain one here.
    if text["summary"] and isinstance(data.get("summary"), str) and data["summary"].strip():
        out["summary"] = data["summary"].strip()
    for role, new in zip(out.get("experience") or [], roles):
        bullets = new.get("bullets") if isinstance(new, dict) else None
        if isinstance(bullets, list) and all(isinstance(b, str) for b in bullets):
            role["bullets"] = [b.strip() for b in bullets if b.strip()]
    for proj, new in zip(out.get("projects") or [], projects):
        if not isinstance(new, dict):
            continue
        if isinstance(new.get("description"), str) and new["description"].strip():
            proj["description"] = new["description"].strip()
        if isinstance(new.get("tech"), list):
            proj["tech"] = [str(t).strip() for t in new["tech"] if str(t).strip()]
    return out


async def _revise_letter_text(letter: dict, findings: list[dict], persona: dict, job: dict) -> dict | None:
    """The cover-letter counterpart of _revise_cv_text: fixes the flagged paragraphs only."""
    data = await _llm_json(
        system=(
            "You check a cover letter against the candidate's own data and the job ad. Fix ONLY the listed "
            "issues and leave every other word as it is. A number or technology that neither the candidate "
            "data nor the job ad states must be removed or replaced by one they do state — never invent one. "
            'Return ONLY JSON: {"paragraphs": [str]}, the same number of paragraphs in the same order.'
        ),
        user=(f"ISSUES TO FIX:\n{_issue_lines(findings)}\n\n"
              f"LETTER (JSON):\n{json.dumps({'paragraphs': letter.get('paragraphs', [])}, ensure_ascii=False)}\n\n"
              f"JOB: {job.get('title', '')} at {job.get('company', '')}\nDESCRIPTION: {_ad_text(job)}\n\n"
              f"CANDIDATE PERSONA (JSON): {json.dumps(_llm_persona(persona), ensure_ascii=False)}"),
        max_tokens=1024,
        label="revise_letter",
    )
    paragraphs = data.get("paragraphs") if isinstance(data, dict) else None
    if (not isinstance(paragraphs, list) or len(paragraphs) != len(letter.get("paragraphs") or [])
            or not all(isinstance(p, str) and p.strip() for p in paragraphs)):
        return None
    return {**letter, "paragraphs": [p.strip() for p in paragraphs]}


# Which documents get the critique-and-revise pass on writing quality: DOC_CRITIQUE is a comma-separated
# list of "cv" and "letter" ("0" or empty for none). Letters only by default. On the quality eval
# (evals/test_doc_quality_eval.py, three runs of six adverts) the critiqued letter beat its draft every run
# (4-2, 5-1, then 2-1 with 3 ties when judged in both orders); CVs were mixed (1-3, 4-0, 2-0), so for CVs
# it isn't yet worth the extra model call.
_DOC_CRITIQUE = {k.strip() for k in os.environ.get("DOC_CRITIQUE", "letter").split(",")} & {"cv", "letter"}
_CRITIQUE_GROWTH = 1.15   # a rewrite may run this much longer before it would crowd the page


def _critique_holds(doc_type: str, before: dict, after: dict, persona: dict, job: dict, research: str = "") -> bool:
    """A quality rewrite is kept only if the document check finds nothing new in it and it hasn't grown
    past _CRITIQUE_GROWTH."""
    def found(doc):
        return (doc_check.check_facts(doc_type, doc, persona, job, research) + doc_check.check_style(doc_type, doc)
                + (doc_check.check_stock(doc) + doc_check.check_gap_talk(doc) if doc_type == "cover_letter" else []))
    text = (lambda d: d.get("paragraphs")) if doc_type == "cover_letter" else _cv_text
    return (_finding_keys(found(after)) <= _finding_keys(found(before))
            and _word_count(text(after)) <= _CRITIQUE_GROWTH * max(1, _word_count(text(before))))


def _better(before: list[dict], after: list[dict]) -> bool:
    """A revision is kept only when it clears findings and introduces none of its own."""
    return len(after) < len(before) and _finding_keys(after) <= _finding_keys(before)


def _seniority(persona: dict) -> str:
    """
    Classify a persona as 'junior' (recent grad / early career) or 'experienced'.
    Drives CV section order (Education-first for juniors), length discipline, and
    cover-letter framing — per the 2026 graduate application strategy.
    """
    import datetime as _dt
    hist = [e for e in persona.get("history") or [] if not e.get("is_activity")]   # a society's lead isn't a senior job
    senior_kw = ("senior", "lead", "principal", "staff", "head of",
                 "director", "manager", " vp", "vice president", "chief")
    if any(any(k in (e.get("title", "") or "").lower() for k in senior_kw) for e in hist):
        return "experienced"

    now = _dt.date.today().year
    starts, ends = [], []
    for e in hist:
        sm = re.search(r"(19|20)\d{2}", str(e.get("start_date", "")))
        if sm:
            starts.append(int(sm.group(0)))
        if e.get("is_current"):
            ends.append(now)
        else:
            em = re.search(r"(19|20)\d{2}", str(e.get("end_date", "")))
            if em:
                ends.append(int(em.group(0)))
    span = (max(ends) - min(starts)) if (starts and ends) else 0
    # Internships / placements don't make a recent grad "experienced" — only count
    # substantive roles when using the role-count heuristic (the graduate flow's
    # whole point is to keep interns on the Education-first / junior track).
    intern_kw = ("intern", "internship", "placement", "trainee", "work experience")
    substantive = [
        e for e in hist
        if not any(k in (e.get("title", "") or "").lower() for k in intern_kw)
    ]
    if span >= 4 or len(substantive) >= 3:
        return "experienced"
    return "junior"


career_stage = _seniority  # the feed ranks jobs at this level higher (jobs_db.get_jobs)


def _headline_from_persona(persona: dict, level: str) -> str:
    """
    A concise professional-identity line for the cover-letter header, e.g.
    'Computer Science Graduate'. Juniors derive it from their degree subject;
    experienced candidates use their most recent role title. Fallback only —
    the LLM normally supplies this.
    """
    edu = persona.get("education", []) or []
    hist = persona.get("history", []) or []
    if level == "junior" and edu:
        deg = edu[0].get("degree", "") or ""
        subj = re.sub(
            r"(?i)\b(b\.?sc|b\.?a|m\.?sc|m\.?a|b\.?eng|m\.?eng|ph\.?d|bachelor(?:'s)?|"
            r"master(?:'s)?|of|hons?|honours|honors|degree|with|in)\b", " ", deg)
        subj = re.sub(r"[()]", " ", subj)
        subj = re.sub(r"\s+", " ", subj).strip(" ,-")
        if subj:
            return f"{subj} Graduate"
    if hist:
        return hist[0].get("title", "")
    return ""


_CVDOC_SCHEMA = (
    '{"name":str,"headline":str,'
    '"contact":{"email":str,"phone":str,"location":str,"linkedin":str,"github":str,"website":str},'
    '"summary":str,"skills":[{"category":str,"items":[str]}],'
    '"experience":[{"title":str,"employer":str,"location":str,"start_date":str,"end_date":str,"bullets":[str]}],'
    '"education":[{"degree":str,"institution":str,"year":str,"grade":str}],'
    '"projects":[{"name":str,"description":str,"tech":[str],"link":str}],'
    '"certifications":[{"name":str,"issuer":str,"year":str}]}'
)


_ARCHETYPE_KEYWORDS: dict[str, list[str]] = {
    "SoftwareEngineer": [
        "backend", "frontend", "full stack", "infrastructure", "distributed",
        "microservices", "api", "platform", "devops", "cloud", "kubernetes",
        "scalability", "reliability", "systems design",
    ],
    "DataML": [
        "machine learning", "deep learning", "model", "pytorch", "tensorflow",
        "data pipeline", "analytics", "nlp", "natural language", "llm",
        "neural network", "training", "inference", "dataset", "feature engineering",
    ],
    "FinanceAnalyst": [
        "financial model", "valuation", "m&a", "equity", "quantitative",
        "trading", "investment", "portfolio", "risk", "derivatives",
        "fixed income", "hedge fund", "private equity", "due diligence",
    ],
}


def _detect_archetype(job_title: str, description: str) -> str:
    text = (job_title + " " + description).lower()
    scores = {arch: sum(1 for kw in kws if kw in text) for arch, kws in _ARCHETYPE_KEYWORDS.items()}
    return max(scores, key=lambda k: scores[k])


class _DDGLiteParser(HTMLParser):
    """
    Parser for DuckDuckGo Lite (https://lite.duckduckgo.com/lite/) HTML results.
    Results use class='result-link' for titles and class='result-snippet' for snippets.
    """

    def __init__(self):
        super().__init__()
        self._results: list[dict] = []
        self._current_title: str = ""
        self._current_url: str = ""
        self._current_snippet: str = ""
        self._in_title: bool = False
        self._in_snippet: bool = False

    def handle_starttag(self, tag, attrs):
        attrs_d = dict(attrs)
        cls = attrs_d.get("class", "")
        if tag == "a" and "result-link" in cls:
            self._in_title = True
            self._current_title = ""
            self._current_url = attrs_d.get("href", "")
        elif tag == "td" and "result-snippet" in cls:
            self._in_snippet = True
            self._current_snippet = ""

    def handle_data(self, data):
        if self._in_title:
            self._current_title += data
        elif self._in_snippet:
            self._current_snippet += data

    def handle_endtag(self, tag):
        if tag == "a" and self._in_title:
            self._in_title = False
            title = re.sub(r"\s+", " ", self._current_title).strip()
            if title and self._current_url:
                self._results.append({
                    "title": title,
                    "url": self._current_url,
                    "snippet": "",
                })
            self._current_title = ""
            self._current_url = ""
        elif tag == "td" and self._in_snippet:
            self._in_snippet = False
            snippet = re.sub(r"\s+", " ", self._current_snippet).strip()
            if self._results:
                self._results[-1]["snippet"] = snippet
            self._current_snippet = ""


async def _ddg_search(query: str, max_results: int = 15) -> list[dict]:
    """
    Query DuckDuckGo Lite endpoint (no API key required).
    Uses the lite POST endpoint which is more scraping-friendly than the main HTML endpoint.
    Returns a list of {title, url, snippet} dicts.
    """
    try:
        async with http_client.async_client(
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
            follow_redirects=True,
            timeout=12.0,
        ) as client:
            resp = await client.post(
                "https://lite.duckduckgo.com/lite/",
                data={"q": query, "kl": "uk-en"},
            )
            resp.raise_for_status()
            html = resp.text

        parser = _DDGLiteParser()
        parser.feed(html)
        return parser._results[:max_results]

    except Exception as exc:
        import logging as _logging
        _logging.getLogger("windrush.agent").warning("web_search failed: %s", exc)
        return []


async def _research_company(company: str, role: str = "") -> str:
    """
    Pull a few public facts about the employer (mission, product, what they do) via the
    DuckDuckGo Lite tool so the cover letter's "Why them?" paragraph can be grounded in
    real, company-specific detail rather than restating the job description. Best-effort:
    returns "" on failure so the letter still generates.
    """
    company = (company or "").strip()
    if not company:
        return ""
    try:
        results = await _ddg_search(f"{company} company mission what they do product", max_results=6)
    except Exception:
        return ""
    # Only results that name THIS employer: a search on a shared or ambiguous name otherwise returns
    # other companies' snippets, which the letter would then state as facts about the employer.
    name = _normalise_company_name(company)
    lines = []
    for r in results:
        snip = (r.get("snippet") or "").strip()
        about = _normalise_company_name(f"{r.get('title') or ''} {snip}")
        if snip and len(snip) > 30 and name and f" {name} " in f" {about} ":
            lines.append(f"- {snip}")
        if len(lines) >= 5:
            break
    research = "\n".join(lines)
    logger.info("cover_letter: company_research for %r -> %d facts", company[:40], len(lines))
    return research


# CV text sent for extraction. A dense two-page CV runs to ~10k characters; the old 4k cap cut off
# whatever came last (often projects or education).
_CV_TEXT_LIMIT = 15000


async def execute_tool(name: str, tool_input: dict) -> dict:
    if name == "extract_cv_profile":
        cv_text = tool_input.get("cv_text", "")
        # The persona is the source every CV, cover letter and form answer is written from, so this
        # keeps the CV's detail: each role's bullet points and stack, projects, certifications.
        data = await _llm_json(
            system=(
                "Extract a structured profile from this CV. Return ONLY one valid JSON object with no "
                "markdown fences. Copy facts from the CV; never invent, embellish or merge entries. Use "
                "\"\" or [] when the CV does not say. Keys:\n"
                "name, email, phone, address (full postal address if present), location (city/region),\n"
                "linkedin, github, website: the candidate's own profile URLs, from the CV text or the "
                "'Links in this CV' list at the end (\"\" if absent),\n"
                "summary: 1-2 sentences on who the candidate is professionally, from the CV's own "
                "profile section when it has one,\n"
                "skills: [{category, skills: [string]}], e.g. [{category: 'Languages', skills: ['Python']}],\n"
                "job_titles: [string] (max 3), experience_years: number,\n"
                "experience: every role, most recent first: [{employer, title, location, dates, "
                "summary (one sentence), achievements: [each bullet point for the role, in full and "
                "in the CV's words], tech_stack: [technologies the CV names for that role]}],\n"
                "education: [{institution, degree (without the grade), dates, grade (e.g. '2:1', "
                "'First Class Honours', '3.8 GPA')}],\n"
                "projects: [{name, url (its link from the CV, else \"\"), description (what it is and "
                "the problem it solves, in the CV's words), outcomes (results and metrics the CV "
                "states), technologies: [string]}],\n"
                "certifications: [{name, issuer, date}]."
            ),
            user=cv_text[:_CV_TEXT_LIMIT],
            max_tokens=6000,
            label="extract_cv_profile",
        )
        return data or {}

    elif name == "score_job_fit":
        jobs = tool_input.get("jobs", [])
        persona = tool_input.get("persona", {})

        if not jobs:
            return {"ranked_jobs": []}

        # Use LLM for deep semantic analysis instead of keyword counting
        text = await _llm(
            system=(
                "You are an expert technical recruiter and career advisor. "
                "Analyse the conceptual alignment between the candidate's Persona and the provided Job Descriptions. "
                "Return ONLY valid JSON with a 'ranked_jobs' array containing objects for each job. "
                "Each object MUST have: "
                "1. job_id: (string, from the input), "
                "2. fit_score: (integer 0-100, based on responsibility overlap and skill alignment), "
                "3. level_match: (string: 'strong', 'ok', or 'reach' based on seniority alignment), "
                "4. matched_skills: (array of strings, key strengths user has for THIS role), "
                "5. skill_gaps: (array of strings, specific areas for growth or missing domain knowledge), "
                "6. reasoning: (string, 1-sentence justification for the score). "
                "STRICT RULES: Do NOT match literally; use semantic reasoning (e.g., 'Distributed Systems' matches 'High-Frequency Trading'). "
                "Identify 'Reach' roles accurately if seniority is a jump. "
                "Output ONLY the JSON, no markdown."
            ),
            user=(
                f"Candidate Persona: {json.dumps(_llm_persona(persona))}\n\n"
                f"Jobs to Analyse: {json.dumps(jobs[:5])}"
            ),
            max_tokens=2048,
        )
        
        text = text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        try:
            data = json.loads(text or "{}")
            ranked = data.get("ranked_jobs", [])
            
            # Merge back any missing metadata from original jobs if necessary
            # (though the LLM should return most of it if we asked, but let's be safe)
            for r in ranked:
                orig = next((j for j in jobs if j.get("job_id") == r.get("job_id")), {})
                for k, v in orig.items():
                    if k not in r: r[k] = v
            
            return {"ranked_jobs": ranked}
        except json.JSONDecodeError:
            return {"ranked_jobs": []}

    elif name == "generate_cover_letter":
        job = tool_input.get("job", {})
        off_names = off_project_names(tool_input.get("persona", {}))
        persona = documents_persona(tool_input.get("persona", {}))
        tone = tool_input.get("tone", "professional")
        archetype = _detect_archetype(job.get("title", ""), job.get("description", ""))
        
        archetype_guidance = {
            "SoftwareEngineer": "Emphasise technical depth, system design decisions, and production reliability.",
            "DataML": "Emphasise model performance, pipeline scale, evaluation rigour, and research grounding.",
            "FinanceAnalyst": "Emphasise quantitative precision, domain-specific modelling, and analytical frameworks.",
        }[archetype]
        
        directives = persona.get("custom_directives", "")
        core = persona.get("core_info", {})
        full_name = f"{core.get('first_name', '')} {core.get('last_name', '')}".strip()
        level = _seniority(persona)
        # The candidate's own reason for wanting this job, when they gave one: the one thing a model can't know.
        reason = " ".join(str(tool_input.get("reason") or "").split())[:tracker.LETTER_REASON_CHARS]
        # The most domain-relevant projects, named by role: the model uses whichever project it's told to (with the
        # top three in reverse, every letter opened on the third), so the code picks the first, never one the candidate
        # keeps out of openings (Project.not_in_opening); those can still be evidence.
        ranked_projects = _rank_projects_by_relevance(job, _persona_projects_for_llm(persona))
        # The projects its CV shows, when it has one, come first: the two documents should make the same case.
        on_cv = [_project_keys(str(n)) for n in tool_input.get("projects") or []]
        ranked_projects.sort(key=lambda p: next((i for i, keys in enumerate(on_cv) if keys & _project_keys(p["name"])),
                                                len(on_cv)))
        barred = {p.get("name") for p in persona.get("projects") or [] if p.get("not_in_opening")}
        hook_project = next((p["name"] for p in ranked_projects if p["name"] not in barred), "")
        evidence_projects = [p["name"] for p in ranked_projects if p["name"] != hook_project][:2]
        # Live company research grounds the "Why them?" paragraph (best-effort; "" on failure).
        company_research = await _research_company(job.get("company", ""), job.get("title", ""))

        import datetime
        base_letter = {
            "candidate_name": full_name,
            "headline": "",
            "company": job.get("company", ""),
            "job_title": job.get("title", ""),
            "company_location": job.get("location", ""),   # the employer's, never the candidate's
            "date": datetime.date.today().strftime("%d %B %Y"),
            "contact": {
                "address_line_1": core.get("address_line_1", ""),
                "city": core.get("city", "") or core.get("location", ""),
                "postcode": core.get("postcode", ""),
                "country": core.get("country", ""),
                "email": core.get("email", ""),
                "phone": core.get("phone", ""),
            },
            "salutation": "Dear Hiring Manager",
            "paragraphs": [],
            "signoff": _SIGN_OFF,
            "archetype": archetype,
            "subject": doc_render.letter_subject(job.get("title", ""), job.get("location", "")),
            "reason": reason,
        }

        opening, close = _letter_opening(job), _letter_close(job)

        # The candidate's own voice, from what they wrote before AI tools (a gap-year essay, job emails): what happened
        # and what they did about it, in everyday words. Described, not quoted: a sample letter's facts would leak into
        # other letters. The shape is what UK careers services agree on: a concrete reason for wanting this job first,
        # one or two proofs, a short close, and nothing about what the candidate lacks.
        system = (
            f"Write a UK-English cover letter in the candidate's own voice for a {level} candidate. "
            f"Archetype: {archetype}. {archetype_guidance} "
            'Return ONLY a JSON object (no prose, no code fences) with this shape: '
            '{"headline":str,"salutation":str,"paragraphs":[str,...],"signoff":str,"gaps":[str,...]}. '
            "'headline' = the candidate's concise professional identity in 2-4 words "
            "(e.g. 'Computer Science Graduate'); do NOT put the role being applied for. "
            "'gaps' = the languages, tools or fields the ad calls essential or required that the candidate data shows "
            "nothing of, as short names, for the candidate only ([] when there are none). "
            f"{VOICE}"
            "Write EXACTLY 4 paragraphs, 270-310 words in all and never under 250: "
            "(1) OPENING, about 70 words: who is writing, why this job, and the closest thing they've already built or "
            "worked on. "
            + (("The candidate has given their OWN REASON for wanting this job. Build the paragraph on it, in their words "
                "as nearly as the grammar allows, and add no other reason or feeling. Say who they are now and name the "
                "closest thing they've built. ") if reason
               else f"{_LETTER_OPENINGS[opening]} ") +
            f"{_OPENING_RULES}"
            "Say what their work and this job have in common in your own words, as a likeness, never as a cause ('because "
            "I built', 'which made me want to') and never with the phrase 'the closest thing'. Use 'I'd like to' at most "
            "ONCE in the whole letter, here. No praise, and don't repeat the employer's slogan. It MUST fail the "
            "'swap-the-company-name' test: if another employer's name could replace theirs, it is too generic. NEVER "
            "begin with 'I am writing' or say what was hard or hardest. "
            "(2) FIRST PROOF, about 95 words: the story of that closest thing, not repeating what paragraph 1 said. Say in "
            "a few words what it is and who it was for, what the problem was, what they did about it and what came of "
            "it. (3) SECOND PROOF, about 85 words, told the same way but starting differently: ONE other thing, for a "
            "different need in the ad. Use a job, an internship or work for a team here when one fits. In one of the "
            "two include something that went wrong or didn't work, when the candidate data has it. Use the ad's own "
            "word for a skill where the candidate has it, and at most two figures a paragraph. "
            "GAPS: say nothing in the letter about what the candidate hasn't done or used, never 'I haven't'. The one "
            "exception: a skill the ad calls essential, where the candidate data shows something close. Then ONE "
            "positive sentence in paragraph 2 or 3 says what they've used and that they'd learn the other on the job. "
            f"(4) CLOSE: {_LETTER_CLOSES[close]}. {_CLOSING_RULES}. No thanks and no sign-off line: they're added "
            "afterwards. No perks, benefits, salary or working hours. "
            "FACTS: figures ONLY from the candidate data, the ad or the company research; never invent, estimate or "
            "round one, and never claim more than the data says. No clichés or buzzwords. Do NOT use any of "
            "these words: delve, testament, tapestry, landscape, foster, underscore, beacon, synergy, pivotal, "
            "intricate, unleash, elevate, seamless, robust, leverage. No placeholders. "
            "Salutation: 'Dear Hiring Manager' (no comma) unless a named contact is provided. Sign-off: "
            f"'{_SIGN_OFF}'."
            + (f"\n\nDirectives from user: {directives}" if directives else "")
        )
        data = await _llm_json(
            system=system,
            user=(
                f"CANDIDATE PERSONA (JSON): {json.dumps(_llm_persona(persona))}\n\n"
                f"JOB: {job.get('title')} at {job.get('company')}\n"
                f"DESCRIPTION: {_ad_text(job)}"
                + (f"\n\nCANDIDATE'S OWN REASON FOR WANTING THIS JOB: {reason}" if reason else "")
                + (f"\n\nCLOSEST PROJECT, for paragraph 1 and the first proof (a job of theirs instead, if one is clearly closer): {hook_project}" if hook_project else "")
                + (f"\nOTHER PROJECTS CLOSE TO THE AD, for the second proof: {', '.join(evidence_projects)}"
                   if evidence_projects else "")
                + (f"\nDo NOT name {', '.join(_project_short_name(b) for b in sorted(barred))} in the first paragraph."
                   if barred else "")
                + (f"\n\nCOMPANY RESEARCH (it may include other companies with a similar name: ignore "
                   f"those, and prefer the ad):\n{company_research}" if company_research else "")
            ),
            max_tokens=1024,
            label="cover_letter",
        )

        letter = dict(base_letter)
        if data:
            if data.get("headline"):
                letter["headline"] = str(data["headline"]).strip()
            if isinstance(data.get("paragraphs"), list) and data["paragraphs"]:
                letter["paragraphs"] = [str(p) for p in data["paragraphs"] if str(p).strip()]
            if data.get("salutation"):
                letter["salutation"] = str(data["salutation"]).strip()
            if data.get("signoff"):
                letter["signoff"] = str(data["signoff"]).strip()
        if not letter.get("headline"):
            letter["headline"] = _headline_from_persona(persona, level)
        if not letter["paragraphs"]:
            letter["paragraphs"] = [
                persona.get("summary", "")
                or f"I am writing to apply for the {job.get('title', '')} role at {job.get('company', '')}."
            ]

        # Critique and revise against the rubric; kept only if it adds no unsupported claim and
        # stays about the same length.
        review: dict = {"issues": [], "kept": False}
        if data and "letter" in _DOC_CRITIQUE:
            revised, review["issues"] = await _critique_letter_text(letter, persona, job, company_research)
            if revised is not None:
                review["kept"] = _critique_holds("cover_letter", letter, revised, persona, job, company_research)
                if review["kept"]:
                    letter = revised

        # Numbers and tools the persona, the ad and the company research don't state, and
        # machine-sounding words: one targeted revision, kept only if it clears them.
        revision = "fallback"
        if data:
            findings = _letter_findings(letter, persona, job, company_research, hook_project, off_names)
            revision = "clean"
            if findings:
                revised = await _revise_letter_text(letter, findings, persona, job)
                if revised is None:
                    revision = f"{len(findings)} found, bad reply"
                else:
                    after = _letter_findings(revised, persona, job, company_research, hook_project, off_names)
                    kept = _better(findings, after)
                    revision = f"{len(findings)}->{len(after)} {'kept' if kept else 'rejected'}"
                    if kept:
                        letter = revised

        # The candidate's own sign-off and closing line, whatever the model or a revision wrote, and the salutation
        # as a heading (no comma).
        letter["signoff"] = _SIGN_OFF
        letter["salutation"] = (letter.get("salutation") or "Dear Hiring Manager").strip().rstrip(",")
        if data:
            letter["paragraphs"] = _with_closing_line([doc_check.abbreviate(p) for p in letter["paragraphs"]])

        (logger.warning if data is None else logger.info)(
            "cover_letter: llm_used=%s, paragraphs=%d, opening=%s, close=%s, archetype=%s, level=%s, critique=%d issues %s, revision=%s "
            "| job=%r",
            data is not None, len(letter["paragraphs"]), "reason" if reason else opening, close, archetype, level, len(review["issues"]),
            "kept" if review["kept"] else "not kept", revision, (job.get("title") or "")[:60],
        )

        return {
            "status": "ready",
            "job_title": job.get("title", ""),
            "company": job.get("company", ""),
            "candidate_name": full_name,
            "letter": letter,
            "archetype": archetype,
            "review": review,
            # For the candidate, not the employer: what the ad requires that their profile doesn't show.
            "gaps": _letter_gaps((data or {}).get("gaps"), persona),
            # What the letter may say about the company beyond the ad: its fact check needs it.
            "research": company_research,
        }

    elif name == "generate_career_plan":
        from . import career_plan
        plan = await career_plan.generate(tool_input.get("persona", {}), tool_input.get("market") or {})
        return {"status": "generated" if plan else "empty", "plan": plan}

    elif name == "generate_tailored_cv":
        job = tool_input.get("job", {})
        off_names = off_project_names(tool_input.get("persona", {}))
        persona = documents_persona(tool_input.get("persona", {}))
        template_id = tool_input.get("template_id", "classic")

        base_cv = _persona_to_cvdoc(persona)
        # What kind of job it is decides which papers and results are printed, and whether there is a summary at all
        # (cv_layout).
        kind = cv_layout.job_kind(job)
        with_summary = cv_layout.wants_summary(job, kind)
        # Feed the model the persona twin's FULL project data (problem statement,
        # quantified outcomes and technologies) instead of the thin 2-sentence
        # projection, so it can both SELECT by relevance and DESCRIBE with real metrics.
        # Contact details are restored from base_cv after generation, so the model never needs them.
        # Which projects is decided first, on its own (project_picks), and the writer sees only those. When that can't
        # be done it chooses from them all, as below.
        all_projects = _rank_projects_by_relevance(job, _persona_projects_for_llm(persona))
        usable = {p["name"] for p in _drop_employer_projects({**base_cv, "projects": all_projects})}
        in_profile_order = [p for p in _persona_projects_for_llm(persona) if p["name"] in usable]
        # A paper Research will print doesn't take a project's place too, unless the user asks for it there.
        papers = await project_picks.rank_papers(job, _ad_text(job), *cv_layout.papers_for(persona, kind))
        offered = [p for p in in_profile_order
                   if not any(cv_layout.same_work(r, p["name"]) for r in papers[:cv_layout.RESEARCH_SHOWN])]
        if len(offered) < cv_layout.MAX_PROJECTS:
            offered = in_profile_order
        offered_names = {p["name"] for p in offered}
        chosen_projects = project_picks.as_asked(tool_input.get("projects") or [], in_profile_order)
        if not chosen_projects:
            chosen_projects = await project_picks.choose(job, _ad_text(job), offered, doc_render.printed_roles(base_cv),
                                                         persona.get("custom_directives") or "")
            if chosen_projects:
                chosen_projects["others"] += [{"name": p["name"], "reason": "Under Research on this CV."}
                                              for p in in_profile_order if p["name"] not in offered_names]
        picked = [p["name"] for p in (chosen_projects or {}).get("picks") or []]
        by_name = {p["name"]: p for p in in_profile_order}
        llm_cv = {**base_cv, "contact": {}, "projects": [by_name[n] for n in picked] if picked else
                  [p for p in all_projects if p["name"] not in usable or p["name"] in offered_names]}
        # Printed as the candidate wrote them, so the model has nothing to do with them.
        llm_cv.pop("activities")
        if not with_summary:
            llm_cv.pop("summary")
        which_projects = (
            "PROJECTS: the projects in the data were already chosen for this job, best first. Write EVERY one, in that "
            "order, and keep each 'name' exactly as given; each has its problem, quantified 'outcomes' and "
            "'technologies'/'tech_source'. "
        ) if picked else (
            "PROJECTS: the candidate's full project list is provided (ALREADY ORDERED by relevance to this "
            "job), each with its problem, quantified 'outcomes' and 'technologies'/'tech_source'. SELECT the "
            "3 most relevant to THIS job's domain and responsibilities and keep each 'name' exactly as given. "
            "Never select one that is also an employer in 'experience' (the same product or company): its strongest "
            "facts go in that role's bullets, and another project takes the place. "
        )
        if persona.get("custom_directives"):
            llm_cv["candidate_rules"] = persona["custom_directives"]
        own_note = _own_company_note(persona)
        summary_rules = (
            f"SUMMARY: exactly 2 sentences, 35-50 words and at most {doc_render.SUMMARY_CHARS} characters in all, "
            "leading with a specific specialism + domain + ONE concrete strength "
            "drawn from the candidate data. Never repeat a number or result the rest of the CV gives. "
            "Write it in an implied-subject style with NO pronouns at all — "
            "no 'I', 'me', 'my', 'we', and no 'he', 'she', 'they' (e.g. 'Computer Science graduate "
            "specialising in…'). Do NOT open with a generic cliché ('Highly motivated', "
            "'Results-driven', 'Detail-oriented', 'Passionate') and do NOT close with vague filler ('strong "
            "problem-solving skills and attention to detail', 'hardworking team player'). Do NOT spend a "
            "sentence naming assumed or basic tooling (e.g. Git / version control). "
        ) if with_summary else (
            "SUMMARY: this CV has none, so return \"summary\" as an empty string. The ad's key words the candidate can "
            "back go in the bullets, descriptions and skills that show them instead. "
        )
        phrases = doc_check.ad_phrases(job)
        phrases_note = (
            f"THE AD'S OWN PHRASES: {', '.join(phrases)}. Where a role or project really is that work, say the phrase "
            f"exactly as written here, in the bullet or description that shows it. {_PHRASE_RULES}. "
        ) if phrases else ""
        level = _seniority(persona)
        if level == "junior":
            level_guidance = (
                "This is an early-career / graduate candidate. Treat substantial university projects, "
                "capstones, internships and part-time (incl. retail/hospitality) roles as first-class "
                "experience, reframing duties as transferable competencies (stakeholder management, data "
                "analysis, operational delivery, working under pressure)."
            )
        else:
            level_guidance = (
                "This is an experienced candidate. Lead with scope of ownership, leadership and measurable "
                "business impact. The CV should fit 1-2 pages."
            )

        cv = await _llm_json(
            system=(
                "You are an expert CV writer for the 2026 ATS-driven graduate market. Return ONLY a JSON "
                "object (no prose, no code fences) using EXACTLY this shape: " + _CVDOC_SCHEMA + ". "
                "Tailor to the target job: reorder and reword to mirror the job's exact, conventional keywords. "
                f"{phrases_note}"
                "ATS RULES: use standard industry skill names. ABBREVIATIONS ONLY: write AI, API, LLM, ML, UX, CI/CD and "
                "every other technical term that has one as the abbreviation alone, never the full name and never both, "
                "as in 'large language model (LLM)'. Keep every date exactly as the candidate data gives it "
                "(MM/YYYY); never reformat one. "
                "BULLETS: the ONE role most relevant to this job gets 3 bullets whenever its data holds three or "
                "more distinct achievements (up to 3 for the ONE role, fewer only when the data has fewer); every "
                "other role gets 1-2 (one is right when the role is one story). Each bullet one or two lines "
                "(~20-35 words); no more than ~60 words per role in all (~90 for that most relevant role); "
                "each beginning with a strong, varied action verb (never 'Responsible for' or 'Helped "
                "with'); follow Action + Task/Tool + quantified Result, and combine closely related achievements "
                "into one bullet rather than listing them. Quantify ONLY with metrics actually present in the candidate data; if a bullet has no "
                "source number, convey scope/scale with concrete specifics instead — NEVER invent, estimate or "
                "round up a percentage, count or efficiency gain. NEVER pad to a count: write only bullets backed "
                "by a real achievement in the "
                "source and drop a weak one rather than invent a generic catch-all (e.g. 'Collaborated with "
                "cross-functional teams', 'Implemented a scalable data pipeline', 'delivered a seamless user "
                "experience'). PRESERVE the source's concrete specifics verbatim — exact counts ('10-table star "
                "schema'), named breakdowns ('macronutrients, micronutrients, and functional health tags'), tools "
                "and metrics; do NOT generalise them away. "
                f"{level_guidance} "
                f"{which_projects}"
                "Write a tailored 'description' as ONE paragraph of 2-3 full sentences (~40-55 words): what the "
                "project is and what it achieves (include ONE real quantified outcome from its 'outcomes' when "
                "available — never invent, estimate or round a number), then HOW IT WORKS — its architecture, "
                "core approach or key technique. Set 'tech' to 5-10 clean, canonical technology "
                "names (languages, frameworks, datastores, key libraries) drawn from that project's "
                "'technologies'/'tech_source', omitting evaluation metrics and verbose phrases and normalising to "
                "the common name (e.g. 'PostgreSQL', 'FastAPI', 'Next.js'). "
                f"{summary_rules}"
                f"SKILLS: choose the {_MIN_CV_SKILLS}-{_MAX_CV_SKILLS} skills from the candidate data most "
                f"relevant to THIS job and group them into at most {doc_render.MAX_SKILL_GROUPS} rows of no more "
                "than 8 skills, with short, conventional names such as 'Languages', 'Frontend', 'Backend & Data', "
                "'ML & AI', 'Tools'; where two fit equally, choose the one with the shorter name. Copy each chosen "
                "skill EXACTLY as written, character for character (never shorten, expand or rename one), and "
                "never add one the candidate data doesn't list. Leave "
                "out spoken languages: they aren't technical skills. "
                "LENGTH: at most 4 most-recent roles and 3 projects. A graduate's CV must fit ONE page. "
                "BANNED words (recruiters flag these as AI-written — never use them in bullets, summary or "
                "project text): delve, testament, robust, seamless, synergy, leverage, pivotal, intricate, "
                "elevate, foster, underscore, tapestry, landscape. "
                "Leave 'headline' EMPTY — do not add a title line or echo the target job's role under the "
                "candidate's name. "
                f"{_CV_RULES_NOTE}{own_note}"
                "Use ONLY facts present in the provided candidate data — do NOT invent employers, dates, "
                "metrics or skills. Leave 'contact' empty — it is filled in separately."
            ),
            user=(
                f"TARGET JOB: {job.get('title','')} at {job.get('company','')}\n"
                f"JOB DESCRIPTION:\n{_ad_text(job)}\n\n"
                f"CANDIDATE DATA (JSON):\n{json.dumps(llm_cv, ensure_ascii=False)}"
            ),
            max_tokens=2048,
            label="tailored_cv",
        )

        base_proj_n = len(base_cv.get("projects") or [])
        model_proj_n = len((cv or {}).get("projects") or [])
        used_fallback = not cv or not (cv.get("experience") or cv.get("summary") or cv.get("projects"))
        if used_fallback:
            cv = dict(base_cv)
        if not with_summary:
            cv["summary"] = ""
        # Trust our own structured data — never let the model alter identity, contact details,
        # education or certifications; its choice of skills is used only when every one is the
        # candidate's own (otherwise the profile's full list).
        cv["contact"] = base_cv["contact"]
        cv["education"] = base_cv["education"]
        cv["certifications"] = base_cv["certifications"]
        chosen = None
        if base_cv.get("skills"):
            chosen = None if used_fallback else _chosen_skills(cv.get("skills"), base_cv["skills"])
            cv["skills"] = chosen or base_cv["skills"]
        if cv.get("projects") and base_cv.get("projects"):
            cv["projects"] = _restore_project_depth(cv["projects"], base_cv["projects"])
        # A project turned off for documents never stays in the projects section, whatever the model wrote.
        if cv.get("projects"):
            cv["projects"] = _drop_off_projects(cv["projects"], tool_input.get("persona", {}))
        if picked:
            cv["projects"] = _only_picked(cv.get("projects") or [], picked, base_cv["projects"])
        if cv.get("experience") and base_cv.get("experience"):
            cv["experience"] = _restore_role_dates(cv["experience"], base_cv["experience"])
        # Nor does one the experience already covers (after the dates, which decide the roles that are printed).
        cv["projects"] = _fill_projects(_drop_employer_projects(cv),
                                        [p["name"] for p in (*offered, *in_profile_order)], base_cv["projects"])
        if not cv.get("name"):
            cv["name"] = base_cv["name"]
        # The ad's terms the candidate lists as skills but the model left out go into the skills rows.
        added_skills: list[str] = []
        if chosen:
            cv["skills"], added_skills = _top_up_skills(cv["skills"], base_cv["skills"], cv, job)
        # Critique and revise against the rubric; kept only if it adds no unsupported claim and
        # stays about the same length (the page fit is measured on the final text).
        review: dict = {"issues": [], "kept": False}
        if not used_fallback and "cv" in _DOC_CRITIQUE:
            revised, review["issues"] = await _critique_cv_text(cv, llm_cv, job, own_note)
            if revised is not None:
                review["kept"] = _critique_holds("cv", cv, revised, persona, job)
                if review["kept"]:
                    cv = revised
        # Check the text against the candidate's data; one targeted revision when it flags something.
        revision = "fallback"
        if not used_fallback:
            findings = _cv_findings(cv, persona, job, off_names)
            revision = "clean"
            if findings:
                revised = await _revise_cv_text(cv, findings, llm_cv, job, own_note)
                if revised is None:
                    revision = f"{len(findings)} found, bad reply"
                else:
                    after = _cv_findings(revised, persona, job, off_names)
                    kept = _better(findings, after)
                    revision = f"{len(findings)}->{len(after)} {'kept' if kept else 'rejected'}"
                    if kept:
                        cv = revised
        cv, credited = _add_credits(_lay_out(cv, persona, kind, papers), persona)
        cv = doc_check.abbreviate_cv(_say_my_own(cv, persona))
        cv["seniority"] = level  # drives section order in the renderer

        # Diagnostic: confirms how often the bad-JSON fallback fires AND whether the
        # same projects recur across roles (the model is meant to tailor the selection).
        final_proj_names = [(p.get("name") or "")[:40] for p in (cv.get("projects") or [])][:5]
        (logger.warning if used_fallback else logger.info)(
            "tailored_cv: fallback=%s, layout=%s, summary=%s, level=%s, skills chosen=%s, added=%s, critique=%d issues %s, revision=%s, "
            "credits added=%d, projects base=%d model=%d final=%d %s | job=%r",
            used_fallback, kind, with_summary, level, chosen is not None, added_skills, len(review["issues"]),
            "kept" if review["kept"] else "not kept", revision, credited, base_proj_n, model_proj_n,
            len(cv.get("projects") or []), final_proj_names, (job.get("title") or "")[:60],
        )
        # Why each project is there, and the ones left out, for the user to swap: nothing in the CV itself.
        return {"cv": cv, "template_id": template_id, "review": review, "project_choice": chosen_projects}

    return {"error": f"Unknown tool: {name}"}


def _sse(event_type: str, data: dict) -> str:
    payload = {"type": event_type, "timestamp": time.time(), **data}
    return f"data: {json.dumps(payload)}\n\n"


async def run_apply(
    user_id: str,
    job_id: str,
    job_url: str = "",
    cover_letter: str = "",
    session_id: str = "",
    instruction_queue: asyncio.Queue | None = None,
    frame_queue: asyncio.Queue | None = None,
    job_email: str = "",
    job_password: str = "",
    cv_path: str = "",
    cover_letter_path: str = "",
    answerer=None,
) -> AsyncGenerator[str, None]:
    """Apply phase: browser automation. `answerer` answers the form's questions (see answers.py)."""
    persona = tracker.get_user_persona(user_id)

    yield _sse("start", {"message": "Starting browser application with your Persona…", "session_id": session_id})

    submitted = False
    if job_url and instruction_queue is not None:
        # aclosing: close the browser generator (its finally kills Chromium) as soon as we
        # stop iterating — on `break` below or when our own consumer disconnects.
        async with aclosing(apply_with_browser(
            job_url, persona, cover_letter, instruction_queue, frame_queue,
            job_email=job_email, job_password=job_password, cv_path=cv_path,
            cover_letter_path=cover_letter_path, answerer=answerer,
        )) as steps:
            async for step in steps:
                event_type = "browser_blocked" if step.get("blocked") else "browser_action"
                event = {
                    "action": step.get("action", ""),
                    "screenshot": step.get("screenshot"),
                    "reason": step.get("reason"),
                    "interactive": step.get("interactive", False),
                }
                if step.get("notes"):
                    event["notes"] = step["notes"]
                if step.get("questions"):
                    event["questions"] = step["questions"]
                if step.get("warning"):          # the review: a send that didn't go through, or doesn't look sent
                    event["warning"] = step["warning"]
                if "your_turn" in step:        # the agent waits for the user (True), or has gone back to work
                    event.update(your_turn=step["your_turn"], turn_kind=step.get("turn_kind", ""),
                                 turn_detail=step.get("turn_detail", ""))
                yield _sse(event_type, event)
                if step.get("done"):
                    submitted = bool(step.get("submitted"))
                    break

    # `submitted` is the only signal the caller should treat as "application sent";
    # `done` alone also fires on skip / cancel / timeout / browser errors.
    yield _sse("done", {"message": "Done", "submitted": submitted})
