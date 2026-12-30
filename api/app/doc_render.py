"""
Structured document rendering for Windrush CVs and cover letters.

The LLM emits a typed CVDoc / LetterDoc (see agent.py). This module:
  1. turns that doc into trimmed, render-ready template data (the length limits hold
     even if the model ignores the prompt),
  2. renders it to HTML via Jinja (reused by both the live preview and the PDF), fitting it
     to its page target — a cover letter or a graduate's CV to one page, other CVs to two — by
     measuring it in WeasyPrint and tightening (then, for a CV, trimming) until it fits,
  3. renders that HTML to a PDF via WeasyPrint, falling back to the legacy fpdf2
     renderer if WeasyPrint is unavailable or errors.

The same HTML drives the in-app preview and the PDF, so what the user sees is what
recruiters get (modulo small font-metric differences between Blink and WeasyPrint).
"""
from __future__ import annotations

import asyncio
import functools
import logging
import re
import uuid

from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import cv_layout, pdf_generator
from .templates import registry

logger = logging.getLogger("windrush.doc_render")

import os

_TEMPLATES_DIR = os.path.join(os.path.dirname(__file__), "templates")

_env = Environment(
    loader=FileSystemLoader(_TEMPLATES_DIR),
    autoescape=select_autoescape(["html", "xml"]),
    trim_blocks=True,
    lstrip_blocks=True,
)
# A word joiner between plus signs keeps "C++" on one line; WeasyPrint otherwise breaks it as "C+ / +". A filter,
# not the data: the fallback PDF writes latin-1, which has no word joiner.
_env.filters["unbroken"] = lambda text: str(text).replace("++", "+⁠+")

# ── Length limits ────────────────────────────────────────────────────────────────
# These bound what any doc can put on the page; fitting a CV to its page target is _fitted_cv_html's job.
SUMMARY_CHARS = 400            # what the writer is asked for: 2 sentences
_MAX_SUMMARY_CHARS = 700       # far past that, so a whole summary is printed; only a runaway one is cut
_MAX_ROLES = 4
_MAX_BULLETS = 4
MAX_SKILL_GROUPS = 5           # rows, as in the candidate's CV design; extra groups fold into "Other"
_MAX_PROJECTS = 4
_MAX_PROJECT_DESC_CHARS = 520  # room for 2-3 sentences (what it is, how it works, a result)
_MAX_EDUCATION = 4
_MAX_CERTS = 6
_MAX_ACTIVITIES = 2            # positions of responsibility, under the competitions

# Pages a CV must fit: one for a graduate / early-career candidate, two otherwise.
_PAGE_TARGET = {"junior": 1, "experienced": 2}

# When a CV runs over its page target, these steps are tried in order until it fits. Each adds to
# the one before: tighter spacing, then 10pt type (the floor), then trimming the least important
# content — project technology lists, each role's 4th bullet, project descriptions after their
# first sentence. "tight" and "small" are CSS classes on <body> (base.css); the rest trim the data.
_FIT_STEPS: tuple[tuple[str, ...], ...] = (
    (),
    ("tight",),
    ("tight", "small"),
    ("tight", "small", "no_tech"),
    ("tight", "small", "no_tech", "three_bullets"),
    ("tight", "small", "no_tech", "three_bullets", "one_sentence"),
)
_LAYOUT_STEPS = ("tight", "small")
# The same for a CV with a layout (cv_layout), whose roles never have a 4th bullet. What goes is what the job will miss
# least: the last bullet of the oldest job, then every role's 3rd bullet. All three projects and both papers stay.
_LAYOUT_FIT_STEPS: tuple[tuple[str, ...], ...] = (
    (),
    ("tight",),
    ("tight", "small"),
    ("tight", "small", "oldest_bullet"),
    ("tight", "small", "oldest_bullet", "two_bullets"),
    ("tight", "small", "oldest_bullet", "two_bullets", "no_tech"),
    ("tight", "small", "oldest_bullet", "two_bullets", "no_tech", "one_sentence"),
)
# A cover letter is one page and is never trimmed: only its layout tightens.
_LETTER_FIT_STEPS: tuple[tuple[str, ...], ...] = ((), ("tight",), ("tight", "small"))
_OTHER_CATEGORIES = ("other", "others", "additional", "miscellaneous", "misc")


# ── helpers ─────────────────────────────────────────────────────────────────────

def _truncate(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    # prefer ending on a sentence boundary, else a word boundary
    for sep in (". ", "; "):
        idx = cut.rfind(sep)
        if idx > limit * 0.35:  # prefer ending on a whole sentence over a mid-clause '…'
            return cut[: idx + 1].strip()
    idx = cut.rfind(" ")
    return (cut[:idx] if idx > 0 else cut).strip() + "…"


def _render_recency(entry: dict) -> tuple[int, int]:
    """Reverse-chronological sort key (year, month); current/ongoing entries rank first.
    Mirrors agent._recency_key but works on rendered CVDoc fields (end_date / year)."""
    end = str(entry.get("end_date") or entry.get("year") or entry.get("start_date") or "").strip().lower()
    if entry.get("is_current") or end in ("present", "current", "ongoing", "now"):
        return (9999, 13)
    ym = re.search(r"(19|20)\d{2}", end)
    year = int(ym.group(0)) if ym else 0
    m1 = re.search(r"\b(0?[1-9]|1[0-2])[/-](?:19|20)\d{2}", end)
    m2 = re.search(r"(?:19|20)\d{2}[-/](0?[1-9]|1[0-2])\b", end)
    month = int(m1.group(1)) if m1 else (int(m2.group(1)) if m2 else 0)
    return (year, month)


# Leading "I am a / I'm an / He is a / She is / They are …" subject+verb opener.
_LEAD_SUBJECT_RE = re.compile(
    r"(?i)^\s*(i\s*['’]?\s*a?m|he\s+is|he['’]?s|she\s+is|she['’]?s|they\s+are|they['’]?re)\s+(an?\s+)?")
# Trailing pronoun-bearing aspirational filler clause ("…, seeking a role where I can …").
# Tolerates a trailing period so the final '.' doesn't defeat the end anchor.
_FILLER_CLAUSE_RE = re.compile(
    r"(?i)[;,]\s*(seeking|looking|hoping|aiming|eager|wanting|keen)\b[^.]*\b(i|my|me|we|our)\b[^.]*\.?\s*$")


def _depersonalise(text: str) -> str:
    """
    Strip personal pronouns from a CV summary (LSE guidance: avoid pronouns entirely).
    Conservative — handles the common cases without mangling grammar: removes a leading
    'I am a / He is a …' subject opener and drops a trailing pronoun-bearing aspirational
    filler clause (e.g. '…, seeking a role where I can apply my skills'). Other wording is
    left intact (the prompt is the primary guard; this is the safety net).
    """
    t = (text or "").strip()
    if not t:
        return t
    t = _LEAD_SUBJECT_RE.sub("", t)
    t = _FILLER_CLAUSE_RE.sub("", t).strip()
    if t and t[0].islower():
        t = t[0].upper() + t[1:]
    t = t.rstrip(" ,;")
    if t and t[-1] not in ".!?":
        t += "."
    return t


def _clean_text(text: str) -> str:
    """Strip stray HTML (literal <br>, leftover tags) and collapse whitespace — guards
    against verbose persona fields leaking markup into a rendered description."""
    t = re.sub(r"(?i)<br\s*/?>", " ", text or "")
    t = re.sub(r"<[^>]+>", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _abs_url(url: str) -> str:
    """Ensure a profile link is an absolute URL so it is clickable in the PDF."""
    u = (url or "").strip()
    if not u:
        return ""
    if u.startswith("http://") or u.startswith("https://"):
        return u
    return "https://" + u.lstrip("/")


_ORCID = re.compile(r"(?:https?://)?(?:www\.)?(?:orcid\.org/)?(\d{4}-\d{4}-\d{4}-\d{3}[\dX])/?", re.I)


def _orcid_url(value: str) -> str:
    """An ORCID iD, bare or as an orcid.org link, as its https://orcid.org/ address; "" for anything else."""
    m = _ORCID.fullmatch((value or "").strip())
    return f"https://orcid.org/{m.group(1).upper()}" if m else ""


def _contact_items(contact: dict) -> list[dict]:
    """
    Header contact entries as {text, href?} objects, in the order of the candidate's CV design:
    location and phone as plain text, then the email (a mailto: link) and labelled profile links
    ("LinkedIn" / "GitHub" / "Website") rather than long raw URLs.
    """
    if not isinstance(contact, dict):
        return []
    items: list[dict] = []
    loc = (contact.get("location") or "").strip()
    phone = (contact.get("phone") or "").strip()
    email = (contact.get("email") or "").strip()
    if loc:
        items.append({"text": loc})
    if phone:
        items.append({"text": phone})
    if email:
        items.append({"text": email, "href": "mailto:" + email})
    for key, label in (("linkedin", "LinkedIn"), ("github", "GitHub"), ("website", "Website")):
        url = _abs_url(contact.get(key, ""))
        if url:
            items.append({"text": label, "href": url})
    orcid = _orcid_url(contact.get("orcid", ""))
    if orcid:
        items.append({"text": "ORCID", "href": orcid})
    return items


def _role_dates(role: dict) -> str:
    start = (role.get("start_date") or "").strip()
    end = (role.get("end_date") or "").strip() or ("Present" if role.get("is_current") else "")
    if start and end:
        return f"{start} – {end}"
    return start or end


def _skill_rows(groups: list) -> list[dict]:
    """
    The CV's skill rows, at most MAX_SKILL_GROUPS of them, without losing a skill: past the limit,
    the extra groups fold into one "Other" row (an existing "Other"-like group absorbs them, last).
    """
    rows = []
    for grp in groups or []:
        items = [str(s).strip() for s in (grp.get("items") or []) if s and str(s).strip()]
        if items:
            rows.append({"category": (grp.get("category") or "Skills").strip() or "Skills", "items": items})
    if len(rows) <= MAX_SKILL_GROUPS:
        return rows
    other = next((r for r in rows if r["category"].lower() in _OTHER_CATEGORIES), None)
    rest = [r for r in rows if r is not other]
    kept, folded = rest[:MAX_SKILL_GROUPS - 1], rest[MAX_SKILL_GROUPS - 1:]
    items, seen = [], set()
    for s in (other["items"] if other else []) + [s for r in folded for s in r["items"]]:
        if s.lower() not in seen:
            seen.add(s.lower())
            items.append(s)
    return kept + [{"category": "Other", "items": items}]


def _first_sentence(text: str) -> str:
    return re.split(r"(?<=[.!?])\s+", text.strip(), maxsplit=1)[0]


# ── template-data builders (apply trimming/defaults) ────────────────────────────

def printed_roles(cv: dict) -> list[dict]:
    """The roles a CV has room for, most recent first."""
    return sorted(cv.get("experience") or [], key=_render_recency, reverse=True)[:_MAX_ROLES]


def _role_entry(role: dict, max_bullets: int) -> dict:
    return {
        "title": (role.get("title") or "").strip(),
        "employer": (role.get("employer") or "").strip(),
        "dates": _role_dates(role),
        "bullets": [b.strip() for b in (role.get("bullets") or []) if b and b.strip()][:max_bullets],
    }


def cv_kind(cv: dict) -> str:
    """The kind of job a CV is laid out for (cv_layout.KINDS), or "" for one written before layouts, which keeps its own."""
    kind = (cv or {}).get("layout")
    return kind if isinstance(kind, str) and kind in cv_layout.KINDS else ""


def build_cv_template_data(cv: dict, fit: tuple[str, ...] = ()) -> dict:
    """Render-ready CV data. `fit` is a step from _FIT_STEPS (or _LAYOUT_FIT_STEPS): the layout classes and trims to apply."""
    cv = cv or {}
    kind = cv_kind(cv)
    skills = _skill_rows(cv.get("skills") or [])
    max_bullets = (2 if "two_bullets" in fit else cv_layout.MAX_BULLETS if kind or "three_bullets" in fit
                   else _MAX_BULLETS)
    max_projects = cv_layout.MAX_PROJECTS if kind else _MAX_PROJECTS

    experience = [_role_entry(role, max_bullets) for role in printed_roles(cv)]
    if "oldest_bullet" in fit and len(experience) > 1 and len(experience[-1]["bullets"]) > 1:
        experience[-1]["bullets"].pop()

    projects = []
    for p in (cv.get("projects") or [])[:max_projects]:
        description = _truncate(_clean_text(p.get("description", "")), _MAX_PROJECT_DESC_CHARS)
        # "Name · context" renders the context as a grey subtitle, as in the candidate's CV.
        title, _, subtitle = (p.get("name") or "").partition(" · ")
        projects.append({
            "title": title.strip(),
            "subtitle": subtitle.strip(),
            "description": _first_sentence(description) if "one_sentence" in fit else description,
            "tech": [] if "no_tech" in fit else [t for t in (p.get("tech") or []) if t],
        })

    education = []
    for e in sorted(cv.get("education") or [], key=_render_recency, reverse=True)[:_MAX_EDUCATION]:
        education.append({
            "degree": (e.get("degree") or "").strip(),
            "institution": (e.get("institution") or "").strip(),
            "dates": _role_dates({"start_date": e.get("start_date"), "end_date": e.get("year")}),
            "grade": (e.get("grade") or "").strip(),
        })

    certifications = []
    for c in (cv.get("certifications") or [])[:_MAX_CERTS]:
        certifications.append({
            "name": (c.get("name") or "").strip(),
            "issuer": (c.get("issuer") or "").strip(),
            "year": (c.get("year") or "").strip(),
        })

    research = [{"title": _clean_text(r.get("title", "")), "status": _clean_text(r.get("status", "")),
                 "text": _clean_text(r.get("text", "")), "link": _abs_url(r.get("link", ""))}
                for r in cv.get("research") or [] if (r.get("title") or "").strip()]
    research = research[:cv_layout.RESEARCH_SHOWN]

    # Activities & Achievements: competitions and open source as one entry, then each position of responsibility.
    won = [a for a in cv.get("achievements") or [] if (a.get("text") or "").strip()][:cv_layout.MAX_ACHIEVEMENTS]
    activities = [{"title": cv_layout.achievements_title(won), "employer": "", "dates": cv_layout.achievements_dates(won),
                   "bullets": [_clean_text(a["text"]) for a in won]}] if won else []
    activities += [_role_entry(role, max_bullets) for role in
                   sorted(cv.get("activities") or [], key=_render_recency, reverse=True)[:_MAX_ACTIVITIES]]

    # Section order is seniority-aware: juniors follow the candidate's CV design (education first,
    # skills last); experienced candidates lead with experience and keep education near the end.
    # Certifications are listed under Education. Falls back to a sensible inference if unset.
    seniority = (cv.get("seniority") or "").lower()
    if seniority not in ("junior", "experienced"):
        seniority = "junior" if (education and len(experience) <= 1) else "experienced"
    if kind:
        sections = list(cv_layout.SECTIONS)
    elif seniority == "junior":
        sections = ["summary", "education", "experience", "projects", "skills"]
    else:
        sections = ["summary", "experience", "projects", "skills", "education"]

    return {
        "name": (cv.get("name") or "").strip(),
        "headline": (cv.get("headline") or "").strip(),
        "contact_items": _contact_items(cv.get("contact", {})),
        "summary": _truncate(_depersonalise(cv.get("summary", "")), _MAX_SUMMARY_CHARS),
        "skills": skills,
        "experience": experience,
        "projects": projects,
        "education": education,
        "certifications": certifications,
        "research": research,
        "activities": activities,
        "seniority": seniority,
        "sections": sections,
        "page_target": _PAGE_TARGET[seniority],
        "body_class": " ".join(s for s in fit if s in _LAYOUT_STEPS),
    }


def _letter_contact_lines(contact: dict) -> list[dict]:
    """Contact block for a cover letter, as the candidate's own letter has it: town and postcode, phone, email.
    No street address: the persona asks for it only where a form requires one."""
    if not isinstance(contact, dict):
        return []
    lines: list[dict] = []
    city = (contact.get("city") or contact.get("location") or "").strip()
    postcode = (contact.get("postcode") or "").strip()
    phone = (contact.get("phone") or "").strip()
    email = (contact.get("email") or "").strip()
    city_line = " ".join(x for x in [city, postcode] if x).strip()
    if city_line:
        lines.append({"text": city_line + "."})
    if phone:
        lines.append({"text": phone, "href": "tel:" + re.sub(r"[^\d+]", "", phone)})
    if email:
        lines.append({"text": email, "href": "mailto:" + email})
    return lines


def letter_subject(title: str, location: str = "") -> str:
    """The letter's subject line: the job's title without the town or work setting a board adds to its end
    ("Graduate Researcher  - London" -> "Application for Graduate Researcher")."""
    title = " ".join((title or "").split())
    town = _letter_town(location)
    ends = "|".join([*([re.escape(town)] if town else []), "london", "uk", "united kingdom", "remote", "hybrid"])
    title = re.sub(rf"(?:\s*(?:[-–—|,]\s*|\()(?:{ends})\)?)+$", "", title, flags=re.I).strip(" -–—|,")
    return f"Application for {title}" if title else ""


def build_letter_template_data(letter: dict, fit: tuple[str, ...] = ()) -> dict:
    """Render-ready letter data. `fit` is a step from _LETTER_FIT_STEPS: layout classes only."""
    letter = letter or {}
    # Every paragraph is kept (the model may write five, the editor can add more); fitting the
    # letter to one page is _fitted's job, which only ever tightens the layout.
    paragraphs = [p.strip() for p in (letter.get("paragraphs") or []) if p and p.strip()]
    name = (letter.get("candidate_name") or "").strip().rstrip(".")
    first_names, _, last_name = name.rpartition(" ") if " " in name else (name, "", "")
    company = (letter.get("company") or "").strip()
    company_location = (letter.get("company_location") or "").strip()
    return {
        "page_target": 1,
        "body_class": " ".join(fit),
        "candidate_name": name,
        # The name heading sets the surname apart (in the accent colour), as the candidate's letter does.
        "first_names": first_names,
        "last_name": last_name,
        "headline": (letter.get("headline") or "").strip(),
        "company": company,
        "job_title": (letter.get("job_title") or "").strip(),
        "company_location": company_location,
        "date": (letter.get("date") or "").strip(),
        "contact_lines": _letter_contact_lines(letter.get("contact", {})),
        "recipient_lines": _letter_recipient_lines(company, company_location),
        # A heading in the letter, so no trailing comma ("Dear Hiring Manager").
        "salutation": (letter.get("salutation") or "Dear Hiring Manager").strip().rstrip(","),
        "subject": (letter.get("subject") or "").strip(),
        "paragraphs": paragraphs,
        "signoff": (letter.get("signoff") or "Kind regards").strip(),
    }


_COUNTRY = r"(?:united kingdom|great britain|england|scotland|wales|northern ireland|gbr?|uk|united states|usa|us)"
# Before the town: "GB - London", "GBR-Nottingham-1 Chapel Qtr", "Hybrid - London", "Full-Time – London", "August 2026 - London".
_NOT_THE_TOWN_YET = re.compile(
    rf"^\s*(?:{_COUNTRY}|hybrid|remote|on-?site|home|office(?: based)?|(?:full|part)-?time|[a-z]+ \d{{4}})\s*[-–—]\s*", re.I)
# After it: "Glasgow Campus", "Belfast  United Kingdom", "Berlin Metropolitan Area", "Massachusetts Remote Work".
_NOT_THE_TOWN_ANY_MORE = re.compile(rf"\s+(?:campus|metropol[a-z]+ area|remote(?: work)?|{_COUNTRY})$", re.I)
_NOT_A_TOWN = re.compile(rf"^(?:{_COUNTRY}\b|(?:hybrid|remote|on-?site|office|home|multiple locations|various|see listing|telecommute)$)", re.I)

# A job open across a region has no one town, so none of the places listed after it is where the letter goes either
# ("Remote; Europe; Switzerland; Poland").
_REGION = re.compile(r"^(?:(?:all )?europe(?:an union)?|eu|emea|apac|amer(?:icas)?|global(?:ly)?|world ?-?wide|anywhere\b.*|"
                     r"flexible(?: location)?)$", re.I)


def _letter_town(location: str) -> str:
    """The first town in a job's location, whichever way the employer's system writes it: no country, work setting or
    street address ("United Kingdom - London", "Belfast 10 Mays Meadow", "LONDON, United Kingdom" -> a town each)."""
    for part in re.split(r"[,;/|]", re.sub(r"\([^)]*\)", " ", location or "")):
        while _NOT_THE_TOWN_YET.match(part):
            part = _NOT_THE_TOWN_YET.sub("", part, count=1)
        # What follows it: a street number ("-1 Chapel Qtr", " 10 Mays Meadow"), a site ("London - Shell Centre").
        part = re.split(r"[\s-]+\d|^\d|\s+[-–—]\s+", part.strip())[0]
        part = _NOT_THE_TOWN_ANY_MORE.sub("", part).strip(" -–—")
        if _REGION.match(part):
            return ""
        if part and not _NOT_A_TOWN.match(part):
            return part.title() if part.isupper() and len(part) > 3 else part
    return ""


def _letter_recipient_lines(company: str, location: str) -> list[str]:
    """Who the letter is to, under the contact block: "Recruitment Team," / "Acme," / "London." The town is the
    first part of the job's location, without a work setting ("London, UK (Hybrid)" -> "London")."""
    if not company:
        return []
    town = _letter_town(location)
    return ["Recruitment Team,", f"{company}{',' if town else '.'}"] + ([f"{town}."] if town else [])


# ── HTML rendering ───────────────────────────────────────────────────────────────

@functools.lru_cache(maxsize=1)
def _weasyprint_html():
    """WeasyPrint's HTML class, or None where it can't load (ImportError, or OSError without Pango)."""
    try:
        from weasyprint import HTML
        return HTML
    except Exception:
        return None


def _page_count(html: str) -> int | None:
    """Pages the HTML lays out to in WeasyPrint, or None where WeasyPrint can't load."""
    weasy = _weasyprint_html()
    return None if weasy is None else len(weasy(string=html, base_url=_TEMPLATES_DIR).render().pages)


def _fitted(doc_type: str, doc: dict, template: str) -> tuple[str, dict]:
    """
    The document's HTML, and the data it shows, at the first fit step (_FIT_STEPS for a CV, _LETTER_FIT_STEPS for a
    letter) that keeps it within its page target, so the preview and the PDF agree. Without
    WeasyPrint to measure with, it's rendered as written.
    """
    tpl = _env.get_template(template)
    if doc_type == "cover_letter":
        steps, build, name = _LETTER_FIT_STEPS, build_letter_template_data, "letter"
    else:
        steps, build, name = _LAYOUT_FIT_STEPS if cv_kind(doc) else _FIT_STEPS, build_cv_template_data, "cv"
    for fit in steps:
        data = build(doc, fit)
        html = tpl.render(**{name: data})
        pages = _page_count(html)
        if pages is None or pages <= data["page_target"]:
            return html, data
    logger.warning("%s still runs to %d pages (target %d) after every fit step", name, pages, data["page_target"])
    return html, data


def fitted_cv(cv: dict, template_id: str | None = None) -> tuple[str, dict]:
    """The CV's HTML and the data it shows: what was cut to fit the page isn't in it."""
    return _fitted("cv", cv, registry.resolve(template_id)["cv"])


def render_cv_html(cv: dict, template_id: str | None = None) -> str:
    return fitted_cv(cv, template_id)[0]


def render_letter_html(letter: dict, template_id: str | None = None) -> str:
    return _fitted("cover_letter", letter, registry.resolve(template_id)["letter"])[0]


def render_html(doc_type: str, doc: dict, template_id: str | None = None) -> str:
    if doc_type == "cover_letter":
        return render_letter_html(doc, template_id)
    return render_cv_html(doc, template_id)


# ── PDF rendering ────────────────────────────────────────────────────────────────

def _weasyprint_pdf(html: str) -> str:
    """Render HTML to a PDF on disk via WeasyPrint. Returns a 32-hex doc_id."""
    from weasyprint import HTML  # imported lazily so a missing dep doesn't break import

    doc_id = uuid.uuid4().hex
    HTML(string=html, base_url=_TEMPLATES_DIR).write_pdf(pdf_generator.get_pdf_path(doc_id))
    return doc_id


def _fallback_pdf(doc_type: str, doc: dict) -> str:
    """Legacy fpdf2 path used only if WeasyPrint is unavailable/errors."""
    if doc_type == "cover_letter":
        data = build_letter_template_data(doc)
        # fpdf2 prints the name as the heading; who it's to opens the text, as in the letter's left column.
        head = ([data["headline"]] if data["headline"] else []) + [c["text"] for c in data["contact_lines"]]
        body = ["\n".join(data["recipient_lines"])] if data["recipient_lines"] else []
        body += [data["salutation"], *([data["subject"]] if data["subject"] else []), *data["paragraphs"], data["signoff"], data["candidate_name"]]
        text = "\n".join(head) + "\n\n" + "\n\n".join(body)
        return pdf_generator.generate_pdf("cover_letter", text, {"name": data["candidate_name"]})
    data = build_cv_template_data(doc)
    lines: list[str] = []
    if data["name"]:
        lines.append(f"# {data['name']}")
    if data["headline"]:
        lines.append(data["headline"])
    if data["contact_items"]:
        lines.append(" | ".join(c["text"] for c in data["contact_items"]))

    def roles(entries: list[dict]) -> list[str]:
        out = []
        for r in entries:
            head = " — ".join(p for p in [r["title"], r["employer"]] if p)
            out.append(f"### {head}" + (f" ({r['dates']})" if r["dates"] else ""))
            out += [f"- {b}" for b in r["bullets"]]
        return out

    def titled(entries: list[dict], under: str, body: str) -> list[str]:
        return [line for e in entries for line in
                (f"### {e['title']}" + (f" · {e[under]}" if e[under] else ""), e[body]) if line]

    schools = []
    for e in data["education"]:
        head = " — ".join(p for p in [e["degree"], e["institution"]] if p)
        schools.append(f"### {head}" + (f" ({e['dates']})" if e["dates"] else ""))
        if e["grade"]:
            schools.append(f"Grade: {e['grade']}")
    for c in data["certifications"]:
        schools.append("### " + " — ".join(p for p in [c["name"], c["issuer"]] if p) + (f" ({c['year']})" if c["year"] else ""))
    projects = []
    for p in data["projects"]:
        projects += titled([p], "subtitle", "description")
        if p["tech"]:
            projects.append(f"Technologies: {', '.join(p['tech'])}")
    parts = {
        "summary": ("Summary", [data["summary"]] if data["summary"] else []),
        "skills": ("Skills", [f"**{g['category']}:** {', '.join(g['items'])}" for g in data["skills"]]),
        "experience": ("Experience", roles(data["experience"])),
        "projects": ("Projects", projects),
        "research": ("Research", titled(data["research"], "status", "text")),
        "activities": ("Activities & Achievements", roles(data["activities"])),
        "education": ("Education", schools),
    }
    for key in data["sections"] if cv_kind(doc) else ("summary", "skills", "experience", "projects", "education"):
        heading, body = parts[key]
        if body:
            lines += ["", f"## {heading}", *body]
    return pdf_generator.generate_pdf("cv", "\n".join(lines), {})


async def render_pdf(doc_type: str, doc: dict, template_id: str | None = None) -> str:
    """
    Render a CV/cover-letter doc to a PDF and return its 32-hex doc_id.
    WeasyPrint runs in a worker thread (it is synchronous + CPU-bound). On any
    failure we degrade to the fpdf2 renderer so the feature never hard-fails.

    We log a *missing-dependency* fallback at WARNING (expected in some envs) but a
    template/render failure at ERROR with a traceback — a Jinja or template bug must
    not slip out as a silently unstyled PDF.
    """
    try:
        html = render_html(doc_type, doc, template_id)
    except Exception:
        logger.exception("Template render failed (%s); falling back to fpdf2", doc_type)
        return await asyncio.to_thread(_fallback_pdf, doc_type, doc)

    try:
        return await asyncio.to_thread(_weasyprint_pdf, html)
    except ImportError as exc:
        logger.warning("WeasyPrint unavailable (%s); falling back to fpdf2", exc)
    except Exception:
        logger.exception("WeasyPrint render failed (%s); falling back to fpdf2", doc_type)
    return await asyncio.to_thread(_fallback_pdf, doc_type, doc)
