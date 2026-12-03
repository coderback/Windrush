"""Reading an application form off its tracker before a browser opens it: shapes as each tracker gave them, 2026-12-03."""
import asyncio
import html
import json

import httpx
import pytest

from app import form_preview, http_client

JOB = "2d256112-b336-4539-8133-a0bf7f6698f0"
GREENHOUSE = "https://job-boards.eu.greenhouse.io/acme/jobs/4742955005"
ASHBY = f"https://jobs.ashbyhq.com/Acme%20Labs/{JOB}"
LEVER = f"https://jobs.lever.co/acme/{JOB}"
WORKABLE = "https://apply.workable.com/acme/j/A05D18FEF1/"


@pytest.fixture
def web(monkeypatch):
    """Serve `reply` (a handler of httpx.Request) to every preview; the requests made are kept in `.seen`."""
    class Web:
        reply = staticmethod(lambda request: httpx.Response(500))
        seen: list[httpx.Request] = []

    w = Web()
    w.seen = []

    def handler(request):
        w.seen.append(request)
        return w.reply(request)
    monkeypatch.setattr(http_client, "async_client",
                        lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(handler), **kw))
    return w


def read(url):
    return asyncio.run(form_preview.read(url))


def field(name, kind="input_text", values=()):
    return {"name": name, "type": kind, "values": [{"label": v, "value": i} for i, v in enumerate(values)]}


def test_greenhouse(web):
    web.reply = lambda request: httpx.Response(200, json={"questions": [
        {"label": "First Name", "required": True, "fields": [field("first_name")]},
        {"label": "Resume/CV", "required": True, "fields": [field("resume", "input_file"), field("resume_text", "textarea")]},
        {"label": "Do you need a visa? ", "required": True, "description": "<p>We can&#39;t sponsor.</p>",
         "fields": [field("question_1", "multi_value_single_select", ["Yes", "No"])]},
        {"label": "Languages", "required": False,
         "fields": [field("question_2[]", "multi_value_multi_select", ["Python", "Rust"])]},
        {"label": "Why us?", "required": True, "fields": [field("question_3", "textarea")]},
    ], "compliance": None, "demographic_questions": {"questions": [
        {"label": "Gender", "required": False, "type": "multi_value_single_select", "answer_options": [{"label": "Woman"}]},
        {"label": "Age bracket", "required": True, "type": "multi_value_single_select", "answer_options": [{"label": "18-24"}]},
    ]}})
    got = read(GREENHOUSE)
    assert got.open and got.questions == [
        {"question": "Do you need a visa?", "options": ["Yes", "No"], "required": True, "details": "We can't sponsor."},
        {"question": "Languages", "options": ["Python", "Rust"], "required": False, "multi": True},
        {"question": "Why us?", "options": [], "required": True},
        {"question": "Age bracket", "options": ["18-24"], "required": True}]
    assert str(web.seen[0].url) == "https://boards-api.greenhouse.io/v1/boards/acme/jobs/4742955005?questions=true"


def entry(kind, title, required=True, path="x", **extra):
    return {"field": {"type": kind, "title": title, "path": path, **extra}, "isRequired": required, "descriptionHtml": None}


def test_ashby(web):
    web.reply = lambda request: httpx.Response(200, json={"data": {"jobPosting": {"applicationForm": {"sections": [
        {"fieldEntries": [
            entry("String", "Name", path="_systemfield_name"), entry("File", "Portfolio"),
            entry("Boolean", "Authorized to work here?"),
            entry("MultiValueSelect", "Where have you used Go?",
                  selectableValues=[{"label": "Work", "isArchived": False}, {"label": "Old", "isArchived": True},
                                    {"label": "Study"}]),
            entry("LongText", "Why us?", required=False), entry("String", "Old question", isDeactivated=True),
        ]}]}}}})
    got = read(ASHBY)
    assert [(q["question"], q["options"], q["required"], q.get("multi")) for q in got.questions] == [
        ("Authorized to work here?", ["Yes", "No"], True, None),
        ("Where have you used Go?", ["Work", "Study"], True, True), ("Why us?", [], False, None)]
    assert json.loads(web.seen[0].content)["variables"] == {"organizationHostedJobsPageName": "Acme Labs",
                                                            "jobPostingId": JOB}


def test_lever(web):
    card = {"text": "Acme UK", "fields": [
        {"type": "textarea", "text": "What's your notice period?", "required": True, "description": ""},
        {"type": "multiple-select", "text": "Days you can do✱", "required": False, "description": "Select all",
         "options": [{"text": "Mon"}, {"text": "Tue"}]},
        {"type": "file-upload", "text": "Transcript", "required": True}]}
    survey = {"fields": [{"type": "multiple-choice", "text": "Gender", "required": False, "options": [{"text": "Man"}]}]}
    page = "".join(f'<input type="hidden" value="{html.escape(json.dumps(c))}" name="{name}[1-2][baseTemplate]">'
                   for name, c in (("cards", card), ("surveysResponses", survey)))
    web.reply = lambda request: httpx.Response(200, text=f'<form><input type="file" name="resume">{page}</form>')
    got = read(LEVER + "?lever-source=x")
    assert got.questions == [
        {"question": "What's your notice period?", "options": [], "required": True},
        {"question": "Days you can do", "options": ["Mon", "Tue"], "required": False, "multi": True, "details": "Select all"}]
    assert str(web.seen[0].url) == LEVER + "/apply"


def test_workable(web):
    web.reply = lambda request: httpx.Response(200, json=[
        {"name": "Personal", "fields": [{"id": "firstname", "label": "First name", "required": True, "type": "text"}]},
        {"fields": [
            {"id": "QA_1", "label": "Based in the UK?", "required": True, "type": "boolean"},
            {"id": "CA_2", "label": "Which?", "required": True, "type": "multiple", "singleOption": False,
             "options": [{"name": "1", "value": "A"}, {"name": "2", "value": "B"}]},
            {"id": "CA_3", "label": "One of", "required": False, "type": "dropdown", "singleOption": True,
             "options": [{"name": "1", "value": "A"}, {"name": "2", "value": "B"}]},
            {"id": "CA_4", "label": "Right to work document", "required": True, "type": "text", "maxLength": 127},
            {"id": "QA_5", "label": "Transcript", "required": True, "type": "file"}]}])
    got = read(WORKABLE)
    assert [(q["question"], q["options"], q.get("multi"), q.get("max_length")) for q in got.questions] == [
        ("Based in the UK?", ["Yes", "No"], None, None), ("Which?", ["A", "B"], True, None),
        ("One of", ["A", "B"], None, None), ("Right to work document", [], None, 127)]


@pytest.mark.parametrize("url", [GREENHOUSE, LEVER, WORKABLE, "https://apply.workable.com/j/A05D18FEF1"])
def test_a_job_its_tracker_no_longer_has_is_closed(web, url):
    web.reply = lambda request: httpx.Response(404, text="Not Found")
    assert read(url).open is False


def test_an_ashby_job_taken_down_is_closed_but_a_moved_api_says_nothing(web):
    web.reply = lambda request: httpx.Response(200, json={"data": {"jobPosting": None}})
    assert read(ASHBY).open is False
    for reply in (httpx.Response(404), httpx.Response(200, json={"errors": [{"message": "no"}], "data": None}),
                  httpx.Response(200, json={"data": {}})):
        web.reply = lambda request, r=reply: r
        assert read(ASHBY) is None


@pytest.mark.parametrize("url", [GREENHOUSE, ASHBY, LEVER, WORKABLE])
@pytest.mark.parametrize("reply", [
    lambda r: httpx.Response(500), lambda r: httpx.Response(429), lambda r: httpx.Response(200, text="<html>Hello</html>"),
    lambda r: httpx.Response(302, headers={"Location": "https://evil.example/"}),
])
def test_anything_else_leaves_it_to_the_filled_form(web, url, reply):
    web.reply = reply
    assert read(url) is None
    assert len(web.seen) == 1           # a redirect isn't followed


def test_a_tracker_that_cant_be_reached_says_nothing(web):
    def refuse(request):
        raise httpx.ConnectError("down")
    web.reply = refuse
    assert read(GREENHOUSE) is None


@pytest.mark.parametrize("url", [
    "", "https://www.linkedin.com/jobs/view/1", "http://boards.greenhouse.io/acme/jobs/1",
    "https://greenhouse.io.evil.example/acme/jobs/1", "https://boards.greenhouse.io/../jobs/1",
    "https://jobs.lever.co/acme/not-a-uuid", "https://boards.greenhouse.io/acme/jobs/x", "https://jobs.workable.com/view/1",
])
def test_only_known_addresses_are_ever_asked_for(web, url):
    assert read(url) is None and web.seen == []


def test_several_are_read_in_order(web):
    web.reply = lambda request: httpx.Response(404 if "workable" in str(request.url) else 500)
    got = asyncio.run(form_preview.read_many([GREENHOUSE, WORKABLE, "https://x.example/"]))
    assert [g and g.open for g in got] == [None, False, None]
