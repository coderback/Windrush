"""How a CV is laid out for the kind of job (cv_layout), and that a parser reads each part of it back where it belongs."""
import asyncio
import copy
import io
import json
import os
import re
import shutil
import subprocess

import pytest

from app import agent, cv_layout, doc_check, doc_render, pdf_generator, persona_export, project_picks
from app.models import Persona
from tests.test_documents import GRADUATE, needs_weasyprint

SOFTWARE = {"job_id": "1", "title": "Graduate Software Engineer", "company": "Acme", "description": "Python services."}
QUANT = {"job_id": "2", "title": "Quantitative Researcher", "company": "Acme Capital", "description": "Signals in Python."}

PERSONA = copy.deepcopy(GRADUATE)
PERSONA["history"].append({
    "employer": "Northfield Robotics Society", "title": "Sponsorship Officer", "start_date": "09/2023", "end_date": "05/2025",
    "is_activity": True, "achievements": ["Raised £4,000 from three sponsors", "Ran a careers evening for 60 students",
                                          "Set up a mentoring scheme", "Wrote the newsletter"]})
PERSONA["research"] = [
    {"title": "Sleep and Grades: A Replication", "status": "Working paper, 2025", "finding": "None of 12 pre-registered tests held."},
    {"title": "Routing Agents Through Code", "status": "SSRN working paper, 2026", "finding": "Hints raised solved tasks from 12 to 30.",
     "url": "https://papers.example/routing", "suits": ["software", "ml"]},
    {"title": "Rail Delay Forecaster: Evaluation", "status": "Preprint, 2025", "finding": "Error fell to 2.1 minutes."},
    {"title": "Not Ready", "finding": "Unfinished.", "not_in_documents": True},
]
PERSONA["achievements"] = [
    {"text": "Ranked 40th of 2,000 teams in a forecasting contest.", "year": "2026"},
    {"text": "Reached the top 10 at a civic hackathon.", "year": "2025"},
    {"text": "Submitted a fix to an open-source client (awaiting review).", "kind": "open_source", "year": "2026",
     "suits": ["software", "ml"]},
    {"text": "82nd of 485 in a chess engine contest, team entry.", "year": "2026", "suits": ["quant"], "project": "Chess Engine"},
]


@pytest.fixture
def llm(monkeypatch):
    class Fake:
        reply = "{}"
        picks = "{}"
        papers = "{}"
        asked: list[tuple[str, str]] = []

    async def fake_llm(system, user, max_tokens=2048):
        Fake.asked.append((system, user))
        return {project_picks.SYSTEM: Fake.picks, project_picks.PAPERS_SYSTEM: Fake.papers}.get(system, Fake.reply)
    Fake.asked = []
    monkeypatch.setattr(agent, "_llm", fake_llm)
    return Fake


def _write(job=SOFTWARE, persona=PERSONA, **extra) -> dict:
    return asyncio.run(agent.execute_tool("generate_tailored_cv", {"job": job, "persona": persona, **extra}))


def _headings(html: str) -> list[str]:
    return re.findall(r"<h2>(.*?)</h2>", html)


# ── The kind of job ───────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("title, kind", [
    ("Graduate Software Engineer", "software"), ("Junior Full Stack Developer", "software"), ("Platform Engineer, Trading", "software"),
    ("AI Engineer", "ml"), ("Machine Learning Engineer", "ml"), ("Junior Data Analyst", "ml"), ("NLP Engineer", "ml"),
    ("Research Engineer, LLMs", "research"), ("Graduate Researcher", "research"), ("UX Researcher", "software"),
    ("Quantitative Researcher", "quant"), ("Quant Developer", "quant"), ("Graduate Trader", "quant"),
    ("Trading Standards Officer", "software"),
    ("Graduate Scheme 2027", "scheme"), ("Management Graduate Programme", "scheme"),
    ("Technology Graduate Programme", "software"), ("", "software"),
])
def test_a_title_says_what_kind_of_job_it_is(title, kind):
    assert cv_layout.job_kind({"title": title, "description": "You will work with people."}) == kind


@pytest.mark.parametrize("ad, kind", [
    ("Backtest systematic strategies and derivatives with time series methods.", "quant"),
    ("Machine learning in PyTorch on our data pipelines.", "ml"),
    ("Some machine learning.", "software"),                              # one word settles nothing
])
def test_a_title_that_says_nothing_leaves_it_to_the_ad(ad, kind):
    assert cv_layout.job_kind({"title": "Analyst", "description": ad}) == kind


@pytest.mark.parametrize("ad, wanted", [
    ("Python services.", False),
    ("Your CV should open with a personal profile.", True),
    ("Send a CV including a personal statement at the top.", True),
    ("Send your CV and a personal statement.", False),                   # two documents
    ("Send your CV with your LinkedIn profile.", False),
])
def test_a_summary_is_printed_only_when_it_is_asked_for(ad, wanted):
    assert cv_layout.wants_summary({"description": ad}, "software") is wanted
    assert cv_layout.wants_summary({"description": ad}, "scheme") is True      # a scheme's CV has to say which job it is for


# ── What goes on it ───────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("title", ["Graduate Software Engineer", "ML Engineer", "Research Engineer", "Quantitative Researcher"])
def test_every_job_has_the_same_section_order(llm, title):
    html = doc_render.render_cv_html(_write({**SOFTWARE, "title": title})["cv"])
    assert _headings(html) == ["Education", "Experience", "Projects", "Skills &amp; Technical Proficiency", "Research",
                               "Activities &amp; Achievements"]


@pytest.mark.parametrize("seniority", ["junior", "experienced"])
def test_a_scheme_adds_a_summary(seniority):
    html = doc_render.render_cv_html({**_kind_cv("scheme"), "seniority": seniority})
    assert _headings(html) == ["Professional Summary", "Education", "Experience", "Projects",
                               "Skills &amp; Technical Proficiency", "Research", "Activities &amp; Achievements"]


def test_no_summary_is_asked_for_or_printed_unless_the_job_calls_for_one(llm):
    llm.reply = json.dumps({"summary": "A keen graduate.", "experience": [], "projects": [{"name": "Pantry Planner", "description": "Plans meals."}]})
    assert _write()["cv"]["summary"] == ""
    writer, data = llm.asked[-1]
    assert "this CV has none" in writer and GRADUATE["summary"] not in data
    asked = {**SOFTWARE, "description": "Your CV should start with a personal statement."}
    assert _write(asked)["cv"]["summary"] == "A keen graduate."
    assert "exactly 2 sentences" in llm.asked[-1][0]


def test_a_position_of_responsibility_is_an_activity_not_a_job(llm):
    cv = _write()["cv"]
    assert [r["employer"] for r in cv["experience"]] == ["Brightwave Analytics"]
    assert [r["title"] for r in cv["activities"]] == ["Sponsorship Officer"]
    assert "Robotics Society" not in llm.asked[-1][1]                    # printed as written: nothing for the model to change
    data = doc_render.build_cv_template_data(cv)
    assert [(a["title"], a["dates"], len(a["bullets"])) for a in data["activities"]] == [
        ("Competitions & Open Source", "2025 – 2026", 3), ("Sponsorship Officer", "09/2023 – 05/2025", 3)]


def test_a_society_lead_is_not_a_senior_job():
    persona = copy.deepcopy(PERSONA)
    persona["history"][1]["title"] = "Society Lead"
    assert agent._seniority(persona) == "junior"


def test_no_job_has_more_than_three_bullets(llm):
    persona = copy.deepcopy(PERSONA)
    persona["history"][0]["achievements"] = [f"Built service {i}" for i in range(6)]
    assert len(_write(persona=persona)["cv"]["experience"][0]["bullets"]) == 3


def _papers(cv: dict) -> list[str]:
    return [r["title"] for r in cv["research"]]


def test_papers_marked_for_other_jobs_only_fill_a_gap():
    def order(kind, papers=PERSONA["research"]):
        return [[r["title"][:7] for r in group] for group in cv_layout.papers_for({"research": papers}, kind)]
    assert order("software") == [["Routing", "Sleep a", "Rail De"], []]           # marked for it first
    assert order("research")[0][0] == "Routing"                                   # good for ML, so good for research
    assert order("quant") == [["Sleep a", "Rail De"], ["Routing"]]
    assert order("scheme", [{"title": "A", "suits": ["ml"]}, {"title": "B", "not_in_documents": True}]) == [[], ["A"]]


@pytest.mark.parametrize("title", ["Graduate Software Engineer", "ML Engineer", "Research Engineer", "Quantitative Researcher",
                                   "Technology Graduate Scheme"])
def test_every_cv_shows_exactly_two_papers(llm, title):
    cv = _write({**SOFTWARE, "title": title})["cv"]
    assert len(cv["research"]) == 2
    # A third one added by hand isn't printed, and the fullest trim of the page keeps both.
    cv["research"].append({"title": "Tides and Timetables", "status": "Preprint, 2026", "text": "No link found."})
    for fit in doc_render._LAYOUT_FIT_STEPS:
        assert _papers(doc_render.build_cv_template_data(cv, fit)) == _papers(cv)[:2]


def test_the_two_papers_are_the_best_for_the_ad(llm):
    persona = copy.deepcopy(PERSONA)
    persona["research"][2]["title"] = "Tides and Timetables"
    llm.papers = '{"order": [2, 1, 0]}'                       # as listed: Routing, Sleep, Tides
    assert _papers(_write(persona=persona)["cv"]) == ["Tides and Timetables", "Sleep and Grades: A Replication"]
    asked = next(user for system, user in llm.asked if system == project_picks.PAPERS_SYSTEM)
    assert "Python services." in asked and "Not Ready" not in asked
    # Half an answer, a wrong one or none: the rest keep the profile's order, and there are still two.
    for reply, first in (('{"order": [2, 9, "x", 2]}', "Tides and Timetables"), ('{"order": 3}', "Routing Agents Through Code"),
                         ("nonsense", "Routing Agents Through Code")):
        llm.papers = reply
        papers = _papers(_write(persona=persona)["cv"])
        assert papers[0] == first and len(set(papers)) == 2
    # With only two for this kind of job there is nothing to ask.
    llm.asked.clear()
    _write(QUANT, persona)
    assert not any(system == project_picks.PAPERS_SYSTEM for system, _ in llm.asked)


def test_a_work_is_told_once(llm):
    # The chess engine is one of this CV's projects, so its placing isn't listed again.
    names = ["Pantry Planner", "Chess Engine · Personal project", "Campus Lost & Found"]
    cv = _write(QUANT, projects=names)["cv"]
    assert not any("chess" in a["text"] for a in cv["achievements"])
    cv = _write(QUANT, projects=[names[0], names[2], "Rail Delay Forecaster"])["cv"]
    assert any("chess" in a["text"] for a in cv["achievements"])
    assert not any("Submitted a fix" in a["text"] for a in cv["achievements"])     # marked for other jobs
    # A project asked for by name keeps its place, and the paper on the same work leaves Research.
    assert "Rail Delay Forecaster: Evaluation" not in [r["title"] for r in cv["research"]]


def test_a_paper_research_prints_is_not_offered_as_a_project_too(llm):
    llm.picks = json.dumps({"needs": [{"need": "x", "weight": 3}], "projects": [
        {"id": i, "fit": [3], "match": 8, "evidence": 3, "like": [], "reason": "R."} for i in range(4)], "set": [0, 1, 2]})
    persona = copy.deepcopy(PERSONA)
    persona["projects"].append({"name": "Tide Clock", "problem_solved": "Shows tides.", "outcomes": ""})
    llm.papers = '{"order": [2, 0, 1]}'
    result = _write({**SOFTWARE, "title": "Machine Learning Engineer"}, persona)
    assert "Rail Delay Forecaster" not in [p["name"] for p in result["cv"]["projects"]]
    assert {"name": "Rail Delay Forecaster", "reason": "Under Research on this CV."} in result["project_choice"]["others"]


def test_entries_are_printed_word_for_word(llm):
    html = doc_render.render_cv_html(_write()["cv"])
    assert '<a href="https://papers.example/routing">Routing Agents Through Code</a></span><span class="cv-muted"> · SSRN working paper, 2026' in html
    for text in ("Hints raised solved tasks from 12 to 30.", "Ranked 40th of 2,000 teams in a forecasting contest."):
        assert text in html
    assert "Unfinished" not in html


def test_the_checks_know_the_new_parts(llm):
    cv = _write()["cv"]
    assert doc_check.check_facts("cv", cv, PERSONA, SOFTWARE) == []
    cv["research"][0]["text"] = "Hints raised solved tasks to 99."
    cv["activities"][0]["employer"] = "Elsewhere"
    assert {(f["field"], f["value"]) for f in doc_check.check_facts("cv", cv, PERSONA, SOFTWARE)} == {
        ("research.0.text", "99"), ("activities.0.employer", "Elsewhere")}


def test_a_profile_without_the_new_parts_still_loads_and_prints(llm):
    persona = Persona(**{k: v for k, v in GRADUATE.items() if k not in ("research", "achievements")}).model_dump()
    assert persona["research"] == persona["achievements"] == [] and persona["history"][0]["is_activity"] is False
    html = doc_render.render_cv_html(_write(persona=persona)["cv"])
    assert "Research" not in _headings(html) and "Activities" not in html
    assert "## Research" not in persona_export.persona_to_markdown(persona)
    assert "Routing Agents Through Code" in persona_export.persona_to_markdown(PERSONA)


def test_a_cv_written_before_layouts_keeps_the_layout_it_was_sent_in():
    old = {**agent._persona_to_cvdoc(GRADUATE), "seniority": "junior"}
    old.pop("activities")
    assert _headings(doc_render.render_cv_html(old)) == ["Professional Summary", "Education", "Experience", "Projects",
                                                         "Skills &amp; Technical Proficiency"]
    assert len(doc_render.build_cv_template_data(old)["projects"]) == 4


def test_a_cv_over_its_page_keeps_its_projects_and_papers(llm, monkeypatch):
    persona = copy.deepcopy(PERSONA)
    persona["history"][0]["achievements"] = [f"Built service {i}" for i in range(3)]
    persona["history"].insert(1, {"employer": "Old Mill", "title": "Intern", "start_date": "06/2021", "end_date": "08/2021",
                                  "achievements": ["Wrote the rota tool", "Tidied the wiki"]})
    cv = {**_write({**SOFTWARE, "title": "ML Engineer"}, persona)["cv"]}
    left = []

    def pages(html):
        left.append((html.count("Working paper") + html.count("Preprint") + html.count("SSRN"),
                     sum(p["name"].split(" ·")[0].replace("&", "&amp;") in html for p in cv["projects"]), "Tidied the wiki" in html,
                     html.count("Built service")))
        return 2
    monkeypatch.setattr(doc_render, "_page_count", pages)
    doc_render.fitted_cv(cv)
    papers, projects, oldest, newest = zip(*left)
    assert left[0] == left[1] == left[2]                     # spacing and type size first
    assert set(papers) == {2} and set(projects) == {3}       # both papers and all three projects stay
    assert oldest[2] and not oldest[3]                       # then the oldest job's last bullet
    assert newest[3] == 3 and newest[4] == 2                 # and only then a 3rd bullet


# ── Read back by a parser ─────────────────────────────────────────────────────────────────────

def _read(pdf: bytes) -> list[str]:
    import fitz
    from pypdf import PdfReader
    with fitz.open(stream=pdf, filetype="pdf") as doc:
        return ["\n".join(p.get_text() for p in doc), "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(pdf)).pages)]


def _kind_cv(kind: str) -> dict:
    cv = agent._lay_out(agent._persona_to_cvdoc(PERSONA), PERSONA, kind)
    return {**cv, "seniority": "junior", "summary": cv["summary"] if kind == "scheme" else ""}


def _text_of(data: dict) -> str:
    """The page as a parser should read it."""
    return "\n".join([data["name"], *(line for key, entries in doc_check._cv_entries(data)
                                      for line in (doc_check._HEADINGS[key], *(x for name, date, inside in entries
                                                                               for x in (name, date, *inside))))])


def test_misread_catches_what_a_bad_layout_does():
    data = doc_render.build_cv_template_data(_kind_cv("software"))
    good = _text_of(data)
    assert doc_check.misread(data, good) == []
    assert doc_check.misread(data, good.replace("\nResearch\n", "\n")) == ["the Research heading"]
    # A bullet drawn after everything else, as absolutely positioned text is.
    bullet = data["experience"][0]["bullets"][-1]
    assert doc_check.misread(data, good.replace(bullet + "\n", "") + "\n" + bullet) == ["Software Engineering Intern | Brightwave Analytics"]
    date = data["activities"][-1]["dates"]
    assert doc_check.misread(data, good.replace(date + "\n", "")) == ["Sponsorship Officer | Northfield Robotics Society"]


@pytest.mark.parametrize("kind", cv_layout.KINDS)
def test_the_fallback_pdf_has_every_section_in_order(kind, tmp_path):
    pdf_generator.init_pdf_dir(str(tmp_path))
    cv = _kind_cv(kind)
    path = pdf_generator.get_pdf_path(doc_render._fallback_pdf("cv", cv))
    text = _read(open(path, "rb").read())[0]
    data = doc_render.build_cv_template_data(cv)
    headings = [doc_check._HEADINGS[k].replace("Professional ", "").upper() for k, _ in doc_check._cv_entries(data)]
    lines = [line.strip() for line in text.splitlines()]
    assert [h for h in headings if h in lines] == headings
    assert "09/2022 - 06/2025" in text and "AWS Cloud Practitioner" in text and "Technologies: Python, PyTorch" in text
    assert [lines.index(h) for h in headings] == sorted(lines.index(h) for h in headings)


@needs_weasyprint
@pytest.mark.parametrize("kind", cv_layout.KINDS)
def test_an_ats_reads_every_section_of_every_layout(kind):
    report = doc_check.check_ats("cv", _kind_cv(kind))
    failed = [c for c in report["checks"] if not c["ok"]]
    assert failed == [] and report["pages"] == 1
    assert "Every entry reads back under its own heading" in {c["check"] for c in report["checks"]}


def _out_of_section(data: dict, text: str) -> list[str]:
    """Entries whose name or date a parser read outside their own section."""
    lines, sections = [" ".join(line.split()) for line in text.splitlines()], doc_check._cv_entries(data)
    starts = [next((i for i, line in enumerate(lines) if line.startswith(doc_check._HEADINGS[key]) and len(line) < 40), -1)
              for key, _ in sections]
    assert -1 not in starts and starts == sorted(starts), "every heading is read, in order"
    wrong = []
    for (_, entries), start, end in zip(sections, starts, [*starts[1:], len(lines)]):
        inside = doc_check._squash(" ".join(lines[start:end]))
        wrong += [name for name, date, _ in entries if doc_check._squash(name) not in inside or doc_check._squash(date) not in inside]
    return wrong


def test_a_date_read_under_the_next_heading_is_caught():
    data = doc_render.build_cv_template_data(_kind_cv("software"))
    text = _text_of(data)
    assert _out_of_section(data, text) == []
    school = data["education"][0]
    moved = text.replace(f"{school['dates']}\n", "", 1).replace("\nExperience\n", f"\nExperience\n{school['dates']}\n", 1)
    assert [n.split(" |")[0] for n in _out_of_section(data, moved)] == [school["degree"]]


@needs_weasyprint
@pytest.mark.skipif(not shutil.which("pdftotext") and not os.environ.get("CI"), reason="needs pdftotext (poppler-utils)")
@pytest.mark.parametrize("mode", [[], ["-layout"], ["-raw"]], ids=["by position", "by line", "as stored"])
@pytest.mark.parametrize("body_class", ["cv", "cv tight", "cv tight small"])
def test_another_reader_keeps_each_date_with_its_entry(body_class, mode, tmp_path):
    # Read by line or as stored, every date comes with its own entry. A reader that goes by position takes dates at the
    # far side of short lines for a column of their own, and lists them after the names: with this design they can only be
    # held to their section, so a degree's dates never read as a job's.
    cv = _kind_cv("software")
    cv["education"] = [*cv["education"], {"degree": "Summer School", "institution": "Example Labs", "start_date": "2026", "year": ""}]
    html, data = doc_render.fitted_cv(cv)
    html = re.sub(r'<body class="[^"]*">', f'<body class="{body_class}">', html)
    pdf = tmp_path / "cv.pdf"
    doc_render._weasyprint_html()(string=html, base_url=doc_render._TEMPLATES_DIR).write_pdf(pdf)
    read = subprocess.run(["pdftotext", *mode, "-enc", "UTF-8", str(pdf), "-"], capture_output=True, check=True, timeout=30)
    text = read.stdout.decode()
    assert (doc_check.misread(data, text) if mode else _out_of_section(data, text)) == [], text


@needs_weasyprint
def test_a_cv_with_too_much_on_it_says_what_was_cut():
    cv = _kind_cv("ml")
    cv["projects"] = [{**p, "description": " ".join(["Built a measured service that people use daily."] * 11)} for p in cv["projects"]]
    cv["experience"] = [{**cv["experience"][0], "title": f"Engineer {i}", "bullets": ["Built a service " * 14] * 3} for i in range(3)]
    checks = {c["check"]: c for c in doc_check.check_ats("cv", cv)["checks"]}
    assert not checks["Nothing cut to fit the page"]["ok"] and "the last bullet of Engineer 2" in checks["Nothing cut to fit the page"]["detail"]
    assert checks["Fits on 1 page"]["ok"] and checks["Every entry reads back under its own heading"]["ok"]
