"""
How a tailored CV is laid out: the order of its sections, the same for every job, and what depends on the kind of job it is
for: which of the candidate's papers and competition results go on it, and whether it opens with a summary.

A CV written this way carries its kind as `layout`. One without it was written before, and keeps the layout it was sent in.
Nothing here calls a model: the entries are printed in the candidate's own words.
"""
from __future__ import annotations

import re

# The kinds of job a CV can be for.
KINDS = {"software": "Software", "ml": "AI, ML and data", "research": "Research", "quant": "Quant and trading",
         "scheme": "Graduate scheme"}

# One order for every job, the candidate's decision: no study shows that changing it by role helps. A summary prints only
# when the CV has one. "activities" holds competitions, open source and positions of responsibility.
SECTIONS = ("summary", "education", "experience", "projects", "skills", "research", "activities")

MAX_PROJECTS = 3
MAX_BULLETS = 3
MAX_ACHIEVEMENTS = 3
RESEARCH_SHOWN = 2      # every CV shows two papers when the profile has them: the two that fit the job best


# ── The kind of job ───────────────────────────────────────────────────────────────────────────

_ENGINEER = re.compile(r"\b(?:software|developer|programmer|engineer(?:ing)?|full[- ]?stack|back[- ]?end|front[- ]?end|web|devops|"
                       r"platform|sre|cloud|technology|technologist|qa|test(?:er|ing)?)\b", re.I)
_QUANT = re.compile(r"\bquant(?:s|itative)?\b", re.I)
_TRADING = re.compile(r"\b(?:trader|trading|market[- ]mak\w+)\b(?! standards)", re.I)
_RESEARCH = re.compile(r"(?<!ux )(?<!user )(?<!market )(?<!clinical )\bresearch(?:er)?s?\b|\bph\.?d\b", re.I)
_ML = re.compile(r"\b(?:machine learning|deep learning|ml|mlops|ai|gen ?ai|llms?|nlp|computer vision|applied scientist|"
                 r"data (?:scien\w+|engineer\w*|analy\w+)|analytics|business intelligence|bi)\b", re.I)
_SCHEME = re.compile(r"\b(?:graduate|leadership|management|rotational|early careers?|trainee)\b.*\b(?:scheme|program(?:me)?)\b", re.I)

# For a title that says nothing ("Analyst", "Graduate"): the different words of each field its ad uses.
_AD_QUANT = re.compile(r"\b(?:quantitative|alpha|derivatives|market making|systematic|stochastic|time series|backtest\w*|"
                       r"hedge fund|order book|trading strateg\w+|options pricing)\b", re.I)
_AD_ML = re.compile(r"\b(?:machine learning|deep learning|pytorch|tensorflow|scikit-learn|nlp|llms?|computer vision|"
                    r"data pipelines?|data science|data warehous\w+|dashboards?|power bi|tableau|statistical model\w*)\b", re.I)
_ENOUGH = 3


def job_kind(job: dict) -> str:
    """Which of KINDS a job is, by its title, else by its ad. Software when neither says."""
    title = " ".join(str(job.get("title") or "").split())
    if _QUANT.search(title) or (_TRADING.search(title) and not _ENGINEER.search(title)):
        return "quant"
    if _RESEARCH.search(title):
        return "research"
    if _ML.search(title):
        return "ml"
    if _ENGINEER.search(title):
        return "software"
    if _SCHEME.search(title):
        return "scheme"
    ad = str(job.get("description") or "")
    quant, ml = (len({m.lower() for m in p.findall(ad)}) for p in (_AD_QUANT, _AD_ML))
    if max(quant, ml) >= _ENOUGH:
        return "quant" if quant > ml else "ml"
    return "software"


# "Your CV should open with a personal profile", not "a CV and a personal statement", which are two documents.
_ASKS_FOR_SUMMARY = re.compile(r"\b(?:cv|resum[eé]|résumé)\b[^.\n]{0,60}\b(?:includ\w+|contain\w*|with|open\w*|start\w*|begin\w*)\b"
                               r"[^.\n]{0,40}\b(?:personal (?:statement|profile|summary)|(?:opening|professional) (?:statement|summary)|"
                               r"career objective)\b", re.I)


def wants_summary(job: dict, kind: str) -> bool:
    """Whether the CV should open with a summary: when the ad asks for one, or the job isn't obvious from the page, as
    with a graduate scheme. Otherwise it only repeats what is below it, and its lines are worth more there."""
    return kind == "scheme" or bool(_ASKS_FOR_SUMMARY.search(str(job.get("description") or "")))


# ── The candidate's papers, competitions and open source ──────────────────────────────────────

def _key(name) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def _short_key(name) -> str:
    """A name before its tagline: "Atlas: Route Planner · Hackathon 2026" -> atlas."""
    return _key(re.split(r"[:·]", str(name or ""))[0])


def _suited(entries, kind: str) -> list[dict]:
    """The entries for this kind of job: those marked for it first, then those marked for none, each in the profile's
    order. One marked only for other kinds stays off."""
    kinds = {kind, "ml"} if kind == "research" else {kind}   # a paper good for ML jobs is good for research ones
    usable = [e for e in entries or [] if isinstance(e, dict) and not e.get("not_in_documents")]
    marked = [e for e in usable if kinds & set(e.get("suits") or [])]
    return marked + [e for e in usable if not e.get("suits")]


def papers_for(persona: dict, kind: str) -> tuple[list[dict], list[dict]]:
    """(the profile's papers for this kind of CV, the rest it may use to fill a gap), each in the order to fall back on
    when the ad hasn't been read for the best two (project_picks.rank_papers)."""
    papers = [r for r in persona.get("research") or [] if isinstance(r, dict) and (r.get("title") or "").strip()
              and not r.get("not_in_documents")]
    suited = _suited(papers, kind)
    return suited, [r for r in papers if not any(r is s for s in suited)]


def same_work(entry: dict, project_name: str) -> bool:
    """Whether a paper or result is the same work as a project: the profile says so, or they share a name."""
    said = _key(entry.get("project"))
    return bool(said and said in {_key(project_name), _short_key(project_name)}) or (
        len(_short_key(project_name)) >= 4 and _short_key(entry.get("title")) == _short_key(project_name))


def achievements_for(persona: dict, kind: str, project_names: list[str]) -> list[dict]:
    """The profile's competition results and open source for this kind of CV, without any a project on it already tells.
    Those marked for it are sure of a place, and they print in the profile's order."""
    usable = [a for a in _suited(persona.get("achievements"), kind) if (a.get("text") or "").strip()
              and not any(same_work(a, name) for name in project_names)]
    kept = [id(a) for a in usable[:MAX_ACHIEVEMENTS]]
    return [a for a in persona.get("achievements") or [] if id(a) in kept]


def cv_research(entries: list[dict]) -> list[dict]:
    """Profile papers in the CV's shape."""
    return [{"title": r.get("title", ""), "status": r.get("status", ""), "text": r.get("finding", ""),
             "link": r.get("url") or ""} for r in entries]


def cv_achievements(entries: list[dict]) -> list[dict]:
    """Profile results in the CV's shape."""
    return [{"text": a.get("text", ""), "kind": a.get("kind") or "competition", "year": a.get("year", "")} for a in entries]


_LABELS = {"competition": "Competitions", "open_source": "Open Source", "award": "Awards"}


def achievements_title(entries: list[dict]) -> str:
    """The heading over them: "Competitions & Open Source"."""
    kinds = {e.get("kind") for e in entries}
    names = [label for kind, label in _LABELS.items() if kind in kinds] or ["Competitions"]
    return " & ".join([", ".join(names[:-1]), names[-1]] if len(names) > 1 else names)


def achievements_dates(entries: list[dict]) -> str:
    """The years they cover: "2026", or "2025 – 2026"."""
    years = sorted({y for e in entries for y in re.findall(r"\b(?:19|20)\d{2}\b", str(e.get("year") or ""))})
    return f"{years[0]} – {years[-1]}" if len(years) > 1 else (years[0] if years else "")
