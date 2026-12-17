"""Jobs from LinkedIn's job alert and saved-job emails."""
import asyncio
import base64
from datetime import datetime, timedelta, timezone

import pytest

from app import gmail, job_alerts, jobs_db, search_plan, tracker
from app.job_searcher import skip_pattern

ALERT = """Hi Sam,
Acme Robotics is hiring for a Software Engineer role. This is based on your alert for "software engineer".

Manage alerts: https://www.linkedin.com/comm/jobs/alerts?lipi=abc
Software Engineer
Acme Robotics
London

This company is actively hiring
View job: https://www.linkedin.com/comm/jobs/view/4000000001/?trackingId=x

---------------------------------------------------------
Senior Software Engineer
Beta Systems
London Area, United Kingdom
Apply with resume & profile
View job: https://www.linkedin.com/comm/jobs/view/4000000002/?trackingId=y

---------------------------------------------------------
Graduate Developer
Gamma Labs
Manchester, England, United Kingdom
3 school alumni
View job: https://www.linkedin.com/comm/jobs/view/4000000003/

---------------------------------------------------------
See all jobs on LinkedIn: https://www.linkedin.com/comm/jobs/search-results/
New jobs from your other alerts
<strong class="font-bold">software engineer</strong> jobs in United States
Junior Software Engineer
Delta Inc
Denver, CO
View job: https://www.linkedin.com/comm/jobs/view/4000000004/
---------------------------------------------------------
Unsubscribe: https://www.linkedin.com/job-alert-email-batch-unsubscribe
"""

SAVED = """Your saved job at Epsilon AI is still available.

Senior AI Engineer
Epsilon AI
London, England, United Kingdom
View job: https://www.linkedin.com/comm/jobs/view/4000000005?trackingId=z

Apply now
https://www.linkedin.com/comm/jobs/view/4000000005?lipi=q

Your other saved jobs
Software Engineer
Acme Robotics
London
View job: https://www.linkedin.com/comm/jobs/view/4000000001/
"""

SENT = """Your application was sent to Zeta Ltd
Data Engineer
Zeta Ltd
London
View job: https://www.linkedin.com/comm/jobs/view/4000000009/
"""


def _email(text, subject="Software Engineer at Acme Robotics"):
    return {"subject": subject, "text": text, "sender_address": "jobalerts-noreply@linkedin.com"}


def test_an_alert_lists_its_jobs_by_title_employer_and_place():
    assert job_alerts.cards(ALERT) == [
        {"linkedin_id": "4000000001", "title": "Software Engineer", "company": "Acme Robotics", "location": "London"},
        {"linkedin_id": "4000000002", "title": "Senior Software Engineer", "company": "Beta Systems",
         "location": "London Area, United Kingdom"},
        {"linkedin_id": "4000000003", "title": "Graduate Developer", "company": "Gamma Labs",
         "location": "Manchester, England, United Kingdom"},
        {"linkedin_id": "4000000004", "title": "Junior Software Engineer", "company": "Delta Inc", "location": "Denver, CO"},
    ]
    assert [c["title"] for c in job_alerts.cards(SAVED)] == ["Senior AI Engineer", "Software Engineer"]


def test_only_jobs_in_their_places_and_at_their_level_are_kept_but_a_saved_one_always_is():
    skip = skip_pattern(search_plan.skip_words([{"preferences": {"target_titles": ["Software Engineer"]},
                                                 "skills": [{"skills": ["Python"]}]}]))
    jobs = job_alerts.jobs_from(_email(ALERT), ["London"], skip)
    assert [(j["title"], j["company"]) for j in jobs] == [("Software Engineer", "Acme Robotics")]
    job = jobs[0]
    assert (job["job_id"], job["url"], job["source"]) == ("linkedin-4000000001",
                                                          "https://www.linkedin.com/jobs/view/4000000001/", "linkedin")
    saved = job_alerts.jobs_from(_email(SAVED, "Apply now to 'Senior AI Engineer at Epsilon AI'"), ["London"], skip)
    assert [j["title"] for j in saved] == ["Senior AI Engineer", "Software Engineer"]
    assert job_alerts.jobs_from(_email(SENT, "Your application was sent to Zeta Ltd"), None, skip) == []


def _message(i, text, when):
    data = base64.urlsafe_b64encode(text.encode()).decode()
    return {"id": f"m{i}", "threadId": f"t{i}", "internalDate": str(int(when.timestamp() * 1000)), "snippet": "",
            "payload": {"mimeType": "text/plain", "body": {"data": data},
                        "headers": [{"name": "From", "value": "LinkedIn <jobalerts-noreply@linkedin.com>"},
                                    {"name": "Subject", "value": "Software Engineer at Acme Robotics"}]}}


@pytest.fixture
def connected(user, monkeypatch):
    tracker.update_user_persona(user, {"preferences": {"target_titles": ["Software Engineer"],
                                                       "preferred_locations": ["London"]},
                                       "skills": [{"category": "Tech", "skills": ["Python"]}]})
    tracker.save_gmail_account(user, "sam@example.com", "refresh")
    monkeypatch.setattr(gmail, "_FETCH_GAP_S", 0)
    return user


def test_reading_the_alerts_adds_their_jobs_once(connected, ollama, monkeypatch):
    now = datetime.now(timezone.utc)
    messages = {"m1": _message(1, ALERT, now - timedelta(hours=2)), "m2": _message(2, SAVED, now - timedelta(hours=1))}
    queries = []

    async def ids(token, query, limit=500):
        queries.append(query)
        return ["m2", "m1"]                                   # Gmail lists the newest first

    async def get(token, path, params=None):
        return messages[path.rsplit("/", 1)[1]]
    monkeypatch.setattr(gmail, "_message_ids", ids)
    monkeypatch.setattr(gmail, "_get", get)

    got = asyncio.run(job_alerts.read(connected, "token"))
    assert got == {"emails": 2, "jobs": 3, "added": 2}         # the Acme job is in both
    assert "from:(jobalerts-noreply@linkedin.com OR jobs-noreply@linkedin.com)" in queries[0]
    stored = sorted((j["title"], j["company"]) for j in jobs_db.get_jobs(limit=10)[0])
    assert stored == [("Senior AI Engineer", "Epsilon AI"), ("Software Engineer", "Acme Robotics")]
    until = tracker.get_gmail_account(connected)["alerts_until"]
    assert abs(until - (now.timestamp() - 600)) < 60

    asyncio.run(job_alerts.read(connected, "token"))
    assert f"after:{until} " in queries[1]
    assert len(jobs_db.get_jobs(limit=10)[0]) == 2


def test_a_job_from_an_email_outlasts_a_collection_that_doesnt_list_it(db, ollama):
    old = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    jobs_db.add_jobs([
        {"id": "a", "job_id": "linkedin-1", "title": "Software Engineer", "company": "Acme", "location": "London",
         "description": "", "url": "https://www.linkedin.com/jobs/view/1/", "source": "linkedin"},
        {"id": "b", "job_id": "gh-1", "title": "Data Engineer", "company": "Beta", "location": "London",
         "description": "", "url": "https://boards.greenhouse.io/beta/jobs/1", "source": "live"}])
    import sqlite3
    con = sqlite3.connect(jobs_db._DB_PATH)
    with con:
        con.execute("UPDATE jobs SET created_at = ?, updated_at = ?", (old, old))
    con.close()
    jobs_db.expire_unseen((datetime.now(timezone.utc) - timedelta(days=3)).isoformat())
    assert [j["company"] for j in jobs_db.get_jobs(limit=10)[0]] == ["Acme"]
