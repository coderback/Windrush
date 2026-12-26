"""Interviews and tests whose result the user is still waiting for, and when it's late enough to ask about.

One reminder for each: counted from the day the employer said they'd answer, when the user has noted one, or else from
the interview or test. Windrush can't send mail, so it gives a short message to copy and the person to send it to, when
one has written. An application nobody has answered isn't here: there's nobody to ask, and no sign that asking helps.
"""
import re
from datetime import date, timedelta
from email.utils import parseaddr

from . import assessments, tracker

STAGES = ("interview", "test")
STATES = ("sent", "skipped", "later", "open")
_GRACE_WORKDAYS = 5             # past the day they gave
_INTERVIEW_WORKDAYS = 10        # when they gave none
_TEST_DAYS = 28
_LATER_DAYS = 7
_STILL_SHOWN_DAYS = 60          # overdue for longer than this, a reminder has nothing left to rescue
_WAITING_FOR = {"Applied", "Responded", "Interview"}
_NO_REPLIES = re.compile(r"no[-_.]?reply|do[-_.]?not[-_.]?reply|notif|mailer|automated|bounce", re.I)
_NOT_A_PERSON = re.compile(r"\b(recruit\w*|talent|team|careers?|hiring|hr|people|support|admin|graduates?|jobs?|ltd|limited|"
                           r"plc|group|services|info)\b|\d", re.I)


def _day(value: str) -> date:
    return date.fromisoformat(value[:10])


def _workdays_after(day: date, n: int) -> date:
    while n:
        day += timedelta(days=1)
        n -= day.weekday() < 5
    return day


def _said(day: date) -> str:
    return f"{day.day} {day:%B}"


def _contact(events: list[dict], own: set[str]) -> dict | None:
    """The last person to write about the application from an address that takes replies."""
    for event in reversed(events):
        name, address = parseaddr(event["sender"] or "")
        if "@" in address and address.lower() not in own and not _NO_REPLIES.search(address):
            return {"name": name or address, "email": address, "gmail_id": event["gmail_id"]}
    return None


def _message(stage: str, role: str, on: date | None, expected: date | None, contact: dict | None, me: str) -> str:
    name = (contact or {}).get("name") or ""
    first = name.split()[0] if len(name.split()) > 1 and "@" not in name and not _NOT_A_PERSON.search(name) else ""
    job = f"the {role} position" if role else "your position"
    when = f" on {_said(on)}" if on else ""
    did = (f"Thank you again for the interview{when} for {job}." if stage == "interview"
           else f"I completed the assessment for {job}{when}.")
    said = f" You said I might hear by {_said(expected)}." if expected else ""
    return "\n\n".join([f"Hello {first}," if first else "Hello,",
                        f"{did}{said} Is there any update, or anything else you need from me?",
                        f"Kind regards,\n{me}".strip()])


def _waits(user_id: str) -> list[dict]:
    """Every interview or finished test with no answer yet: {key, stage, app, events, moment}, where moment is the day it
    was last arranged or was finished."""
    by_app: dict[str, list[dict]] = {}
    for event in tracker.application_emails(user_id):
        by_app.setdefault(event["application_id"], []).append(event)
    groups = assessments._groups(user_id)
    marks = tracker.assessment_marks(user_id)
    out = []
    for app in tracker.applications_waiting(user_id, _WAITING_FOR):
        events = by_app.get(app["id"], [])
        arranged = [_day(e["received_at"]) for e in events if e["kind"] == "interview"]
        if app["status"] == "Interview" and not arranged and app["interview_at"]:     # they moved it there by hand
            arranged = [_day(app["interview_at"])]
        key = f"app:{app['id']}"
        group = groups.get(key) or {}
        finished = list(group.get("finished") or [])
        if (mark := marks.get(key)) and mark["state"] == "done":
            finished.append(_day(mark["marked_at"]))
        asked = [_day(e["received_at"]) for e in group.get("requests") or []]
        again = timedelta(days=assessments._NEW_TEST_AFTER_DAYS)
        # The later stage is the one they're waiting on, and a test asked for since isn't finished
        if arranged and (not finished or max(arranged) >= max(finished)):
            stage, moment = "interview", max(arranged)
        elif finished and not any(day > max(finished) + again for day in asked):
            stage, moment = "test", max(finished)
        else:
            continue
        if any(e["kind"] in ("rejected", "offer") and _day(e["received_at"]) >= moment for e in events):
            continue
        out.append({"key": app["id"], "stage": stage, "app": app, "events": events, "moment": moment})
    return out


def _row(wait: dict, note: dict | None, me: str, own: set[str], today: date) -> dict:
    note, moment, stage = note or {}, wait["moment"], wait["stage"]

    def noted(field: str) -> date | None:
        """A date they noted, unless it was for an earlier interview than the one now arranged."""
        value = note.get(field)
        return _day(value) if value and max(value[:10], note["dates_at"][:10]) >= moment.isoformat() else None

    on, expected = noted("happened_on"), noted("expected_on")
    heard = max([_day(e["received_at"]) for e in wait["events"] if e["kind"] != "received"] + [moment, on or moment])
    if expected and expected >= heard:
        due = _workdays_after(expected, _GRACE_WORKDAYS)
    else:       # nothing said, or they've written since the day they gave
        due = _workdays_after(heard, _INTERVIEW_WORKDAYS) if stage == "interview" else heard + timedelta(days=_TEST_DAYS)
    state = note.get("state") if note.get("state") and note["state_at"][:10] >= moment.isoformat() else None
    if state == "later":
        due, state = max(due, _day(note["state_at"]) + timedelta(days=_LATER_DAYS)), None
    contact, app = _contact(wait["events"], own), wait["app"]
    return {
        "key": wait["key"], "stage": stage, "company": app["company"], "role": app["job_title"], "state": state,
        "since": moment.isoformat(), "happened_on": on and on.isoformat(), "expected_on": expected and expected.isoformat(),
        "remind_on": due.isoformat(), "days_over": (today - due).days, "contact": contact, "job_url": app["job_url"] or "",
        "message": _message(stage, app["job_title"], on or (moment if stage == "test" else None), expected, contact, me),
    }


def _record(user_id: str, notes: dict) -> dict:
    """Of the messages sent, how many were answered: whether this is worth keeping."""
    sent = {key: note["sent_at"] for (key, _), note in notes.items() if note.get("sent_at")}
    answered = {e["application_id"] for e in tracker.application_emails(user_id)
                if e["application_id"] in sent and e["kind"] != "received" and e["received_at"] > sent[e["application_id"]]}
    return {"sent": len(sent), "answered": len(answered)}


def overview(user_id: str, today: date | None = None) -> dict:
    """{overdue, waiting, record}: results late enough to ask about, longest first, and those still in good time."""
    today = today or date.today()
    core = (tracker.get_user_persona(user_id) or {}).get("core_info") or {}
    me = f"{core.get('first_name') or ''} {core.get('last_name') or ''}".strip()
    own = {str(a).lower() for a in (core.get("email"), (tracker.get_gmail_account(user_id) or {}).get("email")) if a}
    notes = tracker.result_notes(user_id)
    rows = [_row(w, notes.get((w["key"], w["stage"])), me, own, today) for w in _waits(user_id)]
    rows = [r for r in rows if not r["state"] and r["days_over"] <= _STILL_SHOWN_DAYS]
    rows.sort(key=lambda r: r["remind_on"])
    return {"overdue": [r for r in rows if r["days_over"] >= 0], "waiting": [r for r in rows if r["days_over"] < 0],
            "record": _record(user_id, notes)}


def _known(user_id: str, key: str, stage: str) -> None:
    if not any(w["key"] == key and w["stage"] == stage for w in _waits(user_id)):
        raise LookupError(key)


def mark(user_id: str, key: str, stage: str, state: str) -> dict:
    """'sent', 'skipped' (don't remind me), 'later' (in a week), or 'open' to take that back."""
    if state not in STATES:
        raise ValueError(f"state must be one of {', '.join(STATES)}")
    _known(user_id, key, stage)
    tracker.set_result_state(user_id, key, stage, None if state == "open" else state)
    return overview(user_id)


def set_dates(user_id: str, key: str, stage: str, happened_on: str | None, expected_on: str | None) -> dict:
    """Note when the interview or test was and the day they said they'd answer by; None clears one."""
    days = []
    for value in (happened_on, expected_on):
        try:
            days.append(date.fromisoformat(value).isoformat() if value else None)
        except (TypeError, ValueError):
            raise ValueError("Dates must look like 2027-01-31")
    if all(days) and days[1] < days[0]:
        raise ValueError(f"The answer can't be due before the {stage}")
    _known(user_id, key, stage)
    tracker.set_result_dates(user_id, key, stage, *days)
    return overview(user_id)
