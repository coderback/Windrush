"""
Gmail tracking: reads the user's job emails (read-only) and keeps their applications' statuses up to date.

Connecting is Google's OAuth with the gmail.readonly scope: Windrush can read mail and nothing else (it can't
send, delete or change anything). The refresh token is stored encrypted (crypto.py), like the job-site password.

A sync (every 30 minutes, or on demand) looks only at mail that could be about an application: from an applicant
tracking system, or naming a company the user has applied to, or with an application-style subject. A model
reads each one and says what it means (received / assessment / interview / offer / rejected / other / unrelated)
and which application it is about; code then checks the email really names that company. What happens next:
  - a clear step forward (Applied → Interview, … → Rejected) on a matched application is made at once, and can be undone;
  - anything uncertain, or going backwards (an interview after a rejection), or on an application the user
    discarded, is suggested and waits for them;
  - an email about an application Windrush couldn't match waits for the user to link it.
Only the sender, subject, date and a short snippet of a job email are kept; unrelated mail leaves no content.
"""
import asyncio
import base64
import html
import logging
import os
import re
import secrets
import time
from datetime import date, datetime, timedelta, timezone
from email.utils import parseaddr
from urllib.parse import urlencode

from . import agent, http_client, search_plan, tracker
from .company_names import normalise_company_name
from .same_job import employer_key

logger = logging.getLogger("windrush.gmail")

SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN_URL = "https://oauth2.googleapis.com/token"
_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
_API = "https://gmail.googleapis.com/gmail/v1/users/me"

_STATE_TTL_S = 600
_FIRST_SYNC_DAYS = 60       # how far back the first sync reads
_OVERLAP_S = 600            # each sync re-reads the last few minutes, for mail that arrived while one ran
_MAX_LISTED = 500           # message ids listed per sync (cheap)
_MAX_MESSAGES = 150         # read per sync, oldest first; the rest wait for the next one
_BODY_CHARS = 2500          # of each email, for the model
_MAX_APPLICATIONS = 80      # most recent, offered to the model to match
_EVERY_S = 30 * 60
BACKFILL_DAYS = {"6m": 182, "1y": 365, "2y": 730}
_MAX_BACKFILL = 6000        # message ids listed for a backfill
_QUOTA_WAIT_S = 60          # how long a backfill waits when Gmail says it's going too fast
_QUOTA_TRIES = 5

# Applicant tracking systems' mail domains: mail from these is about an application, whoever it names.
ATS_SENDERS = ("greenhouse.io", "greenhouse-mail.io", "lever.co", "ashbyhq.com", "workable.com", "myworkday.com",
               "workday.com", "smartrecruiters.com", "icims.com", "successfactors.com", "taleo.net", "jobvite.com",
               "bamboohr.com", "teamtailor.com", "recruitee.com", "pinpointhq.com", "eightfold.ai", "hirevue.com",
               "oraclecloud.com", "applytojob.com",
               # What they really send from. Workable's replies are titled "Junior Python Engineer - PetLabCo.", with
               # nothing about an application for the subject search to find, rejections included.
               "workablemail.com", "teamtailor-mail.com", "pinpoint.email", "tal.net", "brassring.com", "njoyn.com",
               "ambertrack.global", "beapplied.com", "earlycareerscompany.com",
               # Test platforms: their invitations name the employer in the body, if at all
               "hirevue-app.eu", "arcticshores.com", "canditech.io", "testgorilla.com", "codesignal.com", "hackerrank.com",
               "codility.com", "willotalent.com", "shl.com", "thomas.co", "evolveassess.com", "sovaonline.com", "neurosight.io")
# Gmail matches whole words, so "assessment" doesn't find "Invitation for assessments". "coding challenge" stays out:
# it finds a newsletter of that name, not tests.
_SUBJECT_TERMS = ("application", "applying", "interview", "assessment", "assessments", '"online test"', '"technical challenge"',
                  '"next steps"', "offer", "unfortunately", "candidacy", '"your interest"')
_SUBJECT_RE = re.compile(r"applica|applying|applied|interview|assessment|online test|technical challenge|next step|candidacy|"
                         r"offer|unfortunately|regret|your interest|update on your|recruit", re.I)

KIND_STATUS = {"received": "Applied", "assessment": "Responded", "interview": "Interview", "offer": "Offer",
               "rejected": "Rejected"}
# How far along each status is; an email only moves an application forward on its own.
_RANK = {"Saved": 0, "Evaluated": 0, "Pending Review": 1, "Applied": 2, "Responded": 3, "Interview": 4, "Offer": 5}


class GmailError(Exception):
    """Something the user should be told, in their words."""


class _SlowDown(Exception):
    """Gmail's per-user quota: stop for now, and carry on at the next sync."""


# Gmail charges 5 quota units a message; a new Google project's per-user minute allowance runs out fast.
_FETCH_GAP_S = 0.3


# ── Configuration and connecting ──────────────────────────────────────────────────────────────

def _client_id() -> str:
    return os.environ.get("GOOGLE_CLIENT_ID", "").strip()


def _client_secret() -> str:
    return os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()


def redirect_uri() -> str:
    return os.environ.get("GOOGLE_REDIRECT_URI", "http://localhost/api/gmail/callback").strip()


def configured() -> bool:
    return bool(_client_id() and _client_secret())


_states: dict[str, tuple[str, float]] = {}            # OAuth state → (user id, expires at)
_tokens: dict[str, tuple[str, float]] = {}            # user id → (access token, expires at)


def auth_url(user_id: str) -> str:
    """Google's consent page for this user; its state ties the callback (a plain redirect) back to them."""
    now = time.time()
    for state, (_, expires) in list(_states.items()):
        if expires < now:
            _states.pop(state, None)
    state = secrets.token_urlsafe(24)
    _states[state] = (user_id, now + _STATE_TTL_S)
    return _AUTH_URL + "?" + urlencode({
        "client_id": _client_id(), "redirect_uri": redirect_uri(), "response_type": "code", "scope": SCOPE,
        "access_type": "offline", "prompt": "consent", "include_granted_scopes": "false", "state": state})


async def _post_form(url: str, data: dict) -> dict:
    async with http_client.async_client(timeout=20) as client:
        resp = await client.post(url, data=data)
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code >= 400:
        raise GmailError(f"Google said: {body.get('error_description') or body.get('error') or resp.status_code}")
    return body


async def finish(state: str, code: str) -> str:
    """Complete the OAuth flow: store the account and return whose it is."""
    user_id, expires = _states.pop(state, (None, 0))
    if not user_id or expires < time.time():
        raise GmailError("That sign-in has expired. Connect Gmail again.")
    tokens = await _post_form(_TOKEN_URL, {"code": code, "client_id": _client_id(), "client_secret": _client_secret(),
                                           "redirect_uri": redirect_uri(), "grant_type": "authorization_code"})
    if SCOPE not in str(tokens.get("scope", "")).split():
        raise GmailError("Google didn't grant read access to Gmail. Connect again and allow it.")
    if not tokens.get("refresh_token"):
        raise GmailError("Google didn't give Windrush lasting access. Remove Windrush from your Google account's "
                         "third-party access, then connect again.")
    access = tokens["access_token"]
    profile = await _get(access, "/profile")
    tracker.save_gmail_account(user_id, str(profile.get("emailAddress") or ""), tokens["refresh_token"])
    _tokens[user_id] = (access, time.time() + int(tokens.get("expires_in", 3600)) - 60)
    return user_id


async def _access_token(user_id: str) -> str:
    cached = _tokens.get(user_id)
    if cached and cached[1] > time.time():
        return cached[0]
    account = tracker.get_gmail_account(user_id)
    if not account or not account["refresh_token"]:
        raise GmailError("Gmail isn't connected.")
    try:
        tokens = await _post_form(_TOKEN_URL, {"client_id": _client_id(), "client_secret": _client_secret(),
                                               "refresh_token": account["refresh_token"], "grant_type": "refresh_token"})
    except GmailError as exc:
        if "invalid_grant" in str(exc) or "expired" in str(exc).lower() or "revoked" in str(exc).lower():
            # Google ends a testing-mode app's access after 7 days, and whenever the user removes it.
            tracker.update_gmail_account(user_id, problem="Google ended Windrush's access to Gmail (it does this "
                                                          "every 7 days for apps in testing). Connect again.")
            raise GmailError("Google ended Windrush's access to Gmail. Connect again.") from exc
        raise
    _tokens[user_id] = (tokens["access_token"], time.time() + int(tokens.get("expires_in", 3600)) - 60)
    return tokens["access_token"]


async def disconnect(user_id: str) -> None:
    """Revoke Windrush's access at Google and forget the account (its email events stay)."""
    account = tracker.get_gmail_account(user_id)
    _tokens.pop(user_id, None)
    if account and account["refresh_token"]:
        try:
            await _post_form(_REVOKE_URL, {"token": account["refresh_token"]})
        except Exception as exc:
            logger.info("revoking the Gmail token failed (it may already be gone): %s", exc)
    tracker.delete_gmail_account(user_id)


async def _get(token: str, path: str, params: dict | None = None) -> dict:
    async with http_client.async_client(timeout=20) as client:
        resp = await client.get(_API + path, params=params, headers={"Authorization": f"Bearer {token}"})
    if resp.status_code == 401:
        raise GmailError("Gmail refused the request. Connect again.")
    if resp.status_code == 429 or (resp.status_code == 403 and ("quota" in resp.text.lower() or "rate" in resp.text.lower())):
        raise _SlowDown()
    resp.raise_for_status()
    return resp.json()


# ── Reading a message ─────────────────────────────────────────────────────────────────────────

def _header(payload: dict, name: str) -> str:
    return next((h.get("value", "") for h in payload.get("headers") or [] if h.get("name", "").lower() == name), "")


def _decode(data: str) -> str:
    try:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")
    except Exception:
        return ""


def _text_of(payload: dict) -> str:
    """The message's text: its text/plain part, else its HTML with the tags taken out."""
    plain, rich = [], []

    def walk(part):
        mime, data = part.get("mimeType", ""), (part.get("body") or {}).get("data")
        if data and mime == "text/plain":
            plain.append(_decode(data))
        elif data and mime == "text/html":
            rich.append(_decode(data))
        for child in part.get("parts") or []:
            walk(child)
    walk(payload)
    if plain:
        return "\n".join(plain)
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", "\n".join(rich))
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", text)
    return html.unescape(re.sub(r"<[^>]+>", " ", text))


_QUOTE_START = re.compile(r"^(On .{5,200} wrote:|-{2,}\s*Original Message\s*-{2,}|From: .+)$", re.M)


def message_text(payload: dict) -> str:
    """The new part of a message (quoted replies cut off), tidied, at most _BODY_CHARS long."""
    text = _text_of(payload).replace("\xa0", " ")
    lines = [re.sub(r"[ \t]{2,}", " ", line.strip()) for line in text.splitlines()]
    text = "\n".join(line for line in lines if not line.startswith(">"))
    cut = _QUOTE_START.search(text)
    if cut:
        text = text[:cut.start()]
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:_BODY_CHARS]


def parse(message: dict) -> dict:
    payload = message.get("payload") or {}
    sender = _header(payload, "from")
    name, address = parseaddr(sender)
    received = datetime.fromtimestamp(int(message.get("internalDate", "0")) / 1000, tz=timezone.utc)
    return {"gmail_id": message["id"], "thread_id": message.get("threadId"), "received_at": received.isoformat(),
            "sender": sender, "sender_name": name, "sender_address": address.lower(),
            "subject": _header(payload, "subject"), "snippet": html.unescape(message.get("snippet") or ""),
            "text": message_text(payload)}


# ── Which application, and what it means ──────────────────────────────────────────────────────

_DOMAIN_SUFFIXES = {"careers", "career", "jobs", "job", "talent", "recruiting", "recruitment", "hr", "people", "hire",
                    "group", "global", "hq", "uk", "inc", "ltd", "sports", "tech", "mail", "team", "app", "io"}


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def names_company(email: dict, company: str) -> bool:
    """Whether the email names `company`: in the sender's name or address, the subject or the text."""
    norm = normalise_company_name(company or "")
    if not norm:
        return False
    words = " ".join(re.findall(r"[a-z0-9]+", f"{email['sender']} {email['subject']} {email['text']}".lower()))
    if re.search(rf"(?<![a-z0-9]){re.escape(norm)}(?![a-z0-9])", words):
        return True
    return _from_company(email, norm)


def _from_company(email: dict, company: str) -> bool:
    """The sender's own domain: catapult.com, catapultsports.com, catapultcareers.co.uk all name Catapult;
    cambridgeconsultants.com doesn't name a company called Cambridge."""
    name = _squash(normalise_company_name(company or ""))
    labels = email["sender_address"].split("@")[-1].split(".")
    return len(name) >= 3 and any(label == name or (label.startswith(name) and label[len(name):] in _DOMAIN_SUFFIXES)
                                  for label in labels)


def from_ats(email: dict) -> bool:
    domain = email["sender_address"].split("@")[-1]
    return any(domain == d or domain.endswith("." + d) for d in ATS_SENDERS)


def relevant(email: dict, applications: list[dict]) -> bool:
    """Worth reading at all: from an applicant tracking system, naming a company applied to, or with an
    application-style subject."""
    return (from_ats(email) or bool(_SUBJECT_RE.search(email["subject"]))
            or any(names_company(email, a["company"]) for a in applications))


# Job alerts and other mail about jobs they haven't applied to. Application-style subjects catch these too: a LinkedIn
# alert for a "Junior Application Software Engineer", or "3 application deadlines this week".
_SAYS_THEY_APPLIED = re.compile(r"\byour (?:\w+ )?(?:application|candidacy|interview)\b|"
                                r"\bthank(?:s| you) for (?:applying|your application|your interest)\b|\byou applied\b", re.I)
_ALERT_SENDER = re.compile(r"job[-_.]?alert|jobs-listings@|jobs-noreply@linkedin|@match\.indeed\.|alert@indeed\.", re.I)
_ALERT_SUBJECT = re.compile(
    r"\bmore (?:new )?jobs\b|\bnew jobs?\b|\bjobs? for you\b|\bjob alert|\bjobs? (?:you|that) (?:may|might|could)\b|"
    r"\bjobs? match|\b(?:job|role)s? (?:recommend|picked)|\brecommended (?:jobs?|roles?|for you)\b|"
    r"\b(?:job|role|position) (?:fits?|suits?|matches)\b|\b(?:good|great|strong|perfect) (?:fit|match) for you\b|"
    r"\bfits? you\b|\bapplication deadlines?\b|:\s*up to [£$€]", re.I)


_BODY_SAYS_THEY_APPLIED = re.compile(r"thank(?:s| you)(?: so much| very much)? for (?:applying|your application)|"
                                     r"the position you have applied|we(?:'ve| have) received your application|"
                                     r"your application (?:for|to|has|was|is)\b", re.I)


_ASKS_THEM_TO_TAKE_A_TEST = re.compile(r"\bcomplete (?:your|the|an|our|this) (?:\w+ ){0,2}(?:assessments?|tests?)\b|"
                                       r"(?:\bnot|n.t) yet completed\b|"
                                       r"\b(?:invited?|invitation) (?:you )?to (?:complete|take) (?:an?|the|our) (?:\w+ ){0,2}(?:assessments?|tests?)\b", re.I)


def is_job_alert(email: dict) -> bool:
    """A job alert or recommendation, by its sender or subject: not about an application they made, so not read at all.
    LinkedIn sends both alerts and "your application was sent" from one address, and Leonardo sends its rejections
    from jobalerts.leonardojobs.co.uk, so what the email says about an application comes first."""
    if _SAYS_THEY_APPLIED.search(email["subject"]) or _BODY_SAYS_THEY_APPLIED.search(email.get("text") or ""):
        return False
    # PwC sends its test reminders from a job alerts address
    if _ASKS_THEM_TO_TAKE_A_TEST.search(f"{email['subject']}\n{email.get('text') or ''}"):
        return False
    return bool(_ALERT_SENDER.search(email["sender_address"]) or _ALERT_SUBJECT.search(email["subject"]))


_CLASSIFY_SYSTEM = (
    "You read one email a job seeker received and say what it means for their job applications. You never guess: "
    "you go by what the email plainly says.\n"
    "kind is one of:\n"
    "- received: it confirms their application was submitted or received;\n"
    "- assessment: it asks them to complete a test, coding challenge, online assessment, questionnaire or recorded "
    "video interview;\n"
    "- interview: it invites them to, or arranges, an interview, call or assessment centre with people;\n"
    "- offer: it offers them the job;\n"
    "- rejected: it says they won't be progressed, the role is filled or closed, or they were unsuccessful;\n"
    "- other: it's about one of their applications but none of the above (still under review, a question for them, "
    "or an optional survey about how the employer's hiring went: that isn't a step in the application);\n"
    "- unrelated: anything else, including job alerts, job recommendations, newsletters and marketing.\n"
    "It only counts when it's about an application they actually made. A job they're told fits them, might like or "
    "should apply to is unrelated, even when its title has the word Application in it or it names a company they "
    "applied to. So are invitations to apply, deadline reminders, careers advice, an employer's talent-network "
    "sign-up, and a recruitment agency's first approach about a role they haven't applied for, even one offering an "
    "interview. An employer's own invitation to its interview or test does count, also when a test platform such as "
    "HireVue or TestGorilla sends it: it means they applied. A note that they finished a test counts too: kind other.\n"
    "company is the employer, never the job board that sent the email; leave company or role empty if it doesn't say.\n"
    "application is the number of the application it is about, from the list given, only when the email names "
    "that company (and, when they applied to several roles there, the role); otherwise null.\n"
    "confidence is high only when the email states its meaning outright and names the company; medium or low "
    "otherwise.\n"
    "summary is one short line in plain words, e.g. \"Invites you to a first interview on 21 October\".\n"
    "assessment says where a test stands: requested when the email asks them to take one or reminds them to, completed "
    "when it says they have finished one, missed when it says they didn't finish one in time; otherwise empty.\n"
    "deadline is when a requested test is due, as YYYY-MM-DD, worked out from the Received date if it says something like "
    "within 7 days; empty if it gives no date.\n"
    "minutes is how long it says the test takes in total, the higher figure of a range; null if it doesn't say.\n"
    'Return ONLY JSON: {"kind": str, "application": int | null, "confidence": "high" | "medium" | "low", '
    '"company": str, "role": str, "summary": str, "assessment": "requested" | "completed" | "missed" | "", '
    '"deadline": str, "minutes": int | null}'
)

_FALLBACK = (
    ("rejected", re.compile(r"unfortunately|regret to|not (?:be )?(?:moving|progressing) forward|other candidates|"
                            r"unsuccessful|position has been filled", re.I)),
    ("offer", re.compile(r"pleased to offer|offer letter|job offer", re.I)),
    ("interview", re.compile(r"\binterview\b|schedule a (?:call|chat)|your availability", re.I)),
    ("assessment", re.compile(r"assessment|coding challenge|hackerrank|codility|online test", re.I)),
    ("received", re.compile(r"received your application|thank you for (?:applying|your application)|"
                            r"application (?:has been|was) (?:received|submitted)", re.I)),
)


# "To improve our hiring practices, please complete our anonymous survey": the model reads this right most times, not
# every time, and a wrong read moves the application on by itself. An email that also asks for a test keeps its reading.
_HIRING_WORDS = r"\b(?:hiring|recruit\w*|candidate experience|application experience)\b"
_HIRING_SURVEY = re.compile(rf"\bsurvey\b.{{0,200}}{_HIRING_WORDS}|{_HIRING_WORDS}.{{0,200}}\bsurvey\b", re.I | re.S)
_ASKS_FOR_A_TEST = re.compile(r"assessment|\btests?\b|coding challenge|hackerrank|codility|video interview", re.I)


def _is_hiring_survey(email: dict) -> bool:
    text = f"{email['subject']}\n{email.get('text') or email.get('snippet') or ''}"
    return bool(_HIRING_SURVEY.search(text)) and not _ASKS_FOR_A_TEST.search(text)


_LATEST_DEADLINE_DAYS = 90
_LONGEST_TEST_MINUTES = 600
_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}
_WITHIN = re.compile(r"\b(?:within|have|in the next)\s+(?:the\s+next\s+)?(\d{1,3}|" + "|".join(_NUMBER_WORDS) + r")\s+"
                     r"(?:calendar\s+|working\s+|business\s+)?(days?|hours?)\b", re.I)


def _test_deadline(stated, email: dict) -> str | None:
    """The date the model worked out if it's a sensible one, else what "within 7 days" comes to."""
    received = date.fromisoformat(email["received_at"][:10])
    try:
        due = date.fromisoformat(str(stated or "")[:10])
    except ValueError:
        due = None
    if due and received - timedelta(days=1) <= due <= received + timedelta(days=_LATEST_DEADLINE_DAYS):
        return due.isoformat()
    match = _WITHIN.search(email.get("text") or email.get("snippet") or "")
    if not match:
        return None
    number = _NUMBER_WORDS.get(match.group(1).lower()) or int(match.group(1))
    days = number if match.group(2).lower().startswith("day") else -(-number // 24)
    return (received + timedelta(days=days)).isoformat() if 0 < days <= _LATEST_DEADLINE_DAYS else None


def _test_details(data: dict, email: dict, kind: str) -> dict:
    """{assessment, deadline, minutes}: where a test stands. A request is only ever an email read as an assessment."""
    state = data.get("assessment") if data.get("assessment") in ("requested", "completed", "missed") else ""
    if kind == "assessment" and not state:
        state = "requested"
    if state == "requested" and kind != "assessment":
        state = ""
    if state != "requested":
        return {"assessment": state, "deadline": None, "minutes": None}
    minutes = data.get("minutes")
    minutes = minutes if isinstance(minutes, int) and not isinstance(minutes, bool) and 0 < minutes <= _LONGEST_TEST_MINUTES else None
    return {"assessment": state, "deadline": _test_deadline(data.get("deadline"), email), "minutes": minutes}


def _numbered(applications: list[dict]) -> str:
    return "\n".join(f"{n}. {a['company']} - {a['job_title']} (status: {a['status']})"
                     for n, a in enumerate(applications, 1))


async def read(email: dict, applications: list[dict]) -> dict:
    """{kind, application (dict | None), confidence, company, role, summary} for one email. The model's match is
    kept only when the email names that application's company."""
    user = (f"Their applications:\n{_numbered(applications) or '(none)'}\n\n"
            f"Email from: {email['sender']}\nSubject: {email['subject']}\nReceived: {email['received_at'][:10]}\n\n"
            f"{email['text'] or email['snippet']}")
    data = None
    try:
        data = await agent._llm_json(_CLASSIFY_SYSTEM, user, max_tokens=400, label="email_read")
    except Exception as exc:
        logger.warning("reading an email failed: %s", type(exc).__name__)
    if data is None:
        return _read_without_model(email, applications)
    kind = data.get("kind") if data.get("kind") in KIND_STATUS or data.get("kind") in ("other", "unrelated") else "other"
    if kind == "assessment" and _is_hiring_survey(email):
        kind = "other"
    n = data.get("application")
    app = applications[n - 1] if isinstance(n, int) and 1 <= n <= len(applications) else None
    if app and not names_company(email, app["company"]):
        app = None
    # A board's "your application was sent" is one application: at a recruiter, one for another role is another job.
    if app and kind == "received" and _SENT_BY_BOARD.search(email["subject"]) and str(data.get("role") or "").strip() \
            and _role_words(data["role"]) != _role_words(app["job_title"]):
        app = None
    confidence = data.get("confidence") if data.get("confidence") in ("high", "medium", "low") else "low"
    return {"kind": kind, "application": app, "confidence": confidence,
            "company": str(data.get("company") or (app or {}).get("company") or "")[:200],
            "role": str(data.get("role") or "")[:200], "summary": str(data.get("summary") or "")[:300],
            **_test_details(data, email, kind)}


def _read_without_model(email: dict, applications: list[dict]) -> dict:
    """When the model can't be reached: a keyword reading, never confident enough to change anything by itself."""
    text = f"{email['subject']}\n{email['text']}"
    kind = next((k for k, pattern in _FALLBACK if pattern.search(text)), "other")
    named = [a for a in applications if names_company(email, a["company"])]
    app = named[0] if len({a["company"].lower() for a in named}) == 1 and len(named) == 1 else None
    return {"kind": kind, "application": app, "confidence": "low", "company": (app or {}).get("company", ""),
            "role": "", "summary": email["subject"][:300], "by_model": False, **_test_details({}, email, kind)}


def proposed_change(current: str, kind: str) -> tuple[str | None, bool]:
    """(the status an email of `kind` points to, whether it may be set without asking), or (None, False) when it
    changes nothing. Only a step forward is automatic: never one that goes back, revives a rejected application,
    touches one the user discarded, or overrides an offer."""
    target = KIND_STATUS.get(kind)
    if not target or target == current:
        return None, False
    if current in ("Discarded", "Rejected"):
        return target, False
    if target == "Rejected":
        return target, current != "Offer"
    if current not in _RANK:
        return target, False
    return (target, True) if _RANK[target] > _RANK[current] else (None, False)


# ── Syncing ───────────────────────────────────────────────────────────────────────────────────

def _query(after: int, companies: list[str]) -> str:
    terms = ["from:(" + " OR ".join(ATS_SENDERS) + ")", "subject:(" + " OR ".join(_SUBJECT_TERMS) + ")"]
    terms += ['"' + c.replace('"', "") + '"' for c in companies[:40]]
    return f"after:{after} -in:sent -in:chats -category:promotions -category:social ({' OR '.join(terms)})"


def _first_sync_start() -> int:
    """The first sync reads back this far, whatever is tracked: job mail about applications made elsewhere is
    offered to the user to add to their tracker."""
    return int(time.time()) - _FIRST_SYNC_DAYS * 86400


async def _message_ids(token: str, query: str, limit: int = _MAX_LISTED) -> list[str]:
    """Ids of the messages matching `query`, newest first (Gmail's order)."""
    ids, page = [], None
    while len(ids) < limit:
        params = {"q": query, "maxResults": min(100, limit - len(ids))}
        if page:
            params["pageToken"] = page
        listing = await _get(token, "/messages", params)
        ids += [m["id"] for m in listing.get("messages") or []]
        page = listing.get("nextPageToken")
        if not page:
            break
    return ids


def _confirms(email: dict, reading: dict) -> dict | None:
    """{company, role} when an email plainly confirms an application to a named role at a named employer; else None,
    and what it's about is the user's to say."""
    if reading["kind"] != "received" or reading["confidence"] != "high":
        return None
    company, role = " ".join(reading["company"].split()), " ".join(reading["role"].split())
    if _NO_NAME.match(company) or _NO_NAME.match(role) or _key(company) in _JOB_BOARDS:
        return None
    # The employer as the email names it: "Harnham" for "Harnham - Data & Analytics Recruitment".
    if not (names_company(email, company) or names_company(email, employer_key(company))):
        return None
    return {"company": company, "role": role}


def _add_confirmed(user_id: str, email: dict, named: dict) -> str | None:
    """Track the application a confirmation is for, so its job leaves the feed. None if it couldn't be."""
    job = {"job_id": f"email:{email['gmail_id']}", "title": named["role"], "company": named["company"]}
    app_id = tracker.add_application(user_id, job, {}, "", {}, status="Applied", source="email", at=email["received_at"])
    if app_id:
        tracker.update_status(app_id, "Applied", f"Added from your inbox: {email['subject']}"[:300], user_id=user_id,
                              source="email", at=email["received_at"])
    return app_id


def _apply(user_id: str, email: dict, reading: dict) -> str:
    """Record what an email means, and change the application's status when that is safe. Returns the decision."""
    event = {**{k: email[k] for k in ("gmail_id", "thread_id", "received_at", "sender", "subject")},
             "snippet": email["snippet"][:300], "kind": reading["kind"], "company": reading["company"],
             "role": reading["role"], "summary": reading["summary"], "assessment": reading.get("assessment") or "",
             "deadline": reading.get("deadline"), "minutes": reading.get("minutes")}
    if reading["kind"] == "unrelated":
        # Nothing of an unrelated email is kept but the fact it was read.
        tracker.add_email_event(user_id, {"gmail_id": email["gmail_id"], "received_at": email["received_at"],
                                          "sender": "", "subject": "", "kind": "unrelated", "decision": "ignored"})
        return "ignored"
    app = reading["application"]
    named = _confirms(email, reading) if app is None else None
    if named:
        event.update(named)
        tracked = tracker.same_application(user_id, {"title": named["role"], "company": named["company"]})
        if tracked:     # one they've saved, say: moved on like any other below
            app = tracked.application
        elif search_plan.in_their_field(user_id, named["role"]):    # not a weekend job they don't track here
            app_id = _add_confirmed(user_id, email, named)
            if app_id:
                tracker.add_email_event(user_id, {**event, "application_id": app_id, "proposed": "Applied",
                                                  "decision": "applied"})
                return "applied"
    if app is None:
        tracker.add_email_event(user_id, {**event, "decision": "unmatched", "proposed": KIND_STATUS.get(reading["kind"])})
        return "unmatched"
    current = (tracker.get_application(user_id, app["id"]) or app)["status"]
    target, safe = proposed_change(current, reading["kind"])
    if target is None:
        decision = "noted"
    elif safe and reading["confidence"] == "high":
        tracker.update_status(app["id"], target, user_id=user_id, source="email", at=email["received_at"])
        decision = "applied"
    else:
        decision = "suggested"
    tracker.add_email_event(user_id, {**event, "application_id": app["id"], "proposed": target, "decision": decision,
                                      "status_before": current})
    return decision


_syncing: set[str] = set()
_last: dict[str, dict] = {}


async def sync(user_id: str) -> dict:
    """Read the job emails that arrived since the last sync and act on them. Returns counts by decision."""
    account = tracker.get_gmail_account(user_id)
    if not account:
        raise GmailError("Gmail isn't connected.")
    if account.get("problem"):
        raise GmailError(account["problem"])
    if user_id in _syncing:
        return {"note": "A sync is already running."}
    _syncing.add(user_id)
    counts: dict[str, int] = {}
    try:
        token = await _access_token(user_id)
        applications = tracker.list_applications(user_id)[:_MAX_APPLICATIONS]
        started = int(time.time())
        after = account.get("synced_until") or _first_sync_start()
        companies = list(dict.fromkeys(a["company"] for a in applications if a.get("company")))
        unseen = [i for i in await _message_ids(token, _query(after, companies)) if not tracker.email_seen(user_id, i)]
        # The oldest first, so later news wins; what doesn't fit waits for the next sync, which starts from the
        # same point (the period is marked as read only once nothing in it is left).
        ids = list(reversed(unseen))[:_MAX_MESSAGES]
        emails, fetched = [], 0
        for message_id in ids:
            try:
                emails.append(parse(await _get(token, f"/messages/{message_id}", {"format": "full"})))
            except _SlowDown:
                logger.info("gmail sync: hit the per-user quota after %d messages; the rest wait", fetched)
                break
            except Exception as exc:   # gone since it was listed, say: skip it rather than stop
                logger.warning("gmail sync: couldn't read a message (%s)", type(exc).__name__)
            fetched += 1
            await asyncio.sleep(_FETCH_GAP_S)
        more = len(unseen) > fetched
        for email in sorted(emails, key=lambda e: e["received_at"]):   # oldest first: later news wins
            if is_job_alert(email) or not relevant(email, applications):
                decision = "ignored"
                tracker.add_email_event(user_id, {"gmail_id": email["gmail_id"], "received_at": email["received_at"],
                                                  "sender": "", "subject": "", "kind": "unrelated", "decision": "ignored"})
            else:
                decision = _apply(user_id, email, await read(email, applications))
                applications = tracker.list_applications(user_id)[:_MAX_APPLICATIONS]   # statuses may have moved
            counts[decision] = counts.get(decision, 0) + 1
        tracker.update_gmail_account(user_id, synced_until=after if more else started - _OVERLAP_S,
                                     last_sync_at=datetime.now(timezone.utc).isoformat())
        if more:
            counts["waiting"] = len(unseen) - fetched
        try:   # the jobs LinkedIn's alert emails list, for the feed
            from . import job_alerts
            found = await job_alerts.read(user_id, token)
            if found["added"]:
                counts["alert_jobs"] = found["added"]
        except Exception:
            logger.exception("reading job alert emails failed")
        logger.info("gmail sync: %d messages read, %s", len(emails), counts)
        return {"counts": counts}
    finally:
        _syncing.discard(user_id)
        _last[user_id] = {"finished_at": datetime.now(timezone.utc).isoformat(), "counts": counts}


def start_sync(user_id: str) -> bool:
    if user_id in _syncing:
        return False

    async def go():
        try:
            await sync(user_id)
        except GmailError as exc:
            _last[user_id] = {"finished_at": datetime.now(timezone.utc).isoformat(), "counts": {}, "error": str(exc)}
        except Exception:
            logger.exception("gmail sync failed")
    asyncio.create_task(go())
    return True


def status(user_id: str) -> dict:
    account = tracker.get_gmail_account(user_id)
    return {"configured": configured(), "connected": bool(account), "email": (account or {}).get("email"),
            "problem": (account or {}).get("problem"), "last_sync_at": (account or {}).get("last_sync_at"),
            "syncing": user_id in _syncing, "last": _last.get(user_id), "redirect_uri": redirect_uri(),
            "backfill": backfill_status(user_id)}


# ── Reading older mail ────────────────────────────────────────────────────────────────────────

_backfills: dict[str, dict] = {}


def _past_query(period: str) -> str:
    """Tracked company names aren't searched for here: over months of mail they mostly find mail that isn't about jobs."""
    return _query(int(time.time()) - BACKFILL_DAYS[period] * 86400, [])


async def _unread_past_ids(user_id: str, period: str) -> tuple[int, list[str]]:
    """(how many emails match, the ids of those not read yet, oldest first)."""
    ids = await _message_ids(await _access_token(user_id), _past_query(period), limit=_MAX_BACKFILL)
    return len(ids), [i for i in reversed(ids) if not tracker.email_seen(user_id, i)]


async def backfill_count(user_id: str, period: str) -> dict:
    total, unread = await _unread_past_ids(user_id, period)
    return {"period": period, "total": total, "to_read": len(unread)}


_JOB_BOARDS = ("indeed", "linkedin", "glassdoor", "reed", "totaljobs", "cv-library", "cwjobs", "adzuna", "monster")
_NO_NAME = re.compile(r"^(?:unknown|un?specified.*|not (?:specified|stated|provided|mentioned|named|given).*|n/?a|none|"
                      r"(?:online )?assessment|the (?:company|employer|role|position))?$", re.I)
_NO_ROLE = "Role not stated"


def _with_real_names(email: dict, reading: dict) -> dict:
    """The model sometimes fills a blank with "Unknown", or takes the job board for the employer. A board's own
    confirmation that names only the role is still an application: it goes under a name saying the employer wasn't given."""
    company, role = reading["company"].strip(), reading["role"].strip()
    company = "" if _NO_NAME.match(company) or _key(company) in _JOB_BOARDS else company
    role = "" if _NO_NAME.match(role) else role
    board = next((b for b in _JOB_BOARDS if b in email["sender_address"].split("@")[-1]), None)
    if (not company and role and board and reading["kind"] == "received"
            and re.search(r"\bapplication\b", email["subject"], re.I)):
        return {**reading, "company": f"Employer not named (via {board.title()})", "role": role, "confidence": "high"}
    return {**reading, "company": company, "role": role}


def _shows_an_application(email: dict, reading: dict, companies: set[str]) -> bool:
    """Whether an email about an untracked application is enough to add it unasked. Saying it was received or turned
    down means they applied. An interview, test or offer could be a recruiter's approach, so it also has to come from
    an applicant tracking system, the employer's own address, or a company another of these emails already showed they
    applied to."""
    company = _key(normalise_company_name(reading["company"]))
    if reading["confidence"] != "high" or not company:
        return False
    return (reading["kind"] in ("received", "rejected")
            or (reading["kind"] in KIND_STATUS
                and (from_ats(email) or _from_company(email, reading["company"]) or company in companies)))


def _note_past_email(user_id: str, email: dict, reading: dict, companies: set[str]) -> str:
    """Record an older email without asking anything of the user: it goes into its application's history, moving the
    status only when it's a safe step newer than anything known. Returns the decision."""
    if reading["application"] is None:
        reading = _with_real_names(email, reading)
    event = {**{k: email[k] for k in ("gmail_id", "thread_id", "received_at", "sender", "subject")},
             "snippet": email["snippet"][:300], "kind": reading["kind"], "company": reading["company"],
             "role": reading["role"], "summary": reading["summary"], "assessment": reading.get("assessment") or "",
             "deadline": reading.get("deadline"), "minutes": reading.get("minutes")}
    target_status = KIND_STATUS.get(reading["kind"])
    app = reading["application"]
    if app is None:
        if _shows_an_application(email, reading, companies):
            companies.add(_key(normalise_company_name(reading["company"])))
            tracker.add_email_event(user_id, {**event, "decision": "unmatched", "proposed": target_status})
            return "unmatched"
        tracker.add_email_event(user_id, {**event, "decision": "dismissed", "proposed": target_status})
        return "dismissed"
    current = (tracker.get_application(user_id, app["id"]) or app)["status"]
    target, safe = proposed_change(current, reading["kind"])
    if target and safe and reading["confidence"] == "high" and email["received_at"] > tracker.latest_status_change(user_id, app["id"]):
        tracker.update_status(app["id"], target, user_id=user_id, source="email", at=email["received_at"])
        tracker.add_email_event(user_id, {**event, "application_id": app["id"], "proposed": target, "decision": "applied",
                                          "status_before": current})
        return "applied"
    if target_status and reading["confidence"] == "high":
        tracker.add_past_status(user_id, app["id"], target_status, email["received_at"])
    tracker.add_email_event(user_id, {**event, "application_id": app["id"], "decision": "noted"})
    return "noted"


async def _fetch_past(user_id: str, message_id: str) -> dict:
    for attempt in range(_QUOTA_TRIES):
        try:
            return parse(await _get(await _access_token(user_id), f"/messages/{message_id}", {"format": "full"}))
        except _SlowDown:
            logger.info("gmail backfill: hit the per-user quota; waiting")
            if attempt < _QUOTA_TRIES - 1:
                await asyncio.sleep(_QUOTA_WAIT_S)
    raise GmailError("Gmail kept saying it was too busy. Start it again later: it carries on where it stopped.")


async def _read_past(user_id: str, state: dict) -> None:
    _, ids = await _unread_past_ids(user_id, state["period"])
    state["to_read"] = len(ids)
    companies: set[str] = set()
    to_add: set[str] = set()
    applications = tracker.list_applications(user_id)
    try:
        for message_id in ids:
            if state["stop"]:
                break
            try:
                email = await _fetch_past(user_id, message_id)
            except GmailError:
                raise
            except Exception as exc:   # gone since it was listed, say: skip it rather than stop
                logger.warning("gmail backfill: couldn't read a message (%s)", type(exc).__name__)
                state["read"] += 1
                continue
            await asyncio.sleep(_FETCH_GAP_S)
            named = [a for a in applications if names_company(email, a["company"])]
            if is_job_alert(email) or not relevant(email, named):
                decision = "ignored"
                tracker.add_email_event(user_id, {"gmail_id": email["gmail_id"], "received_at": email["received_at"],
                                                  "sender": "", "subject": "", "kind": "unrelated", "decision": "ignored"})
            else:
                reading = await read(email, named)
                if not reading.get("by_model", True):
                    # Left unread rather than recorded as read on a keyword guess, so the next run gets it.
                    raise GmailError("The model couldn't be reached. Start it again later: it carries on where it stopped.")
                if reading["kind"] == "unrelated":
                    decision = _apply(user_id, email, reading)
                else:
                    decision = _note_past_email(user_id, email, reading, companies)
                if decision == "applied":
                    applications = tracker.list_applications(user_id)
                if decision == "unmatched":
                    to_add.add(email["gmail_id"])
            state["read"] += 1
            state["counts"][decision] = state["counts"].get(decision, 0) + 1
    finally:
        # Also when stopped part way: what it has found so far goes into the tracker, in one go so that each
        # application's emails become its history.
        if to_add:
            state["added"] = track_all(user_id, only=to_add)


def start_backfill(user_id: str, period: str) -> bool:
    if (_backfills.get(user_id) or {}).get("running"):
        return False
    state = {"period": period, "running": True, "stop": False, "to_read": None, "read": 0, "counts": {}, "added": None,
             "error": None, "finished_at": None}
    _backfills[user_id] = state

    async def go():
        try:
            await _read_past(user_id, state)
        except GmailError as exc:
            state["error"] = str(exc)
        except Exception:
            logger.exception("gmail backfill failed")
            state["error"] = "Reading older mail failed. Start it again: it carries on where it stopped."
        finally:
            state["running"] = False
            state["finished_at"] = datetime.now(timezone.utc).isoformat()
    state["task"] = asyncio.create_task(go())
    return True


def stop_backfill(user_id: str) -> bool:
    state = _backfills.get(user_id)
    if not state or not state["running"]:
        return False
    state["stop"] = True
    return True


def backfill_status(user_id: str) -> dict | None:
    state = _backfills.get(user_id)
    return {k: v for k, v in state.items() if k != "task"} if state else None


# ── What the user does with an email ──────────────────────────────────────────────────────────

def confirm(user_id: str, event_id: str, application_id: str | None = None) -> dict:
    """Make the change an email points to (on `application_id` when the user links an unmatched one)."""
    event = tracker.get_email_event(user_id, event_id)
    if not event:
        raise LookupError("No such email")
    if event["decision"] not in ("suggested", "unmatched", "noted", "dismissed"):
        raise GmailError("That email has already been dealt with.")
    app = tracker.get_application(user_id, application_id or event["application_id"] or "")
    if not app:
        raise GmailError("Choose which application this email is about.")
    target = KIND_STATUS.get(event["kind"])
    if target and target != app["status"]:
        tracker.update_status(app["id"], target, user_id=user_id, source="email", at=event["received_at"])
    tracker.update_email_event(user_id, event_id, decision="confirmed", application_id=app["id"],
                               proposed=target, status_before=app["status"])
    return tracker.get_email_event(user_id, event_id)


def track(user_id: str, event_id: str, company: str, role: str) -> dict:
    """Add the application an unmatched email is about to the tracker (as `company` / `role`, which the user can
    correct), at the status the email points to, and link the email to it."""
    event = tracker.get_email_event(user_id, event_id)
    if not event:
        raise LookupError("No such email")
    if event["decision"] not in ("unmatched", "dismissed"):
        raise GmailError("That email is already linked to an application.")
    company, role = " ".join(str(company or "").split())[:200], " ".join(str(role or "").split())[:200]
    if not company or not role:
        raise GmailError("Give the company and the role.")
    status = KIND_STATUS.get(event["kind"]) or "Applied"
    job = {"job_id": f"email:{event['gmail_id']}", "title": role, "company": company}
    app_id = (tracker.add_application(user_id, job, {}, "", {}, status="Applied", source="email", at=event["received_at"])
              or tracker.find_application_id(user_id, company, role))
    tracker.update_status(app_id, status, f"Added from your inbox: {event['subject']}"[:300], user_id=user_id,
                          source="email", at=event["received_at"])
    tracker.update_email_event(user_id, event_id, decision="confirmed", application_id=app_id, proposed=status,
                               status_before=None)
    return tracker.get_email_event(user_id, event_id)


def _key(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(text or "").lower()))


_SENT_BY_BOARD = re.compile(r"your application was sent to", re.I)
_ROLE_NOISE = frozenset({"graduate", "junior", "senior", "entry", "level", "the", "and", "of", "for", "a", "in", "at", "to",
                         "uk", "role", "position", "programme", "program", "scheme", "opportunity"})
_SAME_APPLICATION_DAYS = 120    # a follow-up further from the application than this is about another one
_APPLIED_AGAIN_DAYS = 14        # a confirmation sooner than this after a later step is the same application's


def _role_words(role: str) -> set[str]:
    """What tells one role at a company from another; a bare number is a requisition or a year."""
    return {w for w in _key(role).split() if w not in _ROLE_NOISE and not w.isdigit()}


def _days_apart(earlier: str, later: str) -> int:
    return (date.fromisoformat(later[:10]) - date.fromisoformat(earlier[:10])).days


def _application_for(email: dict, company_groups: list[list[dict]]) -> list[dict] | None:
    """The application a follow-up email naming its role differently belongs to: "Full Stack Engineer - Intern" and
    "Full Stack Developer Intern" at one company a fortnight apart. Its email thread settles it, or else the one
    application whose role shares its words: with several it could be any, so it isn't guessed. Two confirmations are
    two applications, however alike their roles."""
    def could_be(group: list[dict]) -> bool:
        return (_days_apart(group[-1]["received_at"], email["received_at"]) <= _SAME_APPLICATION_DAYS
                and not (email["kind"] == "received" and any(e["kind"] == "received" for e in group)))

    possible = [g for g in company_groups if could_be(g)]
    in_thread = [g for g in possible if email.get("thread_id") and any(e.get("thread_id") == email["thread_id"] for e in g)]
    if len(in_thread) == 1:
        return in_thread[0]
    words = _role_words(email["role"])
    alike = [g for g in possible if any(words & _role_words(e["role"]) for e in g)]
    return alike[0] if len(alike) == 1 else None


def _steps_shown(events: list[dict]) -> list[tuple[str, str]]:
    """(status, when) for each step a run of emails shows, oldest first. A confirmation arriving just after a test or a
    rejection doesn't undo it; one well after it means they applied again."""
    steps: list[tuple[str, str]] = []
    for e in events:
        status = KIND_STATUS.get(e["kind"])
        if not status or (steps and steps[-1][0] == status):
            continue
        if status == "Applied" and steps and _days_apart(steps[-1][1], e["received_at"]) < _APPLIED_AGAIN_DAYS:
            continue
        steps.append((status, e["received_at"]))
    return steps


def _catch_up(user_id: str, app_id: str, events: list[dict]) -> None:
    """Emails linked to an application already tracked move it by the usual rules: forward when they're news, otherwise
    only into its history."""
    for e in events:
        status = KIND_STATUS.get(e["kind"])
        if not status:
            continue
        target, safe = proposed_change(tracker.get_application(user_id, app_id)["status"], e["kind"])
        if target and safe and e["received_at"] > tracker.latest_status_change(user_id, app_id):
            tracker.update_status(app_id, target, user_id=user_id, source="email", at=e["received_at"])
        else:
            tracker.add_past_status(user_id, app_id, status, e["received_at"])


def track_all(user_id: str, only: set[str] | None = None) -> dict:
    """Add every application the unmatched emails are about (or just the emails in `only`, by Gmail id): one per
    company and role, at the status its emails show, with all its emails linked. An email naming no role takes the
    company's one role from its other emails; when there's none (or several), it is left for the user."""
    unmatched = [e for e in tracker.list_email_events(user_id, limit=_MAX_BACKFILL + 1000)
                 if e["decision"] == "unmatched" and (only is None or e["gmail_id"] in only)]
    unmatched.sort(key=lambda e: e["received_at"])
    roles: dict[str, set[str]] = {}
    for e in unmatched:
        if e["role"].strip():
            roles.setdefault(_key(normalise_company_name(e["company"])), set()).add(e["role"].strip())
    groups: dict[tuple[str, str], list[dict]] = {}
    skipped = 0
    for e in unmatched:
        company = " ".join(e["company"].split())
        company_key = _key(normalise_company_name(company))
        role = e["role"].strip() or (next(iter(roles[company_key])) if len(roles.get(company_key, ())) == 1 else "")
        if not role and only is not None and company_key not in roles:
            role = _NO_ROLE     # a run adds what it shows was applied to; asking about each is what it's there to avoid
        if not company_key or not role:
            skipped += 1
            continue
        email = {**e, "company": company, "role": role}
        same_role = groups.get((company_key, _key(role)))
        at_company = [g for (known, _), g in groups.items() if known == company_key]
        group = same_role if same_role is not None else _application_for(email, at_company)
        if group is None:
            group = groups.setdefault((company_key, _key(role)), [])
        group.append(email)
    added = linked = 0
    for events in groups.values():
        newest = events[-1]
        # Its role as the confirmation gave it, when there is one: follow-ups tend to shorten it.
        role = next((e["role"] for e in events if e["kind"] == "received"), newest["role"])
        job = {"job_id": f"email:{newest['gmail_id']}", "title": role, "company": newest["company"]}
        app_id = tracker.add_application(user_id, job, {}, "", {}, status="Applied", source="email",
                                         at=events[0]["received_at"])
        if app_id:
            added += 1
            for status, at in _steps_shown(events):     # so its history is the path it took
                tracker.update_status(app_id, status, user_id=user_id, source="email", at=at)
            tracker.update_status(app_id, tracker.get_application(user_id, app_id)["status"],
                                  f"Added from your inbox: {newest['subject']}"[:300], user_id=user_id, source="email",
                                  at=newest["received_at"])
        else:   # already tracked under that company and role: link to it
            app_id = tracker.find_application_id(user_id, newest["company"], role)
            linked += 1
            if app_id:
                _catch_up(user_id, app_id, events)
        for e in events:
            tracker.update_email_event(user_id, e["id"], decision="confirmed", application_id=app_id,
                                       proposed=KIND_STATUS.get(e["kind"]), status_before=None)
    return {"added": added, "linked": linked, "emails": sum(len(g) for g in groups.values()), "left": skipped}


def dismiss(user_id: str, event_id: str) -> None:
    event = tracker.get_email_event(user_id, event_id)
    if not event:
        raise LookupError("No such email")
    if event["decision"] not in ("suggested", "unmatched", "noted"):
        raise GmailError("That email has already been dealt with.")
    tracker.update_email_event(user_id, event_id, decision="dismissed")


def undo(user_id: str, event_id: str) -> dict:
    """Put the application back to where it was before this email changed it. One the email added is taken out again,
    and the email waits for the user to say what it's about."""
    event = tracker.get_email_event(user_id, event_id)
    if not event:
        raise LookupError("No such email")
    if event["decision"] == "applied" and event["application_id"] and not event["status_before"]:
        if not tracker.remove_email_application(user_id, event["application_id"], event["gmail_id"]):
            raise GmailError("That application has changed since it was added: change it on the board instead.")
        tracker.update_email_event(user_id, event_id, decision="unmatched", application_id=None)
        return tracker.get_email_event(user_id, event_id)
    if event["decision"] not in ("applied", "confirmed") or not event["application_id"] or not event["status_before"]:
        raise GmailError("There's nothing to undo for that email.")
    app = tracker.get_application(user_id, event["application_id"])
    if not app:
        raise GmailError("That application no longer exists.")
    if event["proposed"] and app["status"] != event["proposed"]:
        raise GmailError(f"It has moved on since (it's now {app['status']}): change it on the board instead.")
    tracker.update_status(app["id"], event["status_before"], user_id=user_id, source="undo")
    tracker.update_email_event(user_id, event_id, decision="undone")
    return tracker.get_email_event(user_id, event_id)


async def keep_syncing() -> None:
    """Sync every connected account every 30 minutes."""
    while True:
        await asyncio.sleep(_EVERY_S)
        if not configured():
            continue
        for user_id in tracker.gmail_users():
            try:
                await sync(user_id)
            except GmailError as exc:
                logger.info("gmail sync skipped: %s", exc)
            except Exception:
                logger.exception("gmail sync failed")
