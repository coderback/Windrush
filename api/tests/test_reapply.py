"""When the user can apply again to an employer that turned them down."""
import sqlite3
from datetime import date

import pytest

from app import reapply, tracker

TODAY = date(2026, 12, 25)


def _rejected(uid, company, on, applied=None):
    app = tracker.add_application(uid, {"job_id": company + on, "title": f"Engineer {on}", "company": company}, {}, "", {}, status="Rejected")
    with sqlite3.connect(tracker._DB_PATH) as con:
        con.execute("UPDATE applications SET date_applied=? WHERE id=?", (applied or on, app))
        con.execute("DELETE FROM status_history WHERE application_id=?", (app,))
        con.execute("INSERT INTO status_history (id, user_id, application_id, status, source, changed_at) VALUES (?,?,?,?,?,?)",
                    (app, uid, app, "Rejected", "email", f"{on}T09:00:00+00:00"))
    return app


@pytest.mark.parametrize("company, applied, on, day", [
    ("Optiver", "2026-08-01", "2026-09-22", "2027-05-22"),
    ("Jane Street", "2026-08-01", "2026-09-22", "2027-09-22"),
    ("Arcadis", "2026-08-01", "2026-08-31", "2027-02-28"),              # no 31 February
    ("Capgemini Group", "2025-06-01", "2025-08-03", "2025-09-01"),
    ("Deloitte", "2026-08-20", "2026-10-10", "2026-09-01"),             # counted from the application, not the answer
    ("Deloitte", "2026-10-01", "2026-12-10", "2027-09-01"),
])
def test_an_employers_published_rule_gives_the_date(db, user, company, applied, on, day):
    _rejected(user, company, on, applied)
    found = reapply.at(user, company, TODAY)
    assert (found["date"], found["from"], found["early"]) == (day, "employer", day > TODAY.isoformat())
    assert found["url"].startswith("https://") and found["rule"]["says"]


def test_the_latest_rejection_counts(db, user):
    _rejected(user, "Optiver", "2025-01-10")
    _rejected(user, "Optiver Europe", "2026-09-22")
    assert reapply.at(user, "Optiver", TODAY)["rejected_on"] == "2026-09-22"


def test_an_employer_with_no_known_rule_has_no_date_and_no_warning(db, user):
    _rejected(user, "Acme Robotics", "2026-12-01")
    found = reapply.at(user, "Acme Robotics", TODAY)
    assert (found["date"], found["from"], found["early"]) == (None, None, False)


def test_an_employer_that_hasnt_turned_them_down_has_nothing(db, user):
    tracker.add_application(user, {"title": "Engineer", "company": "Optiver"}, {}, "", {}, status="Applied")
    assert reapply.at(user, "Optiver", TODAY) is None and reapply.at(user, "", TODAY) is None


def test_their_own_date_wins_until_removed_or_turned_down_again(db, user):
    _rejected(user, "Optiver", "2026-09-22")
    found = reapply.save(user, "Optiver", "2030-01-31", "https://example.com/rule")
    assert (found["date"], found["from"], found["url"]) == ("2030-01-31", "you", "https://example.com/rule")
    assert "That's the date you saved." in reapply.warning(found) and "31 January 2030" in reapply.warning(found)
    _rejected(user, "Optiver", "2099-01-01")
    assert reapply.at(user, "Optiver", TODAY)["from"] == "employer"
    assert reapply.save(user, "Optiver", None)["from"] == "employer" and tracker.reapply_dates(user) == {}


def test_the_api_saves_a_date_and_refuses_nonsense(db, user, client_for, make_user):
    _rejected(user, "Acme Robotics", "2026-12-01")
    client, at = client_for(user), {"company": "Acme Robotics"}
    assert client.get("/reapply", params=at).json()["found"]["date"] is None
    assert client.post("/reapply", json={**at, "date": "2099-06-01"}).json()["found"]["early"] is True
    assert client.post("/reapply", json={**at, "date": "June"}).status_code == 400
    assert client.post("/reapply", json={**at, "date": "2099-06-01", "url": "javascript:alert(1)"}).status_code == 400
    assert client.post("/reapply", json={"company": "Nobody", "date": "2099-06-01"}).status_code == 404
    assert client_for(make_user("other@example.com")).get("/reapply", params=at).json() == {"found": None}
