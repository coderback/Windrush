"""What a collection looks for, from the users' profiles: the title words that rule a job out, and related titles."""
import asyncio

import pytest

from app import agent, discovery, job_searcher, search_plan, tracker


def _persona(titles=(), skills=(), history=()):
    return {"preferences": {"target_titles": list(titles), "preferred_locations": ["London"]},
            "skills": [{"category": "Tech", "skills": list(skills)}] if skills else [],
            "history": [{"title": t, "start_date": "2025", "end_date": "2026"} for t in history]}


def _keeps(skip, title, *queries):
    return job_searcher._passes_title_filter(title, *queries, skip=job_searcher.skip_pattern(skip))


def test_with_no_profile_every_word_rules_a_title_out():
    assert search_plan.skip_words([]) == job_searcher._NEGATIVE_KW


def test_a_technology_in_the_profile_is_no_longer_ruled_out():
    skip = search_plan.skip_words([_persona(["Software Engineer"], ["Python", "Java", "C#", "JavaScript"])])
    assert "Java" not in skip and ".NET" not in skip
    assert {"PHP", "iOS", "Senior", "Intern"} <= set(skip)
    assert _keeps(skip, "Junior Java Developer") and _keeps(skip, "Graduate .NET Developer")
    assert not _keeps(skip, "Senior Java Developer")            # still not at their level
    assert not _keeps(skip, "PHP Developer")
    # JavaScript isn't Java
    assert "Java" in search_plan.skip_words([_persona(["Frontend Developer"], ["JavaScript"])])


def test_seniority_and_internships_follow_the_profiles():
    junior = _persona(["Software Engineer"], ["Python"])
    experienced = _persona(["Software Engineer"], ["Python"], history=["Senior Software Engineer"])
    assert "Senior" in search_plan.skip_words([junior])
    assert not set(job_searcher._SENIOR_KW) & set(search_plan.skip_words([junior, experienced]))
    assert "Lead" not in search_plan.skip_words([_persona(["Lead Data Engineer"], ["SQL"])])
    assert "Intern" in search_plan.skip_words([junior])
    assert "Intern" not in search_plan.skip_words([_persona(["Software Engineering Intern"], ["Python"])])


def test_the_collection_rules_out_only_what_every_profile_does(user, make_user):
    tracker.update_user_persona(user, _persona(["Software Engineer"], ["Python", "Kotlin"]))
    other = make_user("other@example.com")
    tracker.update_user_persona(other, _persona(["Backend Engineer"], ["Ruby on Rails"]))
    skip = discovery.title_skips()
    assert "Android" not in skip and "Ruby" not in skip and "Java" in skip


def test_suggested_titles_are_cleaned():
    persona = _persona(["ML Engineer", "Quant Developer"], ["Python"])
    skip = search_plan.skip_words([persona])
    got = search_plan.clean(["Machine Learning Engineer", "ML engineer", "Senior ML Engineer", "Quantitative Developer",
                             "machine learning engineer", 7, "A title that has far too many words in it to search",
                             "Graduate AI Engineer", "Junior Data Scientist", "Python Developer"], persona, skip)
    assert got == ["Machine Learning Engineer", "Quantitative Developer", "AI Engineer", "Data Scientist"]
    assert search_plan.clean(["Junior ML Engineer", "Graduate"], persona, skip) == []     # a target; nothing left


def test_related_titles_are_suggested_once_per_profile_and_searched_after_the_targets(user, monkeypatch):
    monkeypatch.setenv("RELATED_TITLES", "1")
    tracker.update_user_persona(user, _persona(["ML Engineer"], ["Python", "PyTorch"]))
    asked = []

    async def model(system, prompt, **kw):
        asked.append(prompt)
        return {"titles": ["Machine Learning Engineer", "Senior ML Engineer", "AI Engineer"]}
    monkeypatch.setattr(agent, "_llm_json", model)

    assert asyncio.run(search_plan.refresh_related()) == 1
    assert "Target titles: ML Engineer" in asked[0] and "PyTorch" in asked[0]
    assert discovery.collection_plan()[0] == ["ML Engineer", "Machine Learning Engineer", "AI Engineer"]
    assert asyncio.run(search_plan.refresh_related()) == 0 and len(asked) == 1     # same profile: no call

    tracker.update_user_persona(user, _persona(["ML Engineer", "Data Scientist"], ["Python", "PyTorch"]))
    assert asyncio.run(search_plan.refresh_related()) == 1 and len(asked) == 2


def test_a_failed_suggestion_is_tried_again_and_off_means_no_call(user, monkeypatch):
    tracker.update_user_persona(user, _persona(["ML Engineer"], ["Python"]))
    calls = []

    async def broken(system, prompt, **kw):
        calls.append(1)
        return None
    monkeypatch.setattr(agent, "_llm_json", broken)
    assert asyncio.run(search_plan.refresh_related()) == 0 and calls == []          # RELATED_TITLES=0 in tests
    monkeypatch.setenv("RELATED_TITLES", "1")
    assert asyncio.run(search_plan.refresh_related()) == 0
    assert asyncio.run(search_plan.refresh_related()) == 0 and len(calls) == 2
    assert tracker.search_titles(user) is None
    assert discovery.collection_plan()[0] == ["ML Engineer"]


def test_a_collection_searches_twenty_one_titles_targets_first(user, monkeypatch):
    monkeypatch.setenv("RELATED_TITLES", "1")
    targets = [f"Target Role {n} Engineer" for n in range(18)]
    related = ["Backend Developer", "Python Developer", "API Developer", "Platform Engineer"]
    tracker.update_user_persona(user, _persona(targets, ["Python"]))

    async def model(system, prompt, **kw):
        return {"titles": related}
    monkeypatch.setattr(agent, "_llm_json", model)

    assert asyncio.run(search_plan.refresh_related()) == 1
    assert discovery.collection_plan()[0] == targets + related[:3]     # the 22nd is left out


@pytest.mark.parametrize("title", ["Graduate Java Engineer", "Java Developer"])
def test_a_java_role_is_collected_for_a_profile_with_java(title):
    skip = search_plan.skip_words([_persona(["Software Engineer"], ["Java"])])
    assert _keeps(skip, title, "Software Engineer")


@pytest.mark.parametrize("role, theirs", [
    ("Software Engineering Graduate Programme - Glasgow", True), ("Jr AI Engineer", True), ("Data Science Graduate", True),
    ("Kitchen Assistant", False), ("Chef de Partie", False), ("Retail Associate", False), ("Graduate Trainee", False)])
def test_a_role_is_in_their_field_when_it_shares_the_kind_of_work(monkeypatch, role, theirs):
    monkeypatch.setattr(tracker, "get_user_persona", lambda u: {"preferences": {
        "target_titles": ["Graduate Software Engineer", "AI Engineer", "KTP Associate", "Data Scientist"]}})
    monkeypatch.setattr(tracker, "search_titles", lambda u: None)
    assert search_plan.in_their_field("u", role) is theirs


def test_no_role_is_in_the_field_of_a_profile_without_titles(monkeypatch):
    monkeypatch.setattr(tracker, "get_user_persona", lambda u: {})
    monkeypatch.setattr(tracker, "search_titles", lambda u: None)
    assert search_plan.in_their_field("u", "Software Engineer") is False
