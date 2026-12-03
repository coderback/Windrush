"""
What a job's application form asks, read before a browser opens it: from the applicant tracking system's own public
job data, which its own pages load (Greenhouse's job board API, Ashby's posting, Lever's apply page, Workable's form).

Filling a form in a browser takes minutes and dozens of model calls, and most forms autopilot filled were then held on
a question it could have known about from the start; others turned out to be for jobs that had closed. A preview says
whether the job is still open and which questions its form asks, with their options. It is only ever a preview: the
filled form is still what decides whether anything goes out (autopilot.hold_reasons).
"""
import asyncio
import html
import json
import logging
import re
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import quote, unquote, urlparse

import httpx

from . import http_client

logger = logging.getLogger("windrush.form_preview")

_TIMEOUT_S = 15
_MAX_BYTES = 8_000_000      # Lever's apply page carries whole university lists
_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; Windrush)"}
_CLOSED = {404, 410}


@dataclass
class Preview:
    open: bool                                  # False: the job has closed
    questions: list[dict] = field(default_factory=list)     # {question, options, required, multi?, max_length?, details?}


class _Unreadable(Exception):
    """The tracker didn't give the form in a shape this knows."""


async def read(url: str) -> Preview | None:
    """The form at a job's address; None when it can't be told (another tracker, a site that's down)."""
    reader, args = _reader(url)
    if reader is None:
        return None
    try:
        async with http_client.async_client(timeout=_TIMEOUT_S, headers=_HEADERS, follow_redirects=False) as client:
            return await reader(client, *args)
    except (httpx.HTTPError, _Unreadable, ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.info("couldn't preview a form on %s: %s", urlparse(url).hostname, type(exc).__name__)
        return None


async def read_many(urls: list[str], at_once: int = 4) -> list[Preview | None]:
    gate = asyncio.Semaphore(at_once)

    async def one(url):
        async with gate:
            return await read(url)
    return await asyncio.gather(*(one(u) for u in urls))


_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F-]{27}"


def _reader(url: str):
    """(reader, its arguments) for a job's address, or (None, ()). Only these trackers' own hosts are ever asked."""
    parsed = urlparse(url or "")
    host, path = (parsed.hostname or "").lower(), parsed.path
    if parsed.scheme != "https":
        return None, ()
    if host == "greenhouse.io" or host.endswith(".greenhouse.io"):
        if m := re.match(r"^/([A-Za-z0-9_-]+)/jobs/(\d+)", path):
            return _greenhouse, (m[1], m[2])
    if host == "jobs.ashbyhq.com":
        if m := re.match(rf"^/([^/]+)/({_UUID})", path):
            return _ashby, (unquote(m[1]), m[2])
    if host in ("jobs.lever.co", "jobs.eu.lever.co"):
        if m := re.match(rf"^/([A-Za-z0-9_.-]+)/({_UUID})", path):
            return _lever, (host, m[1], m[2])
    if host == "apply.workable.com":
        if m := re.match(r"^(?:/[^/]+)?/j/([A-Za-z0-9]+)", path):
            return _workable, (m[1],)
    return None, ()


async def _get(client: httpx.AsyncClient, method: str, url: str, **kwargs) -> httpx.Response | None:
    """The response; None when the job is gone. Raises for anything else that isn't a 200."""
    resp = await client.request(method, url, **kwargs)
    if resp.status_code in _CLOSED:
        return None
    if resp.status_code != 200 or len(resp.content) > _MAX_BYTES:
        raise _Unreadable(f"status {resp.status_code}")
    return resp


def _plain(markup) -> str:
    text = re.sub(r"<[^>]+>", " ", html.unescape(str(markup or "")))
    return " ".join(html.unescape(text).split())


def _question(label, options=(), *, required: bool, multi: bool = False, max_length=None, details: str = "") -> dict:
    out = {"question": _plain(label).replace("✱", "").strip(), "options": [_plain(o) for o in options if _plain(o)],
           "required": bool(required)}
    if multi and len(out["options"]) > 1:
        out["multi"] = True
    if isinstance(max_length, int) and max_length > 0:
        out["max_length"] = max_length
    if details:
        out["details"] = details[:800]
    return out


# The applicant's own details and uploads, which the fill agent puts in from the profile.
_GREENHOUSE_DETAILS = {"first_name", "last_name", "preferred_name", "email", "phone", "resume", "resume_text",
                       "cover_letter", "cover_letter_text", "location", "latitude", "longitude"}


async def _greenhouse(client, board: str, job: str) -> Preview:
    # The same API serves boards hosted in the EU (job-boards.eu.greenhouse.io).
    resp = await _get(client, "GET", f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{job}?questions=true")
    if resp is None:
        return Preview(open=False)
    data = resp.json()
    questions = []

    def add(q: dict, required_only: bool = False):
        fields = [f for f in q.get("fields") or [] if f.get("type") not in ("input_file", "input_hidden")]
        if not fields or {f.get("name") for f in fields} <= _GREENHOUSE_DETAILS:
            return
        if required_only and not q.get("required"):
            return
        first = fields[0]
        questions.append(_question(q.get("label"), [v.get("label") for v in first.get("values") or []],
                                   required=q.get("required"), multi=first.get("type") == "multi_value_multi_select",
                                   details=_plain(q.get("description"))))

    for q in data.get("questions") or []:
        add(q)
    for block in data.get("compliance") or []:
        for q in (block or {}).get("questions") or []:
            add(q, required_only=True)
    demographic = data.get("demographic_questions") or {}
    for q in demographic.get("questions") or []:
        if q.get("required"):
            questions.append(_question(q.get("label"), [o.get("label") for o in q.get("answer_options") or []],
                                       required=True, multi=q.get("type") == "multi_value_multi_select"))
    return Preview(open=True, questions=questions)


_SCHOOLS_TTL_S = 24 * 3600
_schools: dict[str, tuple[float, list[str]]] = {}


async def greenhouse_schools(url: str) -> list[str]:
    """Every school a Greenhouse form's School box can find; [] when it can't be read. The box itself lists the first
    hundred, in alphabetical order, and searches the rest."""
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    m = re.match(r"^/([A-Za-z0-9_-]+)/jobs/\d+", parsed.path)
    if parsed.scheme != "https" or not (host == "greenhouse.io" or host.endswith(".greenhouse.io")) or not m:
        return []
    board = m[1]
    if board in _schools and time.monotonic() - _schools[board][0] < _SCHOOLS_TTL_S:
        return _schools[board][1]
    address = f"https://boards-api.greenhouse.io/v1/boards/{board}/education/schools"
    try:
        async with http_client.async_client(timeout=_TIMEOUT_S, headers=_HEADERS, follow_redirects=False) as client:
            first = (await _get(client, "GET", address)).json()
            pages = min(60, -(-int(first["meta"]["total_count"]) // max(1, int(first["meta"]["per_page"]))))
            gate = asyncio.Semaphore(6)

            async def page(n):
                async with gate:
                    return (await _get(client, "GET", f"{address}?page={n}")).json()["items"]
            rest = await asyncio.gather(*(page(n) for n in range(2, pages + 1)))
        names = [_plain(i["text"]) for items in [first["items"], *rest] for i in items]
    except (httpx.HTTPError, _Unreadable, ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.info("couldn't read a school list: %s", type(exc).__name__)
        return []
    _schools[board] = (time.monotonic(), list(dict.fromkeys(names)))
    return _schools[board][1]


_ASHBY_FORM = "{ sections { fieldEntries { field isRequired descriptionHtml } } }"
_ASHBY_QUERY = ("query ApiJobPosting($organizationHostedJobsPageName: String!, $jobPostingId: String!) { "
                "jobPosting(organizationHostedJobsPageName: $organizationHostedJobsPageName, "
                "jobPostingId: $jobPostingId) { id applicationForm " + _ASHBY_FORM + " } }")
_ASHBY_SKIP = {"File", "Email", "Phone", "Location", "SocialLink"}


async def _ashby(client, org: str, job: str) -> Preview:
    resp = await _get(client, "POST", "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobPosting",
                      json={"operationName": "ApiJobPosting", "query": _ASHBY_QUERY,
                            "variables": {"organizationHostedJobsPageName": org, "jobPostingId": job}})
    if resp is None:
        raise _Unreadable("the API has moved")      # the address is the API's, not the job's
    body = resp.json()
    if body.get("errors") or "jobPosting" not in (body.get("data") or {}):
        raise _Unreadable("the query wasn't taken")
    posting = body["data"]["jobPosting"]
    if posting is None:
        return Preview(open=False)
    questions = []
    for section in posting["applicationForm"]["sections"]:
        for entry in section["fieldEntries"]:
            f = entry["field"]
            kind = f.get("type")
            if kind in _ASHBY_SKIP or f.get("isDeactivated") or str(f.get("path") or "").startswith("_systemfield"):
                continue
            options = (["Yes", "No"] if kind == "Boolean"
                       else [v.get("label") for v in f.get("selectableValues") or [] if not v.get("isArchived")])
            questions.append(_question(f.get("title"), options, required=entry.get("isRequired"),
                                       multi=kind == "MultiValueSelect", details=_plain(entry.get("descriptionHtml"))))
    return Preview(open=True, questions=questions)


class _LeverCards(HTMLParser):
    """The question cards an apply page carries as JSON in hidden inputs. The equality surveys beside them
    (surveysResponses) are shown by the applicant's country and are never required."""

    def __init__(self):
        super().__init__()
        self.cards: list[dict] = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "input" and re.fullmatch(r"cards\[[^\]]+\]\[baseTemplate\]", attrs.get("name") or ""):
            card = json.loads(attrs.get("value") or "{}")
            if isinstance(card, dict):
                self.cards.append(card)


async def _lever(client, host: str, org: str, job: str) -> Preview:
    resp = await _get(client, "GET", f"https://{host}/{quote(org)}/{job}/apply")
    if resp is None:
        return Preview(open=False)
    if 'name="resume"' not in resp.text and "application-form" not in resp.text:
        raise _Unreadable("no form on the page")
    page = _LeverCards()
    page.feed(resp.text)
    questions = []
    for card in page.cards:
        for f in card.get("fields") or []:
            if f.get("type") == "file-upload":
                continue
            questions.append(_question(f.get("text"), [o.get("text") for o in f.get("options") or []],
                                       required=f.get("required"), multi=f.get("type") == "multiple-select",
                                       details=_plain(f.get("description"))))
    return Preview(open=True, questions=questions)


async def _workable(client, code: str) -> Preview:
    resp = await _get(client, "GET", f"https://apply.workable.com/api/v1/jobs/{code}/form")
    if resp is None:
        return Preview(open=False)
    questions = []
    for section in resp.json():
        for f in section.get("fields") or []:
            # Custom questions only: the rest are the applicant's details, uploads and history.
            if not re.match(r"(?:QA|CA)_", str(f.get("id") or "")) or f.get("type") in ("file", "group"):
                continue
            options = (["Yes", "No"] if f.get("type") == "boolean"
                       else [o.get("value") for o in f.get("options") or []])
            questions.append(_question(f.get("label"), options, required=f.get("required"),
                                       multi=bool(options) and f.get("type") == "multiple" and not f.get("singleOption"),
                                       max_length=f.get("maxLength"), details=_plain(f.get("helper"))))
    return Preview(open=True, questions=questions)
