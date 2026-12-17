"""One job, however it reached Windrush: the matcher (same_job) and what uses it — the tracker not tracking a job twice,
the feed and autopilot leaving out jobs already applied to, pasted links resolving to the feed's copy, and merging
applications tracked more than once. Titles and employers below are the shapes found in real data (December 2026)."""
import sqlite3

import pytest

from app import autopilot, jobs_db, same_job, tracker
from tests.conftest import make_job

SCORES = {"composite_score": 0, "exposure_score": 0.5, "fit_score": 0, "skill_gaps": [], "level_match": "ok"}


# ── Postings ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("url, job_id, key", [
    ("https://job-boards.greenhouse.io/maven/jobs/7654321", "", "greenhouse:7654321"),
    ("https://boards.greenhouse.io/maven/jobs/7654321?gh_src=li", "", "greenhouse:7654321"),
    ("https://job-boards.eu.greenhouse.io/cc/jobs/4500123005", "", "greenhouse:4500123005"),
    ("https://www.squarepoint-capital.com/opportunity-details?id=6040910&gh_jid=7918610", "", "greenhouse:7918610"),
    ("https://boards.greenhouse.io/embed/job_app?for=acme&token=5551234", "", "greenhouse:5551234"),
    ("https://jobs.ashbyhq.com/aries/0b1c2d3e-4f50-6a7b-8c9d-0e1f2a3b4c5d/application", "",
     "ashby:0b1c2d3e-4f50-6a7b-8c9d-0e1f2a3b4c5d"),
    ("https://jobs.eu.lever.co/acme/0B1C2D3E-4F50-6A7B-8C9D-0E1F2A3B4C5D", "", "lever:0b1c2d3e-4f50-6a7b-8c9d-0e1f2a3b4c5d"),
    ("https://apply.workable.com/nology/j/AB12CD34EF/", "", "workable:ab12cd34ef"),
    ("https://motorolasolutions.wd5.myworkdayjobs.com/en-US/Careers/job/Glasgow/Graduate-Software-Engineer_R54321",
     "", "workday:motorolasolutions:r54321"),
    ("https://motorolasolutions.wd5.myworkdayjobs.com/Careers/job/Glasgow/Graduate-Software-Engineer_R54321/apply",
     "", "workday:motorolasolutions:r54321"),
    ("https://www.adzuna.co.uk/jobs/details/4412345678", "", "adzuna:4412345678"),
    ("https://amododesign.com/careers/graduate-software-engineer", "", "link:amododesign.com/careers/graduate-software-engineer"),
    ("https://example.com/careers", "", ""),                       # a list of jobs, not one
    ("", "gh-123456", "greenhouse:123456"),                        # a feed job's source id
    ("", "4f1a2b3c4d5e", ""),                                       # a pasted ad's random id
])
def test_posting_key(url, job_id, key):
    assert same_job.posting_key(url, job_id) == key


# ── Employers ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("a, b, same", [
    ("Maven", "Maven Securities", True),
    ("Marshall Wace - Graduate & Associate roles", "Marshall Wace", True),
    ("Capula Investment Management", "Capula", True),
    ("Pexip AS", "Pexip", True),
    ("VITOL SERVICES LIMITED", "Vitol", True),
    ("nology", "Nology", True),
    ("Squarepoint Capital", "Capula", False),
    ("Employer not named (via Indeed)", "Employer not named (via Indeed)", False),   # says nothing
    ("job-boards.greenhouse.io", "Catapult", False),
    ("Checkout.com", "Checkout.com", True),                                          # a real employer's name
    ("Sky", "Sky Betting & Gaming", False),                                         # too short to stand for another
    ("Arm", "Arm Holdings", True),                                                   # "Holdings" is a legal suffix
])
def test_same_employer(a, b, same):
    assert same_job.same_employer(a, b) is same


# ── Titles at one employer ────────────────────────────────────────────────────

@pytest.mark.parametrize("a, b, kind", [
    ("Graduate AI Engineer (2027 start) ", "Graduate AI Engineer (2027 start)", "same_title"),
    ("Junior Software Engineer - up to £50,000 - ID44703", "Junior Software Engineer - ID44703", "same_role"),
    ("Graduate Machine Learning Engineer - Edinburgh - £30,000", "Graduate ML Engineer", "same_role"),
    ("2025 Graudate Software Developer", "Graduate Software Developer", "same_role"),
    ("Junior Technology Consultant Opportunities", "Junior Technology Consultant", "same_role"),
    ("Technology Graduate Programme", "Technology Graduate", "same_role"),
    ("Graduate Software Engineer (July 2027 Intake)", "Graduate Software Engineer", "same_role"),
    ("Junior Software Developer (Java)", "Junior Software Developer", "similar"),
    ("Graduate AI Engineer (2026 start)", "Graduate AI Engineer (2027 start)", None),           # next year's intake
    ("Graduate - Technology and AI - London", "Graduate - Technology and AI - Manchester", None),  # another office
    ("Software Engineer - ID111", "Software Engineer - ID222", None),                           # another advert
    ("Graduate Quant Developer", "Junior Quant Developer", None),
    ("Role not stated", "Role not stated", None),                                                # nothing to compare
    ("Software Engineer L3", "Software Engineer (L3)", "same_title"),
    ("Machine Learning Engineer 2", "Machine Learning Engineer 4", None),                       # another level
    ("Data Engineer II", "Data Engineer", None),
    ("Software Engineer (L3) Remote - US Posted 2 days ago", "Software Engineer (L3) Remote - US Posted 3 days ago",
     "same_role"),                                                                               # not a level
    ("Graduate STEM Developer (January 2027)", "Graduate STEM Developer (Summer 2027)", None),   # another intake
    ("Graduate AI Engineer (UK)", "Graduate AI Engineer (United Kingdom)", "same_role"),
])
def test_titles(a, b, kind):
    assert same_job.compare({"company": "Acme", "title": a}, {"company": "Acme", "title": b}) == kind


def test_employer_name_in_the_title_is_set_aside():
    assert same_job.compare({"company": "Amodo", "title": "Graduate Software Engineer"},
                            {"company": "Amodo Design", "title": "Graduate Software Engineer - Amodo Design"}) == "same_role"


def test_one_link_at_two_employers_is_not_one_job():
    """A link left over from another job (the paste-ad bug) doesn't make two employers' jobs one."""
    link = "https://www.squarepoint-capital.com/opportunity-details?id=6040910&gh_jid=7918610"
    assert same_job.compare({"company": "Capula", "title": "Technology Graduate", "url": link},
                            {"company": "Longshot Systems", "title": "Graduate ML Researcher", "url": link}) is None
    assert same_job.compare({"company": "Maven", "title": "Python Developer", "url": link},
                            {"company": "Maven Securities", "title": "Data Developer", "url": link}) == "same_posting"


def test_an_old_application_is_only_similar():
    old = {"id": "a", "company": "Acme", "job_title": "Technology Graduate Programme", "status": "Rejected",
           "created_at": "2025-01-10T00:00:00+00:00"}
    match = same_job.ApplicationIndex([old]).find({"company": "Acme", "title": "Technology Graduate Programme"})
    assert match.kind == "similar" and not match.certain


# ── The tracker ───────────────────────────────────────────────────────────────

def test_the_same_job_spelt_differently_isnt_tracked_twice(user):
    first = tracker.add_application(user, {"title": "Python Developer", "company": "Maven Securities",
                                           "url": "https://job-boards.greenhouse.io/maven/jobs/7654321"}, {}, "", SCORES)
    again = {"title": "Python Developer - Data & Analytics", "company": "Maven",
             "url": "https://boards.greenhouse.io/maven/jobs/7654321?gh_src=li"}
    assert tracker.add_application(user, again, {}, "", SCORES) is None
    assert tracker.find_application_id(user, again["company"], again["title"], again["url"]) == first

    spaced = tracker.add_application(user, {"title": "Graduate AI Engineer (2027 start) ", "company": "CC"}, {}, "", SCORES)
    assert tracker.add_application(user, {"title": "Graduate AI Engineer (2027 start)", "company": "CC"}, {}, "",
                                   SCORES) is None
    assert tracker.find_application_id(user, "CC", "Graduate AI Engineer (2027 start)") == spaced
    # Next year's intake is another job.
    assert tracker.add_application(user, {"title": "Graduate AI Engineer (2028 start)", "company": "CC"}, {}, "", SCORES)


def test_jobs_save_returns_the_application_it_already_is(client, user):
    first = client.post("/jobs/save", json={"job": {"title": "Junior Software Engineer - ID44703",
                                                    "company": "Humand Talent"}}).json()["id"]
    r = client.post("/jobs/save", json={"job": {"title": "Junior Software Engineer - up to £50,000 - ID44703",
                                                "company": "Humand Talent"}}).json()
    assert r["status"] == "duplicate" and r["id"] == first


def test_match_endpoint_says_certain_or_similar(client, user):
    tracker.add_application(user, {"title": "Junior Software Developer", "company": "LMAX Group"}, {}, "", SCORES,
                            status="Applied")
    same = client.post("/applications/match", json={"job": {"title": "Junior Software Developer", "company": "LMAX"}})
    maybe = client.post("/applications/match", json={"job": {"title": "Junior Software Developer (Java)",
                                                             "company": "LMAX"}})
    none = client.post("/applications/match", json={"job": {"title": "Data Engineer", "company": "LMAX"}})
    assert same.json()["match"]["certain"] is True and same.json()["match"]["application"]["status"] == "Applied"
    assert maybe.json()["match"]["kind"] == "similar" and maybe.json()["match"]["certain"] is False
    assert none.json()["match"] is None


# ── Merging what's already there ──────────────────────────────────────────────

def _insert(user, title, company, status, created, url="", notes=None, letter=""):
    """A row as an older Windrush stored it (before it compared jobs), with its first step in the history."""
    con = sqlite3.connect(tracker._DB_PATH)
    app_id = f"{company}-{title}-{created}".replace(" ", "")
    con.execute("INSERT INTO applications (id, user_id, job_id, job_title, company, job_url, status, date_applied, "
                "cover_letter, notes, created_at, skill_gaps) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (app_id, user, "", title, company, url, status,
                 created[:10] if status not in ("Saved", "Discarded") else None, letter, notes, created, "[]"))
    con.execute("INSERT INTO status_history (id, user_id, application_id, status, source, changed_at) "
                "VALUES (?,?,?,?,?,?)", (app_id + "-h", user, app_id, status, "you", created))
    con.commit()
    con.close()
    return app_id


def test_duplicates_are_grouped_and_merged(client, user):
    applied = _insert(user, "Graduate Software Engineer", "Pexip AS", "Applied", "2026-11-03T09:00:00+00:00",
                      url="https://job-boards.greenhouse.io/pexip/jobs/1234567", letter="Dear Pexip")
    rejected = _insert(user, "Graduate Software Engineer", "Pexip", "Rejected", "2026-11-20T09:00:00+00:00",
                       notes="Rejected by email")
    _insert(user, "Data Engineer", "Pexip", "Applied", "2026-11-04T09:00:00+00:00")   # another job there
    con = sqlite3.connect(tracker._DB_PATH)
    con.execute("INSERT INTO email_events (id, user_id, gmail_id, received_at, sender, subject, kind, application_id, "
                "decision, created_at) VALUES ('e1', ?, 'g1', '2026-11-20', 'x', 'Update', 'rejected', ?, 'applied', "
                "'2026-11-20')", (user, rejected))
    con.commit()
    con.close()

    groups = client.get("/applications/duplicates").json()["groups"]
    assert len(groups) == 1
    assert {a["id"] for a in groups[0]["applications"]} == {applied, rejected}
    assert groups[0]["keep"] == applied                 # sent, with its posting's link
    assert groups[0]["why"] == "Same employer and job title"

    r = client.post("/applications/merge", json={"keep": applied, "drop": [rejected]})
    assert r.status_code == 200
    kept = {a["id"]: a for a in tracker.list_applications(user)}
    assert rejected not in kept
    row = kept[applied]
    assert row["status"] == "Rejected"                  # the latest step of the whole history
    assert row["date_applied"] == "2026-11-03"
    assert row["notes"] == "Rejected by email"
    assert [s["status"] for s in row["history"]] == ["Applied", "Rejected"]
    con = sqlite3.connect(tracker._DB_PATH)
    assert con.execute("SELECT application_id FROM email_events WHERE id='e1'").fetchone()[0] == applied
    con.close()
    assert client.get("/applications/duplicates").json()["groups"] == []


def test_a_discard_doesnt_undo_an_application(user):
    sent = _insert(user, "Graduate Software Engineer", "Amodo", "Applied", "2026-12-15T09:00:00+00:00")
    later = _insert(user, "Graduate Software Engineer - Amodo Design", "Amodo Design", "Discarded",
                    "2026-12-15T10:00:00+00:00")
    tracker.merge_applications(user, sent, [later])
    assert tracker.application_row(user, sent)["status"] == "Applied"


def test_merge_refuses_different_jobs_and_other_users(client, user, make_user):
    a = _insert(user, "Graduate Quant Developer", "Squarepoint", "Applied", "2026-12-03T09:00:00+00:00")
    b = _insert(user, "Junior Quant Developer", "Squarepoint", "Rejected", "2026-12-03T10:00:00+00:00")
    assert client.post("/applications/merge", json={"keep": a, "drop": [b]}).status_code == 400
    other = make_user("other@x.com")
    theirs = _insert(other, "Graduate Quant Developer", "Squarepoint Capital", "Applied", "2026-12-04T09:00:00+00:00")
    assert client.post("/applications/merge", json={"keep": a, "drop": [theirs]}).status_code == 404
    assert len(tracker.list_applications(user)) == 2


def test_different_jobs_arent_offered_again(client, user):
    a = _insert(user, "AI Engineer", "Intellect Group", "Applied", "2026-11-03T09:00:00+00:00")
    b = _insert(user, "Artificial Intelligence Engineer", "Intellect Group", "Applied", "2026-11-03T10:00:00+00:00")
    assert len(client.get("/applications/duplicates").json()["groups"]) == 1
    assert client.post("/applications/duplicates/dismiss", json={"ids": [a, b]}).status_code == 200
    assert client.get("/applications/duplicates").json()["groups"] == []


# ── The feed, pasted links and autopilot ──────────────────────────────────────

def test_feed_leaves_out_jobs_applied_to_under_another_spelling(client, user, ollama):
    jobs_db.add_jobs([make_job("gh-1", "Python Developer", "Maven Securities"),
                      make_job("gh-2", "Data Engineer", "Maven Securities")])
    tracker.add_application(user, {"title": "Python Developer", "company": "Maven"}, {}, "", SCORES, status="Applied")
    titles = [j["title"] for j in client.get("/jobs").json()["jobs"]]
    assert titles == ["Data Engineer"]


def test_a_pasted_link_finds_the_feeds_copy(db):
    jobs_db.add_jobs([{**make_job("gh-7654321", "Python Developer", "Maven Securities"),
                       "url": "https://job-boards.greenhouse.io/maven/jobs/7654321"},
                      make_job("ash-1", "Graduate Software Engineer", "Aries Global", location="London, UK")])
    by_posting = jobs_db.find_same({"title": "Python Developer - Options", "company": "Maven",
                                    "url": "https://boards.greenhouse.io/maven/jobs/7654321?gh_src=li"})
    by_title = jobs_db.find_same({"title": "Graduate Software Engineer", "company": "Aries Global",
                                  "location": "London, UK", "url": "https://aries.example/careers/gse"})
    elsewhere = jobs_db.find_same({"title": "Graduate Software Engineer", "company": "Aries Global",
                                   "location": "Paris", "url": "https://aries.example/careers/gse-paris"})
    assert by_posting["title"] == "Python Developer"
    assert by_title["company"] == "Aries Global"
    assert elsewhere is None


@pytest.mark.parametrize("a, b, same", [
    ("United Kingdom", "UK", True),
    ("London, UK", "London", True),
    ("London, England", "London, United Kingdom", True),
    ("Cambridge", "UK", True),                     # a town, and a country that may hold it
    ("See listing", "Paris", True),                # says nowhere: could be anywhere
    ("London, UK", "Manchester, UK", False),
    ("Remote - US", "Remote - UK", False),
    ("Remote - Estonia", "Remote - Ireland", False),
    ("United Kingdom", "United States", False),
])
def test_same_place(a, b, same):
    assert same_job.same_place(a, b) is same


def _feed_titles(client):
    return sorted((j["title"], j["location"]) for j in client.get("/jobs").json()["jobs"])


def test_one_job_stored_twice_is_shown_once(client, user, ollama):
    jobs_db.add_jobs([make_job("gh-1", "Graduate Software Engineer", "Graphcore", location="Bristol, UK"),
                      make_job("l1-1", "Graduate Software Engineer", "Graphcore Early Careers", location="Bristol"),
                      make_job("gh-2", "Graduate Software Engineer", "Graphcore", location="Cambridge, UK"),
                      make_job("gh-3", "Software Engineer (L2)", "Twilio", location="Remote - US"),
                      make_job("gh-4", "Software Engineer (L3)", "Twilio", location="Remote - US")])
    assert jobs_db.mark_duplicates() == 1
    feed = _feed_titles(client)
    assert [t for t, _ in feed] == ["Graduate Software Engineer"] * 2 + ["Software Engineer (L2)", "Software Engineer (L3)"]
    assert sorted(place.split(",")[0] for _, place in feed[:2]) == ["Bristol", "Cambridge"]
    # Both rows' own links lead to the one kept.
    assert jobs_db.find_by_job_id("l1-1")["id"] == jobs_db.find_by_job_id("gh-1")["id"]


def test_rows_join_only_when_all_are_one_job(db):
    """A row saying nowhere matches the London and the New York one; it mustn't make them one job."""
    jobs_db.add_jobs([make_job("a", "Software Engineer", "Jane Street", location="London, UK"),
                      make_job("b", "Software Engineer", "Jane Street", location=""),
                      make_job("c", "Software Engineer", "Jane Street", location="New York, NY"),
                      make_job("d", "Software Engineer, New York", "Jane Street", location="")])
    jobs_db.mark_duplicates()
    con = sqlite3.connect(jobs_db._DB_PATH)
    marks = dict(con.execute("SELECT job_id, (SELECT job_id FROM jobs k WHERE k.id = j.duplicate_of) FROM jobs j"))
    con.close()
    assert marks["a"] is None and marks["c"] is None          # two offices, two jobs
    assert marks["d"] == "c"                                    # the title says where
    assert marks["b"] in ("a", "c")                             # one or the other, not both


def test_a_mark_is_undone_when_the_rows_differ(db):
    jobs_db.add_jobs([make_job("a", "Data Engineer", "Acme", location="Leeds"),
                      make_job("b", "Data Engineer", "Acme", location="Leeds, UK")])
    assert jobs_db.mark_duplicates() == 1
    con = sqlite3.connect(jobs_db._DB_PATH)
    with con:
        con.execute("UPDATE jobs SET title = 'Data Engineer II' WHERE job_id = 'b'")
    con.close()
    assert jobs_db.mark_duplicates() == 0


def test_autopilot_holds_a_job_that_may_have_been_applied_to(user):
    tracker.add_application(user, {"title": "Junior Software Developer", "company": "LMAX Group"}, {}, "", SCORES,
                            status="Applied")
    certain = autopilot._applied_before(user, {"title": "Junior Software Developer", "company": "LMAX"})
    maybe = autopilot._applied_before(user, {"title": "Junior Software Developer (Java)", "company": "LMAX"},
                                      maybe=True)
    assert certain and certain.certain
    assert autopilot._applied_before(user, {"title": "Junior Software Developer (Java)", "company": "LMAX"}) is None
    assert maybe and not maybe.certain
    assert "may have applied" in autopilot._maybe_applied_reason(maybe)
