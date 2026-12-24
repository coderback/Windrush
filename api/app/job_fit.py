"""
Each user's fit with the jobs in their feed, read by the model in the background.

The feed used to rank by how close a job's text is to the whole profile's (semantic.py), which bunches most jobs
together (half the feed between 66% and 73%) and puts senior roles near the top; the model's fit verdict
(score_job_fit: a 0-100 score, the seniority match and a reason) was only asked for when the user opened a job
or autopilot weighed one. keep_scoring now reads it for the top of every user's feed, a few calls at a time, and
the feed ranks a scored job by it (jobs_db.get_jobs `fits`).

A score is kept against the version of the profile it was judged by (fit_key): after the profile changes, the
old scores are shown until they're read again, new jobs first. An ad too short to judge isn't sent.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os

logger = logging.getLogger(__name__)

BATCH = 5                 # jobs per score_job_fit call (it reads at most five)
DESCRIPTION_CHARS = 2500  # of each ad: what it asks for often comes after who they are
MIN_AD_TEXT = 200         # characters of ad text below which a job isn't scored (a title and a line say too little)
_DEPTH = 300              # how far down each user's feed (by text similarity) jobs are scored
_PER_TICK = 20            # jobs scored per user per pass
_CONCURRENCY = 2
_MAX_TRIES = 3            # reads that gave nothing for a job, per profile version, before it's left
_FIRST_DELAY_S = 3 * 60   # after a start, let the collection and the other readers go first
_IDLE_S = 5 * 60          # between passes when nothing was waiting
_BACKOFF_S = 600          # after a pass where every call failed (the model is down or rate-limited)


def enabled() -> bool:
    """JOB_FIT_LLM=1/0 forces it; by default it's on except with the small local Ollama model, as for the other
    background readers (job_attributes.enabled)."""
    setting = os.environ.get("JOB_FIT_LLM", "").strip()
    if setting in ("0", "1"):
        return setting == "1"
    return os.environ.get("LLM_BACKEND", "ollama").lower() != "ollama"


def fit_key(persona: dict) -> str:
    """Which version of the profile a fit was judged by: the part of it the model is shown."""
    from .agent import _llm_persona
    slim = _llm_persona(persona or {})
    return hashlib.sha1(json.dumps(slim, sort_keys=True, default=str).encode()).hexdigest()[:16]


async def fit_scores(jobs: list[dict], persona: dict) -> dict[str, dict]:
    """job id → score_job_fit's verdict {fit_score, level_match, reasoning…}, BATCH jobs a call; jobs it couldn't
    score are missing."""
    from . import agent

    async def score(chunk: list[dict]) -> list[dict]:
        batch = [{"job_id": str(j["id"]), "title": j.get("title", ""), "company": j.get("company", ""),
                  "location": j.get("location", ""), "level": j.get("level", ""),
                  "description": (j.get("description") or "")[:DESCRIPTION_CHARS]} for j in chunk]
        try:
            result = await agent.execute_tool("score_job_fit", {"jobs": batch, "persona": persona})
        except Exception as exc:
            logger.warning("fit scoring failed: %s", exc)
            return []
        return result.get("ranked_jobs") or []

    chunks = [jobs[i:i + BATCH] for i in range(0, len(jobs), BATCH)]
    out: dict[str, dict] = {}
    for verdicts in await asyncio.gather(*(score(c) for c in chunks)):
        for verdict in verdicts:
            if isinstance(verdict, dict) and isinstance(verdict.get("fit_score"), (int, float)):
                out[str(verdict.get("job_id"))] = verdict
    return out


def waiting(jobs: list[dict], fits: dict[str, dict], key: str) -> list[dict]:
    """The feed jobs (best match first) to score: with enough ad text, not scored against this profile, and not
    given up on. Never-scored ones come before ones scored against an older profile."""
    new, stale = [], []
    for job in jobs:
        fit = fits.get(str(job["id"])) or {}
        if len((job.get("description") or "").strip()) < MIN_AD_TEXT:
            continue
        if fit.get("fit_score") is not None and fit.get("profile_key") == key:
            continue
        if fit.get("tried_key") == key and (fit.get("tries") or 0) >= _MAX_TRIES:
            continue
        (stale if fit.get("fit_score") is not None else new).append(job)
    return new + stale


async def _feed(user_id: str, persona: dict) -> list[dict]:
    """The user's default feed (their places and sponsorship needs, nothing they've applied to or discarded), best
    text match first, _DEPTH deep, with each ad's text."""
    from . import eligibility, jobs_db, semantic, tracker
    from .agent import career_stage
    prefs = persona.get("preferences") or {}
    needs_sponsorship = (persona.get("core_info") or {}).get("require_sponsorship") is True
    vector = await semantic.get_embedding(semantic.vectorize_persona(persona), timeout=20.0)
    if not vector:
        return []
    dealt_with = await asyncio.to_thread(tracker.application_index, user_id, HIDDEN_STATUSES)
    jobs, _ = await asyncio.to_thread(
        jobs_db.get_jobs, location=[l for l in prefs.get("preferred_locations") or [] if l], persona_vector=vector,
        limit=_DEPTH, exclude=lambda job: dealt_with.find(job, certain_only=True) is not None,
        sponsorship="possible" if needs_sponsorship else "any", marks=tracker.get_job_marks(user_id),
        career_stage=career_stage(persona), needs_sponsorship=needs_sponsorship,
        graduation=eligibility.graduation(persona))
    return jobs


# What the feed leaves out (main._HIDE_STATUSES): no use scoring those.
HIDDEN_STATUSES = {"Applied", "Responded", "Interview", "Offer", "Rejected", "Discarded"}


async def score_user(user_id: str, limit: int = _PER_TICK) -> tuple[int, int]:
    """Score up to `limit` of the user's waiting feed jobs. Returns (jobs sent, jobs scored)."""
    from . import tracker
    persona = await asyncio.to_thread(tracker.get_user_persona, user_id)
    key = fit_key(persona)
    fits = await asyncio.to_thread(tracker.job_fits, user_id)
    todo = waiting(await _feed(user_id, persona), fits, key)[:limit]
    if not todo:
        return 0, 0
    verdicts = await fit_scores(todo, persona)
    missed = [str(j["id"]) for j in todo if str(j["id"]) not in verdicts]
    await asyncio.to_thread(tracker.store_job_fits, user_id, key, verdicts, missed)
    return len(todo), len(verdicts)


async def score_pending() -> tuple[int, int]:
    """One pass over every user with a profile. Returns (jobs sent, jobs scored)."""
    from . import tracker
    sent = scored = 0
    gate = asyncio.Semaphore(_CONCURRENCY)

    async def one(user_id: str) -> tuple[int, int]:
        async with gate:
            try:
                return await score_user(user_id)
            except Exception as exc:
                logger.warning("fit scoring for a user failed: %s", exc)
                return 1, 0

    for s, k in await asyncio.gather(*(one(u) for u in await asyncio.to_thread(tracker.users_with_profiles))):
        sent, scored = sent + s, scored + k
    return sent, scored


async def keep_scoring() -> None:
    """Background task: score the top of every feed as jobs arrive and profiles change (see enabled())."""
    if not enabled():
        logger.info("Feed fit scoring is off; the feed ranks by text similarity")
        return
    await asyncio.sleep(_FIRST_DELAY_S)
    while True:
        try:
            sent, scored = await score_pending()
        except Exception as exc:
            logger.warning("feed fit scoring failed: %s", exc)
            sent, scored = 1, 0
        if sent:
            logger.info("Scored the fit of %d of %d feed jobs", scored, sent)
        await asyncio.sleep(_BACKOFF_S if sent and not scored else _IDLE_S if not sent else 0)
