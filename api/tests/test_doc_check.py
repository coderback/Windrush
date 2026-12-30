"""Document checks: keywords against the ad, claims the persona doesn't back, style, ATS read-back."""
import asyncio
import copy
import json

import pytest

from app import agent, doc_check, project_picks, tracker
from tests.test_documents import GRADUATE, needs_weasyprint

AD = {
    "title": "Graduate Backend Engineer",
    "company": "Northwind Labs",
    "description": "You'll build Python and FastAPI services on PostgreSQL, deployed with Docker and Kubernetes. "
                   "Experience with Redis or Kafka is a plus. Our team of 40 engineers ships daily.",
}


# A CV has a summary only when the job calls for one (cv_layout.wants_summary).
SUMMARY_AD = {**AD, "description": AD["description"] + " Your CV should open with a personal profile."}


def _cv(**changes) -> dict:
    cv = agent._persona_to_cvdoc(copy.deepcopy(GRADUATE))
    cv.update(changes)
    return cv


# ── Matching terms and numbers ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text, expected", [
    ("REST APIs in Python", {"REST", "Python"}),
    ("the rest of the team", set()),                       # an ordinary word, not REST
    ("JavaScript, not Java", {"JavaScript", "Java"}),
    ("PostgreSQL and MySQL", {"PostgreSQL", "MySQL"}),     # no bare SQL inside either name
    ("Postgres with k8s", {"PostgreSQL", "Kubernetes"}),   # aliases map to one name
    ("Go and gRPC; the go-live date", {"Go"}),
    ("GitHub Actions", {"GitHub Actions"}),                # not Git
    ("C++ and C# on .NET", {"C++", "C#", ".NET"}),
    ("Next, we ship", set()),
])
def test_terms_are_matched_as_whole_names(text, expected):
    assert doc_check.terms_in(text) == expected


def test_numbers_skip_years_and_dates_and_read_units():
    found = dict(doc_check.numbers_in("From 06/2024 in 2024: 40k readings, 52% to 81%, £2m, 2,500 users, 10x, "
                                      "300+ people, GPT-4 on S3"))
    assert found == {"40k": 40_000, "52%": 52, "81%": 81, "£2m": 2_000_000, "2,500": 2500, "10x": 10, "300+": 300}


# ── Keywords ──────────────────────────────────────────────────────────────────────────────────

def test_keywords_split_into_shown_worth_adding_and_gaps():
    cv = _cv(summary="Computer Science graduate who builds Python and FastAPI services.", experience=[], projects=[])
    cv["skills"] = [{"category": "Backend", "items": ["Python", "FastAPI", "PostgreSQL"]}]
    kw = doc_check.check_keywords("cv", cv, GRADUATE, AD)
    assert kw["matched"] == ["FastAPI", "PostgreSQL", "Python"]
    # Docker and Redis are in the persona, so the CV can show them; Kubernetes and Kafka are real gaps.
    assert kw["missing_have"] == ["Docker", "Redis"]
    assert kw["gaps"] == ["Kafka", "Kubernetes"]
    assert kw["score"] == 60                                # 3 of the 5 the candidate has


PHRASES_AD = {**AD, "description": "You care about API design and data modelling, and will run our data pipelines."}


@pytest.mark.parametrize("bullet, expected", [
    ("Designed a PostgreSQL database with a 10-table star schema.", ["data modelling"]),
    ("Built three REST APIs, with importers that ingest food data nightly.", ["API design", "data pipelines"]),
    ("Led the API design for three services.", []),            # said already
    ("Ran workshops with patients.", []),                      # nothing on the CV shows the work
])
def test_an_ads_set_phrase_is_asked_for_only_where_the_cv_shows_the_work(bullet, expected):
    cv = _cv(summary="Graduate who builds APIs.", projects=[], skills=[])   # a summary alone proves nothing
    cv["experience"] = [{"title": "Engineer", "employer": "Acme", "bullets": [bullet]}]
    found = doc_check.check_phrases(cv, PHRASES_AD)
    assert [f["value"] for f in found] == expected
    assert all(f["field"] == "experience.0.bullets.0" for f in found)
    assert doc_check.check_phrases(cv, {**AD, "description": "You'll write Python."}) == []


# ── Facts ─────────────────────────────────────────────────────────────────────────────────────

def test_claims_the_persona_backs_are_not_flagged():
    cv = _cv()
    cv["experience"][0]["bullets"] = ["Built a FastAPI service ingesting 40k sensor readings a day into PostgreSQL, "
                                      "and cut dashboard load time from 6 s to 1.5 s with Redis caching."]
    assert doc_check.check_facts("cv", cv, GRADUATE, AD) == []


def test_invented_numbers_technologies_employers_and_projects_are_flagged():
    cv = _cv()
    cv["experience"][0]["bullets"] = ["Cut latency by 35% by moving the service to Kubernetes."]
    cv["experience"].append({"title": "Engineer", "employer": "Initech", "bullets": []})
    cv["projects"].append({"name": "Quantum Ledger", "description": "A ledger.", "tech": ["Rust"]})
    found = {(f["kind"], f["value"]) for f in doc_check.check_facts("cv", cv, GRADUATE, AD)}
    assert found == {("number", "35%"), ("technology", "Kubernetes"), ("employer", "Initech"),
                     ("project", "Quantum Ledger"), ("technology", "Rust")}


def test_a_letter_may_quote_the_ad():
    letter = {"paragraphs": ["Your team of 40 engineers runs Kubernetes, and I have shipped FastAPI services.",
                             "I raised test coverage to 95%."]}
    found = [(f["kind"], f["value"]) for f in doc_check.check_facts("cover_letter", letter, GRADUATE, AD)]
    # The ad's own number and stack are fine to mention; a coverage figure the persona lacks isn't.
    assert found == [("number", "95%")]


def test_findings_name_the_field_they_are_in():
    cv = _cv()
    cv["summary"] = "Graduate with 7 years of Kotlin."
    f = doc_check.check_facts("cv", cv, GRADUATE, AD)
    assert {(x["field"], x["label"], x["value"]) for x in f} == {("summary", "Summary", "7"), ("summary", "Summary", "Kotlin")}


def test_machine_sounding_words_are_flagged():
    letter = {"paragraphs": ["I leveraged robust pipelines.", "A seamless handover."]}
    words = [(f["field"], f["value"].lower()) for f in doc_check.check_style("cover_letter", letter)]
    assert words == [("paragraphs.0", "leveraged"), ("paragraphs.0", "robust"), ("paragraphs.1", "seamless")]


# ── Endpoint and ATS read-back ────────────────────────────────────────────────────────────────

def test_check_endpoint_uses_the_signed_in_persona(client, user):
    tracker.update_user_persona(user, copy.deepcopy(GRADUATE))
    cv = _cv()
    cv["experience"][0]["bullets"] = ["Shipped 12 releases."]
    r = client.post("/documents/check", json={"type": "cv", "doc": cv, "job": AD, "ats": False})
    assert r.status_code == 200
    body = r.json()
    assert [(f["kind"], f["value"]) for f in body["facts"]] == [("number", "12")]
    assert "Kubernetes" in body["keywords"]["gaps"]
    assert body["ats"] is None
    assert client.post("/documents/check", json={"type": "memo", "doc": {}}).status_code == 400


@needs_weasyprint
def test_ats_reads_the_cv_back_from_its_pdf():
    report = doc_check.check_ats("cv", {**_cv(), "seniority": "junior"})
    by_name = {c["check"]: c for c in report["checks"]}
    assert all(c["ok"] for c in report["checks"]), report
    assert {"Text can be read", "Your name is at the top", "Email can be read", "Phone can be read",
            "Standard section headings, in order", "Every skill reads back", "Role dates read back",
            "Fits on 1 page"} <= set(by_name)
    assert report["pages"] == 1


@needs_weasyprint
def test_ats_a_simple_parser_reads_each_skill_whole():
    # Kerned pairs ("AW", "V,") once read back from the PDF as "A WS" and "OpenCV ,", which a keyword search misses.
    # No certificates: the fixture's "AWS Cloud Practitioner" would otherwise supply a whole "AWS".
    cv = _cv(certifications=[], skills=[{"category": "Tools", "items": ["Docker", "AWS", "OpenCV", "Numba JIT", "Azure"]}])
    by_name = {c["check"]: c for c in doc_check.check_ats("cv", cv)["checks"]}
    assert by_name["Skills read back whole"]["ok"], by_name["Skills read back whole"]


def test_a_split_skill_is_caught_by_the_whole_word_read():
    simple = doc_check._spaced("Tools: Docker, A WS,\nOpenCV ,  JavaScript, laws")
    assert not doc_check._has_word(simple, "aws")
    assert not doc_check._has_word(simple, "java")
    assert doc_check._has_word(simple, "docker") and doc_check._has_word(simple, "opencv")


@needs_weasyprint
def test_ats_reads_the_letter_back():
    letter = {"candidate_name": "Sam Okafor", "salutation": "Dear Hiring Manager,", "signoff": "Yours faithfully,",
              "paragraphs": ["I build backend services that keep working under uneven load. " * 3,
                             "Northwind's logistics APIs are the kind of problem I want to work on. " * 3]}
    report = doc_check.check_ats("cover_letter", letter)
    assert all(c["ok"] for c in report["checks"]), report


# ── Generation: skills top-up and the targeted revision ──────────────────────────────────────

@pytest.fixture
def replies(monkeypatch):
    """The model's replies in order (one per call); the prompts it was sent are kept too."""
    import asyncio as _asyncio  # noqa: F401

    class Q:
        queue: list[str] = []
        prompts: list[str] = []

    async def fake_llm(system, user, max_tokens=2048):
        if system == project_picks.SYSTEM:       # which projects: test_project_picks
            return "{}"
        Q.prompts.append(system + "\n" + user)
        return Q.queue.pop(0) if Q.queue else "{}"

    async def no_research(*args, **kwargs):
        return ""
    monkeypatch.setattr(agent, "_llm", fake_llm)
    monkeypatch.setattr(agent, "_research_company", no_research)
    return Q


# Three projects, as every CV has: a revision that doesn't return the same ones is turned away.
_PROJECTS = [{"name": "Pantry Planner", "description": "A meal planner matching 12,000 recipes.", "tech": ["FastAPI"]},
             {"name": "Rail Delay Forecaster", "description": "Predicts delays at commuter stations.", "tech": []},
             {"name": "Chess Engine · Personal project", "description": "A chess engine in Java.", "tech": ["Java"]}]


def _model_cv(bullet: str) -> dict:
    return {
        "name": "Sam Okafor", "headline": "", "contact": {},
        "summary": "Computer Science graduate who builds Python and FastAPI services.",
        "skills": [{"category": "Languages", "items": ["Python", "TypeScript", "Java", "SQL"]},
                   {"category": "Backend", "items": ["FastAPI", "Node.js", "Spring Boot"]},
                   {"category": "Frontend", "items": ["React", "Next.js", "Tailwind CSS"]},
                   {"category": "Data", "items": ["PostgreSQL", "pandas"]},
                   {"category": "Testing", "items": ["pytest", "Jest", "Playwright"]},
                   {"category": "Tools", "items": ["Git", "GitHub Actions", "CI/CD"]}],
        "experience": [{"title": "Software Engineering Intern", "employer": "Brightwave Analytics",
                        "start_date": "06/2024", "end_date": "09/2024", "bullets": [bullet]}],
        "education": [], "certifications": [],
        "projects": copy.deepcopy(_PROJECTS),
    }


def _text_reply(bullet: str) -> str:
    return json.dumps({"summary": "Computer Science graduate who builds Python and FastAPI services.",
                       "experience": [{"title": "Software Engineering Intern", "employer": "Brightwave Analytics",
                                       "bullets": [bullet]}],
                       "projects": _PROJECTS})


def _generate_cv() -> dict:
    return asyncio.run(agent.execute_tool("generate_tailored_cv", {"job": AD, "persona": GRADUATE}))["cv"]


def test_skills_the_ad_wants_and_the_candidate_has_are_added(replies):
    replies.queue = [json.dumps(_model_cv("Built a FastAPI service ingesting 40k readings a day into PostgreSQL."))]
    cv = _generate_cv()
    rows = {g["category"]: g["items"] for g in cv["skills"]}
    # The ad asks for Docker and Redis; the profile lists both (Cloud, Data), the model left them out.
    assert "Redis" in rows["Data"]
    assert any("Docker" in items for items in rows.values())
    assert not any("Kubernetes" in items or "Kafka" in items for items in rows.values())   # real gaps stay out
    assert not any("scikit-learn" in items for items in rows.values())     # still the model's choice, topped up
    assert len(replies.prompts) == 1                         # nothing flagged, so no revision call


def test_an_invented_figure_is_revised_away(replies):
    replies.queue = [json.dumps(_model_cv("Cut API latency by 35% with Redis caching.")),
                     _text_reply("Cut dashboard load time from 6 s to 1.5 s with Redis caching.")]
    cv = _generate_cv()
    assert cv["experience"][0]["bullets"] == ["Cut dashboard load time from 6 s to 1.5 s with Redis caching."]
    assert "35%" in replies.prompts[1] and "isn't in your persona" in replies.prompts[1]


def test_a_revision_that_invents_something_new_is_dropped(replies):
    replies.queue = [json.dumps(_model_cv("Cut API latency by 35% with Redis caching.")),
                     _text_reply("Cut API latency with Redis caching across 9 services.")]
    cv = _generate_cv()
    assert cv["experience"][0]["bullets"] == ["Cut API latency by 35% with Redis caching."]   # original kept


def test_a_revision_in_the_wrong_shape_is_dropped(replies):
    replies.queue = [json.dumps(_model_cv("Cut API latency by 35% with Redis caching.")), json.dumps({"summary": "x"})]
    assert _generate_cv()["experience"][0]["bullets"] == ["Cut API latency by 35% with Redis caching."]


def test_the_most_relevant_role_keeps_a_third_bullet(replies):
    bullets = ["Built a FastAPI service ingesting 40k readings a day into PostgreSQL.",
               "Wrote tests for the ingestion service in Python.",
               "Documented the service's API for the analytics team."]
    model = _model_cv(bullets[0])
    model["experience"][0]["bullets"] = bullets
    replies.queue = [json.dumps(model)]
    assert _generate_cv()["experience"][0]["bullets"] == bullets
    assert "up to 3 for the ONE role" in replies.prompts[0]


def test_a_cv_is_told_the_ads_phrases_and_asked_to_say_one_it_shows(replies):
    before = "Designed a PostgreSQL schema for sensor readings."
    after = "Designed a PostgreSQL schema, including the data modelling for sensor readings."
    replies.queue = [json.dumps(_model_cv(before)), _text_reply(after)]
    job = {**AD, "description": "Data modelling matters here."}
    result = asyncio.run(agent.execute_tool("generate_tailored_cv", {"job": job, "persona": GRADUATE}))
    assert "THE AD'S OWN PHRASES: data modelling." in replies.prompts[0]
    assert "“data modelling” once" in replies.prompts[1] and "leave it exactly as it is" in replies.prompts[1]
    assert "(“Designed a PostgreSQL schema for sensor readings.…”)" in replies.prompts[1]    # which bullet it means
    assert result["cv"]["experience"][0]["bullets"] == [after]


def _revised(cv: dict, reply: dict, replies, findings: list[dict]) -> dict:
    replies.queue = [json.dumps(reply)]
    return asyncio.run(agent._revise_cv_text(cv, findings, {}, PHRASES_AD))


def _two_entry_cv(first: str, second: str, project: str, tech: list[str], summary: str = "Graduate.") -> dict:
    return {"summary": summary, "experience": [{"title": "Engineer", "employer": "Acme", "bullets": [first, second]}],
            "projects": [{"name": "Thesis", "description": project, "tech": tech}]}


def test_adding_a_phrase_changes_no_other_line(replies):
    cv = _two_entry_cv("Designed a PostgreSQL schema for readings.", "Led development of the tests.",
                       "Owned the engine.", ["TanStack Query"])
    said = "Designed a PostgreSQL schema, including the data modelling for readings."
    reply = _two_entry_cv(said, "Developed the tests.", "Handled the engine.", ["React Query"], "A keen graduate.")
    found = doc_check.check_phrases(cv, {**AD, "description": "Data modelling matters here."})
    assert _revised(cv, reply, replies, found) == _two_entry_cv(said, "Led development of the tests.", "Owned the engine.",
                                                                ["TanStack Query"])


@pytest.mark.parametrize("after", [
    "Did the data modelling for readings in PostgreSQL.",                   # takes "Designed" away
    "Led and designed the data modelling for readings in PostgreSQL.",      # claims more
])
def test_a_phrase_that_changes_the_candidates_part_is_dropped(replies, after):
    cv = _two_entry_cv("Designed a PostgreSQL schema for readings.", "Wrote the tests.", "A planner.", [])
    found = doc_check.check_phrases(cv, {**AD, "description": "Data modelling matters here."})
    assert _revised(cv, _two_entry_cv(after, "Wrote the tests.", "A planner.", []), replies, found) == cv
    # The same words are fine when the line had something else wrong with it.
    found.append({**found[0], "kind": "word", "value": "schema", "message": "", "fields": None})
    assert _revised(cv, _two_entry_cv(after, "Wrote the tests.", "A planner.", []), replies, found) != cv


def test_a_phrase_can_go_in_any_line_that_shows_the_work_but_takes_no_bullet_out(replies):
    cv = _two_entry_cv("Designed a schema for readings.", "Built a data model for users.", "A planner.", [])
    said = "Built a data model for users, including the data modelling for roles."
    found = doc_check.check_phrases(cv, {**AD, "description": "Data modelling matters here."})
    reply = _two_entry_cv("Designed a schema for readings.", said, "A planner.", [])
    assert _revised(cv, reply, replies, found) == reply
    reply["experience"][0]["bullets"] = [said]
    assert _revised(cv, reply, replies, found) == cv


def test_a_role_that_has_to_credit_others_may_say_so_in_any_bullet(replies):
    cv = _two_entry_cv("Wrote the tests.", "Ran the demo.", "A planner.", [])
    reply = _two_entry_cv("Wrote the tests.", "Ran the demo with a teammate.", "A planner.", [])
    found = [{"kind": "credit", "field": "experience.0.bullets.0", "label": "Experience: Acme", "value": "Acme: shared work",
              "message": "it doesn't say Acme was shared work"}]
    assert _revised(cv, reply, replies, found) == reply


def test_an_ad_without_a_set_phrase_adds_nothing_to_the_prompt(replies):
    replies.queue = [json.dumps(_model_cv("Designed a PostgreSQL schema for sensor readings."))]
    asyncio.run(agent.execute_tool("generate_tailored_cv", {"job": AD, "persona": GRADUATE}))
    assert "OWN PHRASES" not in replies.prompts[0] and len(replies.prompts) == 1


def test_a_letter_with_a_flagged_word_is_revised(replies):
    first = {"salutation": "Dear Hiring Manager,", "signoff": "Yours faithfully,", "headline": "Graduate",
             "paragraphs": ["As a graduate I leverage FastAPI daily.", "Your team of 40 engineers ships daily."]}
    replies.queue = [json.dumps(first),
                     json.dumps({"paragraphs": ["As a graduate I use FastAPI daily.", "Your team of 40 engineers ships daily."]})]
    letter = asyncio.run(agent.execute_tool("generate_cover_letter", {"job": AD, "persona": GRADUATE}))["letter"]
    assert letter["paragraphs"] == ["As a graduate I use FastAPI daily.",
                                    f"Your team of 40 engineers ships daily. {agent._CLOSING_LINE}"]


def test_job_ad_vocabulary_doesnt_rank_a_project_first():
    job = {"title": "Graduate Developer", "description": "Our global teams value communication and quality. Apply for "
           "this career in London: the application process, job requirements and hiring. You will price options."}
    careers = {"name": "Careers", "problem_solved": "A job search and application process for global teams, on quality "
               "and communication.", "outcomes": "Career and hiring requirements in London.", "technologies": []}
    options = {"name": "Pricer", "problem_solved": "Options pricing.", "outcomes": "", "technologies": []}
    assert agent._rank_projects_by_relevance(job, [careers, options])[0]["name"] == "Pricer"


def _with_barred_project() -> dict:
    persona = copy.deepcopy(GRADUATE)
    persona["projects"] = [{"name": "Windrush: Career Advisor", "problem_solved": "FastAPI Python services.",
                            "outcomes": "", "technologies": ["FastAPI", "Python"], "not_in_opening": True},
                           {"name": "Pantry Planner", "problem_solved": "A meal planner.", "outcomes": "", "technologies": []}]
    return persona


def test_the_letter_opens_on_the_best_project_the_candidate_allows_there(replies):
    opening = "I'm a graduate, and I built Pantry Planner."
    replies.queue = [json.dumps({"paragraphs": [opening, "Windrush used FastAPI."]})]
    letter = asyncio.run(agent.execute_tool("generate_cover_letter", {"job": AD, "persona": _with_barred_project()}))["letter"]
    assert letter["paragraphs"][0] == opening
    assert "is clearly closer): Pantry Planner" in replies.prompts[0]
    assert "OTHER PROJECTS CLOSE TO THE AD, for the second proof: Windrush: Career Advisor" in replies.prompts[0]
    assert "Do NOT name Windrush in the first paragraph." in replies.prompts[0]
    assert len(replies.prompts) == 1                         # naming it as evidence isn't an issue, so no revision


def test_a_gap_is_told_to_the_candidate_not_the_employer(replies):
    replies.queue = [json.dumps({"paragraphs": ["I use FastAPI at work.", "I haven't used Kubernetes yet."],
                                 "gaps": ["Kubernetes", "FastAPI", "", 7]}),
                     json.dumps({"paragraphs": ["I use FastAPI at work.", "I deploy with Docker."]})]
    result = asyncio.run(agent.execute_tool("generate_cover_letter", {"job": AD, "persona": GRADUATE}))
    assert result["gaps"] == ["Kubernetes"]                       # FastAPI is in the profile: the model missed it
    assert "Kubernetes" not in json.dumps(result["letter"]["paragraphs"])
    assert "say nothing in the letter about what the candidate hasn't done" in replies.prompts[0]
    assert "points out something you lack" in replies.prompts[1]


@pytest.mark.parametrize("text, found", [
    ("I haven't used dbt yet.", ["I haven't"]),
    ("I haven\u2019t worked with Elixir.", ["I haven\u2019t"]),
    ("I'd be new to Go, and I have no experience of Rust.", ["I'd be new to", "no experience"]),
    ("I tested it on matches it hadn't seen, and the scores haven't moved.", []),
    ("I've built APIs in Python and I'd learn Ruby on the job.", []),
])
def test_talk_of_what_the_candidate_lacks_is_found(text, found):
    assert [f["value"] for f in doc_check.check_gap_talk({"paragraphs": [text]})] == found


def test_the_letter_is_built_on_the_candidates_own_reason(replies):
    reason = "I went to your  talk on 640 ferry routes"
    replies.queue = [json.dumps({"paragraphs": ["I'm a graduate, and I went to your talk on 640 ferry routes.", "I use FastAPI."]})]
    letter = asyncio.run(agent.execute_tool("generate_cover_letter",
                                            {"job": AD, "persona": GRADUATE, "reason": reason}))["letter"]
    assert "WANTING THIS JOB: I went to your talk on 640 ferry routes" in replies.prompts[0]
    assert "their OWN REASON" in replies.prompts[0]
    assert not any(opening in replies.prompts[0] for opening in agent._LETTER_OPENINGS.values())
    # The number is theirs, so no check asks for it to come out, here or on the page.
    assert len(replies.prompts) == 1 and doc_check.check_facts("cover_letter", letter, GRADUATE, AD) == []


@pytest.mark.parametrize("text, found", [
    ("The hardest part wasn't training the model.", ["The hardest part"]),
    ("The most difficult challenge was timing.", ["The most difficult challenge"]),
    ("Two projects demonstrate the care I'd bring.", ["Two projects demonstrate", "care I'd bring"]),
    ("Both projects show the same discipline.", ["Both projects show", "same discipline"]),
    ("That\u2019s the approach I\u2019d bring to your team.", ["approach I\u2019d bring"]),
    ("That is what draws me to Northwind.", ["draws me to"]),
    ("I'd like to do that same work at Northwind.", ["do that same work"]),
    ("I'd like to do similar work at Northwind.", ["do similar work"]),
    ("I worked hard on part of the API, and two projects use it at the same time.", []),
    ("The same approach failed twice, so I went with Ridge.", ["same approach"]),
    ("I looked into it, and none of the features matched.", []),
])
def test_stock_phrases_in_a_letter_are_found(text, found):
    assert [f["value"] for f in doc_check.check_stock({"paragraphs": [text]})] == found


def test_a_letter_with_a_stock_phrase_is_revised(replies):
    replies.queue = [json.dumps({"paragraphs": ["The hardest part of Pantry Planner was timing.", "I use FastAPI."]}),
                     json.dumps({"paragraphs": ["Pantry Planner kept timing out, so I cached it.", "I use FastAPI."]})]
    letter = asyncio.run(agent.execute_tool("generate_cover_letter", {"job": AD, "persona": GRADUATE}))["letter"]
    assert letter["paragraphs"][0] == "Pantry Planner kept timing out, so I cached it."
    assert "is a stock phrase" in replies.prompts[1]


def test_a_critique_that_brings_a_stock_phrase_in_is_dropped():
    before = {"paragraphs": ["I cached the results, so the page loads in time."]}
    after = {"paragraphs": ["I cached the results. The hardest part was timing."]}
    assert agent._critique_holds("cover_letter", before, before, GRADUATE, AD)
    assert not agent._critique_holds("cover_letter", before, after, GRADUATE, AD)


def test_letters_open_in_different_ways_but_a_job_keeps_its_own():
    jobs = [{"title": "Graduate Developer", "company": f"Company {n}"} for n in range(40)]
    openings = [agent._letter_opening(j) for j in jobs]
    assert set(openings) == set(agent._LETTER_OPENINGS)
    assert openings == [agent._letter_opening(j) for j in jobs]
    # The ending varies on its own, so letters that open alike don't all end alike.
    assert {(agent._letter_opening(j), agent._letter_close(j)) for j in jobs} == {
        (o, c) for o in agent._LETTER_OPENINGS for c in agent._LETTER_CLOSES}


@pytest.mark.parametrize("ending, stock", [
    ("I'd like to ask how the team checks a model trained on one competition.", True),
    ("I'd be interested to hear how the team tests a new feature.", True),
    ("I’d like to talk about how I’d test a feature before release.", True),
    ("If useful, I'd be happy to talk through how I'd test it.", True),
    (f"I'd like to learn how to turn a forecast into advice a competition can use. {agent._CLOSING_LINE}", False),
])
def test_a_letter_ends_on_the_job_not_on_a_question_for_the_team(ending, stock):
    assert bool(doc_check.check_stock({"paragraphs": ["I built a forecaster.", ending]})) is stock


def test_the_letter_is_told_how_to_end(replies):
    asyncio.run(agent.execute_tool("generate_cover_letter", {"job": AD, "persona": GRADUATE}))
    assert agent._LETTER_CLOSES[agent._letter_close(AD)] in replies.prompts[0] and agent._CLOSING_RULES in replies.prompts[0]
    # It comes back to what the opening said; an ending on something new read as if from nowhere.
    assert "NOTHING the letter hasn't already mentioned" in agent._CLOSING_RULES and "hasn't named yet" not in replies.prompts[0]
    assert "never over 30" in agent._CLOSING_RULES and "more than 30 words" in agent._LETTER_RUBRIC


@pytest.mark.parametrize("paragraphs, kinds", [
    (["Northwind Labs helps shops ship faster. I'm a graduate and I built an API."], ["employer_first"]),
    (["I built an API for shops. I'd like to do that at Northwind."], ["who"]),
    (["I built an API at BrightWorks and I'd like to build yours."], []),                # their employer says who
    (["I\u2019m a Computer Science graduate, and I\u2019d like to build APIs.", "I'd like to help."], ["wish"]),
    (["I'm a graduate, and I use FastAPI."], []),
    (["I'm a graduate who can build Python and FastAPI services on PostgreSQL, deployed with Docker."], ["echo"]),
    (["I'm a graduate.", "I use FastAPI.", "Shops need tools that work. I want to build them."], ["employer_first"]),
    (["I'm a graduate.", "I use Python and FastAPI services on PostgreSQL, deployed with care.", "I want to help."], []),
])
def test_an_opening_or_ending_that_could_be_anyones_is_found(paragraphs, kinds):
    persona = {**GRADUATE, "history": [{"title": "Intern", "employer": "BrightWorks"}]}
    assert [f["kind"] for f in doc_check.check_letter_ends({"paragraphs": paragraphs}, persona, AD)] == kinds


def test_applying_for_a_graduate_job_doesnt_say_who_is_writing():
    letter = {"paragraphs": ["I'd like the Graduate Backend Engineer job."]}
    assert [f["kind"] for f in doc_check.check_letter_ends(letter, GRADUATE, AD)] == ["who"]
    assert doc_check.check_letter_ends(letter, {}, AD) == []       # an empty profile has nothing to say


def test_a_letter_that_opens_on_the_employer_is_revised(replies):
    better = "I'm a graduate who built a meal planner, and I'd like to build Northwind's services."
    replies.queue = [json.dumps({"paragraphs": ["Northwind Labs builds services for shops.", "I use FastAPI."]}),
                     json.dumps({"paragraphs": [better, "I use FastAPI."]})]
    letter = asyncio.run(agent.execute_tool("generate_cover_letter", {"job": AD, "persona": GRADUATE}))["letter"]
    assert letter["paragraphs"][0] == better
    assert "leaves the candidate out" in replies.prompts[1] and "doesn't say who is writing" in replies.prompts[1]


def test_a_letter_opening_on_a_barred_project_is_revised(replies):
    replies.queue = [json.dumps({"paragraphs": ["I'm a graduate and built Windrush.", "Pantry Planner too."]}),
                     json.dumps({"paragraphs": ["I'm a graduate and built Pantry Planner.", "Windrush too."]})]
    letter = asyncio.run(agent.execute_tool("generate_cover_letter", {"job": AD, "persona": _with_barred_project()}))["letter"]
    assert letter["paragraphs"][0] == "I'm a graduate and built Pantry Planner."
    assert "open on Pantry Planner instead" in replies.prompts[1]


# ── Critique and revise (writing quality) ─────────────────────────────────────────────────────

@pytest.fixture
def critique(monkeypatch, replies):
    monkeypatch.setattr(agent, "_DOC_CRITIQUE", {"cv", "letter"})
    return replies


GOOD_BULLET = "Built a FastAPI service ingesting 40k readings a day into PostgreSQL."


def _critique_reply(summary: str, bullet: str = GOOD_BULLET, issues=("Summary misses the ad's FastAPI focus",)) -> str:
    text = json.loads(_text_reply(bullet))
    text["summary"] = summary
    return json.dumps({"issues": list(issues), "revised": text})


def _generate(kind: str):
    tool = "generate_tailored_cv" if kind == "cv" else "generate_cover_letter"
    return asyncio.run(agent.execute_tool(tool, {"job": SUMMARY_AD, "persona": GRADUATE}))


def test_a_critique_rewrite_that_holds_up_is_kept(critique):
    better = "Computer Science graduate building Python and FastAPI services on PostgreSQL."
    critique.queue = [json.dumps(_model_cv(GOOD_BULLET)), _critique_reply(better)]
    out = _generate("cv")
    assert out["cv"]["summary"] == better
    assert out["review"] == {"issues": ["Summary misses the ad's FastAPI focus"], "kept": True}
    assert "demanding recruiter" in critique.prompts[1] and "RELEVANCE" in critique.prompts[1]


def test_a_critique_rewrite_that_invents_a_claim_is_dropped(critique):
    critique.queue = [json.dumps(_model_cv(GOOD_BULLET)),
                      _critique_reply("Graduate who cut latency by 35% with FastAPI.")]
    out = _generate("cv")
    assert out["cv"]["summary"] == "Computer Science graduate who builds Python and FastAPI services."
    assert out["review"]["kept"] is False


def test_a_critique_rewrite_that_runs_long_is_dropped(critique):
    long_summary = "Computer Science graduate who builds Python and FastAPI services. " * 6
    critique.queue = [json.dumps(_model_cv(GOOD_BULLET)), _critique_reply(long_summary)]
    assert _generate("cv")["review"]["kept"] is False


def test_no_issues_leaves_the_cv_alone(critique):
    critique.queue = [json.dumps(_model_cv(GOOD_BULLET)), json.dumps({"issues": [], "revised": {}})]
    out = _generate("cv")
    assert out["cv"]["experience"][0]["bullets"] == [GOOD_BULLET]
    assert out["review"] == {"issues": [], "kept": False}


def test_the_letter_critique_rewrites_the_flagged_paragraph(critique):
    first = {"salutation": "Dear Hiring Manager,", "signoff": "Yours faithfully,", "headline": "Graduate",
             "paragraphs": ["I am writing to apply for this role.", "I build FastAPI services on PostgreSQL."]}
    critique.queue = [json.dumps(first), json.dumps({
        "issues": ["Opening is generic"],
        "paragraphs": ["Northwind's API platform is where I want to build.", "I build FastAPI services on PostgreSQL."]})]
    out = _generate("letter")
    assert out["letter"]["paragraphs"][0] == "Northwind's API platform is where I want to build."
    assert out["review"] == {"issues": ["Opening is generic"], "kept": True}


# ── The candidate's own company ───────────────────────────────────────────────────────────────

FOUNDER = {"history": [{"employer": "Northgate Labs", "title": "Software Engineer", "summary": "Solo founder of a mapping SaaS. Built solo."},
                       {"employer": "Brightwave", "title": "Intern", "summary": "Reported to the founder of a founder-led startup."}]}


@pytest.mark.parametrize("entry, own", [
    ({"title": "Founder & CEO"}, True), ({"title": "Self-employed developer"}, True), ({"summary": "Co-founded a mapping SaaS."}, True),
    ({"summary": "Built the app. Founded with a grant."}, True), ({"title": "Founding Engineer"}, False),
    ({"title": "CTO & Co-founder"}, True), ({"title": "Product Owner"}, False), ({"title": "Assistant to the Founder"}, False),
    ({"title": "Product Manager", "summary": "Worked with the founder of a startup."}, False),
])
def test_an_own_company_is_told_from_a_job(entry, own):
    assert doc_check.own_companies({"history": [{"employer": "Northgate Labs", **entry}]}) == (["Northgate Labs"] if own else [])


@pytest.mark.parametrize("summary, bullet, kinds", [
    ("Engineer building maps.", "Built a map renderer for my own product.", []),
    ("Engineer building maps.", "Founded and built a mapping service.", []),
    ("Solo founder of Northgate Labs.", "Built a map renderer for my own mapping product.", ["founder"]),
    ("Engineer building maps.", "Built a map renderer.", ["own_company"]),
    ("Founded Northgate Labs.", "Took ownership of the renderer.", ["founder", "own_company"]),
])
def test_an_own_company_is_said_in_the_experience_not_the_summary(summary, bullet, kinds):
    cv = {"summary": summary, "experience": [{"title": "Software Engineer", "employer": "Northgate Labs", "bullets": [bullet]},
                                             {"title": "Intern", "employer": "Brightwave", "bullets": ["Built a form."]}]}
    assert [f["kind"] for f in doc_check.check_founder(cv, FOUNDER)] == kinds
    assert doc_check.check_founder(cv, {"history": FOUNDER["history"][1:]}) == []


# ── Shared and set work ───────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("says, kinds", [
    ("Atlas was a team entry: say 'our engine'.", ["shared work"]),
    ("Atlas was built with a teammate.", ["shared work"]),
    ("Atlas was a mentor-constructed brief, not a live client product.", ["a set brief"]),
    ("Atlas has no paying customers. Beacon was a team entry.", []),        # a rule about another project
    ("Atlas won no prize.", []),
])
def test_the_rules_say_which_work_was_shared_or_set(says, kinds):
    persona = {"projects": [{"name": "Atlas: Route Planner · Hackathon 2026"}], "custom_directives": says}
    assert [k for _, _, k in doc_check.credits_due(persona)] == kinds


@pytest.mark.parametrize("text, kinds", [
    ("Built with a teammate at a hackathon.", ["shared work"]),
    ("Entered as a team; I led the performance work.", ["shared work"]),
    ("Helps teams plan sprints with a colleague's calendar.", []),
])
def test_a_projects_own_text_says_it_was_shared(text, kinds):
    assert [k for _, _, k in doc_check.credits_due({"projects": [{"name": "Atlas", "outcomes": text}]})] == kinds


@pytest.mark.parametrize("description, credited", [
    ("A route planner for delivery teams.", False), ("The team's route planner; led the search work.", True),
    ("Route planner, a team entry.", True), ("Built in a team of three.", True), ("Co-built route planner.", True),
])
def test_a_cv_entry_has_to_credit_the_team(description, credited):
    persona = {"projects": [{"name": "Atlas: Route Planner"}], "custom_directives": "Atlas was a team entry."}
    found = doc_check.check_credit({"projects": [{"name": "Atlas: Route Planner", "description": description}]}, persona)
    assert (found == []) is credited


@pytest.mark.parametrize("before,after", [
    ("Used one large language model (LLM) call per page", "Used one LLM call per page"),
    ("A large language model (LLM) reads each filing", "An LLM reads each filing"),
    ("Built a machine learning model", "Built an ML model"),
    ("Finds a stock keeping unit (SKU)", "Finds a SKU"),
    ("Gives non-player characters (NPCs) a memory", "Gives NPCs a memory"),
    ("Trained graph convolutional networks (GCN)", "Trained GCNs"),
    ("Scored 0.498 intersection over union (IoU)", "Scored 0.498 IoU"),
    ("Built continuous integration and delivery (CI/CD), with tests in continuous integration", "Built CI/CD, with tests in CI"),
    ("Uses fourth-order Runge–Kutta (RK4) steps", "Uses RK4 steps"),
    ("Tutored the Machine Learning module", "Tutored the Machine Learning module"),
    ("Kept GNNs (PyTorch Geometric) and a hackathon version (SQLite)", "Kept GNNs (PyTorch Geometric) and a hackathon version (SQLite)"),
    ("", ""),
])
def test_technical_terms_are_written_as_the_abbreviation_alone(before, after):
    assert doc_check.abbreviate(before) == after
    assert doc_check.abbreviate(after) == after


def test_a_cvs_names_keep_their_full_form():
    cv = {"summary": "Engineer in artificial intelligence (AI).", "headline": "",
          "experience": [{"title": "User Experience (UX) Researcher", "employer": "Machine Learning Ltd", "bullets": ["Led user experience (UX) work"]},
                         {"title": "Machine Learning Engineer", "employer": "Acme", "bullets": []}],
          "projects": [{"name": "Machine learning (ML) notes", "description": "A machine learning guide.", "tech": ["Model Context Protocol (MCP)"]}],
          "skills": [{"category": "Machine Learning", "items": ["Natural Language Processing", "NLP", "Python"]}],
          "education": [{"degree": "MSc Artificial Intelligence (AI)"}]}
    out = doc_check.abbreviate_cv(cv)
    assert out["summary"] == "Engineer in AI."
    assert [(r["title"], r["employer"], r["bullets"]) for r in out["experience"]] == [
        ("UX Researcher", "Machine Learning Ltd", ["Led UX work"]), ("Machine Learning Engineer", "Acme", [])]
    assert out["projects"] == [{"name": "Machine learning (ML) notes", "description": "An ML guide.", "tech": ["MCP"]}]
    assert out["skills"] == [{"category": "ML", "items": ["NLP", "Python"]}] and out["education"] == cv["education"]


def test_an_abbreviation_counts_as_the_ads_keyword():
    assert doc_check.terms_in("machine learning, large language models, natural language processing, continuous integration") \
        == doc_check.terms_in("ML, LLMs, NLP, CI")
