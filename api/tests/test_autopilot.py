"""Autopilot: which jobs it tries, when it sends a form and when it holds it for the user."""
import asyncio
import base64
import io
import json
import os
import uuid
import zipfile

import pytest
from conftest import make_job

from app import (agent, ai_rules, answers, autopilot, browser_agent, doc_check, doc_render, form_preview, jobs_db,
                 pdf_generator, shared_browser, tracker)

JPEG = base64.b64encode(b"\xff\xd8\xff\xe0fake-jpeg").decode()
PERSONA = {"core_info": {"first_name": "Ada", "last_name": "Lovelace"},
           "preferences": {"preferred_locations": ["London"]}}
CLEAN = {"question": "Do you have the right to work in the UK?", "options": ["Yes", "No"], "kind": "fact",
         "source": "profile", "answer": "Yes", "because": "", "bank_id": "", "flags": []}


def _answer(question, source, answer="", kind="fact"):
    return {"question": question, "options": [], "kind": kind, "source": source, "answer": answer, "because": "",
            "bank_id": "", "flags": []}


# ── The rule ──────────────────────────────────────────────────────────────────

def test_a_clean_fill_can_go():
    filled = {"ready": True, "error": "", "questions": [CLEAN, _answer("Notice period", "saved", "Immediately")],
              "empty": []}
    assert autopilot.hold_reasons(filled, []) == []


@pytest.mark.parametrize("filled, expected", [
    ({"ready": True, "questions": [_answer("Do you need a visa?", "needs_you")]}, "1 question only you can answer"),
    ({"ready": True, "questions": [_answer("Why us?", "drafted", "Because…", "written")]},
     "1 written answer drafted for this job that you haven't read"),
    ({"ready": True, "questions": [CLEAN], "empty": ["Pronouns", "Salary"]}, "2 required fields still empty"),
    ({"ready": False, "questions": []}, "The agent couldn't finish the form"),
    # The site's bot check stopped it: said so, as the user can open the form in their own browser.
    ({"ready": False, "questions": [], "notes": "Northgate's Workday security check prevented me from opening the form."},
     "A security check on the employer's site stopped the agent"),
    ({"ready": False, "questions": [], "notes": "The apply page showed a CAPTCHA I can't solve."}, "A security check"),
    ({"ready": False, "questions": [], "notes": "The page asked me to verify you are human."}, "A security check"),
    # Not a bot check: still the plain reason.
    ({"ready": False, "questions": [], "notes": "There was no option for the security clearance check question."},
     "The agent couldn't finish the form"),
    ({"ready": True, "error": "page crashed", "questions": []}, "The agent hit a problem: page crashed"),
    ({"ready": True, "questions": [{**CLEAN, "flags": ["odd"]}]}, "didn't come from your saved answers or profile"),
    ({"ready": True, "questions": [CLEAN], "self_answered": ["What is your age bracket?: 18 to under 25"]},
     "1 answer the agent chose itself"),
])
def test_anything_new_or_missing_holds_the_form(filled, expected):
    reasons = autopilot.hold_reasons({"error": "", "empty": [], **filled}, [])
    assert len(reasons) == 1 and expected in reasons[0]


def _held(questions, empty=()):
    return autopilot.hold_reasons({"ready": True, "error": "", "questions": questions, "empty": list(empty)}, [])


def test_follow_ups_the_answer_before_rules_out_dont_hold_the_form():
    # DV Trading's form, as asked: each follow-up comes straight after the question it follows.
    questions = [
        _answer("Do you have relevant internship experience at a proprietary trading firm?", "saved", "No"),
        _answer("If yes, select your most recent proprietary trading firm experience", "needs_you"),
        _answer("If other, please specify", "needs_you"),
        _answer("What country do you currently reside in?", "profile", "United Kingdom"),
        _answer("If applicable, which US state do you reside in?", "needs_you"),
        _answer("How did you hear about DV Trading?", "saved", "LinkedIn"),
        _answer("If other, please explain", "needs_you"),
        _answer("What year did you graduate?", "profile", "2025"),                                  # IMC's
        _answer("If your year of graduation is not listed, please specify.", "needs_you"),
    ]
    assert _held(questions) == []


@pytest.mark.parametrize("before, follow_up", [
    (_answer("Will you require sponsorship?", "profile", "Yes"), "If yes, please provide your visa type and expiration date."),
    (_answer("How did you hear about us?", "saved", "Other"), "If other, please explain"),
    (_answer("University", "saved", "School not listed"), "If your university isn't listed, please specify"),
    (_answer("Have you worked here before?", "needs_you"), "If so, when?"),   # unsure: the question before is unanswered
    (None, "If yes, give details"),                                          # nothing before it
])
def test_a_follow_up_that_applies_still_holds_the_form(before, follow_up):
    questions = ([before] if before else []) + [_answer(follow_up, "needs_you")]
    reasons = _held(questions)
    assert reasons and follow_up in reasons[0]


def test_a_follow_up_the_form_requires_holds_it_as_an_empty_field():
    questions = [_answer("Country?", "profile", "United Kingdom"), _answer("If applicable, which US state?", "needs_you")]
    assert _held(questions, empty=["If applicable, which US state?"]) == ["1 required field still empty: “If applicable, which US state?”"]


def test_a_document_claim_the_profile_doesnt_back_holds_the_form():
    persona = {"core_info": {"first_name": "Ada"}, "skills": [{"category": "Languages", "skills": ["Python"]}]}
    cv = {"summary": "Python and Kubernetes engineer", "experience": [], "projects": []}
    letter = {"paragraphs": ["I have used Python for 2 years."]}
    problems = autopilot.document_problems(cv, letter, persona, {"title": "Engineer", "description": ""})
    assert len(problems) == 2
    assert problems[0].startswith("The tailored CV") and "Kubernetes" in problems[0]
    assert problems[1].startswith("The cover letter") and "2" in problems[1]
    assert autopilot.hold_reasons({"ready": True, "error": "", "questions": [], "empty": []}, problems) == problems


def test_a_letter_opening_on_a_barred_project_holds_the_form():
    persona = {"core_info": {"first_name": "Ada"}, "projects": [{"name": "Windrush: Career Advisor", "not_in_opening": True}]}
    job = {"title": "Engineer", "description": ""}
    empty = {"summary": "", "experience": [], "projects": []}
    assert autopilot.document_problems(empty, {"paragraphs": ["Building Windrush taught me.", "Next."]}, persona, job) == [
        "The cover letter opens on Windrush, which you keep out of openings."]
    assert autopilot.document_problems(empty, {"paragraphs": ["Other.", "Windrush taught me."]}, persona, job) == []


@pytest.mark.parametrize("url, ats", [
    ("https://boards.greenhouse.io/acme/jobs/1", "Greenhouse"),
    ("https://job-boards.greenhouse.io/acme/jobs/1", "Greenhouse"),
    ("https://jobs.lever.co/acme/abc", "Lever"),
    ("https://jobs.ashbyhq.com/acme/abc", "Ashby"),
    ("https://apply.workable.com/acme/j/ABC/", "Workable"),
    ("http://boards.greenhouse.io/acme/jobs/1", ""),          # not https
    ("https://www.linkedin.com/jobs/view/1", ""),
    ("https://uk.indeed.com/viewjob?jk=1", ""),
    ("https://acme.wd3.myworkdayjobs.com/en-US/careers/job/1", ""),
    ("https://greenhouse.io.evil.example/jobs/1", ""),
    ("", ""),
])
def test_only_forms_on_the_supported_trackers(url, ats):
    assert autopilot.ats_of(url) == ats


def test_settings_are_checked():
    assert autopilot.clean_settings({"live": True, "daily_cap": 5, "min_fit": 60, "other": 1}) == \
        {"live": True, "daily_cap": 5, "min_fit": 60}
    for bad in ({"daily_cap": 0}, {"daily_cap": 11}, {"min_fit": 40}, {"min_fit": 80.5}, {"live": "yes"},
                {"enabled": 1}):
        with pytest.raises(ValueError):
            autopilot.clean_settings(bad)
    assert autopilot.clean_settings({"daily_cap": 99, "live": True}, strict=False) == {"live": True}


# ── A run, with the model and the browser faked ───────────────────────────────

URLS = {
    "alpha": "https://boards.greenhouse.io/alpha/jobs/1",
    "beta": "https://jobs.lever.co/beta/2",
    "gamma": "https://jobs.ashbyhq.com/gamma/3",
    "linked": "https://www.linkedin.com/jobs/view/4",
    "workday": "https://delta.wd3.myworkdayjobs.com/careers/job/5",
}


class World:
    """The fakes' script: each company's fit, and what its form leaves behind."""

    def __init__(self):
        self.fit = {name: (90, "strong") for name in URLS}
        self.forms = {name: {"questions": [CLEAN], "empty": [], "confirm": True} for name in URLS}
        self.filled: list[str] = []      # companies whose form was filled
        self.decided: dict[str, bool] = {}
        self.cv_paths: list[str] = []
        self.written: list[str] = []     # the documents written, as "cv" / "letter"
        self.reasons: list[str] = []     # the reason each letter was written with
        self.asks_for_codes: dict[str, bool] = {}   # company → whether the run could wait for an emailed code
        self.previews: dict[str, form_preview.Preview] = {}    # company → its form as its tracker gives it
        self.previewed: list[str] = []
        self.asked: list[str] = []       # questions put to the answerer
        self.answers: dict[str, dict] = {}   # question → its answer, when the bank and profile have one
        self.while_filling = None        # called with the company while its form is being filled
        self.answered: dict[str, list[dict]] = {}   # company → what the form's answerer said


@pytest.fixture
def world(db, ollama, monkeypatch):
    w = World()

    async def execute_tool(name, tool_input):
        if name == "score_job_fit":
            return {"ranked_jobs": [{"job_id": j["job_id"], "fit_score": w.fit[j["company"]][0],
                                     "level_match": w.fit[j["company"]][1], "reasoning": "why"}
                                    for j in tool_input["jobs"]]}
        if name == "generate_tailored_cv":
            w.written.append("cv")
            return {"cv": {"summary": f"Engineer, draft {len(w.written)}"}, "template_id": "classic"}
        if name == "generate_cover_letter":
            w.written.append("letter")
            w.reasons.append(tool_input["reason"])
            return {"letter": {"salutation": "Dear Hiring Manager,", "paragraphs": ["I'd like to join."],
                               "signoff": "Yours faithfully,", "candidate_name": "Ada Lovelace"}, "research": "", "gaps": ["Kafka"]}
        raise AssertionError(name)

    async def render_pdf(doc_type, doc, template_id=None):
        doc_id = uuid.uuid4().hex
        with open(pdf_generator.get_pdf_path(doc_id), "wb") as f:
            f.write(b"%PDF-1.4 fake")
        return doc_id

    async def ensure_full_description(job):
        return job

    async def apply_with_browser(job_url, persona, cover_letter, queue, frames, *, job_email, job_password, cv_path,
                                 cover_letter_path, answerer, decide, ask_code=None, your_turn=None):
        company = next(name for name, url in URLS.items() if url == job_url)
        w.filled.append(company)
        w.cv_paths.append(cv_path)
        w.asks_for_codes[company] = ask_code is not None
        assert cover_letter.startswith("Dear Hiring Manager,") and os.path.exists(cover_letter_path)
        form = w.forms[company]
        yield {"action": "Step 1: filling", "done": False}
        if w.while_filling:
            await w.while_filling(company)
        if form.get("asks"):
            w.answered[company] = await answerer(form["asks"])
        stopped = ""
        if form.get("turn") and your_turn is not None:    # the page wants the user (see browser_agent._users_turn)
            if not await your_turn(*form["turn"]):
                stopped = f"it waited for you and stopped: {form['turn'][1]}"
        filled = {"ready": not stopped, "error": stopped, "notes": "Filled it", "questions": form["questions"],
                  "empty": form["empty"], **form.get("left", {})}
        final = {"action": "Filled in; not sent", "done": True, "submitted": False, "submit_attempted": False,
                 **filled, "form_screenshot": JPEG}
        send = await decide(filled)
        w.decided[company] = send
        if send and form.get("breaks"):
            raise RuntimeError("the browser crashed")
        if send:
            final.update(submit_attempted=True, submitted=form["confirm"], submit_detail="Thanks for applying",
                         confirm_screenshot=JPEG, code_asked=form.get("code", ""))
            tries = 0   # as browser_agent._finish_unattended: ask, enter, send again, up to three codes
            while final["code_asked"] and ask_code is not None and tries < 3:
                tries += 1
                given = await ask_code(final["code_asked"], tries)
                if not given:
                    break
                if given == form.get("right_code"):
                    final.update(submitted=True, code_asked="")
        yield final

    async def read_many(urls):
        names = [next(name for name, url in URLS.items() if url == u) for u in urls]
        w.previewed += names
        return [w.previews.get(name) for name in names]

    async def answer_questions(questions, persona, bank, job, cover_letter="", extra_facts=(), unattended=None):
        w.asked += [q["question"] for q in questions]
        saved = {e["question"]: e["answer"] for e in bank}
        return [{**_answer(q["question"], "saved", saved[q["question"]]), "options": q.get("options") or []}
                if q["question"] in saved else w.answers.get(q["question"]) or _answer(q["question"], "needs_you")
                for q in questions]

    monkeypatch.setattr(form_preview, "read_many", read_many)
    monkeypatch.setattr(answers, "answer_questions", answer_questions)
    monkeypatch.setattr(agent, "execute_tool", execute_tool)
    monkeypatch.setattr(doc_render, "render_pdf", render_pdf)
    monkeypatch.setattr(jobs_db, "ensure_full_description", ensure_full_description)
    monkeypatch.setattr(browser_agent, "apply_with_browser", apply_with_browser)
    monkeypatch.setattr(doc_check, "check_facts", lambda *a, **k: [])
    monkeypatch.setattr(autopilot, "_CODE_WAIT_S", 0.05)   # nobody types a code in unless a test does
    monkeypatch.setattr(autopilot, "_TURN_WAIT_S", 0.05)   # nor takes a turn
    jobs_db.add_jobs([make_job(i, f"Graduate Engineer {name}", name, url=url, description="Python")
                      for i, (name, url) in enumerate(URLS.items())])
    return w


@pytest.fixture
def ada(world):
    uid = tracker.create_user("ada@example.com", "h")
    tracker.update_user_persona(uid, PERSONA)
    return uid


def _run(uid, **settings):
    if settings:
        autopilot.save_settings(uid, settings)
    return asyncio.run(autopilot.run(uid))


def _runs(uid) -> dict[str, dict]:
    return {r["company"]: r for r in tracker.list_autopilot_runs(uid)}


def test_practice_mode_fills_but_never_sends(ada, world):
    result = _run(ada)
    assert sorted(world.filled) == ["alpha", "beta", "gamma"]            # LinkedIn and Workday never opened
    assert world.decided == {"alpha": False, "beta": False, "gamma": False}
    runs = _runs(ada)
    assert {r["outcome"] for r in runs.values()} == {"ready"} and all(r["practice"] for r in runs.values())
    assert result["counts"] == {"ready": 3}
    assert tracker.list_applications(ada) == []                           # practice leaves the tracker alone
    assert all(path and os.path.exists(path) for path in world.cv_paths)  # the tailored CV went up


def test_live_mode_sends_clean_forms_and_keeps_screenshots(ada, world):
    _run(ada, live=True)
    runs = _runs(ada)
    assert {name: r["outcome"] for name, r in runs.items()} == \
        {"alpha": "submitted", "beta": "submitted", "gamma": "submitted"}
    for run in runs.values():
        for which in ("form", "confirm"):
            with open(autopilot.screenshot_path({**run, "user_id": ada}, which), "rb") as f:
                assert f.read() == base64.b64decode(JPEG)
    apps = {a["company"]: a for a in tracker.list_applications(ada)}
    assert {a["status"] for a in apps.values()} == {"Applied"} and apps["alpha"]["notes"] == "Sent by autopilot."
    assert apps["alpha"]["questions"] == [CLEAN]
    assert autopilot.sent_last_day(ada) == 3


def test_the_daily_limit_stops_the_run(ada, world):
    _run(ada, live=True, daily_cap=2)
    assert sorted(r["outcome"] for r in _runs(ada).values()) == ["submitted", "submitted"]
    assert len(world.filled) == 2
    result = _run(ada)                                                    # same day: nothing more is tried
    assert "limit of 2 a day" in result["note"] and len(world.filled) == 2


def test_a_form_that_needs_the_user_is_held_with_reasons(ada, world):
    world.forms["alpha"]["questions"] = [CLEAN, _answer("Do you hold SC clearance?", "needs_you")]
    world.forms["beta"]["empty"] = ["Preferred pronouns"]
    _run(ada, live=True)
    runs = _runs(ada)
    assert runs["alpha"]["outcome"] == "needs_you" and "Do you hold SC clearance?" in runs["alpha"]["reasons"][0]
    assert runs["beta"]["outcome"] == "needs_you" and "Preferred pronouns" in runs["beta"]["reasons"][0]
    assert runs["gamma"]["outcome"] == "submitted"
    assert world.decided == {"alpha": False, "beta": False, "gamma": True}
    apps = {a["company"]: a for a in tracker.list_applications(ada)}
    assert apps["alpha"]["status"] == "Pending Review" and apps["gamma"]["status"] == "Applied"


def test_a_click_the_page_doesnt_confirm_is_not_counted_as_applied(ada, world):
    world.forms["alpha"]["confirm"] = False
    _run(ada, live=True)
    run = _runs(ada)["alpha"]
    assert run["outcome"] == "unconfirmed" and "Check whether it went through" in run["reasons"][0]
    assert {a["company"]: a["status"] for a in tracker.list_applications(ada)}["alpha"] == "Pending Review"
    assert autopilot.sent_last_day(ada) == 3                              # still counts toward the limit


ASKED = ("A verification code was sent to ada@example.com. To submit your application, enter the 8-character code to "
         "confirm you're a human.")


def test_a_site_that_emails_a_code_holds_the_application_for_the_user(ada, world):
    world.forms["alpha"].update(confirm=False, code=ASKED)
    _run(ada, live=True)                            # nobody types the code in
    run = _runs(ada)["alpha"]
    assert run["outcome"] == "needs_you" and ASKED in run["reasons"][0]
    assert "no code was typed in" in run["reasons"][0] and "wasn't sent" in run["reasons"][0]
    app = {a["company"]: a for a in tracker.list_applications(ada)}["alpha"]
    assert app["status"] == "Pending Review" and "asked for a code it emailed you" in app["notes"]
    assert autopilot.sent_last_day(ada) == 2                              # beta and gamma: alpha didn't go


def test_a_code_typed_into_windrush_sends_the_form_held_open_for_it(ada, world, monkeypatch):
    monkeypatch.setattr(autopilot, "_CODE_WAIT_S", 5)
    world.forms["alpha"].update(confirm=False, code=ASKED, right_code="AB12CD34")
    autopilot.save_settings(ada, {"live": True})
    seen: list[dict] = []

    async def type_in(code: str, after: asyncio.Future | None = None) -> asyncio.Future:
        # Wait for the form to be held open for a code (a new wait, not the one answered last), then type it in.
        while not autopilot._codes or next(iter(autopilot._codes.values())) is after:
            await asyncio.sleep(0.01)
        run_id, waiting = next(iter(autopilot._codes.items()))
        seen.append(tracker.get_autopilot_run(ada, run_id))
        assert autopilot.give_code(run_id, code)
        return waiting

    async def main():
        task = asyncio.create_task(autopilot.run(ada))
        first = await asyncio.wait_for(type_in("WRONG123"), 5)      # a code that doesn't take: it asks again
        await asyncio.wait_for(type_in("AB12CD34", after=first), 5)
        return await task
    asyncio.run(main())

    assert [r["outcome"] for r in seen] == ["awaiting_code", "awaiting_code"]
    assert ASKED in seen[0]["reasons"][0] and "Type it in here within" in seen[0]["reasons"][0]
    assert "The last code didn't work" in seen[1]["reasons"][0]
    run = _runs(ada)["alpha"]
    assert run["outcome"] == "submitted" and "Sent after you typed in the code" in run["notes"]
    assert {a["company"]: a["status"] for a in tracker.list_applications(ada)}["alpha"] == "Applied"
    assert autopilot._codes == {}


def test_a_practice_run_never_waits_for_a_code(ada, world):
    _run(ada)
    assert world.asks_for_codes == {"alpha": False, "beta": False, "gamma": False}
    _run(ada, live=True)
    assert world.asks_for_codes == {"alpha": True, "beta": True, "gamma": True}


def test_a_restart_while_a_form_waits_for_its_code_holds_it(ada, world):
    run_id = tracker.start_autopilot_run(ada, {"id": "j1", "title": "Engineer", "company": "alpha"}, "awaiting_code")
    tracker.finish_stale_autopilot_runs()
    run = tracker.get_autopilot_run(ada, run_id)
    assert run["outcome"] == "needs_you" and "restarted while the form waited for the code" in run["reasons"][0]


@pytest.mark.parametrize("go", [True, False])
def test_a_page_only_you_can_deal_with_waits_for_your_word(ada, world, monkeypatch, go):
    monkeypatch.setattr(autopilot, "_TURN_WAIT_S", 5)
    world.forms["alpha"]["turn"] = ("human_check", "an \"I'm not a robot\" box (reCAPTCHA)")
    seen: list[dict] = []

    async def take_it():
        while not autopilot._turns:
            await asyncio.sleep(0.01)
        run_id = next(iter(autopilot._turns))
        seen.append(tracker.get_autopilot_run(ada, run_id))
        assert autopilot.take_turn(run_id, go)
        assert not autopilot.take_turn(run_id, go)      # once only

    async def main():
        task = asyncio.create_task(autopilot.run(ada))
        await asyncio.wait_for(take_it(), 5)
        return await task
    asyncio.run(main())

    assert seen[0]["outcome"] == "your_turn"
    assert seen[0]["reasons"][0].startswith("The site wants to check you're a person: an \"I'm not a robot\" box")
    assert "then press Resume here within 0 minutes, or Skip to leave this job" in seen[0]["reasons"][0]   # 5s here
    run = _runs(ada)["alpha"]
    if go:
        assert run["outcome"] == "ready"                 # practice: it went on, filled it, and would have sent it
    else:
        assert run["outcome"] == "needs_you" and "it waited for you and stopped" in run["reasons"][0]
    assert autopilot._turns == {}


def test_nobody_taking_the_turn_holds_the_form(ada, world):
    world.forms["alpha"]["turn"] = ("sign_in", "a Workday account")
    _run(ada, live=True)
    run = _runs(ada)["alpha"]
    assert run["outcome"] == "needs_you" and "it waited for you and stopped: a Workday account" in run["reasons"][0]
    assert world.decided["alpha"] is False


def test_a_restart_while_a_form_waits_for_you_ends_it(ada, world):
    run_id = tracker.start_autopilot_run(ada, {"id": "j1", "title": "Engineer", "company": "alpha"}, "your_turn")
    tracker.finish_stale_autopilot_runs()
    run = tracker.get_autopilot_run(ada, run_id)
    assert run["outcome"] == "failed" and "restarted" in run["reasons"][0]


def test_the_turn_endpoint_gives_your_word_to_the_waiting_form(ada, world, client_for, monkeypatch):
    run_id = tracker.start_autopilot_run(ada, {"id": "j1", "title": "Engineer", "company": "alpha"}, "your_turn")
    given: list[tuple[str, bool]] = []
    monkeypatch.setattr(autopilot, "take_turn", lambda rid, go: given.append((rid, go)) or True)
    client = client_for(ada)
    assert client.post(f"/autopilot/runs/{run_id}/turn", json={"go": True}).json() == {"accepted": True}
    assert client.post(f"/autopilot/runs/{run_id}/turn", json={"go": False}).json() == {"accepted": True}
    assert given == [(run_id, True), (run_id, False)]

    monkeypatch.setattr(autopilot, "take_turn", lambda rid, go: False)     # its wait ran out
    gone = client.post(f"/autopilot/runs/{run_id}/turn", json={"go": True})
    assert gone.status_code == 409 and "isn't waiting for you" in gone.json()["detail"]
    tracker.update_autopilot_run(run_id, user_id=ada, outcome="needs_you")
    assert client.post(f"/autopilot/runs/{run_id}/turn", json={"go": True}).status_code == 409


def test_poor_fits_and_stretches_are_skipped_without_filling(ada, world):
    world.fit["alpha"] = (60, "strong")
    world.fit["beta"] = (95, "reach")
    _run(ada, live=True)
    runs = _runs(ada)
    assert runs["alpha"]["outcome"] == "skipped" and "under your threshold of 75" in runs["alpha"]["reasons"][0]
    assert runs["beta"]["outcome"] == "skipped" and "stretch" in runs["beta"]["reasons"][0]
    assert world.filled == ["gamma"]


def test_each_job_is_tried_once_but_practice_runs_dont_count_once_live(ada, world):
    world.forms["alpha"]["questions"] = [_answer("Visa?", "needs_you")]
    _run(ada)                                       # practice: all three filled
    _run(ada)                                       # nothing new
    assert len(world.filled) == 3
    _run(ada, live=True)                            # live: the practice ones are tried for real, but for alpha,
    assert sorted(world.filled[3:]) == ["beta", "gamma"]        # still waiting on the same question
    _run(ada)                                       # and then not again
    assert len(world.filled) == 5


def test_a_live_send_uses_the_documents_the_practice_run_showed(ada, world):
    _run(ada)                                       # practice: writes and keeps a CV and letter per job
    practice = _runs(ada)
    assert len(world.written) == 6 and "documents" not in practice["alpha"]   # listings stay small
    _run(ada, live=True)
    live = _runs(ada)
    assert len(world.written) == 6                  # nothing rewritten: what the user saw is what went up
    assert sorted(world.cv_paths[3:]) == sorted(world.cv_paths[:3])
    for name in ("alpha", "beta", "gamma"):
        assert (live[name]["cv_doc_id"], live[name]["letter_doc_id"]) == \
            (practice[name]["cv_doc_id"], practice[name]["letter_doc_id"])
        assert live[name]["notes"].startswith("Used the CV and cover letter from the practice run of ")
    sent_cv = {a["company"]: a["tailored_cv"] for a in tracker.list_applications(ada)}["alpha"]
    assert json.loads(sent_cv) == tracker.autopilot_documents(ada, practice["alpha"]["job_id"])["cv"]


def test_a_practice_run_writes_new_documents_each_time(ada, world):
    _run(ada)
    first = _runs(ada)["alpha"]
    asyncio.run(autopilot.run(ada, first["job_id"]))   # a practice retry of one job
    again = _runs(ada)["alpha"]
    assert len(world.written) == 8 and again["cv_doc_id"] != first["cv_doc_id"]
    assert tracker.autopilot_documents(ada, first["job_id"])["cv"]["summary"] == "Engineer, draft 7"


def test_documents_the_profile_no_longer_backs_are_written_again_but_never_swapped_live(ada, world, monkeypatch):
    _only(world, "alpha")
    _run(ada)
    stale = _runs(ada)["alpha"]["cv_doc_id"]
    kept = autopilot.document_problems

    def problems(cv, letter, persona, job, research=""):
        return ["The tailored CV says something your profile doesn't back: “Old”"] if cv["summary"].endswith("draft 1") \
            else kept(cv, letter, persona, job, research)
    monkeypatch.setattr(autopilot, "document_problems", problems)
    _run(ada, live=True)                            # live: the same CV, so the form is held and nothing goes
    held = _runs(ada)["alpha"]
    assert held["cv_doc_id"] == stale and held["outcome"] == "needs_you" and "doesn't back" in held["reasons"][0]
    assert tracker.autopilot_sent_since(ada, "") == 0 and len(world.written) == 2

    # A practice try that carries on by itself writes new ones.
    tracker.update_autopilot_run(held["id"], user_id=ada, hold="", reasons=[], practice=True)
    _run(ada, live=False)
    again = _runs(ada)["alpha"]
    assert again["outcome"] == "ready" and again["cv_doc_id"] != stale and len(world.written) == 4
    assert not (again["notes"] or "").startswith("Used the CV")


def test_a_live_send_writes_documents_when_the_earlier_ones_are_gone(ada, world):
    _run(ada)
    alpha = _runs(ada)["alpha"]
    os.remove(pdf_generator.get_pdf_path(alpha["letter_doc_id"]))
    _run(ada, live=True)
    live = _runs(ada)
    assert len(world.written) == 8                  # alpha's pair again; beta's and gamma's kept
    assert live["alpha"]["cv_doc_id"] != alpha["cv_doc_id"] and not live["alpha"]["notes"].startswith("Used")
    assert live["beta"]["notes"].startswith("Used the CV and cover letter")


def test_jobs_already_in_the_tracker_are_left_alone(ada, world):
    tracker.add_application(ada, {"job_id": "x", "title": "Graduate Engineer alpha", "company": "alpha"}, {}, "", {},
                            status="Saved")
    _run(ada)
    assert sorted(world.filled) == ["beta", "gamma"]


def test_a_retry_tries_a_held_job_again_even_below_the_threshold(ada, world):
    world.fit["alpha"] = (60, "strong")
    _run(ada, live=True)
    skipped = _runs(ada)["alpha"]
    asyncio.run(autopilot.run(ada, skipped["job_id"]))
    assert _runs(ada)["alpha"]["outcome"] == "submitted"


# ── Endpoints ─────────────────────────────────────────────────────────────────

def test_status_settings_and_runs_endpoints(ada, world, client_for):
    client = client_for(ada)
    status = client.get("/autopilot").json()
    assert status["settings"] == autopilot.DEFAULTS and status["running"] is False and status["sent_last_day"] == 0
    assert client.put("/autopilot/settings", json={"daily_cap": 50}).status_code == 400
    assert client.put("/autopilot/settings", json={"live": True, "daily_cap": 2}).json()["daily_cap"] == 2
    assert client.get("/autopilot").json()["settings"]["live"] is True

    world.forms["alpha"]["questions"] = [_answer("Visa?", "needs_you")]
    asyncio.run(autopilot.run(ada))
    runs = {r["company"]: r for r in client.get("/autopilot/runs").json()}
    assert runs["alpha"]["outcome"] == "needs_you" and runs["alpha"]["screenshots"] == ["form"]
    assert runs["beta"]["screenshots"] == ["form", "confirm"] and "user_id" not in runs["beta"]

    shot = client.get(f"/autopilot/runs/{runs['beta']['id']}/screenshots/confirm")
    assert shot.status_code == 200 and shot.headers["content-type"] == "image/jpeg"
    assert client.get(f"/autopilot/runs/{runs['alpha']['id']}/screenshots/confirm").status_code == 404
    assert client.get(f"/autopilot/runs/{runs['alpha']['id']}/screenshots/passwd").status_code == 404

    assert client.post(f"/autopilot/runs/{runs['beta']['id']}/dismiss").status_code == 400   # sent: stays
    assert client.post(f"/autopilot/runs/{runs['beta']['id']}/retry").status_code == 400
    assert client.post(f"/autopilot/runs/{runs['alpha']['id']}/dismiss").json() == {"dismissed": runs["alpha"]["id"]}
    assert tracker.get_autopilot_run(ada, runs["alpha"]["id"])["outcome"] == "dismissed"


def test_a_handover_pack_holds_what_applying_by_hand_needs(ada, world, client_for):
    world.forms["alpha"]["questions"] = [CLEAN, _answer("Do you hold SC clearance?", "needs_you")]
    asyncio.run(autopilot.run(ada))
    run = _runs(ada)["alpha"]
    reply = client_for(ada).get(f"/autopilot/runs/{run['id']}/pack")
    assert reply.status_code == 200 and reply.headers["content-type"] == "application/zip"
    assert reply.headers["content-disposition"] == 'attachment; filename="Windrush - alpha - Graduate Engineer alpha.zip"'
    with zipfile.ZipFile(io.BytesIO(reply.content)) as pack:
        assert sorted(pack.namelist()) == ["Ada_Lovelace_CV.pdf", "Ada_Lovelace_Cover_Letter.pdf", "alpha - answers.txt"]
        assert pack.read("Ada_Lovelace_CV.pdf") == open(pdf_generator.get_pdf_path(run["cv_doc_id"]), "rb").read()
        sheet = pack.read("alpha - answers.txt").decode()
    assert sheet.startswith(f"Graduate Engineer alpha at alpha\n{URLS['alpha']}\n")
    assert "Held because:\n- 1 question only you can answer" in sheet
    assert "Q: Do you have the right to work in the UK?\nA: Yes" in sheet
    assert "Q: Do you hold SC clearance?\nA: (left for you to answer)" in sheet
    assert "for a form that wants it pasted:\n\nDear Hiring Manager,\n\nI'd like to join." in sheet


def test_the_code_endpoint_hands_a_typed_code_to_the_waiting_form(ada, world, client_for, monkeypatch):
    run_id = tracker.start_autopilot_run(ada, {"id": "j1", "title": "Engineer", "company": "alpha"}, "awaiting_code")
    handed: list[tuple[str, str]] = []
    monkeypatch.setattr(autopilot, "give_code", lambda rid, code: handed.append((rid, code)) or True)
    client = client_for(ada)
    assert client.post(f"/autopilot/runs/{run_id}/code", json={"code": " ab12-cd34 "}).json() == {"accepted": True}
    assert handed == [(run_id, "ab12cd34")]
    assert client.post(f"/autopilot/runs/{run_id}/code", json={"code": "12"}).status_code == 400
    assert client.post(f"/autopilot/runs/{run_id}/code", json={"code": "<script>"}).status_code == 400

    monkeypatch.setattr(autopilot, "give_code", lambda rid, code: False)   # its wait ran out
    gone = client.post(f"/autopilot/runs/{run_id}/code", json={"code": "AB12CD34"})
    assert gone.status_code == 409 and "isn't waiting" in gone.json()["detail"]
    tracker.update_autopilot_run(run_id, user_id=ada, outcome="needs_you")
    assert client.post(f"/autopilot/runs/{run_id}/code", json={"code": "AB12CD34"}).status_code == 409


def test_the_letter_uses_the_reason_kept_for_the_job_and_gaps_are_shown_to_the_user(ada, world, client_for):
    client = client_for(ada)
    asyncio.run(autopilot.run(ada))
    run = _runs(ada)["alpha"]
    assert run["gaps"] == ["Kafka"] and "documents" not in run and set(world.reasons) == {""}

    url = f"/jobs/{run['job_id']}/letter-reason"
    assert client.get(url).json() == {"reason": ""}
    assert client.put(url, json={"reason": "  I use\nalpha every day "}).json() == {"reason": "I use alpha every day"}
    asyncio.run(autopilot.run(ada, run["job_id"]))
    assert world.reasons[-1] == "I use alpha every day"
    assert client.put(url, json={"reason": ""}).json() == {"reason": ""} == client.get(url).json()
    assert len(client.put(url, json={"reason": "x" * 900}).json()["reason"]) == tracker.LETTER_REASON_CHARS


def test_a_letter_reason_is_only_its_own_users(ada, client_for, make_user):
    client_for(ada).put("/jobs/j1/letter-reason", json={"reason": "Mine"})
    assert tracker.letter_reason(make_user("bob@example.com"), "j1") == "" and tracker.letter_reason(ada, "j1") == "Mine"


def test_a_handover_pack_needs_the_runs_documents(ada, world, client_for):
    asyncio.run(autopilot.run(ada))
    run = _runs(ada)["alpha"]
    os.remove(pdf_generator.get_pdf_path(run["letter_doc_id"]))
    reply = client_for(ada).get(f"/autopilot/runs/{run['id']}/pack")
    assert reply.status_code == 404 and "aren't there any more" in reply.json()["detail"]


def test_another_users_runs_are_out_of_reach(ada, world, client_for, make_user):
    asyncio.run(autopilot.run(ada))
    run_id = tracker.list_autopilot_runs(ada)[0]["id"]
    other = client_for(make_user("eve@example.com"))
    assert other.get("/autopilot/runs").json() == []
    for path in (f"/autopilot/runs/{run_id}/screenshots/form", f"/autopilot/runs/{run_id}/pack"):
        assert other.get(path).status_code == 404
    assert other.post(f"/autopilot/runs/{run_id}/dismiss").status_code == 404
    assert other.post(f"/autopilot/runs/{run_id}/retry").status_code == 404
    assert other.post(f"/autopilot/runs/{run_id}/code", json={"code": "AB12CD34"}).status_code == 404


def test_nothing_starts_while_the_users_browser_is_closed(ada, world, client_for, monkeypatch):
    asyncio.run(autopilot.run(ada))
    run_id = tracker.list_autopilot_runs(ada)[0]["id"]
    tracker.update_autopilot_run(run_id, user_id=ada, outcome="failed")
    monkeypatch.setenv(shared_browser.ENV, "http://127.0.0.1:1")
    started = []
    monkeypatch.setattr(autopilot, "start", lambda *a: started.append(a) or True)
    for path in ("/autopilot/run", f"/autopilot/runs/{run_id}/retry"):
        reply = client_for(ada).post(path)
        assert reply.status_code == 409 and "Windrush browser isn't open" in reply.json()["detail"]
    assert started == []


def test_a_run_ends_when_the_users_browser_is_closed_and_uses_up_no_tries(ada, world, monkeypatch):
    monkeypatch.setenv(shared_browser.ENV, "http://127.0.0.1:1")
    result = asyncio.run(autopilot.run(ada))
    assert "Windrush browser isn't open" in result["note"]
    assert not {"failed", "ready", "submitted", "running"} & {r["outcome"] for r in tracker.list_autopilot_runs(ada)}


def test_a_scheduled_run_waits_for_the_users_browser(ada, world, monkeypatch):
    autopilot.save_settings(ada, {"enabled": True})
    monkeypatch.setenv(shared_browser.ENV, "http://127.0.0.1:1")
    monkeypatch.setattr(autopilot, "_TICK_S", 0.01)
    started = []
    monkeypatch.setattr(autopilot, "start", lambda user_id, *a: started.append(user_id))

    async def go():
        task = asyncio.create_task(autopilot.keep_running())
        await asyncio.sleep(3)
        assert started == []
        monkeypatch.delenv(shared_browser.ENV)
        await asyncio.sleep(3)
        task.cancel()
    asyncio.run(go())
    assert started and set(started) == {ada}


def test_one_run_at_a_time(ada, world, client_for, monkeypatch):
    autopilot._runs[ada] = autopilot._Run(started_at="now", live=False)
    try:
        assert client_for(ada).post("/autopilot/run").status_code == 409
        assert autopilot.start(ada) is False
    finally:
        autopilot._runs.pop(ada, None)


# ── Never sending what it shouldn't ───────────────────────────────────────────

def _only(world, *names):
    """Leave just these companies' jobs in the feed."""
    for name in URLS:
        if name not in names:
            world.fit[name] = (10, "ok")


def test_turning_sending_off_mid_fill_stops_the_send(ada, world):
    async def turn_off(company):
        autopilot.save_settings(ada, {"live": False})
    _only(world, "alpha")
    world.while_filling = turn_off
    _run(ada, live=True)
    run = _runs(ada)["alpha"]
    assert world.decided == {"alpha": False} and run["outcome"] == "needs_you"
    assert "Sending was turned off" in run["reasons"][0] and run["hold"] == "off"
    world.while_filling = None
    _run(ada, live=True)                                # back on: it goes, with the same documents
    assert _runs(ada)["alpha"]["outcome"] == "submitted" and len(world.written) == 2


def test_a_job_applied_to_by_hand_meanwhile_isnt_sent_again(ada, world):
    async def apply_by_hand(company):
        tracker.add_application(ada, {"title": f"Graduate  Engineer {company.upper()}", "company": company}, {}, "", {},
                                status="Interview")
    _only(world, "alpha")
    world.while_filling = apply_by_hand
    _run(ada, live=True)
    assert world.decided == {"alpha": False}
    assert "it's Interview in your applications" in _runs(ada)["alpha"]["reasons"][0]
    asyncio.run(autopilot.run(ada, _runs(ada)["alpha"]["job_id"]))      # nor when retried
    assert world.filled == ["alpha"] and "already applied" in autopilot._last[ada]["note"]


def test_one_ad_listed_twice_is_one_application(ada, world):
    jobs_db.add_jobs([make_job(50, "Graduate Engineer Alpha", "alpha", url="https://boards.greenhouse.io/alpha/jobs/99",
                               description="Python", location="London, England")])
    URLS["alpha2"] = "https://boards.greenhouse.io/alpha/jobs/99"
    world.fit["alpha2"], world.forms["alpha2"] = (90, "strong"), world.forms["alpha"]
    try:
        _run(ada, live=True, daily_cap=9)
    finally:
        del URLS["alpha2"]
    assert len([c for c in world.filled if c.startswith("alpha")]) == 1


def test_a_crash_after_the_click_is_never_recorded_as_not_sent(ada, world):
    world.forms["alpha"]["breaks"] = True
    _only(world, "alpha")
    _run(ada, live=True)
    run = _runs(ada)["alpha"]
    assert run["outcome"] == "unconfirmed" and "The submit button was clicked" in run["reasons"][0]
    assert autopilot.sent_last_day(ada) == 1
    _run(ada)
    assert world.filled == ["alpha"]                    # and it isn't sent a second time


def test_dismissing_a_run_that_may_have_gone_keeps_it_counted_and_unsendable(ada, world, client_for):
    world.forms["alpha"]["confirm"] = False
    _only(world, "alpha")
    _run(ada, live=True, daily_cap=1)
    run = _runs(ada)["alpha"]
    client = client_for(ada)
    assert client.post(f"/autopilot/runs/{run['id']}/dismiss").status_code == 200
    assert autopilot.sent_last_day(ada) == 1
    reply = client.post(f"/autopilot/runs/{run['id']}/retry")
    assert reply.status_code == 400 and "may have gone through" in reply.json()["detail"]


def test_a_restart_mid_send_leaves_it_to_check_not_to_retry(ada, world):
    run_id = tracker.start_autopilot_run(ada, {"id": "j1", "title": "T", "company": "C"})
    tracker.update_autopilot_run(run_id, user_id=ada, outcome="unconfirmed", submit_clicked_at=autopilot._clicked_now())
    tracker.finish_stale_autopilot_runs()
    assert tracker.get_autopilot_run(ada, run_id)["outcome"] == "unconfirmed"


def test_stopping_a_run_sends_nothing_and_says_so(ada, world):
    async def main():
        reached = asyncio.Event()

        async def hang(company):
            reached.set()
            await asyncio.sleep(60)
        world.while_filling = hang
        assert autopilot.stop(ada) is False
        assert autopilot.start(ada)
        task = autopilot._runs[ada].task
        await asyncio.wait_for(reached.wait(), 10)
        assert autopilot.stop(ada) and autopilot.status(ada)["stopping"]
        await asyncio.wait_for(task, 10)
    _only(world, "alpha")
    autopilot.save_settings(ada, {"live": True})
    asyncio.run(main())
    run = _runs(ada)["alpha"]
    assert run["outcome"] == "failed" and "You stopped autopilot" in run["reasons"][0]
    assert world.decided == {} and ada not in autopilot._runs and autopilot._last[ada]["note"] == "You stopped this run."


def test_the_stop_endpoint(ada, world, client_for):
    assert client_for(ada).post("/autopilot/stop").status_code == 409


# ── Which jobs it takes ───────────────────────────────────────────────────────

def test_jobs_far_down_the_feed_are_reached(ada, world, monkeypatch):
    # 60 feed jobs were looked at, most of them not on a supported tracker: 10 of 269 were ever in reach.
    seen = {}

    def get_jobs(**kwargs):
        seen.update(kwargs)
        others = [{"id": f"x{i}", "title": f"Job {i}", "company": "X", "url": f"https://www.adzuna.co.uk/{i}"}
                  for i in range(500)]
        return (others + [jobs_db.get_job(str(r)) for r in ids])[:kwargs["limit"]], False
    ids = [j["id"] for j in jobs_db.get_jobs(limit=50)[0]]
    monkeypatch.setattr(jobs_db, "get_jobs", get_jobs)
    _run(ada)
    assert sorted(world.filled) == ["alpha", "beta", "gamma"]


def test_it_keeps_scoring_past_a_batch_of_stretches(ada, world, monkeypatch):
    monkeypatch.setattr(autopilot, "_SCORE_PER_RUN", 1)
    world.fit["alpha"] = world.fit["beta"] = (95, "reach")
    _run(ada)
    assert world.filled == ["gamma"]


def test_employers_to_avoid_and_senior_roles_are_passed_over_without_scoring(ada, world):
    tracker.update_user_persona(ada, {**PERSONA, "preferences": {**PERSONA["preferences"], "companies_to_avoid": ["Beta"]}})
    assert autopilot._passed_over({"company": "beta"}, tracker.get_user_persona(ada))
    _run(ada)
    assert "beta" not in world.filled and "beta" not in _runs(ada)
    junior = {"education": [{"degree": "BSc", "is_currently_enrolled": True}]}
    assert agent.career_stage(junior) == "junior"
    assert autopilot._passed_over({"company": "A", "level": "senior"}, junior)
    assert autopilot._passed_over({"company": "A", "level": "mid", "years_min": 5}, junior)
    assert not autopilot._passed_over({"company": "A", "level": "mid", "years_min": 2}, junior)
    assert not autopilot._passed_over({"company": "A", "level": "mid", "years_min": None}, junior)


def test_lowering_the_threshold_brings_back_jobs_it_had_skipped(ada, world):
    world.fit = {name: (70, "ok") for name in URLS} | {"beta": (70, "reach")}
    _run(ada)
    assert world.filled == []
    _run(ada, min_fit=65)
    assert sorted(world.filled) == ["alpha", "gamma"]       # a stretch stays skipped


def test_a_changed_profile_has_skipped_jobs_scored_again(ada, world):
    world.fit = {name: (40, "ok") for name in URLS}
    _run(ada)
    world.fit = {name: (90, "ok") for name in URLS}
    _run(ada)
    assert world.filled == []                                # nothing changed: not scored again
    tracker.update_user_persona(ada, {**PERSONA, "summary": "Now with Rust"})
    _run(ada)
    assert sorted(world.filled) == ["alpha", "beta", "gamma"]


def test_a_try_that_broke_is_tried_again_after_a_rest_and_not_for_ever(ada, world, monkeypatch):
    _only(world, "alpha")

    async def crash(company):
        raise RuntimeError("Chrome went away")
    world.while_filling = crash
    _run(ada)
    _run(ada)
    assert world.filled == ["alpha"]                         # not straight away
    monkeypatch.setattr(autopilot, "_RETRY_AFTER", autopilot.timedelta(0))
    for _ in range(4):
        _run(ada)
    assert world.filled == ["alpha"] * autopilot._MAX_TRIES


def test_a_form_the_daily_limit_held_goes_first_next_time(ada, world, monkeypatch):
    _only(world, "alpha")
    monkeypatch.setattr(autopilot, "sent_last_day", lambda uid: 3 if world.filled else 0)
    _run(ada, live=True)
    assert _runs(ada)["alpha"]["hold"] == "cap"
    monkeypatch.setattr(autopilot, "sent_last_day", lambda uid: 0)
    _run(ada)
    assert _runs(ada)["alpha"]["outcome"] == "submitted"


def test_a_retry_goes_ahead_when_its_fit_cant_be_scored(ada, world, monkeypatch):
    job_id = jobs_db.get_jobs(limit=50)[0]
    job_id = next(j["id"] for j in job_id if j["company"] == "alpha")

    async def no_scores(jobs, persona):
        return {}
    monkeypatch.setattr(autopilot, "_fit_scores", no_scores)
    asyncio.run(autopilot.run(ada, job_id))
    assert world.filled == ["alpha"]


# ── Reading the form first ────────────────────────────────────────────────────

CLEARANCE = "Do you currently hold an active UK security clearance?"
RIGHT = "Do you have the right to work in the UK?"


def _preview(*questions, required=True):
    return form_preview.Preview(open=True, questions=[{"question": q, "options": ["Yes", "No"], "required": required}
                                                      for q in questions])


def test_a_closed_job_is_dropped_before_anything_is_written(ada, world):
    _only(world, "alpha")
    world.previews["alpha"] = form_preview.Preview(open=False)
    result = _run(ada)
    assert world.filled == [] and world.written == [] and result["counts"]["closed"] == 1
    assert "alpha" not in {j["company"] for j in jobs_db.get_jobs(limit=50)[0]}      # gone from the feed too


def test_a_form_only_the_user_can_answer_is_parked_unopened_and_carries_on_once_answered(ada, world):
    _only(world, "alpha")
    world.previews["alpha"] = _preview(RIGHT, CLEARANCE)
    world.answers[RIGHT] = CLEAN
    result = _run(ada)
    run = _runs(ada)["alpha"]
    assert world.filled == [] and world.written == [] and result["counts"]["parked"] == 1
    assert run["outcome"] == "needs_you" and CLEARANCE in run["reasons"][0] and run["hold"] == "questions,unopened"
    assert [q["source"] for q in run["questions"]] == ["profile", "needs_you"]

    world.asked.clear()
    _run(ada)
    assert world.filled == [] and world.asked == []          # nothing new: not even asked again
    answers.save(ada, CLEARANCE, "No")
    _run(ada)
    assert world.filled == ["alpha"] and _runs(ada)["alpha"]["outcome"] == "ready"


def test_a_held_form_whose_answers_changed_but_still_lacks_one_stays_parked(ada, world):
    _only(world, "alpha")
    world.previews["alpha"] = _preview(CLEARANCE, "Have you worked here before?")
    _run(ada)
    answers.save(ada, CLEARANCE, "No")
    _run(ada)
    run = _runs(ada)["alpha"]
    assert world.filled == [] and "1 question only you can answer" in run["reasons"][0]
    assert "worked here before" in run["reasons"][0]
    assert {q["question"]: q["answer"] for q in run["questions"]}[CLEARANCE] == "No"


def test_the_form_gets_the_answers_the_preview_got(ada, world):
    _only(world, "alpha")
    world.previews["alpha"] = _preview(RIGHT)
    world.answers[RIGHT] = CLEAN
    world.forms["alpha"]["asks"] = [{"question": RIGHT, "options": ["Yes", "No"]}, {"question": "Notice period?"}]
    _run(ada)
    assert world.asked == [RIGHT, "Notice period?"]          # asked once, though the form asked it again
    assert [a["answer"] for a in world.answered["alpha"]] == ["Yes", ""]


def test_a_previewed_answer_the_form_doesnt_offer_is_asked_afresh():
    cached = {answers.question_key(RIGHT): CLEAN}
    assert autopilot._from_preview(cached, {"question": RIGHT, "options": ["Yes", "No"]})["answer"] == "Yes"
    assert autopilot._from_preview(cached, {"question": RIGHT, "options": ["Yes, I do", "No"]}) is None
    assert autopilot._from_preview(cached, {"question": RIGHT, "options": ["Yes"], "saved_only": True}) is None
    assert autopilot._from_preview(cached, {"question": "Another?", "options": []}) is None


def test_the_users_own_retry_fills_the_form_whatever_it_asks(ada, world):
    _only(world, "alpha")
    world.previews["alpha"] = _preview(CLEARANCE)
    _run(ada)
    asyncio.run(autopilot.run(ada, _runs(ada)["alpha"]["job_id"]))
    assert world.filled == ["alpha"]


def test_when_the_previews_questions_cant_be_read_the_form_is_filled(ada, world):
    _only(world, "alpha")
    world.previews["alpha"] = _preview(CLEARANCE)
    world.answers[CLEARANCE] = {**_answer(CLEARANCE, "needs_you"), "because": answers.UNREAD}
    _run(ada)
    assert world.filled == ["alpha"]


def test_an_optional_question_holds_unless_the_user_says_to_leave_it_blank():
    optional = {**_answer("Anything you'd like to tell us?", "needs_you"), "required": False}
    unknown = _answer("Do you hold SC clearance?", "needs_you")
    filled = {"ready": True, "error": "", "questions": [optional], "empty": []}
    assert autopilot.hold_reasons(filled, []) and autopilot.hold_reasons(filled, [], skip_optional=True) == []
    # Not known to be optional: it holds either way.
    assert autopilot.hold_reasons({**filled, "questions": [unknown]}, [], skip_optional=True)


def test_a_question_left_blank_on_purpose_holds_nothing_unless_the_form_requires_it():
    blank = {**_answer("Additional information", "needs_you", kind="written"), "leave_blank": True}
    assert _held([CLEAN, blank]) == []
    assert _held([CLEAN, {**blank, "required": True}])


def test_rules_are_settings_the_user_sets_one_at_a_time(ada, client_for):
    client = client_for(ada)
    assert client.get("/autopilot").json()["settings"]["rules"] == {}
    set_to = client.put("/autopilot/settings", json={"rules": {"ai_notes": "no"}, "rules_at": "9999"}).json()
    assert set_to["rules"] == {"ai_notes": "no"} and set_to["rules_at"] < "9999" and autopilot._nudged[ada]
    assert client.put("/autopilot/settings", json={"rules": {"ai_notes": "perhaps"}}).status_code == 400
    assert client.put("/autopilot/settings", json={"daily_cap": 2}).json()["rules"] == {"ai_notes": "no"}
    cleared = client.put("/autopilot/settings", json={"rules": {"ai_notes": ""}}).json()
    assert cleared["rules"] == {}


def test_a_rule_frees_the_forms_it_settles(ada, world, client_for):
    contact = "Can we contact you about future job opportunities?"
    world.previews["alpha"] = form_preview.Preview(True, [{"question": contact, "options": ["Yes", "No"]}])
    world.answers[contact] = {**_answer(contact, "needs_you"), "options": ["Yes", "No"]}
    _run(ada)
    assert "alpha" not in world.filled
    assert [b["question"] for b in client_for(ada).get("/autopilot/blockers").json()] == [contact]
    autopilot.save_settings(ada, {"rules": {"future_contact": "yes"}})
    assert client_for(ada).get("/autopilot/blockers").json() == []
    world.answers[contact] = {**_answer(contact, "saved", "Yes"), "options": ["Yes", "No"]}   # as the rule answers it
    _run(ada)
    assert "alpha" in world.filled


def test_a_held_form_is_asked_again_after_a_while_though_nothing_changed(ada, world, monkeypatch):
    world.previews["alpha"] = _preview(CLEARANCE)
    _run(ada)
    asked = len(world.asked)
    world.answers[CLEARANCE] = _answer(CLEARANCE, "profile", "No")      # the model missed it the first time
    _run(ada)
    assert world.asked.count(CLEARANCE) == 1 and len(world.asked) >= asked and "alpha" not in world.filled
    monkeypatch.setattr(autopilot, "_RETRY_AFTER", autopilot.timedelta(0))
    _run(ada)
    assert "alpha" in world.filled


def test_a_question_misread_as_one_of_its_options_has_the_form_filled_again(ada, world, monkeypatch):
    misread = {**_answer("YES", "needs_you"), "options": ["YES", "NO"], "unclear": True, "required": True}
    world.forms["alpha"]["questions"] = [CLEAN, misread]
    _run(ada)
    assert _runs(ada)["alpha"]["outcome"] == "needs_you" and world.filled.count("alpha") == 1
    world.forms["alpha"]["questions"] = [CLEAN]                      # read properly this time
    monkeypatch.setattr(autopilot, "_RETRY_AFTER", autopilot.timedelta(0))
    _run(ada)
    assert world.filled.count("alpha") == 2 and _runs(ada)["alpha"]["outcome"] == "ready"
    assert "YES" not in world.asked                                  # nobody was asked what it meant


def test_a_misread_question_is_dropped_but_a_real_one_still_holds(ada, world, monkeypatch):
    misread = {**_answer("No", "needs_you"), "options": ["Yes", "No"], "required": True}
    world.forms["alpha"]["questions"] = [CLEAN, misread, _answer(CLEARANCE, "needs_you")]
    _run(ada)
    monkeypatch.setattr(autopilot, "_RETRY_AFTER", autopilot.timedelta(0))
    _run(ada)
    row = _runs(ada)["alpha"]
    assert world.filled.count("alpha") == 1 and row["outcome"] == "needs_you"
    assert [q["question"] for q in row["questions"]] == [CLEAN["question"], CLEARANCE]
    assert not any("“No”" in r for r in row["reasons"]) and any(CLEARANCE in r for r in row["reasons"])


def test_a_misread_question_stays_once_the_tries_are_used_up():
    misread = {**_answer("YES", "needs_you"), "options": ["YES", "NO"]}
    questions = [_answer(CLEARANCE, "saved", "No"), misread]
    assert autopilot._misreads_dropped({"attempts": 1}, questions) == questions[:1]
    assert autopilot._misreads_dropped({"attempts": autopilot._MAX_TRIES}, questions) == questions
    answered = {**misread, "source": "saved", "answer": "YES"}       # the user said what it was
    assert autopilot._misreads_dropped({"attempts": 1}, [answered]) == [answered]


def test_a_held_drafts_question_is_settled_by_an_approved_answer(ada, world, monkeypatch):
    draft = _answer("The hardest thing you've built?", "drafted", "A draft.", "written")
    box = _answer("Additional information", "drafted", "More.", "written")
    run_id = tracker.start_autopilot_run(ada, {"id": "j1", "title": "T", "company": "C"}, "needs_you")
    tracker.update_autopilot_run(run_id, user_id=ada, questions=[draft, box], hold="questions")
    approved = {**draft, "source": "saved", "answer": "Approved."}

    async def approved_answers(questions, bank, company):
        assert [q["question"] for q in questions] == [draft["question"]]      # the catch-all isn't asked about
        return {answers.question_key(draft["question"]): approved}
    monkeypatch.setattr(answers, "approved_answers", approved_answers)
    row = tracker.get_autopilot_run(ada, run_id)
    assert asyncio.run(autopilot._answered_since(ada, row, PERSONA, False, {})) is True


def test_a_draft_for_a_follow_up_that_doesnt_apply_is_dropped_not_sent(ada, db):
    visa = _answer("Please select your current visa type", "profile", "Graduate")
    draft = {**_answer("If other, please share any additional context", "drafted", "Unread.", "written"), "required": False}
    assert _held([visa, draft])                                     # with its text on the form, it still holds
    run_id = tracker.start_autopilot_run(ada, {"id": "j1", "title": "T", "company": "C"}, "needs_you")
    tracker.update_autopilot_run(run_id, user_id=ada, questions=[visa, draft], hold="questions,unopened")
    assert autopilot.blockers(ada) == []                            # and isn't put to the user to read
    row = tracker.get_autopilot_run(ada, run_id)
    assert asyncio.run(autopilot._answered_since(ada, row, PERSONA, False, {})) is True
    applies = [{**visa, "answer": "Other"}, draft]
    tracker.update_autopilot_run(run_id, user_id=ada, questions=applies)
    assert [b["question"] for b in autopilot.blockers(ada)] == [draft["question"]]
    row = tracker.get_autopilot_run(ada, run_id)
    assert asyncio.run(autopilot._answered_since(ada, row, PERSONA, False, {})) is False


def test_the_form_leaves_blank_what_the_preview_left_blank():
    blank = {**_answer("If other, please share any additional context", "needs_you", kind="written"), "leave_blank": True}
    cached = {answers.question_key(blank["question"]): blank}
    assert autopilot._from_preview(cached, {"question": blank["question"]})["leave_blank"]
    assert autopilot._from_preview(cached, {"question": blank["question"], "required": True}) is None
    assert autopilot._from_preview(cached, {"question": blank["question"], "options": ["Yes", "No"]}) is None


def test_a_form_isnt_sent_on_a_rule_withdrawn_while_it_was_filled(ada, world):
    autopilot.save_settings(ada, {"live": True, "rules": {"ai_notes": "yes"}})

    async def withdraw(company):
        autopilot.save_settings(ada, {"rules": {} if company == "alpha" else {"ai_notes": "yes"}})
    _only(world, "alpha")
    world.while_filling = withdraw
    _run(ada)
    assert world.filled and tracker.autopilot_sent_since(ada, "") == 0


@pytest.mark.parametrize("label, required, parked", [
    ("Last Bonus ***numeric form***", True, True), ("Non-Compete", True, True), ("Non-Compete", False, False),
    ("LinkedIn Profile", True, False), ("City", True, False), ("Full name", True, False), ("School", True, False),
])
def test_a_short_labelled_question_the_form_requires_is_asked_before_the_form_is_opened(ada, world, label, required, parked):
    _only(world, "alpha")
    world.previews["alpha"] = form_preview.Preview(True, [{"question": label, "options": [], "required": required}])
    _run(ada)
    assert (world.filled == []) is parked


def test_blockers_lists_the_answers_that_would_free_the_most(ada, world, client_for):
    contact = "Do you agree to let {} contact you about other jobs?"
    for name in ("alpha", "beta"):
        world.previews[name] = _preview(contact.format(name))
    world.previews["gamma"] = _preview(CLEARANCE, "Have you worked here before?")
    _run(ada)
    listed = client_for(ada).get("/autopilot/blockers").json()
    assert [(b["unlocks"], len(b["jobs"])) for b in listed] == [(2, 2), (0, 1), (0, 1)]
    assert listed[0]["names_employer"] and listed[0]["company"] == ""
    saved = client_for(ada).post("/answers", json={"question": listed[0]["question"], "answer": "Yes",
                                                   "company": listed[0]["jobs"][0]["company"], "every_employer": True}).json()
    assert saved["company"] == "" and autopilot._nudged[ada]
    left = client_for(ada).get("/autopilot/blockers").json()
    assert [b["question"] for b in left] == sorted([CLEARANCE, "Have you worked here before?"])     # answered: gone


def test_a_job_the_user_has_applied_to_leaves_the_waiting_lists(ada, world, client_for):
    world.previews["alpha"] = _preview(CLEARANCE)
    _run(ada)                                                # alpha waits on a question; beta and gamma would have gone
    client = client_for(ada)

    def shown():
        return {r["company"]: r["outcome"] for r in client.get("/autopilot/runs").json() if r["company"] in ("alpha", "beta", "gamma")}
    before = {"alpha": "needs_you", "beta": "ready", "gamma": "ready"}
    assert shown() == before and len(client.get("/autopilot/blockers").json()) == 1

    apps = {c: tracker.add_application(ada, {"title": f"Graduate Engineer {c}", "company": c}, {}, "", {}, status="Saved")
            for c in ("alpha", "beta")}
    tracker.add_application(ada, {"title": "Graduate Data Engineer", "company": "gamma"}, {}, "", {}, status="Applied")
    assert shown() == before                                 # saved isn't applied, and nor is another job there
    tracker.update_status(apps["beta"], "Discarded", user_id=ada)
    assert shown() == before

    for app_id, status in zip(apps.values(), ("Applied", "Rejected")):
        tracker.update_status(app_id, status, user_id=ada)
    assert shown() == {**before, "alpha": "applied", "beta": "applied"}
    assert client.get("/autopilot/blockers").json() == []
    assert _runs(ada)["alpha"]["outcome"] == "needs_you"     # only shown so: moved back, it waits again
    tracker.update_status(apps["alpha"], "Saved", user_id=ada)
    assert shown()["alpha"] == "needs_you" and len(client.get("/autopilot/blockers").json()) == 1


def test_a_scheduled_user_is_picked_up_soon_after_answering(ada, world, monkeypatch):
    started = []
    monkeypatch.setattr(autopilot, "start", lambda uid: started.append(uid))
    monkeypatch.setattr(autopilot, "_TICK_S", 0.01)
    monkeypatch.setattr(autopilot, "_NUDGE_AFTER_S", 0)

    async def ticks():
        task = asyncio.create_task(autopilot.keep_running())
        await asyncio.sleep(0.1)
        task.cancel()
    world.previews["alpha"] = _preview(CLEARANCE)
    _run(ada)                                                # just ran: not due for six hours
    autopilot.nudge(ada)
    asyncio.run(ticks())
    assert started == []                                     # not scheduled: the user presses Run now
    autopilot.save_settings(ada, {"enabled": True})
    asyncio.run(ticks())
    assert started == []
    autopilot.nudge(ada)
    asyncio.run(ticks())
    assert set(started) == {ada}


def test_a_restart_finishes_runs_left_running(ada, world):
    run_id = tracker.start_autopilot_run(ada, {"id": "j1", "title": "T", "company": "C"})
    tracker.finish_stale_autopilot_runs()
    run = tracker.get_autopilot_run(ada, run_id)
    assert run["outcome"] == "failed" and "restarted" in run["reasons"][0]


def test_an_optional_field_for_a_case_nothing_says_is_theirs_doesnt_hold_a_form():
    legal = {**_answer("Legal Name (if different than above)", "needs_you"), "required": False}
    assert autopilot.hold_reasons({"ready": True, "questions": [legal]}, []) == []
    assert autopilot.hold_reasons({"ready": True, "questions": [{**legal, "required": True}]}, [])


# ── Employers that want the candidate's own writing, and several jobs at one ──────────────────

def test_a_form_for_an_employer_with_a_rule_on_ai_is_theirs_to_send(ada, world, monkeypatch):
    async def rule_for(job, questions=()):
        return ai_rules.Rule(ai_rules.NONE, job["company"], "no AI, please", "in the advert or its form") \
            if job["company"] == "alpha" else None
    monkeypatch.setattr(autopilot.ai_rules, "rule_for", rule_for)
    _only(world, "alpha")
    _run(ada, live=True)
    run = _runs(ada)["alpha"]
    assert world.decided == {"alpha": False} and (run["outcome"], run["hold"]) == ("needs_you", "ai_rule")
    assert "alpha asks for no AI in applications (“no AI, please”" in run["reasons"][0]
    _run(ada, live=True)
    assert world.filled == ["alpha"]            # nothing Windrush does changes it, so it isn't tried again by itself


def test_another_job_at_an_employer_already_applied_to_waits_for_them_to_pick_it(ada, world):
    tracker.add_application(ada, {"title": "Office Manager", "company": "Alpha Ltd"}, {}, "", {}, status="Applied")
    _only(world, "alpha")
    _run(ada, live=True)
    run = _runs(ada)["alpha"]
    assert world.decided == {"alpha": False} and run["hold"] == "employer"
    assert "you've already applied to 1 job there" in run["reasons"][0]
    _run(ada, live=True)
    assert world.filled == ["alpha"]
    asyncio.run(autopilot.run(ada, run["job_id"]))      # picked: it goes
    assert _runs(ada)["alpha"]["outcome"] == "submitted"


def test_an_employer_that_turned_them_down_too_recently_waits_for_them_to_pick_it(ada, world):
    tracker.add_application(ada, {"title": "Office Manager", "company": "Alpha Ltd"}, {}, "", {}, status="Rejected")
    autopilot.reapply.save(ada, "Alpha Ltd", "2099-06-01")
    _only(world, "alpha")
    _run(ada, live=True)
    run = _runs(ada)["alpha"]
    assert world.decided == {"alpha": False} and run["hold"] == "employer"
    assert "too soon to apply again until 1 June 2099" in run["reasons"][0]
    assert asyncio.run(autopilot.shown_runs(ada))[0]["too_soon"] == run["reasons"][0]
    asyncio.run(autopilot.run(ada, run["job_id"]))      # picked anyway: it goes
    assert _runs(ada)["alpha"]["outcome"] == "submitted"


def test_the_queue_says_how_many_jobs_wait_at_an_employer_and_which_were_applied_to(ada, world):
    for n, (company, title) in enumerate([("Mistral AI", "Data Engineer"), ("Mistral", "Web Engineer"), ("Beta", "Analyst")]):
        tracker.start_autopilot_run(ada, {"id": f"m{n}", "title": title, "company": company, "url": f"https://jobs.lever.co/x/{n}"},
                                    "ready", practice=True)
    tracker.add_application(ada, {"title": "Office Manager", "company": "Mistral AI"}, {}, "", {}, status="Rejected")
    tracker.add_application(ada, {"title": "Clerk", "company": "Beta"}, {}, "", {}, status="Saved")     # not applied to
    there = {r["job_title"]: r.get("employer") for r in asyncio.run(autopilot.shown_runs(ada))}
    assert there["Analyst"] is None
    assert there["Data Engineer"] == there["Web Engineer"]
    assert there["Web Engineer"]["waiting"] == 2 and [a["title"] for a in there["Web Engineer"]["applied"]] == ["Office Manager"]


def test_the_audit_finds_a_sponsorship_answer_given_to_a_question_that_doesnt_say_when(ada, world):
    persona = {**PERSONA, "core_info": {**PERSONA["core_info"], "require_sponsorship": True}}
    tracker.update_user_persona(ada, persona)
    run_id = tracker.start_autopilot_run(ada, {"id": "a1", "title": "Engineer", "company": "Affirm", "location": "London, UK",
                                               "url": "https://jobs.lever.co/x/9"}, "ready", practice=True)
    because = "Your profile: Require visa sponsorship to work in the UK, now or in the future = Yes"
    tracker.update_autopilot_run(run_id, user_id=ada, questions=[
        {**_answer(q, "profile", "Yes"), "options": ["Yes", "No"], "because": because}
        for q in ("Do you require visa sponsorship to work in the UK?", "Will you require sponsorship in the future to work in the UK?")])
    found = [f for f in autopilot.audit(ada) if f["run_id"] == run_id]
    assert [(f["question"], f["kind"]) for f in found] == [("Do you require visa sponsorship to work in the UK?", "wrong")]
    assert "without saying when" in found[0]["why"]
