"""An employer's rule on using AI to apply: found, read, and kept to."""
import asyncio

import pytest

from app import agent, ai_rules, answers

AD = "We build payments software in Python."
BAN = "Any use of AI in application materials, assessments, or interviews will result in disqualification."
PERSONA = {"core_info": {"first_name": "Ada", "last_name": "L"}}


@pytest.mark.parametrize("text", [
    BAN,
    "Applicants must submit their own work without any AI-generated assistance.",
    "We welcome the thoughtful use of AI to support your application, but we want to get to know the real you.",
    "Learn about our policy for using AI in our application process.",
    "Please don't use ChatGPT for your answers.",
])
def test_a_sentence_about_candidates_using_ai_is_looked_at(text):
    assert ai_rules.passages(f"{AD}\n{text}") != []


@pytest.mark.parametrize("text", [
    "You'll build LLM applications for customers.",
    "Experience with AI agents and LLM application development.",
    "We are an AI company.",
    AD,
])
def test_the_jobs_own_work_with_ai_isnt(text):
    assert ai_rules.passages(text) == []


@pytest.fixture
def says(monkeypatch):
    calls = []

    def install(rule, quote=""):
        ai_rules._read.clear()

        async def llm(system, user, max_tokens=0, label=""):
            calls.append((label, user))
            if label != "ai_rule":
                raise RuntimeError("no model")
            if isinstance(rule, Exception):
                raise rule
            return {"rule": rule, "quote": quote}
        monkeypatch.setattr(agent, "_llm_json", llm)
        return calls
    yield install
    ai_rules._read.clear()


def _rule(company="Air Apps", description=f"{AD} {BAN}", questions=()):
    return asyncio.run(ai_rules.rule_for({"company": company, "description": description}, list(questions)))


def test_the_adverts_own_rule_is_read_once_and_quoted(says):
    calls = says("none", "Any use of AI in application materials")
    rule = _rule()
    assert rule.strict and rule.mode == ai_rules.NONE
    assert "Air Apps asks for no AI in applications (“Any use of AI in application materials”" in rule.for_answer()
    _rule()
    assert len(calls) == 1


def test_words_the_advert_doesnt_have_arent_quoted(says):
    says("none", "Robots will be prosecuted")
    assert _rule().quote == ""


@pytest.mark.parametrize("rule, strict", [("allowed", False), ("first_draft", True), ("unclear", True), ("nonsense", True),
                                          (RuntimeError("down"), True)])
def test_what_cant_be_told_is_the_candidates_to_write(says, rule, strict):
    says(rule)
    assert _rule().strict is strict


def test_nothing_said_is_no_rule_and_asks_no_model(says):
    calls = says("none")
    assert _rule(description=AD) is None and calls == []
    says("no_rule")
    assert _rule() is None


def test_a_published_rule_holds_unless_the_advert_says_otherwise(says):
    says("unclear")
    assert _rule("Anthropic", AD).mode == ai_rules.FIRST_DRAFT
    pointer = f"{AD} Learn about our policy for using AI in our application process."
    assert _rule("Anthropic", pointer).source.startswith("anthropic.com")
    says("allowed")
    assert _rule("PostHog").mode == ai_rules.ALLOWED
    assert _rule("PostHog", AD).mode == ai_rules.NONE


def test_the_forms_own_words_count(says):
    says("none", "Please answer without using AI")
    asked = [{"question": "Why us?", "details": "Please answer without using AI: we want your own words."}]
    assert _rule("Acme", AD, asked).mode == ai_rules.NONE


@pytest.mark.parametrize("question, asks", [
    ("Did you use AI to help write this application?", True),
    ("I confirm my answers were written without using AI", True),
    ("How do you use AI tools in your work?", False),
    ("Tell us about an AI project you have built", False),
])
def test_asking_whether_ai_was_used_on_this_application(question, asks):
    assert ai_rules.asks_if_used(question) is asks


class Reads:
    """A model that reads every question as written, and would draft if asked."""
    def __init__(self):
        self.labels = []

    async def __call__(self, system, user, max_tokens=0, label=""):
        self.labels.append(label)
        if label == "read_questions":
            count = user.split("QUESTIONS:\n", 1)[1].count("\n") + 1
            return {"answers": [{"n": n, "kind": "written", "fact_ids": [], "answer": ""} for n in range(1, count + 1)]}
        if label == "write_answer":
            return {"answer": "I built a ferry timetable in Python."}
        return None


def _saved(question, answer, **kw):
    return {"id": "e1", "question": question, "question_key": answers.question_key(question), "answer": answer,
            "kind": "written", "company": "", "job_id": "", **kw}


def _ask(company, questions, bank=(), unattended=None):
    job = {"title": "Engineer", "company": company, "location": "London, UK", "description": AD, "job_id": "7"}
    return asyncio.run(answers.answer_questions(questions, PERSONA, list(bank), job, unattended=unattended))


@pytest.mark.parametrize("unattended", [None, {}])
def test_nothing_is_drafted_for_an_employer_that_wants_your_own_writing(monkeypatch, unattended):
    fake = Reads()
    monkeypatch.setattr(agent, "_llm_json", fake)
    question = "What is the hardest challenge you have faced?"
    general = _saved(question, "Approved for somebody else.", job_id="3")
    got, = _ask("Anthropic", [question], [general], unattended)
    assert (got["source"], got["answer"]) == ("needs_you", "") and "write the first draft yourself" in got["because"]
    assert not {"write_answer", "plan_answers", "match_written"} & set(fake.labels)
    # What they wrote for this job is used, and other employers get drafts and approved answers as before.
    mine, = _ask("Anthropic", [question], [general, _saved(question, "My own words.", id="e2", job_id="7")], unattended)
    assert mine["answer"] == "My own words."
    assert _ask("Harbourline", [question], [general], unattended)[0]["answer"] == "Approved for somebody else."
    assert _ask("Harbourline", [question], [], unattended)[0]["source"] == "drafted"


def test_whether_ai_was_used_is_only_answered_for_this_job(monkeypatch, db):
    from app import tracker
    monkeypatch.setattr(agent, "_llm_json", Reads())
    uid = tracker.create_user("ada@example.com", "h")
    question = "Did you use AI to help write this application?"
    answers.save(uid, question, "No", company="Harbourline", job_id="3")
    asked = [{"question": question, "options": ["Yes", "No"]}]
    got, = _ask("Harbourline", asked, tracker.list_answers(uid))
    assert got["source"] == "needs_you" and "Only you can say" in got["because"]
    answers.save(uid, question, "Yes", company="Harbourline", job_id="7")
    assert _ask("Harbourline", asked, tracker.list_answers(uid))[0]["answer"] == "Yes"
    assert answers.bank_facts(tracker.list_answers(uid)) == []
