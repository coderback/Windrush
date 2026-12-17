"""More job boards: the boards named by links Windrush has seen and by Common Crawl's index, checked once and
read every collection when they're worth it."""
import asyncio
import json

import httpx
import pytest
from conftest import make_job

from app import board_harvest, discovery, jobs_db, tracker


@pytest.mark.parametrize("url, board", [
    ("https://job-boards.greenhouse.io/maven/jobs/123?gh_src=li", ("greenhouse", "maven")),
    ("https://job-boards.eu.greenhouse.io/JetBrains/jobs/4769511101", ("greenhouse", "jetbrains")),
    ("https://boards.greenhouse.io/embed/job_app?for=squarepoint&token=1", ("greenhouse", "squarepoint")),
    ("https://jobs.ashbyhq.com/elevenlabs/0b1c-uuid", ("ashby", "elevenlabs")),
    ("https://jobs.lever.co/palantir/abc", ("lever", "palantir")),
    ("https://jobs.eu.lever.co/abzena", ("lever_eu", "abzena")),
    ("https://apply.workable.com/nology/j/ABC123/", ("workable", "nology")),
    ("https://apply.workable.com/j/ABC123", None),            # a job link that names no board
    ("https://jobs.ashbyhq.com/robots.txt", None),
    ("https://www.linkedin.com/jobs/view/1", None),
    ("not a link", None),
])
def test_board_from_url(url, board):
    assert board_harvest.board_from_url(url) == board


# ── Reading the index and checking candidates, against a fake web ────────────

CRAWL = "https://index.commoncrawl.org/CC-MAIN-2026-47-index"


def _lines(*urls):
    return "\n".join(json.dumps({"url": u}) for u in urls)


class _Web:
    """Answers board_harvest's calls; `fail` (URL fragments) answer 502."""

    def __init__(self, fail=()):
        self.fail, self.asked = list(fail), []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.asked.append(url)
        if any(f in url for f in self.fail):
            return httpx.Response(502)
        if url.endswith("collinfo.json"):
            return httpx.Response(200, json=[{"cdx-api": CRAWL}])
        if "showNumPages" in url:
            return httpx.Response(200, json={"pages": 2})
        if "jobs.ashbyhq.com" in url and "page=0" in url:
            return httpx.Response(200, text=_lines("https://jobs.ashbyhq.com/acme/1", "https://jobs.ashbyhq.com/acme/2",
                                                   "https://jobs.ashbyhq.com/robots.txt"))
        if "jobs.ashbyhq.com" in url and "page=1" in url:
            return httpx.Response(200, text=_lines("https://jobs.ashbyhq.com/zeta/9"))
        if "job-boards.greenhouse.io" in url and "page=" in url:
            return httpx.Response(200, text=_lines("https://job-boards.greenhouse.io/boardco/jobs/7"))
        if url == "https://boards-api.greenhouse.io/v1/boards/boardco/jobs":
            return httpx.Response(200, json={"jobs": [{"location": {"name": "London, UK"}},
                                                      {"location": {"name": "New York, NY"}}]})
        if url == "https://boards-api.greenhouse.io/v1/boards/boardco":
            return httpx.Response(200, json={"name": "BoardCo"})
        if url == "https://api.ashbyhq.com/posting-api/job-board/acme":
            return httpx.Response(200, json={"jobs": [{"location": "San Francisco"}]})
        if url == "https://jobs.ashbyhq.com/acme":
            return httpx.Response(200, text="<html><title>Acme Jobs</title></html>")
        return httpx.Response(404)


@pytest.fixture
def web(monkeypatch):
    def use(fake):
        monkeypatch.setattr(board_harvest.http_client, "async_client",
                            lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(fake)))
        monkeypatch.setattr(board_harvest.asyncio, "sleep", _no_wait)
        monkeypatch.setattr(board_harvest, "CRAWL_HOSTS", ("jobs.ashbyhq.com", "job-boards.greenhouse.io"))
        return fake
    return use


async def _no_wait(_):
    return None


def test_the_index_is_read_a_few_pages_at_a_time_from_where_it_got_to(web):
    web(_Web())
    first = asyncio.run(board_harvest.run({}, [], ["London"], 2))
    assert first["crawled"] == [("ashby", "acme"), ("ashby", "zeta")]
    assert first["progress"][f"{CRAWL} jobs.ashbyhq.com"] == {"page": 2, "pages": 2}

    second = asyncio.run(board_harvest.run(first["progress"], [], ["London"], 2))
    assert second["crawled"] == [("greenhouse", "boardco")]       # Ashby's done: on to Greenhouse


def test_a_failing_index_is_read_from_the_same_page_next_time(web):
    web(_Web(fail=["page=1"]))
    result = asyncio.run(board_harvest.run({}, [], ["London"], 3))
    assert result["crawled"] == [("ashby", "acme")]
    assert result["progress"][f"{CRAWL} jobs.ashbyhq.com"]["page"] == 1


def test_candidates_are_checked_for_jobs_where_the_feeds_look(web):
    web(_Web(fail=["collinfo"]))
    result = asyncio.run(board_harvest.run({}, [("greenhouse", "boardco"), ("ashby", "acme"), ("lever", "gone")],
                                           ["London"], 3))
    assert sorted(result["checked"]) == [("ashby", "acme", "Acme", 1, 0), ("greenhouse", "boardco", "BoardCo", 2, 1)]
    assert result["gone"] == [("lever", "gone")]


# ── Storing candidates ────────────────────────────────────────────────────────

def test_a_candidate_is_read_every_collection_once_it_proves_worth_it(db):
    assert jobs_db.add_board_candidates([("greenhouse", "BoardCo"), ("ashby", "acme"), ("ashby", "zeta")], "crawl") == 3
    assert jobs_db.add_board_candidates([("ashby", "zeta"), ("lever", "linked")], "link") == 1   # zeta: now a link's
    assert jobs_db.board_candidates_due(10, 60)[:2] == [("ashby", "zeta"), ("lever", "linked")]  # links first

    added = jobs_db.record_candidate_checks(
        [("greenhouse", "boardco", "BoardCo", 2, 1),     # jobs in London
         ("ashby", "acme", "Acme", 1, 0),                # none here: stays a candidate
         ("ashby", "zeta", "Zeta", 3, 0)],               # none here, but from a link
        gone=[("lever", "linked")])
    assert sorted(added) == ["ashby/zeta", "greenhouse/boardco"]
    assert sorted(jobs_db.found_boards()) == [("ashby", "zeta", "Zeta"), ("greenhouse", "boardco", "BoardCo")]
    assert jobs_db.board_candidates_due(10, 60) == []    # acme waits its 60 days; the gone one never comes back
    assert jobs_db.add_board_candidates([("greenhouse", "boardco")], "crawl") == 0


def test_crawl_progress_is_kept(db):
    jobs_db.save_crawl_progress({"c h": {"page": 3, "pages": 9}})
    jobs_db.save_crawl_progress({"c h": {"page": 4, "pages": 9}})
    assert jobs_db.crawl_progress() == {"c h": {"page": 4, "pages": 9}}


def test_a_collection_adds_the_boards_its_links_name(db, ollama, monkeypatch):
    jobs_db.add_jobs([{**make_job("l1-1", "Graduate Engineer", "LinkCo"),
                       "url": "https://job-boards.greenhouse.io/linkco/jobs/55"}])
    uid = tracker.create_user("h@x.com", "h")
    tracker.add_application(uid, {"title": "Data Engineer", "company": "AppCo",
                                  "url": "https://jobs.ashbyhq.com/appco/abc"}, {}, "", {}, status="Applied")
    asked = []

    async def harvest(progress, candidates, locations, pages):
        asked.append(sorted(candidates))
        return {"crawled": [("ashby", "fromindex")], "progress": {"x": {"page": 1, "pages": 2}},
                "checked": [("greenhouse", "linkco", "LinkCo", 4, 0)], "gone": []}
    monkeypatch.setattr(discovery, "_harvest", harvest)

    result = asyncio.run(discovery.harvest_boards())
    assert asked == [[("ashby", "appco"), ("greenhouse", "linkco")]]
    assert result["added"] == ["greenhouse/linkco"] and result["new"] == 1
    assert ("greenhouse", "linkco", "LinkCo") in jobs_db.found_boards()
    assert jobs_db.crawl_progress() == {"x": {"page": 1, "pages": 2}}
    assert ("linkco", "LinkCo") in discovery._boards()["greenhouse"]
