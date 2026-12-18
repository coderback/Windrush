"""
Jobs from LinkedIn's emails: the job alerts a user set up there, and the reminders about jobs they saved. Each lists
jobs as a title, the employer and the place, with a link to the job on LinkedIn; those in the user's preferred places
are added to the jobs the feed shows (source "linkedin", job_id "linkedin-<LinkedIn's id>").

Only the email is read: Windrush doesn't fetch LinkedIn's pages (its terms forbid automated access), so these jobs
come without the ad's text. A job LinkedIn shows is often on the employer's own board too: its employer is looked
up for a board like any other job's (jobs_db.employers_to_look_up), and once that copy is collected the feed shows
it instead, with the ad (jobs_db._kept_first). Alert jobs (not saved ones) skip the titles every profile rules out
(search_plan.skip_words). A job no email has named for ALERT_DAYS leaves the feed (jobs_db.expire_unseen).

Runs after each Gmail sync (gmail.sync), reading the alerts that arrived since the last read, at most _MAX_EMAILS.
"""
import asyncio
import logging
import re
import time
import uuid

from . import jobs_db, tracker

logger = logging.getLogger("windrush.job_alerts")

SENDERS = ("jobalerts-noreply@linkedin.com", "jobs-noreply@linkedin.com")
ALERT_DAYS = 14             # a job from an email stays this long after the last email naming it
_FIRST_READ_DAYS = 14       # how far back the first read goes
_MAX_EMAILS = 40            # read per sync; the rest wait for the next
_OVERLAP_S = 600

_VIEW_JOB = re.compile(r"View job:\s*https?://(?:[a-z]+\.)?linkedin\.com/(?:comm/)?jobs/view/(\d+)", re.I)
_BOUNDARY = re.compile(r"^-{5,}$|https?://")
# Lines in a job's card that aren't its title, employer or place.
_NOISE = re.compile(
    r"^(?:this company is actively hiring|actively recruiting|apply with resume(?: & profile)?|easy apply|promoted|"
    r"be an early applicant|apply now|new|\d+\s+(?:school alum(?:ni)?|connections?|applicants?)\b.*|"
    r"[£$€]\s?\d.*|.*\b(?:per (?:year|annum|hour|day)|/yr|/hr)\b.*|<[^>]+>.*)$", re.I)
# Said by mail about an application they made, which LinkedIn sends from the same address.
_ABOUT_AN_APPLICATION = re.compile(r"\byour application (?:was|has been) (?:sent|viewed)|\byou applied\b", re.I)
_SAVED = re.compile(r"\bsaved jobs?\b", re.I)


def cards(text: str) -> list[dict]:
    """The jobs an email's text lists: [{linkedin_id, title, company, location}], in order, each once."""
    jobs: list[dict] = []
    seen: set[str] = set()
    block: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        view = _VIEW_JOB.search(line)
        if view:
            fields = [l for l in block if not _NOISE.match(l)][-3:]
            if len(fields) >= 2 and view.group(1) not in seen:
                seen.add(view.group(1))
                jobs.append({"linkedin_id": view.group(1), "title": fields[0], "company": fields[1],
                             "location": fields[2] if len(fields) > 2 else ""})
            block = []
        elif not line:
            continue
        elif _BOUNDARY.search(line):
            block = []
        else:
            block.append(line)
    return jobs


def jobs_from(email: dict, locations: list[str] | None, skip=None) -> list[dict]:
    """The jobs to store from one parsed email (gmail.parse with its whole text): none from mail about an
    application; only those in `locations` (None: anywhere); alert jobs whose title `skip` (a pattern) doesn't
    rule out."""
    from .risk_scorer import exposure_fields
    text = email.get("text") or ""
    if _ABOUT_AN_APPLICATION.search(f"{email.get('subject') or ''}\n{text[:400]}"):
        return []
    saved = bool(_SAVED.search(f"{email.get('subject') or ''}\n{text[:400]}"))
    out = []
    for card in cards(text):
        if locations is not None and not jobs_db.in_locations(card["location"], locations):
            continue
        if not saved and skip is not None and skip.search(card["title"]):
            continue
        job = {"id": uuid.uuid4().hex, "job_id": f"linkedin-{card['linkedin_id']}", "title": card["title"],
               "company": card["company"], "location": card["location"], "description": "",
               "url": f"https://www.linkedin.com/jobs/view/{card['linkedin_id']}/", "source": "linkedin"}
        job.update(exposure_fields(job["title"]))
        out.append(job)
    return out


async def read(user_id: str, token: str) -> dict:
    """Add the jobs from the LinkedIn emails that arrived since the last read. Returns {emails, jobs, added}."""
    from . import discovery, gmail
    from .job_searcher import skip_pattern
    account = tracker.get_gmail_account(user_id) or {}
    started = int(time.time())
    after = account.get("alerts_until") or started - _FIRST_READ_DAYS * 86400
    query = f"after:{after} from:(" + " OR ".join(SENDERS) + ")"
    ids = list(reversed(await gmail._message_ids(token, query, limit=_MAX_EMAILS * 3)))   # oldest first
    persona = await asyncio.to_thread(tracker.get_user_persona, user_id) or {}
    locations = [l for l in (persona.get("preferences") or {}).get("preferred_locations") or [] if isinstance(l, str)]
    skip = skip_pattern(await asyncio.to_thread(discovery.title_skips))
    jobs, read, reached = [], 0, after
    for message_id in ids[:_MAX_EMAILS]:
        try:
            message = await gmail._get(token, f"/messages/{message_id}", {"format": "full"})
        except gmail._SlowDown:
            break
        except Exception as exc:
            logger.warning("job alerts: couldn't read a message (%s)", type(exc).__name__)
            read += 1
            continue
        reached = max(reached, int(message.get("internalDate") or 0) // 1000)
        email = gmail.parse(message)
        email["text"] = gmail._text_of(message.get("payload") or {})   # the whole of it: an alert lists many jobs
        jobs += jobs_from(email, locations or None, skip)
        read += 1
        await asyncio.sleep(gmail._FETCH_GAP_S)
    added = 0
    if jobs:
        added, _ = await asyncio.to_thread(jobs_db.add_jobs, jobs)
        await asyncio.to_thread(jobs_db.mark_duplicates)
    # What's left waits for the next read, which starts from the last email read (re-reading it is harmless).
    more = read < len(ids)
    tracker.update_gmail_account(user_id, alerts_until=reached if more else started - _OVERLAP_S)
    logger.info("job alerts: %d emails read, %d jobs named, %d new", read, len(jobs), added)
    return {"emails": read, "jobs": len(jobs), "added": added}
