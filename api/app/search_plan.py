"""
What a collection looks for, from every user's profile (see discovery._collect):
  - the searches: each user's target titles, then up to RELATED other titles the model suggests for their profile
    (one call when the titles, skills or career stage change; kept in tracker's search_titles);
  - the title words that rule a job out (skip_words): a seniority above early career, unless some user is
    experienced or targets it; an internship, unless some user targets one; and a technology (Java, .NET, iOS…),
    unless some user's skills or target titles name it.
With no profiles every word is skipped, as before profiles counted (job_searcher._NEGATIVE_KW).
"""
import hashlib
import json
import logging
import os
import re

from . import job_searcher, same_job, tracker

logger = logging.getLogger("windrush.search_plan")

RELATED = 4                  # other titles suggested per user
_MAX_SKILLS = 40             # sent to the model
_INTERNSHIP_WORDS = ("intern", "interns", "internship", "internships", "placement", "industrial placement")


def enabled() -> bool:
    """Whether related titles are suggested (RELATED_TITLES=0 turns it off)."""
    return os.environ.get("RELATED_TITLES", "1").strip().lower() not in ("0", "false", "no", "off")


def _titles(persona: dict) -> list[str]:
    return [t.strip() for t in (persona.get("preferences") or {}).get("target_titles") or []
            if isinstance(t, str) and t.strip()]


def _skills(persona: dict) -> list[str]:
    return [s.strip() for c in persona.get("skills") or [] if isinstance(c, dict)
            for s in c.get("skills") or [] if isinstance(s, str) and s.strip()]


def _names(text: str, word: str) -> bool:
    """`word` is in `text` as a whole word ("java" isn't in "javascript")."""
    return re.search(rf"(?<![a-z0-9]){re.escape(word.lower())}(?![a-z0-9])", text.lower()) is not None


def _stage(persona: dict) -> str:
    from .agent import career_stage
    return career_stage(persona)


def skip_words(personas: list[dict]) -> list[str]:
    """The title words that rule a job out for everyone whose profile is given (see the module's docstring)."""
    personas = [p for p in personas if isinstance(p, dict) and (_titles(p) or _skills(p))]
    if not personas:
        return list(job_searcher._NEGATIVE_KW)
    titles = " | ".join(t for p in personas for t in _titles(p))
    asked = [" | ".join(_titles(p) + _skills(p)) for p in personas]
    experienced = any(_stage(p) == "experienced" for p in personas)
    skip = [w for w in job_searcher._SENIOR_KW if not experienced and not _names(titles, w)]
    if not any(_names(titles, w) for w in _INTERNSHIP_WORDS):
        skip += job_searcher._INTERN_KW
    skip += [w for w, asks in job_searcher._TECH_KW.items() if not any(_names(t, a) for t in asked for a in asks)]
    return skip


# Say how senior or what kind of post it is, not what the work is.
_ANY_FIELD = {"graduate", "junior", "senior", "associate", "assistant", "intern", "internship", "trainee", "apprentice",
              "apprenticeship", "lead", "early", "career", "entrylevel", "part", "time", "team", "member", "staff"}


def in_their_field(user_id: str, role: str) -> bool:
    """Whether a role is the kind of work the user's profile looks for: it shares a word that says what the work is
    with a target or related title ("Software Engineering Programme" with "Backend Software Engineer", "Kitchen
    Assistant" with none). False when the profile names no titles."""
    persona = tracker.get_user_persona(user_id) or {}
    titles = _titles(persona) + ((tracker.search_titles(user_id) or {}).get("titles") or [])
    wanted = {w for t in titles for w in same_job.title_parts(t).words} - _ANY_FIELD
    return bool(wanted & same_job.title_parts(role).words)


# ── Related titles ────────────────────────────────────────────────────────────

_SYSTEM = (
    "You help a job seeker search job boards. Given the job titles they target, their career stage and skills, "
    f"suggest up to {RELATED} OTHER job titles that employers use in ads for the same kind of work, at the same "
    "seniority, that this person is qualified for. Use titles as UK employers write them, without a seniority word "
    "(no Junior, Graduate, Senior…). Not more senior roles, not a target reworded, not a different field. "
    'Return ONLY a JSON object: {"titles": [string]}.')


def profile_key(persona: dict) -> str:
    """What the suggestions depend on: the target titles, skills and career stage."""
    data = [sorted(t.lower() for t in _titles(persona)), sorted(s.lower() for s in _skills(persona)), _stage(persona)]
    return hashlib.sha1(json.dumps(data).encode()).hexdigest()


def _prompt(persona: dict) -> str:
    recent = [h.get("title") for h in persona.get("history") or [] if isinstance(h, dict) and h.get("title")][:4]
    return (f"Target titles: {', '.join(_titles(persona))}\n"
            f"Career stage: {_stage(persona)}\n"
            f"Skills: {', '.join(_skills(persona)[:_MAX_SKILLS])}\n"
            f"Recent roles: {', '.join(recent) or 'none'}")


def _same(a: str, b: str) -> bool:
    return re.sub(r"[^a-z0-9+#]+", " ", a.lower()).strip() == re.sub(r"[^a-z0-9+#]+", " ", b.lower()).strip()


# An early-career word leading a suggested title: a search for the rest finds those roles too (and the aggregators
# drop such words from a search anyway, job_searcher._SENIORITY_WORDS).
_EARLY = re.compile(r"^(?:(?:junior|graduate|grad|entry[- ]level|trainee|new grad)\b[\s,:-]*)+", re.I)


def clean(suggested, persona: dict, skip: list[str]) -> list[str]:
    """The model's titles that are usable searches: short strings without a leading early-career word, none a
    target or each other, none with a word that rules a title out, at most RELATED."""
    pattern = job_searcher.skip_pattern(skip)
    out: list[str] = []
    for title in suggested if isinstance(suggested, list) else []:
        if not isinstance(title, str):
            continue
        title = _EARLY.sub("", re.sub(r"\s+", " ", title).strip(" .,;")).strip()
        if not 2 < len(title) <= 60 or len(title.split()) > 6:
            continue
        if any(_same(title, t) for t in _titles(persona) + out):
            continue
        if pattern is not None and pattern.search(title):
            continue
        out.append(title)
    return out[:RELATED]


async def suggest(persona: dict, skip: list[str]) -> list[str] | None:
    """Up to RELATED related titles for this profile, or None when the model gave nothing usable."""
    from .agent import _llm_json
    data = await _llm_json(_SYSTEM, _prompt(persona), max_tokens=300, label="related_titles")
    if not isinstance(data, dict) or not isinstance(data.get("titles"), list):
        return None
    return clean(data["titles"], persona, skip)


async def refresh_related() -> int:
    """Suggest related titles for each user whose profile changed since the last suggestion (a model call each).
    Returns how many users got new ones. A failed call is tried again at the next collection."""
    if not enabled():
        return 0
    import asyncio
    users = await asyncio.to_thread(tracker.users_with_profiles)
    personas = {u: await asyncio.to_thread(tracker.get_user_persona, u) for u in users}
    skip = skip_words(list(personas.values()))
    made = 0
    for user, persona in personas.items():
        if not persona or not _titles(persona):
            continue
        key = profile_key(persona)
        stored = await asyncio.to_thread(tracker.search_titles, user)
        if stored and stored["profile_key"] == key:
            continue
        try:
            titles = await suggest(persona, skip)
        except Exception as exc:
            logger.warning("related titles: the model call failed (%s)", type(exc).__name__)
            continue
        if titles is None:
            continue
        await asyncio.to_thread(tracker.store_search_titles, user, key, titles)
        made += 1
    return made
