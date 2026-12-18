"""The model's fit with each feed job, read in the background and used to rank the feed."""
import asyncio

import pytest
from conftest import make_job

from app import job_fit, jobs_db, tracker

AD = "We build trading systems in Python and C++. " * 10        # enough text to judge


def _verdict(score, level="ok", reason="Fits."):
    return {"fit_score": score, "level_match": level, "reasoning": reason, "matched_skills": ["Python"],
            "skill_gaps": []}


@pytest.fixture
def profiled(user):
    tracker.update_user_persona(user, {"skills": [{"category": "Languages", "skills": ["Python"]}], "preferences": {
        "target_titles": ["Software Engineer"], "preferred_locations": ["London"]}})
    return user


def test_waiting_jobs_are_new_ones_first_then_ones_judged_against_an_older_profile():
    jobs = [{"id": "a", "description": AD}, {"id": "b", "description": AD}, {"id": "c", "description": AD},
            {"id": "d", "description": "Short."}, {"id": "e", "description": AD}, {"id": "f", "description": AD}]
    fits = {"a": {"fit_score": 70, "profile_key": "old"},                       # stale
            "b": {"fit_score": 80, "profile_key": "now"},                       # done
            "e": {"fit_score": None, "tried_key": "now", "tries": 3},           # given up on
            "f": {"fit_score": 60, "profile_key": "old", "tried_key": "now", "tries": 1}}
    assert [j["id"] for j in job_fit.waiting(jobs, fits, "now")] == ["c", "a", "f"]


def test_a_miss_against_a_new_profile_keeps_the_old_score_as_old(profiled):
    tracker.store_job_fits(profiled, "v1", {"j1": _verdict(77)})
    tracker.store_job_fits(profiled, "v2", {}, missed=["j1", "j2"])
    tracker.store_job_fits(profiled, "v2", {}, missed=["j2"])
    fits = tracker.job_fits(profiled)
    assert fits["j1"]["fit_score"] == 77 and fits["j1"]["profile_key"] == "v1" and fits["j1"]["tries"] == 1
    assert fits["j2"]["fit_score"] is None and fits["j2"]["tries"] == 2
    tracker.store_job_fits(profiled, "v2", {"j1": _verdict(81)})
    j1 = tracker.job_fits(profiled)["j1"]
    assert (j1["fit_score"], j1["profile_key"], j1["tries"], j1["tried_key"]) == (81, "v2", 0, None)


def test_the_top_of_the_feed_is_scored_and_a_profile_change_rescored(profiled, ollama, monkeypatch):
    jobs_db.add_jobs([make_job("j1", "Software Engineer", "Acme", description=AD),
                      make_job("j2", "Quant Developer", "Beta", description=AD),
                      make_job("j3", "Data Engineer", "Gamma", description="Too short to judge.")])
    sent = []

    async def scores(jobs, persona):
        sent.append(sorted(j["title"] for j in jobs))
        return {str(j["id"]): _verdict(90 if j["company"] == "Beta" else 40) for j in jobs[:1]}
    monkeypatch.setattr(job_fit, "fit_scores", scores)

    assert asyncio.run(job_fit.score_user(profiled)) == (2, 1)
    assert sent == [["Quant Developer", "Software Engineer"]]            # not the job with no ad to read
    assert asyncio.run(job_fit.score_user(profiled)) == (1, 1)          # the one it missed, again
    assert asyncio.run(job_fit.score_user(profiled)) == (0, 0)          # nothing left

    tracker.update_user_persona(profiled, {"skills": [{"category": "Languages", "skills": ["Python", "C++"]}], "preferences": {
        "target_titles": ["Software Engineer"], "preferred_locations": ["London"]}})
    assert asyncio.run(job_fit.score_user(profiled))[0] == 2           # judged again against the new profile


def test_the_feed_ranks_a_scored_job_by_its_fit(profiled, client_for, ollama):
    jobs_db.add_jobs([make_job("j1", "Software Engineer", "Acme", description=AD),
                      make_job("j2", "Quant Developer", "Beta", description=AD)])
    ids = {j["company"]: j["id"] for j in jobs_db.get_jobs(limit=10)[0]}
    tracker.store_job_fits(profiled, "v1", {ids["Beta"]: _verdict(95, "strong", "Strong C++ and Python."),
                                            ids["Acme"]: _verdict(20, "reach")})
    jobs = client_for(profiled).get("/jobs").json()["jobs"]
    assert [(j["company"], j["fit_score"], j["fit_level"]) for j in jobs] == [("Beta", 95, "strong"),
                                                                             ("Acme", 20, "reach")]
    assert jobs[0]["fit_reason"] == "Strong C++ and Python."


def test_a_stretch_in_seniority_ranks_below_a_role_at_your_level_that_fits_a_little_less(profiled, client_for, ollama):
    jobs_db.add_jobs([make_job("j1", "Software Engineer", "Acme", description=AD),
                      make_job("j2", "Senior Software Engineer", "Beta", description=AD),
                      make_job("j3", "Platform Engineer", "Gamma", description=AD)])
    ids = {j["company"]: j["id"] for j in jobs_db.get_jobs(limit=10)[0]}
    tracker.store_job_fits(profiled, "v1", {ids["Beta"]: _verdict(88, "reach"), ids["Acme"]: _verdict(82, "strong"),
                                            ids["Gamma"]: _verdict(70, "ok")})
    jobs = client_for(profiled).get("/jobs").json()["jobs"]
    assert [(j["company"], j["fit_score"]) for j in jobs] == [("Acme", 82), ("Beta", 88), ("Gamma", 70)]


def test_fit_scoring_is_off_with_the_small_local_model(monkeypatch):
    monkeypatch.delenv("JOB_FIT_LLM", raising=False)
    monkeypatch.setenv("LLM_BACKEND", "ollama")
    assert not job_fit.enabled()
    monkeypatch.setenv("LLM_BACKEND", "azure")
    assert job_fit.enabled()
    monkeypatch.setenv("JOB_FIT_LLM", "0")
    assert not job_fit.enabled()
