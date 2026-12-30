"""The projects on a CV are chosen for the job before it is written (project_picks), and the writer uses exactly those."""
import asyncio
import json

import pytest

from app import agent, project_picks, tracker

JOB = {"job_id": "1", "title": "Data Engineer", "company": "Acme", "description": "Pipelines in Python and SQL.",
       "location": "London"}
NAMES = ["Alpha: Shop", "Bravo: Pipelines", "Charlie: Game", "Delta: Warehouse", "Echo: Site", "Foxtrot: Model"]


def _persona(names=NAMES, **extra) -> dict:
    return {"core_info": {"first_name": "Ada", "last_name": "Lovelace"}, "summary": "Graduate engineer.",
            "skills": [{"category": "Languages", "skills": ["Python"]}],
            "history": [{"employer": "Rootlayer Ltd", "title": "Engineer", "start_date": "05/2026", "is_current": True,
                         "achievements": ["Built the audit pipeline"]}],
            "projects": [{"name": n, "url": f"https://x.example/{i}", "problem_solved": f"{n} solves something real.",
                          "outcomes": f"{n} results.", "technologies": ["Python"]} for i, n in enumerate(names)], **extra}


def _scored(fits: dict[int, list[int]], count=len(NAMES), weights=(3, 2), evidence=3) -> str:
    return json.dumps({"needs": [{"need": f"need {i}", "weight": w} for i, w in enumerate(weights)],
                       "projects": [{"id": i, "fit": fits.get(i, [0] * len(weights)), "evidence": evidence,
                                     "match": min(10, 2 * sum(fits.get(i, [0]))), "like": [],
                                     "reason": f"Reason {i}." if i in fits else ""} for i in range(count)]})


def _cv(names) -> str:
    return json.dumps({"name": "Ada Lovelace", "summary": "Graduate engineer who builds pipelines.",
                       "skills": [{"category": "Languages", "items": ["Python"]}],
                       "experience": [{"title": "Engineer", "employer": "Rootlayer Ltd", "start_date": "05/2026",
                                       "end_date": "Present", "bullets": ["Built the audit pipeline"]}],
                       "projects": [{"name": n, "description": f"Tailored {n}.", "tech": ["Python"]} for n in names]})


@pytest.fixture
def llm(monkeypatch):
    class Fake:
        picks = "{}"
        cv = "{}"
        asked: list[tuple[str, str]] = []

    async def fake_llm(system, user, max_tokens=2048):
        Fake.asked.append((system, user))
        return Fake.picks if system == project_picks.SYSTEM else Fake.cv

    async def no_research(*args, **kwargs):
        return ""
    Fake.asked = []
    monkeypatch.setattr(agent, "_llm", fake_llm)
    monkeypatch.setattr(agent, "_research_company", no_research)
    return Fake


def _write(persona=None, **extra) -> dict:
    return asyncio.run(agent.execute_tool("generate_tailored_cv", {"job": JOB, "persona": persona or _persona(), **extra}))


def _rows(fits, match=5, evidence=3, like=()):
    return {i: {"fit": f, "match": match[i] if isinstance(match, list) else match, "like": set(like) if i == 0 else set(),
                "evidence": evidence[i] if isinstance(evidence, list) else evidence, "reason": ""} for i, f in enumerate(fits)}


def test_the_set_covers_different_needs_before_repeating_one():
    rows = _rows([[3, 0, 0], [3, 0, 0], [3, 0, 0], [3, 0, 0], [0, 2, 0], [0, 0, 2]])
    chosen, rest = project_picks.best_set([1 / 3] * 3, rows)
    assert {4, 5} <= set(chosen) and len(chosen) == 3
    assert chosen[0] == 0                       # the strongest leads
    assert sorted(chosen + rest) == list(range(6))


def test_the_job_as_a_whole_outweighs_ticking_a_side_need():
    rows = _rows([[3, 0], [3, 0], [0, 3]], match=[9, 9, 2])
    assert project_picks.best_set([0.7, 0.3], rows, size=2)[0] == [0, 1]


def test_two_near_identical_projects_dont_both_take_a_place():
    fits, match = [[3], [3], [2]], [8, 8, 6]
    assert project_picks.best_set([1.0], _rows(fits, match), size=2)[0] == [0, 1]
    assert project_picks.best_set([1.0], _rows(fits, match, like=[1]), size=2)[0] == [0, 2]


def test_evidence_settles_a_close_call_but_never_beats_fit():
    rows = _rows([[2], [2], [1], [3]], match=[6, 6, 3, 9], evidence=[1, 3, 3, 0])
    assert project_picks.best_set([1.0], rows, size=1)[0] == [3]
    assert project_picks.best_set([1.0], {k: rows[k] for k in (0, 1, 2)}, size=2)[0] == [1, 0]


def test_a_project_that_shows_nothing_the_job_needs_is_left_out():
    assert project_picks.best_set([1.0], _rows([[3], [3], [3], [0], [0], [0]]))[0] == [0, 1, 2]


def test_the_projects_are_read_twice_in_opposite_orders_and_one_reading_will_do(llm, monkeypatch):
    replies = [_scored({1: [3, 3], 0: [1, 1]}), "{}"]
    orders = []

    async def fake(system, user, max_tokens=2048):
        if system != project_picks.SYSTEM:
            return _cv([NAMES[1]])
        orders.append([p["id"] for p in json.loads(user.split("PROJECTS:\n")[1])])
        return replies[len(orders) - 1]
    monkeypatch.setattr(agent, "_llm", fake)
    assert _write()["project_choice"]["picks"][0]["name"] == NAMES[1]
    assert orders == [list(range(6)), list(range(6))[::-1]]


def test_the_writer_sees_and_uses_only_the_chosen_projects_in_order(llm):
    llm.picks = _scored({1: [3, 3], 3: [3, 2], 5: [2, 2], 0: [1, 1]})
    # The writer swaps the order, forgets Foxtrot and adds two that weren't chosen.
    llm.cv = _cv([NAMES[3], NAMES[1], NAMES[0], NAMES[2]])
    result = _write()
    assert [p["name"] for p in result["cv"]["projects"]] == [NAMES[1], NAMES[3], NAMES[5]]
    assert result["cv"]["projects"][0]["description"] == f"Tailored {NAMES[1]}."
    assert "Foxtrot: Model solves something real" in result["cv"]["projects"][2]["description"]   # the profile's own words
    writer = llm.asked[2][1]
    assert NAMES[5] in writer and NAMES[2] not in writer
    assert "already chosen for this job" in llm.asked[2][0] and "SELECT the 3 most relevant" not in llm.asked[2][0]
    choice = result["project_choice"]
    assert choice["picks"][0] == {"name": NAMES[1], "reason": "Reason 1."}
    assert {p["name"] for p in choice["others"]} == {NAMES[0], NAMES[2], NAMES[4]}
    assert "project_choice" not in result["cv"]


@pytest.mark.parametrize("reply", ["{}", "not json", json.dumps({"needs": [{"need": "x", "weight": 3}], "projects": []}),
                                   _scored({}), _scored({1: [3, 3]}, count=3)])
def test_unusable_scores_leave_the_choice_to_the_writer(llm, reply):
    llm.picks = reply
    llm.cv = _cv([NAMES[2], NAMES[4]])
    result = _write()
    assert [p["name"] for p in result["cv"]["projects"]] == [NAMES[2], NAMES[4], NAMES[0]]     # its two, and one more
    assert result["project_choice"] is None
    assert "SELECT the 3 most relevant" in llm.asked[2][0]


def test_a_failed_call_leaves_the_choice_to_the_writer(llm, monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("429")
    monkeypatch.setattr(project_picks, "_scores", lambda *a: pytest.fail("no reply to score"))
    real = agent._llm_json
    monkeypatch.setattr(agent, "_llm_json",
                        lambda **kw: broken() if kw.get("label") == "project_picks" else real(**kw))
    llm.cv = _cv([NAMES[2]])
    assert [p["name"] for p in _write()["cv"]["projects"]] == [NAMES[2], NAMES[0], NAMES[1]]


def test_nothing_is_asked_when_there_is_nothing_to_choose(llm):
    llm.cv = _cv(NAMES[:2])
    result = _write(_persona(NAMES[:3]))
    assert len(llm.asked) == 1 and result["project_choice"] is None


def test_the_employers_own_product_and_turned_off_projects_are_never_offered(llm):
    persona = _persona(NAMES + ["Rootlayer", "Hidden: Tool"])
    persona["projects"][-1]["not_in_documents"] = True
    llm.picks = _scored({1: [3, 3]})
    llm.cv = _cv([NAMES[1]])
    _write(persona)
    offered = llm.asked[0][1].split("PROJECTS:")[1]
    assert "Rootlayer" not in offered and "Hidden" not in offered and NAMES[0] in offered


def test_a_swap_uses_the_projects_asked_for(llm):
    llm.cv = _cv([NAMES[0], NAMES[4]])
    result = _write(projects=[NAMES[4], NAMES[0], "Not mine", NAMES[4]])
    assert len(llm.asked) == 1                                    # nothing to score
    assert [p["name"] for p in result["cv"]["projects"]] == [NAMES[4], NAMES[0], NAMES[1]]    # the open place is filled
    assert len(result["project_choice"]["others"]) == 3


def test_a_cv_always_has_three_projects(llm):
    # Only one shows anything the job needs, and the writer leaves two out.
    llm.picks = _scored({1: [3, 3]})
    llm.cv = _cv([NAMES[1]])
    names = [p["name"] for p in _write(_persona())["cv"]["projects"]]
    assert names[0] == NAMES[1] and len(set(names)) == 3
    # No choice was made, or there was none to make, and the writer returned fewer.
    llm.picks = "{}"
    assert len(_write(_persona())["cv"]["projects"]) == 3
    assert len(_write(_persona(NAMES[:3]))["cv"]["projects"]) == 3
    # The profile has only two.
    assert len(_write(_persona(NAMES[:2]))["cv"]["projects"]) == 2


def test_the_letter_leads_with_the_cvs_first_project(llm):
    llm.cv = json.dumps({"paragraphs": ["Foxtrot was hard.", "Then Bravo."]})
    asyncio.run(agent.execute_tool("generate_cover_letter", {"job": JOB, "persona": _persona(),
                                                             "projects": ["Foxtrot", NAMES[1]]}))
    sent = llm.asked[0][1]
    assert f"for paragraph 1 and the first proof (a job of theirs instead, if one is clearly closer): {NAMES[5]}" in sent
    assert f"for the second proof: {NAMES[1]}" in sent


def test_a_run_shows_why_each_project_is_there(tmp_path, monkeypatch):
    monkeypatch.setattr(tracker, "_DB_PATH", str(tmp_path / "a.db"))
    tracker.init_db()
    run_id = tracker.start_autopilot_run("u", {"id": "1", "title": "T", "company": "C", "url": "https://x"}, "ready")
    picks = [{"name": NAMES[1], "reason": "Reason 1."}]
    tracker.update_autopilot_run(run_id, user_id="u", documents={"cv": {}, "project_choice": {"picks": picks, "others": []}})
    assert tracker.get_autopilot_run("u", run_id)["project_picks"] == picks
    tracker.update_autopilot_run(run_id, user_id="u", documents={"cv": {}, "project_choice": None})
    assert tracker.get_autopilot_run("u", run_id)["project_picks"] == []


def test_a_readings_own_set_settles_close_scores():
    rows = _rows([[2], [2], [2]], match=[6, 6, 6])
    for i, share in ((0, 0.0), (1, 1.0), (2, 0.5)):
        rows[i]["in_set"] = share
    assert project_picks.best_set([1.0], rows, size=2)[0] == [1, 2]


def test_the_set_named_in_a_reply_is_read_and_a_bad_one_ignored():
    reply = json.loads(_scored({1: [3, 3], 0: [1, 1]}))
    for named, expected in (([1, "3", 99, "x"], {1, 3}), ("1, 3", set()), (None, set())):
        _, rows = project_picks._scores({**reply, "set": named}, len(NAMES))
        assert {i for i, r in rows.items() if r["in_set"]} == expected
