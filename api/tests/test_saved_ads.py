"""A saved job's ad can be read when it's opened: found among the feed's jobs by the source id applications carry, kept
with the application so it outlives the ad, read soon after saving, and pasted by the user when the site refuses
Windrush. And the ads of pages with no JSON-LD are read, without taking a shop, a list or a closed ad for one."""
import asyncio
import json
import sqlite3

import pytest

from app import ad_match, ad_page, job_searcher, jobs_db, tracker
from tests.conftest import make_job

AD = "Build trading systems in Python and C++. " * 20
SNIPPET = "Build trading systems in Python and C++. " * 8
WORK = ("<p>We are looking for a graduate developer to join our team in Kingston. In this role you will build and test "
        "software in Python and JavaScript, fix faults that customers report and help to plan what we make next.</p>"
        "<h2>Requirements</h2><ul><li>A degree in computing, or experience of building software</li><li>Good problem "
        "solving skills</li><li>Clear writing</li></ul><p>The salary is £30,000 with a pension and 25 days of annual "
        "leave. You will have a mentor for your first year and time each week to learn. Our office is close to the "
        "station, and most people work from home for two days a week. We make the software our installers use every day.</p><p>To apply, send us your CV.</p>")


@pytest.fixture
def live(monkeypatch):
    """What each link's page gives; links not named give nothing. `fetched` lists the ones asked for."""
    pages, fetched = {}, []

    async def fetch(url, max_chars=8000):
        fetched.append(url)
        return pages.get(url, "")
    monkeypatch.setattr(job_searcher, "fetch_full_description", fetch)
    return pages, fetched


def _save(user, **job):
    return tracker.add_application(user, {"title": "Developer", "company": "KLA", **job}, {}, "", {}, "", "Saved")


def _opened(job_id, url="https://jobs.example.com/gone"):
    """The job as the tracker page opens it: the source id as its id, and no text."""
    return {"id": job_id, "title": "Developer", "company": "KLA", "location": "", "url": url}


def test_a_saved_job_opens_with_the_ad_the_feed_already_has(db, user, live):
    jobs_db.add_jobs([make_job("gh-1", description=AD), make_job("az-2", description=SNIPPET)])
    assert asyncio.run(jobs_db.ensure_full_description(_opened("gh-1")))["description"] == AD.strip()
    assert live[1] == []                                            # nothing fetched: it was there
    # Only the start of it is stored and the ad has closed: that start is still used.
    assert asyncio.run(jobs_db.ensure_full_description(_opened("az-2")))["description"] == SNIPPET.strip()
    by_link = _opened("", "https://jobs.example.com/gh-1")
    assert asyncio.run(jobs_db.ensure_full_description(by_link))["description"] == AD.strip()


def test_a_saved_jobs_ad_is_read_once_soon_after_and_outlives_the_page(db, user, live):
    pages, fetched = live
    url = "https://kla.example.com/jobs/developer"
    app_id = _save(user, job_id="x1", url=url)
    pages[url] = AD
    assert asyncio.run(ad_match.read_saved_ads()) == 1 and tracker.saved_ads_to_read() == []
    pages.clear()                                                   # the ad closes
    assert asyncio.run(ad_match.full_ad(user, _opened("x1", url)))["description"].strip() == AD.strip()
    assert "ad_text" not in next(a for a in tracker.list_applications(user) if a["id"] == app_id)
    assert asyncio.run(ad_match.read_saved_ads()) == 0 and fetched == [url]


def test_an_ad_that_gives_nothing_isnt_looked_for_again_and_again(db, user, live):
    _save(user, job_id="x1", url="https://kla.example.com/closed")
    assert asyncio.run(ad_match.read_saved_ads()) == 1 and asyncio.run(ad_match.read_saved_ads()) == 0


def test_a_pasted_ad_stays_with_the_users_own_application(client, client_for, make_user, user, live, monkeypatch):
    url = "https://www.linkedin.com/jobs/view/1/"
    jobs_db.add_jobs([make_job("linkedin-1", title="Developer", company="KLA", url=url)])
    _save(user, job_id="linkedin-1", url=url)
    other = make_user("other@example.com")
    _save(other, job_id="linkedin-1", url=url)

    async def scored(name, tool_input):
        return {"ranked_jobs": [{"fit_score": 70, "ad": tool_input["jobs"][0]["description"]}]}
    monkeypatch.setattr("app.main.execute_tool", scored)

    def events(c, job):
        lines = c.post("/jobs/analyze", json={"job": job}).text.splitlines()
        return {e["type"]: e for e in (json.loads(line[6:]) for line in lines if line.startswith("data: "))}
    assert "no_text" in events(client, _opened("linkedin-1", url))
    assert "job_fit" in events(client, {**_opened("linkedin-1", url), "description": AD})
    again = events(client, _opened("linkedin-1", url))
    assert again["ad"]["description"].strip() == AD.strip() and "job_fit" in again
    assert "no_text" in events(client_for(other), _opened("linkedin-1", url))
    assert not (jobs_db.find_by_job_id("linkedin-1")["description"] or "")     # the shared feed isn't written to


def test_saving_a_pasted_job_keeps_its_ad_and_merging_doesnt_lose_it(db, user, live):
    app_id = _save(user, job_id="t1", url="", description=AD)
    assert tracker.kept_ad(user, {"id": "t1"}) == (app_id, AD.strip())
    assert tracker.kept_ad(user, {"id": "", "url": ""}) is None and "ad_text" in tracker._MERGE_FILL
    con = sqlite3.connect(tracker._DB_PATH)
    assert con.execute("SELECT count(*) FROM applications WHERE ad_text IS NOT NULL").fetchone() == (1,)
    con.close()


def test_a_small_employers_page_is_read_without_its_menu_or_footer():
    menu = "".join(f'<li><a href="/p{i}">Solar inverters and batteries {i}</a></li>' for i in range(60))
    page = (f'<body class="has-menu modal-open"><div class="product-menu-wrapper"><ul>{menu}</ul></div><main><div>'
            f'<div class="pageContents">{WORK}</div></div></main><div class="modal cart">Your cart is empty</div>'
            '<footer>Copyright</footer><script>var x = "you will"</script></body>')
    text = ad_page.ad_text(page)
    assert text.startswith("We are looking for a graduate developer") and text.endswith("send us your CV.")
    assert "- Clear writing" in text and "inverters" not in text and "cart" not in text


def test_a_list_of_links_beside_the_ad_is_left_out():
    others = "".join(f'<p><a href="/j{i}">Graduate Analyst number {i}, London</a></p>' for i in range(5))
    text = ad_page.ad_text(f'<main>{WORK}<p>Read <a href="/blog">how we work</a>.</p><div class="box">{others}</div></main>')
    assert "Graduate Analyst" not in text and "how we work" in text


def test_smartrecruiters_and_adzuna_mark_where_the_ad_is():
    smart = ('<div itemscope itemtype="http://schema.org/JobPosting"><h1 itemprop="title">Analyst</h1>'
             f'<div itemprop="description"><p>{AD}</p><div itemprop="qualifications">A degree</div></div></div>')
    assert ad_page.ad_text(smart).endswith("A degree") and ad_page.ad_text(smart).count("A degree") == 1
    adzuna = f'<main><section class="adp-body mx-4">{SNIPPET}</section><p>Similar jobs near you</p></main>'
    assert ad_page.ad_text(adzuna) == SNIPPET.strip()


@pytest.mark.parametrize("page", [
    "", "<p>Just a moment...</p>",
    f"<main><p>This job is no longer available.</p>{WORK}</main>",
    "<main>" + "".join(f'<p><a href="/j{i}">Graduate developer: you will need skills and experience, apply to the team '
                       "for the salary and degree requirements</a></p>" for i in range(30)) + "</main>",
    "<main><p>" + "Our batteries come with a guarantee and are sent the next day. " * 40 + "</p></main>",
    "<div>" * 5000 + WORK,
])
def test_a_page_that_isnt_clearly_an_ad_gives_nothing(page):
    assert ad_page.ad_text(page) == ""


def test_linkedins_pages_are_never_fetched(monkeypatch):
    async def fetched(*a, **k):
        raise AssertionError("fetched")
    monkeypatch.setattr(job_searcher.net_guard, "safe_get", fetched)
    monkeypatch.setattr(job_searcher, "_ats_full_description", fetched)
    assert asyncio.run(job_searcher.fetch_full_description("https://uk.linkedin.com/jobs/view/1")) == ""
