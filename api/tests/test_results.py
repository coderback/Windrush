"""Results the user is still waiting for after an interview or test: when to ask, once, and what to say."""
import sqlite3
from datetime import date, timedelta

import pytest

from app import results, tracker

TODAY = date(2026, 12, 25)      # a Friday
_counter = iter(range(10_000))


def _day(days_ago: int) -> str:
    return (TODAY - timedelta(days=days_ago)).isoformat()


def _mail(uid, app_id, kind, days_ago, sender="Dana Reed <dana.reed@example.com>", state="", decision="noted"):
    gmail_id = f"m{next(_counter)}"
    tracker.add_email_event(uid, {
        "gmail_id": gmail_id, "received_at": f"{_day(days_ago)}T10:00:00+00:00", "sender": sender, "subject": "s", "kind": kind,
        "company": "Optiver", "role": "Graduate Engineer", "summary": "", "application_id": app_id, "assessment": state,
        "deadline": None, "minutes": None, "decision": decision})
    return gmail_id


def _app(uid, status="Interview", company="Optiver"):
    return tracker.add_application(uid, {"job_id": company, "title": "Graduate Engineer", "company": company}, {}, "", {}, status=status)


def _see(uid, today=TODAY):
    return results.overview(uid, today)


def _keep(uid, app_id, stage, **fields):
    """A note as it would have been saved on a given day."""
    tracker.set_result_dates(uid, app_id, stage, None, None)
    with sqlite3.connect(tracker._DB_PATH) as con:
        con.execute(f"UPDATE result_notes SET {', '.join(f'{k}=?' for k in fields)} WHERE user_id=? AND application_id=? AND stage=?",
                    (*fields.values(), uid, app_id, stage))


# ── When it's overdue ─────────────────────────────────────────────────────────

def test_an_interview_is_overdue_ten_working_days_after_the_last_word(db, user):
    app = _app(user)
    _mail(user, app, "interview", 14)
    assert [r["key"] for r in _see(user)["overdue"]] == [app]
    day_before = _see(user, TODAY - timedelta(days=1))
    assert not day_before["overdue"] and day_before["waiting"][0]["remind_on"] == TODAY.isoformat()


def test_a_later_email_that_isnt_an_answer_restarts_the_wait(db, user):
    app = _app(user)
    _mail(user, app, "interview", 20)
    _mail(user, app, "other", 3)
    assert not _see(user)["overdue"] and len(_see(user)["waiting"]) == 1


def test_the_day_they_said_beats_the_usual_wait(db, user):
    app = _app(user)
    _mail(user, app, "interview", 14)
    _keep(user, app, "interview", happened_on=_day(10), expected_on="2026-12-22", dates_at=_day(9))
    row, = _see(user)["waiting"]
    assert row["remind_on"] == "2026-12-29"         # five working days on, over a weekend
    assert _see(user, date(2026, 12, 29))["overdue"]


def test_a_finished_test_is_given_four_weeks(db, user):
    app = _app(user, status="Applied")
    _mail(user, app, "assessment", 40, state="requested")
    _mail(user, app, "assessment", 28, state="completed")
    row, = _see(user)["overdue"]
    assert row["stage"] == "test" and "I completed the assessment for the Graduate Engineer position on 27 November." in row["message"]
    assert not _see(user, TODAY - timedelta(days=1))["overdue"]


def test_a_test_not_done_yet_and_a_plain_application_never_show(db, user):
    _mail(user, _app(user, status="Applied"), "assessment", 40, state="requested")
    quiet = _app(user, status="Applied", company="Quiet")
    _mail(user, quiet, "received", 50)
    assert _see(user) == {"overdue": [], "waiting": [], "record": {"sent": 0, "answered": 0}}


@pytest.mark.parametrize("status", ["Rejected", "Offer", "Discarded"])
def test_an_answered_application_isnt_waited_on(db, user, status):
    _mail(user, _app(user, status=status), "interview", 30)
    assert not _see(user)["overdue"]


def test_an_answer_not_yet_put_on_the_application_counts_too(db, user):
    app = _app(user)
    _mail(user, app, "interview", 30)
    _mail(user, app, "rejected", 5, decision="suggested")
    assert not _see(user)["overdue"]


def test_one_long_past_saving_is_left_alone(db, user):
    _mail(user, _app(user), "interview", 200)
    assert _see(user)["overdue"] == _see(user)["waiting"] == []


def test_an_interview_moved_there_by_hand_counts_from_that_day(db, user):
    app = _app(user, status="Applied")
    tracker.update_status(app, "Interview", user_id=user)
    row, = results.overview(user)["waiting"]
    assert row["stage"] == "interview" and row["contact"] is None


# ── One reminder ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("state", ["sent", "skipped"])
def test_sent_or_not_wanted_it_isnt_brought_up_again(db, user, state):
    app = _app(user)
    _mail(user, app, "interview", 14)
    results.mark(user, app, "interview", state)
    assert not _see(user)["overdue"] and not _see(user, TODAY + timedelta(days=30))["overdue"]
    results.mark(user, app, "interview", "open")
    assert _see(user)["overdue"] and _see(user)["record"]["sent"] == 0


def test_later_puts_it_off_a_week(db, user):
    app = _app(user)
    _mail(user, app, "interview", 14)
    _keep(user, app, "interview", state="later", state_at=f"{TODAY.isoformat()}T09:00:00+00:00")
    assert not _see(user)["overdue"]
    assert _see(user, TODAY + timedelta(days=7))["overdue"]


def test_a_second_interview_starts_afresh(db, user):
    app = _app(user)
    _mail(user, app, "interview", 50)
    _keep(user, app, "interview", happened_on=_day(48), expected_on=_day(40), dates_at=_day(47), state="sent", state_at=_day(30),
          sent_at=_day(30))
    assert not _see(user)["overdue"]
    _mail(user, app, "interview", 15)
    row, = _see(user)["overdue"]
    assert (row["happened_on"], row["expected_on"]) == (None, None)
    assert _see(user)["record"] == {"sent": 1, "answered": 1}


def test_merged_applications_keep_the_note(db, user):
    keep, drop = _app(user), _app(user, company="Beta")
    _mail(user, drop, "interview", 14)
    results.mark(user, drop, "interview", "skipped")
    with sqlite3.connect(tracker._DB_PATH) as con:      # tracked twice, as an email can do before the job is known
        con.execute("UPDATE applications SET company='Optiver Europe' WHERE id=?", (drop,))
    tracker.merge_applications(user, keep, [drop])
    assert (keep, "interview") in tracker.result_notes(user) and not _see(user)["overdue"]


# ── What to send, and to whom ─────────────────────────────────────────────────

def test_the_message_names_the_person_and_the_dates(db, user):
    app = _app(user)
    _mail(user, app, "interview", 30)
    _keep(user, app, "interview", happened_on="2026-12-01", expected_on="2026-12-08", dates_at="2026-12-02")
    row, = _see(user)["overdue"]
    assert row["message"].startswith("Hello Dana,\n\nThank you again for the interview on 1 December for the Graduate Engineer position. "
                                     "You said I might hear by 8 December. Is there any update, or anything else you need from me?")
    assert row["contact"]["email"] == "dana.reed@example.com"


def test_an_interview_date_is_never_guessed_from_the_email(db, user):
    _mail(user, _app(user), "interview", 20)
    assert "Thank you again for the interview for the Graduate Engineer position." in _see(user)["overdue"][0]["message"]


@pytest.mark.parametrize("sender, email, hello", [
    ("no-reply@example.com", None, "Hello,"),
    ("Optiver <notifications@example.com>", None, "Hello,"),
    ("Optiver Recruitment Team <recruitment@example.com>", "recruitment@example.com", "Hello,"),
    ("hr@example.com", "hr@example.com", "Hello,"),
])
def test_only_addresses_that_take_replies_are_offered(db, user, sender, email, hello):
    _mail(user, _app(user), "interview", 20, sender=sender)
    row, = _see(user)["overdue"]
    assert (row["contact"] or {}).get("email") == email and row["message"].startswith(hello + "\n")


# ── Over the API ──────────────────────────────────────────────────────────────

def test_the_api_saves_dates_and_marks_and_refuses_nonsense(db, user, client_for, make_user):
    app = _app(user)
    today = date.today()
    tracker.add_email_event(user, {
        "gmail_id": "api", "received_at": f"{(today - timedelta(days=20)).isoformat()}T10:00:00+00:00", "sender": "a@example.com",
        "subject": "s", "kind": "interview", "company": "Optiver", "role": "", "summary": "", "application_id": app, "assessment": "",
        "deadline": None, "minutes": None, "decision": "noted"})
    client, at = client_for(user), {"key": app, "stage": "interview"}
    assert len(client.get("/results").json()["overdue"]) == 1
    soon = (today + timedelta(days=5)).isoformat()
    body = client.post("/results/dates", json={**at, "happened_on": today.isoformat(), "expected_on": soon}).json()
    assert body["waiting"][0]["expected_on"] == soon
    assert client.post("/results/dates", json={**at, "happened_on": soon, "expected_on": today.isoformat()}).status_code == 400
    assert client.post("/results/dates", json={**at, "happened_on": "next week"}).status_code == 400
    assert client.post("/results/mark", json={**at, "state": "maybe"}).status_code == 400
    assert client.post("/results/mark", json={**at, "stage": "test", "state": "sent"}).status_code == 404
    assert client.post("/results/mark", json={**at, "state": "sent"}).json()["record"] == {"sent": 1, "answered": 0}
    assert client_for(make_user("other@example.com")).post("/results/mark", json={**at, "state": "sent"}).status_code == 404
