"""Who an early-careers ad is open to: read from the ad with a quote to back it, and matched to the user's graduation."""
import asyncio
import sqlite3
from datetime import date

import pytest

from app import eligibility, job_searcher, jobs_db, tracker
from app.eligibility import NO_LIMIT, Graduation, graduation, open_to, parse, worth_reading

TODAY = date(2026, 12, 22)
GRADUATE = Graduation("2025-11")          # 13 months ago
STUDENT = Graduation("2027-06", studying=True)


def _raw(students=False, start=None, end=None, within=None, quotes=()):
    return {"students_only": students, "graduation_from": start, "graduation_to": end,
            "graduated_within_months": within, "quotes": list(quotes)}


@pytest.mark.parametrize("title, text, expected", [
    ("Software Engineer Intern", "Build things.", True),
    ("Industrial Placement", "", True),
    ("Graduate Engineer", "Graduated within the last 24 months.", True),
    ("Graduate Engineer", "You are graduating in 2027.", True),
    ("Engineer", "Penultimate-year students only.", True),
    ("Senior Engineer", "Lead our international, internal platform team.", False),
    ("Graduate Engineer", "A great role for a graduate who likes Python.", False),
])
def test_only_ads_that_mention_studies_are_sent_to_the_model(title, text, expected):
    assert worth_reading(title, text) is expected


def test_a_limit_is_kept_with_the_words_that_set_it():
    ad = "Who we want: <b>due to graduate in summer 2027</b> or having graduated within the last 24 months."
    got = parse(_raw(start="2027-01", end="2027-09", within=24, quotes=[
        "due to graduate in summer 2027 or having graduated within the last 24 months"]), "Graduate Engineer", ad)
    assert got == {"students_only": 0, "grad_from": "2027-01", "grad_to": "2027-09", "grad_within": 24,
                   "study_evidence": "due to graduate in summer 2027 or having graduated within the last 24 months"}


@pytest.mark.parametrize("raw", [
    _raw(students=True, quotes=["You must be a current student"]),                    # not in the ad
    _raw(students=True),                                                              # no quote
    _raw(start="2026-01", end="2026-12", quotes=["Join our friendly engineering team"]),   # the quote has no such year
    _raw(within=12, quotes=["Join our friendly engineering team"]),
    _raw(students=True, quotes=["Join our friendly engineering team"]),
    _raw(start="2027-12", end="2027-01", quotes=["starting in September 2027"]),      # back to front
    _raw(start="next year", within=True, quotes=["starting in September 2027"]),
])
def test_a_limit_the_ad_does_not_bear_out_is_dropped(raw):
    assert parse(raw, "Engineer", "Join our friendly engineering team, starting in September 2027.") == NO_LIMIT


def test_the_quote_is_kept_without_the_ads_markup():
    quote = "due to complete by <strong>June 2027</strong>"
    assert parse(_raw(end="2027-06", quotes=[quote]), "Graduate", quote)["study_evidence"] == "due to complete by June 2027"


def test_an_unusable_answer_is_not_a_reading():
    assert parse(None, "Engineer", "") is None and parse({"other": 1}, "Engineer", "") is None


@pytest.mark.parametrize("quote, value, kept", [
    ("open to 2025/26 graduates only", "2026-07", True), ("anyone in the class of '26", "2026-01", True),
    ("salary is £26,000 a year", "2026-01", False)])
def test_a_year_counts_however_the_ad_writes_it(quote, value, kept):
    assert parse(_raw(end=value, quotes=[quote]), "Graduate", quote)["grad_to"] == (value if kept else "")


@pytest.mark.parametrize("limits, graduate, student", [
    ((0, "", "", None), True, True),
    ((None, None, None, None), True, True),             # not read yet
    ((1, "", "", None), False, True),
    ((1, "2026-09", "2027-07", None), False, True),
    ((0, "2027-01", "2027-12", None), False, True),
    ((0, "2025-01", "2026-12", None), True, False),
    ((0, "", "2027-09", None), True, True),             # "graduating before October 2027"
    ((0, "2029-01", "", None), False, False),
    ((0, "", "", 12), False, True),                     # someone still studying will have just graduated
    ((0, "", "", 13), True, True),
    ((0, "2027-01", "2027-12", 24), True, True),        # either way in is enough
    ((0, "2027-01", "2027-12", 12), False, True),
])
def test_an_ad_is_open_by_graduation_date_or_by_time_since(limits, graduate, student):
    assert open_to(GRADUATE, *limits, today=TODAY) is graduate
    assert open_to(STUDENT, *limits, today=TODAY) is student


@pytest.mark.parametrize("education, expected", [
    ([{"end_date": "11/2025"}, {"end_date": "2021"}], GRADUATE),
    ([{"end_date": "06/2027", "is_currently_enrolled": True}, {"end_date": "2023"}], STUDENT),
    ([{"end_date": "Present"}], Graduation("", studying=True)),
    ([{"end_date": "06/2027"}], None),                  # to come, but not marked as enrolled: not certain
    ([{"end_date": "11/2025"}, {"end_date": ""}], None),
    ([], None),
])
def test_the_users_graduation_comes_from_their_education(education, expected):
    assert graduation({"education": education}, TODAY) == expected


@pytest.fixture()
def db(tmp_path):
    old = jobs_db._DB_PATH
    jobs_db.init_db(str(tmp_path / "jobs.db"))
    yield jobs_db
    jobs_db._DB_PATH = old


def _job(title, description):
    return {"job_id": title, "title": title, "company": f"{title} Ltd", "location": "London", "description": description,
            "url": "https://example.com", "source": "test"}


def test_ads_are_read_once_and_the_feed_leaves_out_the_closed_ones(db, monkeypatch):
    monkeypatch.setattr(jobs_db.semantic, "get_embeddings_sync", lambda texts: [None] * len(texts))
    monkeypatch.setattr(tracker, "feed_locations", lambda: ["London"])
    db.add_jobs([_job("Data Intern", "You must be a penultimate-year student."),
                 _job("Graduate Engineer", "Graduates of 2025 or 2026 may apply."),
                 _job("Python Developer", "Build things.")])
    asked = []

    async def model(title, company, description):
        asked.append(title)
        return ({**NO_LIMIT, "students_only": 1, "study_evidence": "a penultimate-year student"} if "Intern" in title
                else {**NO_LIMIT, "grad_from": "2025-01", "grad_to": "2026-12"})
    monkeypatch.setattr(eligibility, "extract", model)

    assert asyncio.run(eligibility.read_pending()) == (3, 2, 2)
    assert sorted(asked) == ["Data Intern", "Graduate Engineer"]
    assert asyncio.run(eligibility.read_pending()) == (0, 0, 0)

    def titles(who):
        return sorted(j["title"] for j in db.get_jobs(graduation=who)[0])
    assert titles(GRADUATE) == ["Graduate Engineer", "Python Developer"]
    assert titles(None) == ["Data Intern", "Graduate Engineer", "Python Developer"]
    assert (db.count_jobs(graduation=GRADUATE), db.count_jobs()) == (2, 3)

    job_id = next(j["id"] for j in db.get_jobs()[0] if j["title"] == "Python Developer")
    db.update_description(job_id, "Build things. Open to current students only.")     # a fuller ad is read again
    assert [r["id"] for r in db.jobs_needing_study(10)] == [job_id]


def test_an_ad_the_model_cannot_read_is_given_up_on(db, monkeypatch):
    monkeypatch.setattr(jobs_db.semantic, "get_embeddings_sync", lambda texts: [None] * len(texts))
    monkeypatch.setattr(tracker, "feed_locations", lambda: None)
    db.add_jobs([_job("Data Intern", "")])

    async def broken(*_):
        return None
    monkeypatch.setattr(eligibility, "extract", broken)
    assert [asyncio.run(eligibility.read_pending()) for _ in range(4)] == [(1, 1, 0)] * 3 + [(0, 0, 0)]
    assert len(db.get_jobs(graduation=GRADUATE)[0]) == 1        # kept: nothing says it's closed


@pytest.mark.parametrize("title, found", [("AI Intern", True), ("Summer Internship 2027", True), ("Interns, Data", True),
                                          ("Internal Auditor", False), ("International Tax Adviser", False)])
def test_an_internship_search_does_not_match_internal_or_international(title, found):
    assert job_searcher._title_matches_query(title, ["intern"]) is found
    assert job_searcher._title_matches_query(title, ["internship"]) is found
