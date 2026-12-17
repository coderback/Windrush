"""
Finding more job boards to read: Greenhouse, Ashby, Lever and Workable boards named by links Windrush has
seen (the feed's, and the applications'), and by Common Crawl's public index of the pages it crawled.

A board found this way is a candidate until it's checked: fetched once, to learn its name and where its jobs
are. One from a link joins the boards read every collection if it has any jobs; one from the index only if
some of its jobs are in the places the feeds show, as most boards on these sites are employers hiring
elsewhere. The index is read a few pages a collection, and its server often fails (502, 504), so where it got
to is kept and the next collection carries on from there.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from urllib.parse import parse_qs, urlparse

import httpx

from . import http_client

logger = logging.getLogger(__name__)

HARVESTED = ("greenhouse", "ashby", "lever", "lever_eu", "workable")

# Paths on these hosts that aren't a board.
_NOT_SLUGS = {"embed", "api", "v1", "j", "jobs", "job", "robots.txt", "favicon.ico", "sitemap.xml", "static",
              "assets", "_next", "careers", "search", "login", "signup", "apply", "oauth", "static-assets", "cdn-cgi",
              "postings", "spa", "widget", "pages", "privacy", "terms", "legal", "about", "en", "de", "fr"}
_SLUG = re.compile(r"[a-z0-9][a-z0-9._-]{1,79}")

# host -> ats, for a link's first path segment.
_HOSTS = {"job-boards.greenhouse.io": "greenhouse", "job-boards.eu.greenhouse.io": "greenhouse",
          "boards.greenhouse.io": "greenhouse", "boards.eu.greenhouse.io": "greenhouse",
          "jobs.ashbyhq.com": "ashby", "jobs.lever.co": "lever", "jobs.eu.lever.co": "lever_eu",
          "apply.workable.com": "workable"}

# The hosts read from the index, and how many of its newest crawls to go through.
CRAWL_HOSTS = ("jobs.ashbyhq.com", "job-boards.greenhouse.io", "job-boards.eu.greenhouse.io", "jobs.lever.co",
               "jobs.eu.lever.co", "apply.workable.com")
CRAWLS = 3
_INDEX = "https://index.commoncrawl.org"
_UA = {"User-Agent": "windrush-board-finder (job board discovery; one request at a time)"}


def board_from_url(url: str) -> tuple[str, str] | None:
    """(ats, slug) of the board a job link is on: "https://job-boards.greenhouse.io/maven/jobs/123" ->
    ("greenhouse", "maven"); a Greenhouse embed link names it in `for`. None for anything else."""
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return None
    host = (parsed.hostname or "").lower().removeprefix("www.")
    ats = _HOSTS.get(host)
    if not ats:
        return None
    parts = [p for p in parsed.path.lower().split("/") if p]
    if ats == "greenhouse" and parts[:1] == ["embed"]:
        slug = (parse_qs(parsed.query).get("for") or [""])[0].lower()
    else:
        slug = parts[0] if parts else ""
    if not _SLUG.fullmatch(slug) or slug in _NOT_SLUGS:
        return None
    return ats, slug


# ── Common Crawl's index ──────────────────────────────────────────────────────

async def _get(client: httpx.AsyncClient, url: str, tries: int = 2) -> httpx.Response | None:
    for attempt in range(tries):
        try:
            resp = await client.get(url, headers=_UA)
            if resp.status_code == 200:
                return resp
            logger.debug("index %s: HTTP %d", url, resp.status_code)
        except httpx.HTTPError as exc:
            logger.debug("index %s: %s", url, type(exc).__name__)
        if attempt + 1 < tries:
            await asyncio.sleep(5)
    return None


async def crawls(client: httpx.AsyncClient) -> list[str]:
    """The index URLs of Common Crawl's newest crawls, newest first (empty when the index can't be reached)."""
    resp = await _get(client, f"{_INDEX}/collinfo.json")
    try:
        return [c["cdx-api"] for c in resp.json()][:CRAWLS] if resp else []
    except (ValueError, KeyError, TypeError):
        return []


def slugs_in(text: str) -> set[tuple[str, str]]:
    """(ats, slug) of the boards an index page's lines (JSON, one per crawled page, with its url) name."""
    found = set()
    for line in text.splitlines():
        try:
            url = json.loads(line).get("url", "")
        except ValueError:
            continue
        board = board_from_url(url)
        if board:
            found.add(board)
    return found


async def read_index(client: httpx.AsyncClient, progress: dict[str, dict], max_pages: int
                     ) -> tuple[set[tuple[str, str]], dict[str, dict]]:
    """Read up to `max_pages` pages of the index, carrying on from `progress` ({"<crawl> <host>": {"page": next page,
    "pages": how many}}): the boards they name, and the progress to keep. A page that fails is read next time."""
    progress = {k: dict(v) for k, v in progress.items()}
    found: set[tuple[str, str]] = set()
    read = 0
    for crawl in await crawls(client):
        for host in CRAWL_HOSTS:
            key = f"{crawl} {host}"
            state = progress.setdefault(key, {"page": 0, "pages": None})
            while read < max_pages:
                if state["pages"] is None:
                    resp = await _get(client, f"{crawl}?url={host}/*&showNumPages=true")
                    try:
                        state["pages"] = int(resp.json()["pages"]) if resp else None
                    except (ValueError, KeyError, TypeError):
                        state["pages"] = None
                    if state["pages"] is None:
                        return found, progress      # the index is failing: try again next collection
                if state["page"] >= state["pages"]:
                    break
                resp = await _get(client, f"{crawl}?url={host}/*&output=json&fl=url&page={state['page']}")
                read += 1
                if resp is None:
                    return found, progress
                found |= slugs_in(resp.text)
                state["page"] += 1
            if read >= max_pages:
                return found, progress
    return found, progress


# ── Checking a candidate ──────────────────────────────────────────────────────

_CHECK_CONCURRENCY = 8      # candidate boards checked at once (each one public API call)

_API = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{slug}",
    "lever": "https://api.lever.co/v0/postings/{slug}?mode=json",
    "lever_eu": "https://api.eu.lever.co/v0/postings/{slug}?mode=json",
    "workable": "https://apply.workable.com/api/v1/widget/accounts/{slug}",
}
_PAGE = {"ashby": "https://jobs.ashbyhq.com/{slug}", "lever": "https://jobs.lever.co/{slug}",
         "lever_eu": "https://jobs.eu.lever.co/{slug}"}
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_TITLE_TAIL = re.compile(r"\s*(?:[-|–:]\s*)?(?:careers?|jobs?|job board|open positions|current openings)\s*$", re.I)


def job_places(ats: str, data) -> list[str]:
    """Each job's location on a board, as the board's fetcher reads it."""
    from .job_searcher import _ashby_location, _greenhouse_location, _place_and_setting
    if ats in ("lever", "lever_eu"):
        return [_place_and_setting([(j.get("categories") or {}).get("location") or j.get("country") or ""],
                                   j.get("workplaceType") or "") for j in (data if isinstance(data, list) else [])]
    jobs = (data or {}).get("jobs") or [] if isinstance(data, dict) else []
    if ats == "greenhouse":
        return [_greenhouse_location(j) for j in jobs]
    if ats == "ashby":
        return [_ashby_location(j) for j in jobs]
    return [f"{j.get('city') or ''}, {j.get('country') or ''}".strip(", ") for j in jobs]


def _name_from_title(html: str) -> str:
    match = _TITLE.search(html or "")
    title = re.sub(r"\s+", " ", match.group(1)).strip() if match else ""
    return _TITLE_TAIL.sub("", title).strip()


async def _board_name(client: httpx.AsyncClient, ats: str, slug: str, data) -> str:
    """The employer's name: the board's own (Greenhouse, Workable), else its page's title ("ElevenLabs Jobs")."""
    try:
        if ats == "greenhouse":
            resp = await client.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}")
            name = resp.json().get("name", "") if resp.status_code == 200 else ""
        elif ats == "workable":
            name = (data or {}).get("name", "") if isinstance(data, dict) else ""
        else:
            resp = await client.get(_PAGE[ats].format(slug=slug), headers={"User-Agent": "Mozilla/5.0"})
            name = _name_from_title(resp.text) if resp.status_code == 200 else ""
    except (httpx.HTTPError, ValueError):
        name = ""
    return name.strip() or slug.replace("-", " ").replace("_", " ").title()


async def check(client: httpx.AsyncClient, ats: str, slug: str, here) -> tuple | None:
    """(ats, slug, name, jobs, jobs here) for a candidate board, `here` telling whether a job's location is in
    the feeds' places; None when it's gone. The name is only looked up for a board with jobs. Raises when the
    board couldn't be read, so a failed call doesn't count as gone."""
    resp = await client.get(_API[ats].format(slug=slug))
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    data = resp.json()
    places = job_places(ats, data)
    near = sum(1 for p in places if p and here(p))
    name = await _board_name(client, ats, slug, data) if places else ""
    return ats, slug, name, len(places), near


async def run(progress: dict[str, dict], candidates: list[tuple[str, str]], locations: list[str],
              max_pages: int) -> dict:
    """Read the index from `progress` and check `candidates` ((ats, slug)) against `locations`:
    {"crawled": [(ats, slug)], "progress": {...}, "checked": [(ats, slug, name, jobs, here)], "gone": [(ats, slug)]}."""
    from .jobs_db import _location_matcher
    matchers = [_location_matcher(l)[2] for l in locations if l and l.strip().lower() != "remote"]

    def here(place: str) -> bool:
        return any(m(place.lower()) for m in matchers)

    out: dict = {"crawled": [], "progress": progress, "checked": [], "gone": []}
    async with http_client.async_client(timeout=60.0) as client:
        if max_pages > 0:
            try:
                crawled, out["progress"] = await read_index(client, progress, max_pages)
                out["crawled"] = sorted(crawled)
            except Exception:
                logger.exception("reading Common Crawl's index failed")
        gate = asyncio.Semaphore(_CHECK_CONCURRENCY)

        async def one(ats: str, slug: str) -> None:
            async with gate:
                try:
                    result = await check(client, ats, slug, here)
                except Exception as exc:
                    logger.debug("candidate board %s/%s failed: %s", ats, slug, type(exc).__name__)
                    return
            (out["checked"].append(result) if result else out["gone"].append((ats, slug)))

        await asyncio.gather(*[one(a, s) for a, s in candidates if a in _API])
    logger.info("Board harvest: %d boards named by the index, %d candidates checked (%d with jobs here), %d gone",
                len(out["crawled"]), len(out["checked"]), sum(1 for c in out["checked"] if c[4]), len(out["gone"]))
    return out
