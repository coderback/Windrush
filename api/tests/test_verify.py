"""Checking what autopilot is about to say: the plain rules, the second reading, and the form read back."""
import asyncio
from datetime import date

import pytest

from app import agent, answers, autopilot, form_preview, tracker, verify
from app.form_widgets import same_question
from test_answers import JOB, PERSONA, WRITTEN, alone, ask, fact, model, written  # noqa: F401

YES_NO = ["Yes", "No"]


# ── Answers the audit found wrong ─────────────────────────────────────────────

@pytest.mark.parametrize("value, options, picked", [
    ("Visa with no work restrictions (please provide details below)", YES_NO, None),        # was "No" to the right to work
    ("No restrictions", YES_NO, None), ("I have no visa restrictions", YES_NO, None),
    ("No, I do not need sponsorship", YES_NO, "No"), ("No I don't", YES_NO, "No"), ("Yes I am authorised", YES_NO, "Yes"),
    ("Consent", YES_NO, "Yes"), ("Checked", YES_NO, "Yes"), ("Consent", ["Consent to this", "Consent to that"], None),
    ("The University of the West of England", ["University of the West", "University of the West of England, Bristol"],
     "University of the West of England, Bristol"),
    ("The University of the West of England, Bristol", ["University of the West", "University of Bristol", "Other"], None),
    ("The University of the West of England", ["University of the West", "University of the West Indies"], None),
    ("BSc (Hons) Computer Science", ["Computer Science", "Mathematics"], "Computer Science"),
])
def test_a_value_is_only_matched_to_an_option_that_says_it(value, options, picked):
    assert answers.pick_option(value, options) == picked


def test_a_skills_list_naming_english_isnt_a_first_language():
    facts = {f.id: f for f in answers.profile_facts({**PERSONA, "skills": [{"category": "Languages", "skills": ["English", "Python"]}]})}
    skills = next(i for i in facts if i == "skills")
    reading = fact(skills, answer="Yes")
    assert answers.resolve_fact({"question": "Is English your primary language?", "options": YES_NO}, reading, facts) is None


def test_where_they_heard_of_one_employer_isnt_where_they_heard_of_another(user, model):
    saved = answers.save(user, "How did you hear about us?", "Job fair", company="Harbourline")
    assert saved["company"] == "Harbourline"
    assert ask(["How did you hear about us?"], bank=[saved])[0]["answer"] == "Job fair"
    model(read={"How did you hear about us?": fact()})
    assert ask(["How did you hear about us?"], bank=[saved], job={**JOB, "company": "Acme"})[0]["source"] == "needs_you"
    old = {**saved, "company": ""}       # kept before they were per employer
    assert ask(["How did you hear about us?"], bank=[old])[0]["source"] == "needs_you"


@pytest.mark.parametrize("options, rule, answer", [
    (["LinkedIn", "Job Board (Indeed, Monster, etc.)", "Friend"], "job_board", "Job Board (Indeed, Monster, etc.)"),
    (["LinkedIn", "Company website", "Friend"], "company_site", "Company website"),
    (["LinkedIn", "Company website", "Friend"], "linkedin", "LinkedIn"), ([], "linkedin", "LinkedIn"),
    (["Social media (LinkedIn, Instagram, X etc)", "Friend"], "linkedin", "Social media (LinkedIn, Instagram, X etc)"),
    (["LinkedIn - advertised role", "LinkedIn - company post"], "linkedin", ""),      # which of them is the user's to say
    (["Our LinkedIn page", "Friend"], "linkedin", ""), (["Job board", "Friend"], "linkedin", ""),
    (["LinkedIn", "Friend"], "job_board", ""), ([], "job_board", "Job board"),
    (["LinkedIn", "Harbourline Blog", "Harbourline Event", "Harbourline Website"], "company_site", "Harbourline Website"),  # Palantir's
    (["Harbourline Careers Page", "Careers Fair", "LinkedIn"], "company_site", "Harbourline Careers Page"),                # Starling's
    (["Careers", "LinkedIn"], "company_site", "Careers"), ([], "company_site", "Company website"),
    (["Harbourline Website", "Careers page"], "company_site", ""),                    # two of them
    (["Acme Website", "LinkedIn"], "company_site", ""),                               # another company's
    (["Our LinkedIn page", "Friend"], "company_site", ""), (["Harbourline Facebook page"], "company_site", ""),
    (["University careers site", "Careers fair"], "company_site", ""),
    (["I'm a user", "News article", "Job board", "Other (please specify)"], "company_site", ""),     # ElevenLabs'
])
def test_a_rule_says_how_a_job_autopilot_found_was_heard_of(model, options, rule, answer):
    q = "How did you hear about this role?"
    model(read={q: fact()})
    assert alone([{"question": q, "options": options}], {"heard": rule})[0]["answer"] == answer


# ── The plain rules ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("question, answer, polarity, uk, caught", [
    ("Do you have the right to work in the UK?", "No", False, True, True),
    ("Do you have the right to work in the UK?", "Yes", True, True, False),
    ("Are you authorised to work permanently in the UK, without a visa?", "No", False, True, False),   # narrower
    ("Do you have the right to work in Germany?", "No", False, False, False),
    ("Will you require sponsorship?", "Yes", True, True, True),
    ("Can you work without sponsorship?", "No", False, True, False),
    ("Do you have the right to work in the UK?", "Student visa", None, True, False),
])
def test_an_answer_cant_contradict_the_profile(question, answer, polarity, uk, caught):
    assert bool(verify.contradiction(question, answer, polarity, PERSONA, uk)) is caught


@pytest.mark.parametrize("question, answer, company, settled", [
    ("Have you previously been employed at Lumenpay for any length of time?",
     "I have not previously been employed at Lumenpay", "Lumenpay", True),                          # Affirm's
    ("Are you currently an employee at Lumenpay?", "No", "Lumenpay", True),
    ("Have you worked at Quillstone before?", "No", "Quillstone.io, Inc.", True),
    ("Have you ever worked for Voleny?", "No", "The Voleny Group", True),
    ("Have you previously been employed at Lumenpay for any length of time?",
     "I have been employed at Lumenpay as an intern", "Lumenpay", False),                             # a yes
    ("Have you previously been employed at Lumenpay?", "Yes", "Lumenpay", False),
    ("Have you worked at Brightwave Analytics before?", "No", "Brightwave Analytics", False),         # in their history
    ("Have you worked at Pantry Planner before?", "No", "Pantry Planner", False),                     # one of their projects
    ("Have you worked for Lumenpay Group or any of its subsidiaries?", "No", "Lumenpay", False),
    ("Do you have family members employed at Lumenpay?", "No", "Lumenpay", False),
    ("Have you worked at Lumenpay before? If so, what are the dates?", "No", "Lumenpay", False),
    ("Have you worked for Orrin or Lumenpay before?", "No", "Lumenpay", False),                       # another employer too
    ("Have you worked for us before?", "No", "Lumenpay", False),                                      # not named
    ("Have you worked at another fintech before?", "No", "Lumenpay", False),
])
def test_a_no_to_working_at_an_employer_their_profile_never_names_needs_no_second_reading(question, answer, company, settled):
    assert verify.never_worked_there(question, answer, PERSONA, company) is settled


PAST_Q = "Have you previously been employed at {} for any length of time?"
NEVER_HERE = {"id": "b", "question": "Have you previously worked at, or are you currently employed by, this company?",
              "question_key": "x", "answer": "No, I have not previously been employed at this company", "kind": "fact", "company": ""}


@pytest.mark.parametrize("company, kept", [("Lumenpay", True), ("Brightwave Analytics", False)])
def test_a_saved_no_to_an_employer_the_profile_never_names_isnt_doubted_by_the_second_reading(model, company, kept):
    q = PAST_Q.format(company)
    options = [f"I have not previously been employed at {company}", f"I have been employed at {company} as an intern"]
    fake = model(read={q: fact("saved_1", answer=options[0])}, verdicts={1: "unsupported"})
    got = alone([{"question": q, "options": options}], bank=[NEVER_HERE], job={**JOB, "company": company})[0]
    assert (got["source"], got["answer"]) == (("saved", options[0]) if kept else ("needs_you", ""))
    assert ("second_opinion" in [label for label, _ in fake.seen]) is not kept


NEEDS = {**PERSONA, "core_info": {**PERSONA["core_info"], "require_sponsorship": True}}


@pytest.mark.parametrize("question, persona, uk, answer", [
    ("Would you now or in the future require a visa for employment for where this job is based?", NEEDS, True, ("require_sponsorship", True)),
    ("Would you now or in the future require a visa for employment?", PERSONA, True, None),       # may hold one
    ("Will you now or in the future require sponsorship (e.g., H-1B)?", NEEDS, True, ("require_sponsorship", True)),
    ("Will you require sponsorship?", PERSONA, True, ("require_sponsorship", False)),
    ("Are you legally authorized to work in the country where the job is located?", PERSONA, True, ("right_to_work_uk", True)),
    ("Will you require sponsorship?", NEEDS, False, None),                                        # not the UK
    ("Can you work without sponsorship?", NEEDS, True, None),
    ("Are you authorised to work permanently in the UK, without a visa?", NEEDS, True, None),
    ("Do you need a visa? If yes, please give its type.", NEEDS, True, None),
    ("What visa do you need?", NEEDS, True, None), ("Do you need a visa to travel to the US on business?", NEEDS, True, None),
    ("Do you have the right to work in the UK?", {"core_info": {}}, True, None),
])
def test_only_a_plain_question_takes_the_profiles_plain_answer(question, persona, uk, answer):
    assert verify.plain_answer(question, persona, uk) == answer


@pytest.mark.parametrize("options, answer", [
    (YES_NO, "Yes"), ([], "Yes"), (["Yes, I will require sponsorship", "No, I won't"], "Yes, I will require sponsorship"),
    (["Now", "In the future", "Never"], ""), (["Yes, now", "Yes, in the future", "No"], ""),
])
def test_a_plain_question_is_answered_without_the_model(model, options, answer):
    q = "Will you now or in the future require sponsorship to work in the UK?"
    fake = model(read={q: fact()})
    got = answers.asyncio.run(answers.answer_questions([{"question": q, "options": options}], NEEDS, [], JOB, unattended={}))[0]
    assert got["answer"] == answer and ("read_questions" in [label for label, _ in fake.seen]) is (answer == "")
    if answer:
        assert got["source"] == "profile" and got["checked"]


def test_a_saved_answer_that_contradicts_the_profile_goes_to_the_user(model):
    q = {"question": "Do you have the right to work in the UK?", "options": YES_NO}
    model(read={})
    got = alone([q], bank=[{**written(q["question"], "No"), "kind": "fact"}])[0]
    assert (got["source"], got["answer"], got["suggestion"]) == ("needs_you", "", "No") and "your profile says yes" in got["because"]


@pytest.mark.parametrize("question, answer, out", [
    ("Anticipated start date? (Month/Year)", "Immediately", "December 2026"),
    ("Anticipated start date? (Month/Year)", "March 2027", "March 2027"),
    ("Anticipated start date? (Month/Year)", "2 weeks", ""),
    ("Start date (DD/MM/YYYY)", "Immediately", ""), ("Start date (DD/MM/YYYY)", "01/02/2027", "01/02/2027"),
    ("Last bonus ***numeric form***", "None", ""), ("When could you start?", "Immediately", "Immediately"),
])
def test_an_answer_is_in_the_form_asked_for(question, answer, out):
    got, why = verify.in_format(question, answer, date(2026, 12, 3))
    assert got == out and bool(why) is (out == "")


@pytest.mark.parametrize("question, answer, raised", [
    ("If other, please share any context", "I hold a UK Skilled Worker visa until 2031.", ["your visa or sponsorship"]),
    ("Provide further context on preference.", "I can start immediately and would need Skilled Worker sponsorship.",
     ["your visa or sponsorship", "when you can start"]),
    ("Please give details of your visa", "I hold a UK Skilled Worker visa until 2031.", []),
    ("Your hardest challenge?", "We joined the Optiver-sponsored contest on day 3.", []),
    ("Something you're proud of?", "It checks adverts for visa sponsorship and quotes them.", []),
    ("Additional information", "I have not yet worked on query planning.", ["what you haven't done"]),
    ("Describe your experience with query engines", "I have not yet built one.", []),
])
def test_a_draft_says_only_what_its_question_asks(question, answer, raised):
    assert [f["value"] for f in verify.unasked(question, answer)] == raised


def test_a_drafts_claims_are_checked_and_shown_to_whoever_reads_it(model):
    draft = "I built a ferry tracker used by 400 ports."
    model(read={"Your proudest work?": WRITTEN}, drafts=[draft],
          unbacked=[{"quote": "used by 400 ports", "why": "no source"}, {"quote": "not in the draft", "why": "x"}])
    flags = ask(["Your proudest work?"])[0]["flags"]
    assert any("used by 400 ports" in f for f in flags) and not any("not in the draft" in f for f in flags)


def test_an_approved_answer_naming_another_employers_product_isnt_reused(model):
    q, new = "Your proudest accomplishment?", "The project you're proudest of?"
    entry = written(q, "I built a tracker, an approach I'd bring to applications in Foundry.")
    model(read={new: WRITTEN}, drafts=["Fresh."], matches=[[{"n": 1, "id": "w1"}]] * 2)
    assert alone([new], bank=[entry])[0]["source"] == "drafted"


# ── The second reading ────────────────────────────────────────────────────────

def _degree(model, **kwargs):
    q = {"question": "What year did you graduate?", "options": []}
    degree = next(f for f in answers.profile_facts(PERSONA) if f.id.startswith("education"))
    year = answers.re.findall(r"20\d\d", degree.value)[-1]
    return q, year, model(read={q["question"]: fact(degree.id, answer=year)}, **kwargs)


def test_an_inferred_answer_stands_only_if_a_second_reading_agrees(model):
    q, year, _ = _degree(model)
    got = alone([q])[0]
    assert (got["answer"], got["checked"]) == (year, True)
    for verdict in ("unsupported", "wrong", "not_an_answer"):
        _degree(model, verdicts={1: verdict})
        got = alone([q])[0]
        assert (got["source"], got["answer"], got["suggestion"]) == ("needs_you", "", year)
    _degree(model, verdicts={1: "wrong"})
    assert ask([q])[0]["answer"] == year            # with the user there to review, it's shown as it is


@pytest.mark.parametrize("reply", [None, {}, {"items": []}, {"items": [{"n": 1, "verdict": "certainly"}]}, "raise"])
def test_a_second_reading_that_cant_be_had_isnt_a_pass(model, monkeypatch, reply):
    q, year, fake = _degree(model)

    async def llm(system, user, max_tokens=0, label=""):
        if label != "second_opinion":
            return await fake(system, user, max_tokens, label)
        if reply == "raise":
            raise RuntimeError("down")
        return reply
    monkeypatch.setattr(agent, "_llm_json", llm)
    assert alone([q])[0]["source"] == "needs_you"


def test_private_values_never_reach_the_second_reader(model):
    q = {"question": "What are your salary expectations?", "options": []}
    gender = {"question": "What is your gender?", "options": ["Woman", "Man"]}
    ids = [f.id for f in answers.profile_facts(PERSONA)]
    fake = model(read={q["question"]: fact(next(i for i in ids if i.startswith("salary"))), gender["question"]: fact("gender")})
    got = alone([q, gender])
    assert got[0]["answer"] and got[1]["answer"] == "Woman"
    seen = "\n".join(t for label, t in fake.seen if label == "second_opinion")
    assert "(private)" in seen and "31,500" not in seen and "ANSWER: Woman" not in seen


# ── Questions as the user sees them ───────────────────────────────────────────

def test_labels_lose_the_widgets_words():
    assert answers.clean_label("Current location No location found. Try entering a different locationLoading") == "Current location"
    assert answers.clean_label("I identify my ethnicity asSelect all that apply") == "I identify my ethnicity as Select all that apply"
    assert answers.unclear({"question": "Yes"}) and not answers.unclear({"question": "Gender"})


def test_a_list_cut_at_its_first_page_is_noticed():
    cut = [f"A{chr(97 + n // 10)}{n} University" for n in range(100)]
    assert answers.cut_short(cut)
    assert not answers.cut_short([chr(65 + n // 4) + f"{n} University" for n in range(100)])       # reaches Z
    assert not answers.cut_short(cut[:93]) and not answers.cut_short(["Alabama"] * 50 + ["Wyoming"])


def test_a_follow_up_says_what_it_follows_and_one_that_doesnt_apply_isnt_asked(model):
    deadline, dates = "Do you have any upcoming offer deadlines?", "If so, what are the dates?"
    saved = [{**written(deadline, "No"), "kind": "fact"}]
    model(read={dates: fact()})
    qs = [{"question": deadline, "options": YES_NO}, {"question": dates, "options": ["August", "September"], "required": False}]
    got = alone(qs, bank=saved)[1]
    assert got["leave_blank"] and "you answered “No”" in got["because"]
    model(read={dates: fact()})
    got = alone(qs, bank=[{**saved[0], "answer": "Yes"}])[1]
    assert not got.get("leave_blank") and got["after"] == {"question": deadline, "answer": "Yes"}
    # A form read before this was kept shows the same way.
    stored = answers.presentable([{"question": deadline, "options": YES_NO, "kind": "fact", "source": "saved", "answer": "No"},
                                  {"question": dates, "options": [], "kind": "fact", "source": "needs_you", "answer": ""}])
    assert stored[1]["leave_blank"] and stored[1]["after"]["answer"] == "No"


def test_a_saved_answer_to_a_follow_up_that_doesnt_apply_stays_off_the_form(model):
    year, other = "When is your expected year of graduation?", "If your year of graduation is not listed, please specify."
    bank = [{**written(year, "2025"), "kind": "fact"}, {**written(other, "2025"), "id": "w2", "kind": "fact"}]
    model(read={})
    got = alone([{"question": year, "options": ["2025", "2026"]}, {"question": other, "required": False}], bank=bank)
    assert got[0]["answer"] == "2025" and got[1]["leave_blank"] and not got[1]["answer"]


def test_a_held_form_is_read_again_before_its_questions_are_asked_again():
    stored = [{"question": "Which university?", "options": ["Aalborg", "Bath"], "kind": "fact", "source": "needs_you", "answer": "",
               "partial": True},
              {"question": "Level?", "options": ["Junior", "Senior"], "kind": "fact", "source": "saved", "answer": "Junior"},
              {"question": "Team?", "options": ["Red"], "kind": "fact", "source": "saved", "answer": "Red"},
              {"question": "Why?", "options": [], "kind": "written", "source": "drafted", "answer": "Because."}]
    now = form_preview.Preview(True, [{"question": "Which university?", "options": ["Aalborg", "Bath", "York"], "required": True},
                                      {"question": "Level?", "options": ["Graduate", "Experienced"], "required": True},
                                      {"question": "Why?", "options": [], "required": False}])
    got = autopilot._reread(stored, now)
    assert got[0]["options"][-1] == "York" and got[0]["required"] and "partial" not in got[0]
    assert (got[1]["source"], got[1]["answer"]) == ("needs_you", "")         # no longer offered
    assert got[2] == stored[2] and got[3]["answer"] == "Because."
    for nothing in (None, form_preview.Preview(False)):
        assert autopilot._reread(stored, nothing) == stored


def test_a_greenhouse_school_list_is_read_whole(monkeypatch):
    pages = {1: ["Aalborg"], 2: ["Bath"], 3: ["Zurich", "Other"]}

    async def get(client, method, url, **kwargs):
        assert url.startswith("https://boards-api.greenhouse.io/v1/boards/acme/education/schools")
        n = int(url.split("page=")[1]) if "page=" in url else 1

        class Resp:
            def json(self):
                return {"items": [{"id": 1, "text": t} for t in pages[n]], "meta": {"total_count": 3, "per_page": 1}}
        return Resp()
    monkeypatch.setattr(form_preview, "_get", get)
    monkeypatch.setattr(form_preview, "_schools", {})
    url = "https://job-boards.greenhouse.io/acme/jobs/123"
    assert asyncio.run(form_preview.greenhouse_schools(url)) == ["Aalborg", "Bath", "Zurich", "Other"]
    assert asyncio.run(form_preview.greenhouse_schools("https://evil.example/acme/jobs/123")) == []
    cut = [f"A{chr(97 + n // 10)}{n} University" for n in range(100)]
    got = asyncio.run(autopilot._whole_lists([{"question": "School", "options": cut}, {"question": "Town", "options": cut}], url))
    assert got[0]["options"][-1] == "Other" and got[1]["options"] == cut


# ── The form, read back ───────────────────────────────────────────────────────

CORE = {"core_info": {"first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.com", "phone": "+44 7700 900456",
                      "linkedin_url": "https://www.linkedin.com/in/ada"}}


def q(question, answer, source="saved"):
    return {"question": question, "answer": answer, "source": source, "kind": "fact", "options": []}


def back(fields, questions, **kwargs):
    fields = None if fields is None else [{"label": k, "value": v} for k, v in fields]
    return {r["label"]: r["status"] for r in verify.read_back(fields, questions, CORE, same_question, **kwargs)}


def test_a_form_that_holds_what_it_should_reads_back_clean():
    fields = [("First Name*", "Ada"), ("Last Name", "Lovelace"), ("Email", "ada@example.com"), ("Phone", "7700900456"),
              ("LinkedIn Profile", "linkedin.com/in/ada/"), ("Do you need a visa?", "No"), ("Languages", "French, English"),
              ("Privacy Statement", "checked")]
    got = back(fields, [q("Do you need a visa?", "No"), q("Languages", "English; French"), q("Privacy Statement", "I Agree")],
               uploads=["Ada_Lovelace_CV.pdf"], page_text="Resume: Ada_Lovelace_CV.pdf")
    assert set(got.values()) == {"ok"} and len(got) == 9


@pytest.mark.parametrize("fields, questions, label, status", [
    ([("Do you need a visa?", "Yes")], [q("Do you need a visa?", "No")], "Do you need a visa?", "mismatch"),
    ([("School", "University of the West")], [q("School", "University of the West of England")], "School", "mismatch"),
    ([("Languages", "English, French, German")], [q("Languages", "English; French")], "Languages", "mismatch"),
    ([("First Name", "Lovelace")], [], "First Name", "mismatch"),                       # the persona's word, in the wrong field
    ([("Email", "ada@exmaple.com")], [], "Email", "mismatch"),
    ([("Phone", "7700900457")], [], "Phone", "mismatch"),
    ([], [q("Do you need a visa?", "No")], "Do you need a visa?", "missing"),
    ([("Do you need a visa?", "No")], [q("Do you need a visa?", "", "needs_you")], "Do you need a visa?", "mismatch"),
    (None, [q("Do you need a visa?", "No")], "The form", "unread"),
])
def test_anything_else_on_the_form_is_caught(fields, questions, label, status):
    assert back(fields, questions)[label] == status


@pytest.mark.parametrize("expected, value, ok", [
    ("Bristol, United Kingdom", "Bristol, England, United Kingdom", True),
    ("The University of the West of England, Bristol", "University of the West of England", True),
    ("The University of the West of England, Bristol", "University of the West", False),
    ("The University of the West of England, Bristol", "University of Bristol", False),
    ("Yes", "Yes, I am authorised", True), ("Yes", "No", False), ("Visa with no work restrictions", "No", False),
    ("Immediately", "Immediately", True), ("2 weeks", "4 weeks", False), ("I agree", "checked", True), ("No", "checked", False),
    ("+44 7700 900456", "7700 900456", True), ("+44 7700 900456", "7700 900457", False),
    ("A" * 400, "A" * 300, True), ("A" * 400, "A" * 100, False),
    # A figures box keeps an amount its own way, but it must be the same amount.
    ("£42,000", "42000", True), ("£42,000", "42,000.00", True), ("42000", "£42,000", True),
    ("£42,000", "43000", False), ("£42,000", "420000", False),
])
def test_a_field_holds_an_answer_as_its_widget_shows_it(expected, value, ok):
    assert verify.holds(expected, value) is ok


CONSENT = "Harbourline Technologies has my consent to contact me about future job opportunities."      # Lever's


@pytest.mark.parametrize("answer, options, label, value, status", [
    (CONSENT, [CONSENT], CONSENT, "checked", "ok"),
    (CONSENT, [CONSENT], "Harbourline Technologies has my consent to share my details", "checked", "mismatch"),    # like it, not it
    (CONSENT, [CONSENT, "No"], CONSENT, "checked", "mismatch"),          # which of two isn't known
    ("No", [CONSENT], CONSENT, "checked", "mismatch"), (CONSENT, [], CONSENT, "checked", "mismatch"),
    (CONSENT, [CONSENT], CONSENT, "Something else", "mismatch"),
])
def test_a_lone_box_ticked_holds_its_own_option(answer, options, label, value, status):
    assert back([(label, value)], [{**q(CONSENT, answer), "options": options}]) == {CONSENT: status}


LEVERS = "Current location ✱No location found. Try entering a different locationLoading"


@pytest.mark.parametrize("label, value, status", [
    (LEVERS, "Northfield", "ok"), ("Current location", "Northfield, England, United Kingdom", "ok"),
    (LEVERS, "Southfield, United Kingdom", "mismatch"), ("Location (City)", "Southfield", "mismatch"),
    ("Current city", "North", "mismatch"), ("Location", "Southfield", None), ("Preferred location", "Southfield", None),
])
def test_where_they_live_reads_back_as_the_profile_has_it(label, value, status):
    persona = {"core_info": {**CORE["core_info"], "city": "Northfield"}}
    got = verify.read_back([{"label": label, "value": value}], [], persona, same_question)
    assert [r["status"] for r in got] == ([status] if status else [])


@pytest.mark.parametrize("label, value, status", [
    (LEVERS, "Southfield", "ok"), ("Current location", "Southfield, England, United Kingdom", "ok"),
    (LEVERS, "Northfield", "ok"),                                                       # the profile's still is
    (LEVERS, "Eastfield", "mismatch"),                                                   # only open to it
    (LEVERS, "Westfield", "mismatch"),
])
def test_the_town_the_directives_give_reads_back_as_theirs(label, value, status):
    persona = {"core_info": {**CORE["core_info"], "city": "Northfield"},
               "custom_directives": "Keep it short. On applications, my location is Southfield (open to Eastfield / hybrid)."}
    got = verify.read_back([{"label": label, "value": value}], [], persona, same_question)
    assert [r["status"] for r in got] == [status]
    if status == "mismatch":
        assert got[0]["why"] == "it isn't the town or city in your profile or your directives"


@pytest.mark.parametrize("directives, towns", [
    ("On applications, my location is Southfield (open to Eastfield / hybrid).", ["Southfield"]),
    ("I'm based in Newcastle upon Tyne, and open to Leeds.", ["Newcastle upon Tyne"]),
    ("I live in Milton Keynes.", ["Milton Keynes"]),
    ("My current city is Stoke-on-Trent", ["Stoke-on-Trent"]),
    ("Open to London. Never mention where I live.", []),
    ("my location is flexible", []),
    ("", []),
])
def test_the_towns_the_directives_give_are_read_from_them(directives, towns):
    assert verify.directed_towns({"custom_directives": directives}) == towns


NOTETAKER = ("In interviews we may use AI notetakers to keep accurate notes. Opting in or out won't affect your "
             "application.")
CHOICES = ["Yes, I consent", "No, I do not consent"]


@pytest.mark.parametrize("held, page, heading_answer, status", [
    ("Yes, I consent", f"Links\nAI Notetaker\n{NOTETAKER}\nYes, I consent\nNo, I do not consent", "Yes, I consent", "ok"),
    ("Yes, I consent", f"Links\n{NOTETAKER}\nYes, I consent", "Yes, I consent", "missing"),           # no such heading
    ("Yes, I consent", f"AI Notetaker\n{'x ' * 200}\n{NOTETAKER}", "Yes, I consent", "missing"),        # not over it
    ("Yes, I consent", f"AI Notetaker\n{NOTETAKER}", "No, I do not consent", "missing"),               # another answer
    ("", f"AI Notetaker\n{NOTETAKER}", "Yes, I consent", "missing"),                                  # not held
])
def test_a_question_asked_again_under_its_heading_is_the_same_one(held, page, heading_answer, status):
    questions = [{**q("AI Notetaker", heading_answer), "options": CHOICES},
                 {**q(NOTETAKER, "Yes, I consent"), "options": CHOICES}]
    assert back([(NOTETAKER, held)], questions, page_text=page)["AI Notetaker"] == status


def test_a_second_consent_with_its_own_empty_box_is_still_caught():
    other = "I agree to be contacted about future roles."
    questions = [{**q(other, "Yes, I consent"), "options": CHOICES}, {**q(NOTETAKER, "Yes, I consent"), "options": CHOICES}]
    got = back([(NOTETAKER, "Yes, I consent"), (other, "")], questions, page_text=f"{other}\n{NOTETAKER}")
    assert got == {NOTETAKER: "ok", other: "mismatch"}


def test_an_answer_checked_as_it_went_in_neednt_show_again():
    assert back([], [q("Are you 18?", "Yes")], checked={"Are you 18?"}) == {"Are you 18?": "ok"}


def test_a_cv_the_page_doesnt_show_as_attached_is_caught():
    assert back([], [], uploads=["Ada_CV.pdf"], page_text="Resume: attach")["Uploaded file"] == "missing"


@pytest.mark.parametrize("text, status", [
    ("Resume\nAugusta_Ada_King_Lovel\nace_CV.pdf\nReplace file", "ok"),           # Workable's
    ("Resume\nAugusta_Ada_King_Lovel\nace_Cover_Letter.pdf\nReplace file", "missing"),
    ("Resume\nSomething went wrong. Please try again later.\nReplace file", "missing"),     # it drops the name
])
def test_a_cv_whose_name_is_shown_in_two_pieces_is_seen(text, status):
    assert back([], [], uploads=["Augusta_Ada_King_Lovelace_CV.pdf"], page_text=text)["Uploaded file"] == status


@pytest.mark.parametrize("status", ["mismatch", "missing", "unread"])
def test_a_form_that_doesnt_read_back_right_is_held(status):
    filled = {"ready": True, "error": "", "questions": [], "empty": [],
              "receipt": [{"label": "Email", "value": "x", "status": status, "why": "it isn't the email in your profile"}]}
    reasons = autopilot.hold_reasons(filled, [])
    assert len(reasons) == 1 and "didn't read back as it should" in reasons[0]
    assert "form" in autopilot._hold_kinds(filled, [], False)
    filled["receipt"][0]["status"] = "ok"
    assert autopilot.hold_reasons(filled, []) == []


# ── Past runs ─────────────────────────────────────────────────────────────────

def test_the_audit_says_what_past_runs_got_wrong(user, client_for):
    tracker.save_user_persona(user, PERSONA) if hasattr(tracker, "save_user_persona") else None
    base = {"kind": "fact", "because": "", "bank_id": "", "flags": [], "source": "saved"}
    run_id = tracker.start_autopilot_run(user, {"id": "j1", "title": "T", "company": "Acme", "location": "London, UK"}, "ready")
    tracker.update_autopilot_run(run_id, user_id=user, receipt=[{"label": "Email", "value": "a", "status": "ok", "why": ""}], questions=[
        {**base, "question": "How did you hear about us?", "options": ["Job fair"], "answer": "Job fair"},
        {**base, "question": "Anticipated start date? (Month/Year)", "options": [], "answer": "Immediately"},
        {**base, "question": "Gender", "options": ["Woman", "Man"], "answer": "Women"},
        {**base, "question": "Any offer deadlines?", "options": YES_NO, "answer": "No"},
        {**base, "question": "If so, what are the dates?", "options": [], "answer": "", "source": "needs_you"},
        {**base, "question": "Additional information", "options": [], "answer": "I hold a UK Skilled Worker visa.", "kind": "written",
         "source": "drafted"},
        {**base, "question": "Yes", "options": ["Yes"], "answer": "", "source": "needs_you"},
    ])
    found = client_for(user).get("/autopilot/audit").json()
    assert [(f["kind"], f["question"]) for f in found] == [
        ("wrong", "How did you hear about us?"), ("wrong", "Anticipated start date? (Month/Year)"), ("wrong", "Gender"),
        ("draft", "Additional information"), ("question", "If so, what are the dates?"), ("question", "Yes")]
    run = client_for(user).get("/autopilot/runs").json()[0]
    assert run["receipt"][0]["status"] == "ok" and run["questions"][4]["leave_blank"]


@pytest.mark.parametrize("question, asked", [
    ("Are you currently in full-time education?", True), ("Are you in full time education?", True),
    ("Are you currently studying?", True), ("Are you still a student?", True), ("Are you a current student?", True),
    ("Are you currently enrolled at a university?", True), ("Are you currently studying for a degree?", True),
    ("Are you currently a student or a recent graduate?", False),                 # either would do
    ("Are you currently in full-time education or employment?", False),
    ("Are you currently on a student visa?", False), ("Do you still have a student discount?", False),
    ("Are you currently studying for a professional qualification?", False),
    ("Are you currently enrolled in a pension scheme?", False),
    ("Are you not currently in full-time education?", False),
    ("What university are you currently studying at or have most recently graduated from?", False),
    ("Are you currently in education? If yes, please give your course.", False),
    ("Do you have experience working with students?", False),
])
def test_whether_a_question_asks_just_if_theyre_studying(question, asked):
    assert verify.asks_if_studying(question) is asked


def test_a_cost_isnt_taken_for_pay():
    assert verify.unasked("How did you know it worked?", "It fell from £0.035 to £0.0026 a page.") == []
    assert verify.unasked("Why us?", "I'd want £28,000.") and verify.unasked("Why us?", "I'd want £28k.")
