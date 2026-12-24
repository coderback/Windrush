"""Application questions: the answer bank, and answers taken only from what the user has given."""
import asyncio
import json
import re
from datetime import date

import pytest

import app.browser_agent as ba
from app import agent, answers, net_guard, tracker
from test_documents import GRADUATE

JOB = {"title": "Graduate Backend Engineer", "company": "Harbourline", "location": "London, UK",
       "description": "Python services with FastAPI and PostgreSQL for our ferry booking platform."}

PERSONA = {
    **GRADUATE,
    "core_info": {**GRADUATE["core_info"], "right_to_work_uk": True, "require_sponsorship": False,
                  "nationality": "British", "dob": "1999-04-02"},
    "screening": {"salary_canonical": "£31,500", "notice_period_canonical": "2 weeks"},
    "diversity": {"gender": "Woman", "ethnicity": "Black British"},
}
PRIVATE_VALUES = ["£31,500", "31,500", "sam@example.com", "+44 7700 900456", "Woman", "Black British", "1999-04-02"]


class FakeModel:
    """Stands in for agent._llm_json: `read` maps a question's text to its reading ({kind, fact_ids,
    answer}); written questions get `drafts` in turn (then `revisions`). Every prompt is kept in `.seen`."""

    def __init__(self, read=None, drafts=(), revisions=(), matches=(), later=None, verdicts=None, unbacked=(),
                 plan=()):
        self.plan = list(plan)
        self.verdicts, self.unbacked = verdicts or {}, list(unbacked)
        self.read, self.drafts, self.revisions = read or {}, list(drafts), list(revisions)
        self.matches, self.later = list(matches), list(later or [])   # later: the readings after the first, in turn
        self.seen: list[tuple[str, str]] = []

    async def __call__(self, system, user, max_tokens=2048, label=""):
        self.seen.append((label, system + "\n" + user))
        if label == "read_questions":
            if self.read is None:
                return None
            numbered = re.findall(r"^(\d+)\. (.+)$", user.split("QUESTIONS:\n", 1)[1], re.M)
            read, self.read = self.read, self.later.pop(0) if self.later else self.read
            return {"answers": [{"n": int(n), **read[q]} for n, q in numbered if q in read]}
        if label == "plan_answers":
            return {"plan": [{"n": n, **p} for n, p in enumerate(self.plan, 1)]} if self.plan else None
        if label == "write_answer":
            return {"answer": self.drafts.pop(0)} if self.drafts else None
        if label == "second_opinion":
            count = len(re.findall(r"^\d+\. QUESTION:", user, re.M))
            return {"items": [{"n": n, "verdict": self.verdicts.get(n, "ok"), "why": "because"} for n in range(1, count + 1)]}
        if label == "check_claims":
            return {"unbacked": self.unbacked, "answers_question": True}
        if label == "match_written":
            return {"matches": self.matches.pop(0)} if self.matches else None
        if label == "revise_answer":
            return {"answer": self.revisions.pop(0)} if self.revisions else None
        raise AssertionError(f"unexpected model call {label}")

    def prompts(self) -> str:
        return "\n".join(text for _, text in self.seen)


@pytest.fixture
def model(monkeypatch):
    def install(**kwargs):
        fake = FakeModel(**kwargs)
        monkeypatch.setattr(agent, "_llm_json", fake)
        return fake
    return install


def ask(questions, persona=PERSONA, bank=(), job=JOB, cover_letter=""):
    return asyncio.run(answers.answer_questions(questions, persona, list(bank), job, cover_letter))


def fact(*ids, answer=""):
    return {"kind": "fact", "fact_ids": list(ids), "answer": answer}


WRITTEN = {"kind": "written", "fact_ids": [], "answer": ""}


# ── Reading questions ─────────────────────────────────────────────────────────

def test_question_keys_ignore_case_punctuation_and_required_marks():
    assert (answers.question_key("Do you have the right to work in the UK? *")
            == answers.question_key("do you have the RIGHT to work in the UK (Required)")
            == "do you have the right to work in the uk")


@pytest.mark.parametrize("value, options, picked", [
    ("Yes", ["Yes, I have the right to work", "No, I don't"], "Yes, I have the right to work"),
    ("No", ["Yes", "No"], "No"),
    ("British", ["British", "British Indian Ocean Territory"], "British"),
    ("Prefer not to say", ["Man", "Woman", "I'd prefer not to say"], "I'd prefer not to say"),
    ("2 weeks", ["Immediately", "1 month", "2 weeks"], "2 weeks"),
    ("Yes", ["Yes - full time", "Yes - part time", "No"], None),       # two options say yes: not ours to pick
    ("£31,500", ["£25k-£30k", "£30k-£35k"], None),                     # a band isn't the value given
    ("Woman", ["Female", "Male"], None),
])
def test_an_option_is_picked_only_when_exactly_one_states_the_value(value, options, picked):
    assert answers.pick_option(value, options) == picked


@pytest.mark.parametrize("question, location, uk", [
    ("Do you have the right to work in the UK?", "", True),
    ("Are you legally authorised to work in Northern Ireland?", "Belfast", True),
    ("Are you authorized to work in the United States?", "London, UK", False),
    ("Do you need a visa to work in the EU?", "", False),
    ("Will you now or in the future require sponsorship? Tell us honestly.", "London, UK", True),
    ("Will you require sponsorship to work in the country where this role is based?", "New York, NY", False),
    ("Will you require sponsorship?", "Austin, TX", False),
    ("Will you require sponsorship?", "Remote", True),
    ("Will you require sponsorship?", "Cambridge, UK", True),
])
def test_a_uk_fact_answers_only_questions_about_the_uk(question, location, uk):
    assert answers.about_uk(question, location) is uk


# ── Checking the model's reading ──────────────────────────────────────────────

FACTS = {f.id: f for f in answers.profile_facts(PERSONA)}


def test_the_town_the_directives_give_is_where_they_are_based():
    core = {"first_name": "Ada", "address_line_1": "1 High Street", "city": "Northfield", "postcode": "NF1 1AA",
            "country": "United Kingdom"}
    plain = {f.id: f for f in answers.profile_facts({"core_info": core})}
    assert "based_in" not in plain and plain["city"].label == "Town or city where they live"
    directed = {f.id: f for f in answers.profile_facts(
        {"core_info": core, "custom_directives": "On applications, my location is Southfield (open to Eastfield)."})}
    assert directed["based_in"].value == "Southfield" and "current location" in directed["based_in"].label
    assert directed["city"].value == "Northfield" and "address only" in directed["city"].label


def resolve(question, reading, options=(), location="London, UK"):
    return answers.resolve_fact({"question": question, "options": list(options)}, reading, FACTS, location)


VISA = {**PERSONA, "core_info": {**PERSONA["core_info"], "visa_type": "Graduate visa", "visa_expiry": "11/2027",
                                 "visa_status": "I hold a UK Graduate visa, valid until 11/2027. It allows me to work "
                                                "full-time for any employer without sponsorship until then."}}
VISA_FACTS = {f.id: f for f in answers.profile_facts(VISA)}


def test_the_visa_is_three_facts_its_name_its_end_and_the_details():
    assert (VISA_FACTS["visa_type"].value, VISA_FACTS["visa_expiry"].value) == ("Graduate visa", "11/2027")
    assert "name only" in VISA_FACTS["visa_type"].label and "in full" in VISA_FACTS["visa_status"].label
    assert "expiry" in VISA_FACTS["visa_expiry"].label


@pytest.mark.parametrize("question, ids, said, expected", [
    ("Visa details", ["visa_status"], "", VISA["core_info"]["visa_status"]),
    ("When does your visa expire?", ["visa_expiry"], "11/2027", "11/2027"),
    ("If you hold a visa, please give its type and expiry date", ["visa_type", "visa_expiry"],
     "Graduate visa, expires 11/2027", "Graduate visa, expires 11/2027"),
    ("If you hold a visa, please give its type and expiry date", ["visa_type", "visa_expiry"],
     "Graduate visa, valid until 11/2027", "Graduate visa, valid until 11/2027"),
])
def test_visa_questions_take_the_fact_they_ask_for(question, ids, said, expected):
    got = answers.resolve_fact({"question": question, "options": []}, {"fact_ids": ids, "answer": said}, VISA_FACTS,
                               "London, UK")
    assert got and got[0] == expected


def test_a_visa_answer_cannot_add_what_the_facts_dont_say():
    reading = {"fact_ids": ["visa_type", "visa_expiry"], "answer": "Graduate visa until 11/2027, extendable to 2030"}
    assert answers.resolve_fact({"question": "Give your visa type and expiry date", "options": []}, reading,
                                VISA_FACTS, "London, UK") is None


def test_an_answer_must_rest_on_a_known_fact():
    assert resolve("Do you hold a full UK driving licence?", fact()) is None
    assert resolve("Do you hold a full UK driving licence?", fact("driving_licence", answer="Yes")) is None


def test_a_uk_fact_is_not_carried_to_another_country():
    assert resolve("Are you authorized to work in the US?", fact("right_to_work_uk", answer="Yes")) is None
    answer, rests_on = resolve("Do you have the right to work in the UK?", fact("right_to_work_uk", answer="Yes"),
                               ["Yes", "No"])
    assert answer == "Yes" and rests_on[0].id == "right_to_work_uk"


def test_a_yes_no_fact_keeps_its_polarity_unless_the_question_turns_it_round():
    # require_sponsorship is "No": a "Yes" to the plain question would be a false statement.
    assert resolve("Will you require visa sponsorship?", fact("require_sponsorship", answer="Yes"), ["Yes", "No"]) is None
    assert resolve("Will you require visa sponsorship?", fact("require_sponsorship", answer="No"),
                   ["Yes", "No"])[0] == "No"
    assert resolve("Can you work in the UK without sponsorship?", fact("require_sponsorship", answer="Yes"),
                   ["Yes", "No"])[0] == "Yes"


def test_private_values_are_filled_in_from_the_persona_not_the_model():
    assert resolve("Salary expectations", fact("salary_annual"))[0] == "£31,500"
    assert resolve("Gender", fact("gender"), ["Man", "Woman", "Prefer not to say"])[0] == "Woman"
    # The stored value isn't an option: left for the user, not mapped by guesswork.
    assert resolve("Gender", fact("gender"), ["Female", "Male"]) is None


@pytest.mark.parametrize("value, picked", [
    ("£31,500", "£30,000-£35,000"),
    ("£40k", "£35,000+"),
    ("£22,000", "Up to £25,000"),
    ("£30,000", None),                    # on the boundary of two bands: not ours to pick
    ("£32,000 - £36,000", None),          # a range that straddles two bands
    ("Negotiable", None),
])
def test_a_salary_goes_in_the_band_that_holds_it(value, picked):
    bands = ["Up to £25,000", "£25,000-£30,000", "£30,000-£35,000", "£35,000+"]
    assert answers.pick_band(value, bands) == picked


def test_a_salary_band_question_is_answered_from_the_salary_fact():
    assert resolve("Desired salary band", fact("salary_annual"), ["£25k-£30k", "£30k-£35k"])[0] == "£30k-£35k"
    assert resolve("Desired salary band", fact("salary_annual"), ["£20k-£25k", "£25k-£30k"]) is None
    # Bands decide on their own: text matching never breaks a tie on a boundary.
    on_boundary = {**FACTS, "salary_annual": answers.Fact("salary_annual", "Salary", "£30,000", private=True)}
    assert answers.resolve_fact({"question": "Salary band", "options": ["£25,000-£30,000", "£30,000-£35,000"]},
                                fact("salary_annual"), on_boundary) is None


def test_an_option_must_be_one_the_form_offers():
    assert resolve("Nationality", fact("nationality", answer="United Kingdom"), ["British", "Irish"])[0] == "British"
    assert resolve("Highest qualification", fact("education_1", "skills", answer="PhD"),
                   ["Bachelor's degree", "Master's degree"]) is None


def test_free_text_the_facts_dont_support_falls_back_to_the_facts_own_value():
    assert resolve("What is your notice period?", fact("notice_period", answer="Two weeks, negotiable"))[0] == "2 weeks"
    assert resolve("Which degree do you hold?", fact("education_1", answer="BSc (Hons) Computer Science"))[0] == \
        "BSc (Hons) Computer Science"


def test_a_degree_line_or_the_skills_list_never_goes_on_the_form_whole():
    # Seen on a live form: "What year did you graduate?" filled with the whole education line.
    assert resolve("What year did you graduate or are expected to graduate?", fact("education_1")) is None
    assert resolve("What year did you graduate or are expected to graduate?",
                   fact("education_1", answer="Summer 2025")) is None
    assert resolve("What year did you graduate or are expected to graduate?",
                   fact("education_1", answer="2025"))[0] == "2025"
    assert resolve("Do you have practical programming experience in at least one of: C, C++, Rust, or Python.",
                   fact("skills", answer="Yes, with Python and Go"))[0] == "Yes"


def test_a_yes_or_no_answers_only_a_yes_or_no_question():
    facts = {**FACTS, "can_start_immediately": answers.Fact("can_start_immediately", "Can start immediately",
                                                            "Yes", yes_no=True)}

    def start(question, said):
        return answers.resolve_fact({"question": question, "options": []}, fact("can_start_immediately", answer=said),
                                    facts, "London, UK")
    assert start("Please provide your ideal start date", "Yes") is None
    assert start("If yes, please give your visa type", "Yes") is None
    assert start("Please provide your ideal start date", "Immediately")[0] == "Immediately"
    assert start("Can you start immediately?", "Yes")[0] == "Yes"
    assert start("Please state whether you can start immediately", "Yes")[0] == "Yes"


def test_a_list_of_skills_says_yes_only_to_what_it_names():
    # Seen on a live form: "Is English your primary language?" answered yes from the skills list.
    english = ["Yes, English is my primary language", "No, English is not my primary language"]
    assert resolve("Is English your primary language?", fact("skills", answer=english[0]), english) is None
    assert resolve("Do you have experience with Python?", fact("skills", answer="Yes"), ["Yes", "No"])[0] == "Yes"
    # A CV leaving something out never says no.
    assert resolve("Do you have experience with Rust?", fact("skills", answer="No"), ["Yes", "No"]) is None
    assert resolve("Do you hold a degree from Oxford?", fact("education_1", answer="No"), ["Yes", "No"]) is None


@pytest.mark.parametrize("said, options, picked", [
    # DV Trading: the model chose "University of Bristol" for a degree at the University of the West of England,
    # Bristol, and it went through because it was an option: every word of it is in the education line.
    ("University of Bristol", ["University of Bath", "University of Bristol"], None),
    # Cambridge Consultants lists the same university as "Bristol, UWE": the institution picks it.
    ("Bristol, UWE", ["University of Bristol", "Bristol, UWE"], "Bristol, UWE"),
    ("Computer Science", ["Mathematics", "Computer Science"], "Computer Science"),
    ("2025", ["2024", "2025", "2026"], "2025"),
    ("Bachelor's Degree", ["Bachelor's Degree", "Master's Degree"], "Bachelor's Degree"),
    ("Master's Degree", ["Bachelor's Degree", "Master's Degree"], None),
])
def test_an_option_from_a_degree_line_must_be_one_it_names(said, options, picked):
    persona = {**PERSONA, "education": [{"institution": "The University of the West of England, Bristol",
                                         "degree": "BSc (Hons) Computer Science", "start_date": "09/2022",
                                         "end_date": "11/2025", "grade": "2:1"}]}
    facts = {f.id: f for f in answers.profile_facts(persona)}
    got = answers.resolve_fact({"question": "Your education", "options": options}, fact("education_1", answer=said),
                               facts)
    assert (got[0] if got else None) == picked


def test_other_is_never_an_answer_from_the_profile():
    # Seen on a live form: "If you have multiple disciplines…" answered "Other" from the education line.
    disciplines = ["Mathematics", "Physics", "Economics", "Other"]
    assert resolve("If you have multiple disciplines, please select all that apply.",
                   fact("education_1", answer="Other"), disciplines) is None
    saved = {**FACTS, "saved_1": answers.Fact("saved_1", "Saved answer", "Other", source="saved")}
    assert answers.resolve_fact({"question": "How did you hear about us?", "options": ["LinkedIn", "Other"]},
                                fact("saved_1", answer="Other"), saved)[0] == "Other"


def test_a_long_dropdown_keeps_every_option(model):
    # Cambridge Consultants lists 350 UK institutions; the candidate's is 320th, under other words.
    unis = [f"College {i}" for i in range(319)] + ["University of Bristol", "Northfield, NU"] + \
           [f"Academy {i}" for i in range(29)]
    question = "What university are you currently studying at or have most recently graduated from?"
    fake = model(read={question: fact("education_1", answer="The Northfield University")})
    persona = {**PERSONA, "education": [{**PERSONA["education"][0], "institution": "The Northfield University"}]}
    got = ask([{"question": question, "options": unis}], persona=persona)
    assert (got[0]["source"], got[0]["answer"]) == ("profile", "Northfield, NU")
    # A list this long is shown cut to what a fact could name; the answer is checked against all of it.
    assert "Northfield, NU" in fake.prompts() and "not shown" in fake.prompts() and "College 318" not in fake.prompts()


def test_a_list_of_thousands_keeps_its_last_options(model):
    # Palantir lists over a thousand universities: cut at 1000, the ones starting with U never had a chance.
    unis = [f"Academy {i}" for i in range(1500)] + ["University of Northfield"]
    question = "Which university did you last attend?"
    model(read={question: fact("education_1", answer="University of Northfield")})
    persona = {**PERSONA, "education": [{**PERSONA["education"][0], "institution": "University of Northfield"}]}
    assert ask([{"question": question, "options": unis}], persona=persona)[0]["answer"] == "University of Northfield"


UWE = {**PERSONA, "education": [{**PERSONA["education"][0],
                                 "institution": "The University of the West of England, Bristol"}]}
OTHER_IF_MISSING = "Which university did you last attend? Please select \"Other (School Not Listed)\" if your school is not listed."


@pytest.mark.parametrize("question, listed, expected", [
    (OTHER_IF_MISSING, ["University of Bristol", "University of Bath"], "Other (School Not Listed)"),
    (OTHER_IF_MISSING, ["University of Bristol", "Bristol, UWE"], "Bristol, UWE"),            # listed under its initials
    (OTHER_IF_MISSING, ["University of West England (Bristol)"], "University of West England (Bristol)"),
    (OTHER_IF_MISSING, ["West of England College"], None),                                     # too close to call unlisted
    ("Which university did you last attend?", ["University of Bristol"], None),                 # the form doesn't say to
])
def test_other_is_chosen_only_when_the_form_says_to_and_the_university_isnt_listed(question, listed, expected):
    facts = {f.id: f for f in answers.profile_facts(UWE)}
    got = answers.resolve_fact({"question": question, "options": [*listed, "Other (School Not Listed)"]},
                               fact("education_1"), facts)
    assert (got[0] if got else None) == expected


SETTINGS = ["1 - Personal Projects", "2 - Classwork", "3 - Internship/Workplace", "4 - Not Used"]
USED = "In which settings have you used Python? Select all that apply."


def test_every_saved_choice_goes_on_a_question_that_takes_several(model):
    bank = [answers_entry(USED, "1 - Personal Projects; 3 - Internship/Workplace")]
    model(read={USED: fact()})
    several = ask([{"question": USED, "options": SETTINGS, "multi": True}], bank=bank)[0]
    assert (several["source"], several["answer"]) == ("saved", "1 - Personal Projects; 3 - Internship/Workplace")
    assert several["multi"] is True
    # A list that takes one answer: the first of them isn't picked with the rest dropped.
    assert ask([{"question": USED, "options": SETTINGS}], bank=bank)[0]["source"] == "needs_you"


def test_none_saved_for_a_holding_says_no_to_a_yes_or_no():
    assert answers.pick_option("None", ["Yes", "No"]) == "No"
    assert answers.pick_option("None", ["Yes", "No", "Pending"]) is None
    assert answers.pick_option("None", ["None", "SC", "DV"]) == "None"


def test_a_country_given_as_an_example_isnt_the_country_asked_about():
    question = "Will you now or in the future require sponsorship for employment visa status (e.g., H-1B, etc.)?"
    assert answers.about_uk(question, "London, United Kingdom") is True
    assert answers.about_uk(question, "New York, NY") is False
    assert answers.about_uk("Do you need an H-1B visa?", "London, United Kingdom") is False


def test_an_answer_for_every_employer_is_reused_under_the_next_ones_name(user, model):
    model()
    asked = "Do you agree to let {} contact you about future jobs?"
    saved = answers.save(user, asked.format("Harbourline"), "Yes", "fact", "Harbourline", every_employer=True)
    assert saved["company"] == "" and "Harbourline" not in saved["question"]
    got = ask([{"question": asked.format("Acme Ltd"), "options": ["Yes", "No"]}], bank=tracker.list_answers(user),
              job={**JOB, "company": "Acme Ltd"})
    assert (got[0]["source"], got[0]["answer"]) == ("saved", "Yes")
    for kind, answer in (("written", "Because."), ("fact", "Harbourline's site")):
        with pytest.raises(ValueError):
            answers.save(user, "How did you find Harbourline?", answer, kind, "Harbourline", every_employer=True)


def test_the_tracker_only_ever_says_yes_to_having_applied_before(user):
    assert answers.history_facts(user, "Acme") == []
    tracker.add_application(user, {"title": "Engineer", "company": "Acme"}, {}, "", {}, status="Saved")
    assert answers.history_facts(user, "Acme") == []            # saved isn't applied
    tracker.add_application(user, {"title": "Analyst", "company": "ACME"}, {}, "", {}, status="Interview")
    assert {f.id: f.value for f in answers.history_facts(user, "acme")} == {
        "applied_before": "Yes", "interviewed_before": "Yes"}
    assert answers.history_facts(user, "") == []


@pytest.mark.parametrize("end, month", [
    ("11/2025", (2025, 11)), ("2025-06", (2025, 6)), ("Nov 2025", (2025, 11)), ("June 2025", (2025, 6)),
    ("2025", (2025, 12)), ("Present", None), ("", None), ("Expected 2027 - ongoing", None),
])
def test_an_end_date_is_read_as_its_month(end, month):
    assert answers._end_month(end) == month


def graduated(education, today=date(2026, 10, 18)):
    facts = {f.id: f for f in answers.profile_facts({**PERSONA, "education": education}, today=today)}
    return facts["graduated"].value if "graduated" in facts else None


def test_whether_they_have_graduated_is_stated_only_when_the_dates_say_so():
    done = {"institution": "Northfield University", "degree": "BSc", "end_date": "06/2025"}
    assert graduated([done]) == "Yes"
    assert graduated([done, {"institution": "Southfield", "degree": "MSc", "is_currently_enrolled": True}]) == "No"
    assert graduated([{**done, "end_date": "Present"}]) == "No"
    # Not marked as enrolled, but not finished yet either; or no end date at all: left out.
    assert graduated([{**done, "end_date": "06/2027"}]) is None
    assert graduated([{**done, "end_date": ""}]) is None
    assert graduated([{**done, "end_date": "10/2026"}]) is None                   # this month: not passed yet
    assert graduated([]) is None


def test_an_expected_graduation_question_is_answered_from_having_graduated(model):
    # DV Trading's "Please re-confirm your expected graduation date" was answered "I've already graduated" on some
    # runs and left for the user on others: the model had to read it off the degree's end date.
    question = "Please re-confirm your expected graduation date"
    options = ["I've already graduated", "August 2026 - December 2026", "January 2027 - July 2027"]
    fake = model(read={question: fact("graduated", answer="I've already graduated")})
    got = ask([{"question": question, "options": options}])
    assert (got[0]["source"], got[0]["answer"]) == ("profile", "I've already graduated")
    assert "graduated: Has already graduated (finished their studies, last in 06/2025): Yes" in fake.prompts()


@pytest.mark.parametrize("degree, subject", [
    ("BSc (Hons) Computer Science", "Computer Science"),
    ("Bachelor of Science in Physics", "Physics"),
    ("Master's Degree in Data Science", "Data Science"),
    ("B.Sc. Mathematics and Statistics", "Mathematics and Statistics"),
    ("MA History of Art", "History of Art"),
    ("Biomedical Sciences BSc (Hons)", "Biomedical Sciences"),
    # No qualification named, or nothing but one: the subject can't be told apart.
    ("Computer Science", ""),
    ("PhD", ""),
    ("Bachelor's degree", ""),
])
def test_a_degrees_subject_is_read_off_its_qualification(degree, subject):
    assert answers.degree_subject(degree) == subject


def test_a_discipline_question_is_answered_from_the_degrees_subject(model):
    # DV Trading's "Undergrad Discipline(s)", read with the rest of the page, was left blank about one time in five
    # with every option in front of the model: the subject was only inside the education line, a summary fact.
    subject = next(f for f in answers.profile_facts(PERSONA) if f.id == "education_1_subject")
    assert (subject.value, subject.summary) == ("Computer Science", False)
    question = "Undergrad Discipline(s)"
    disciplines = ["Mathematics", "Statistics", "Computer Science", "Software Engineering", "Other"]
    fake = model(read={question: fact("education_1_subject", answer="Computer Science")})
    got = ask([{"question": question, "options": disciplines}])
    assert (got[0]["source"], got[0]["answer"]) == ("profile", "Computer Science")
    assert "education_1_subject: Subject / discipline / major of their BSc (Hons) Computer Science" in fake.prompts()
    # The rule against answering a question for a case the facts don't show no longer uses a discipline example.
    assert "multiple disciplines" not in answers._READ_SYSTEM


def test_how_they_heard_about_a_job_is_left_for_the_user():
    assert not [f for f in answers.profile_facts(PERSONA) if "heard" in f.label.lower()]


def test_age_is_derived_without_the_date_of_birth_reaching_the_model():
    facts = {f.id: f for f in answers.profile_facts(PERSONA)}
    assert facts["over_18"].value == "Yes" and facts["dob"].private
    young = {**PERSONA, "core_info": {**PERSONA["core_info"], "dob": "2015-01-01"}}
    assert {f.id: f for f in answers.profile_facts(young)}["over_18"].value == "No"
    assert "over_18" not in {f.id for f in answers.profile_facts({"core_info": {"dob": "sometime"}})}


# ── Answering a form ──────────────────────────────────────────────────────────

def test_each_answer_says_where_it_came_from_and_nothing_is_guessed(model):
    bank = [{"id": "b1", "question": "Do you hold a full UK driving licence?", "question_key": "x",
             "answer": "No", "kind": "fact", "company": ""}]
    fake = model(read={
        "Do you have the right to work in the UK?": fact("right_to_work_uk", answer="Yes"),
        "Do you have a full driving licence?": fact("saved_1", answer="No"),
        "Have you ever been convicted of a criminal offence?": fact(),
        "Why do you want to join Harbourline?": WRITTEN,
    }, drafts=["I want to build Python services for Harbourline's ferry booking platform, as I did with FastAPI "
               "at Brightwave Analytics."])
    got = ask([{"question": "Do you have the right to work in the UK?", "options": ["Yes", "No"]},
               "Do you have a full driving licence?",
               {"question": "Have you ever been convicted of a criminal offence?", "options": ["Yes", "No"]},
               "Why do you want to join Harbourline?"], bank=bank)

    assert [(a["source"], a["answer"]) for a in got[:3]] == [("profile", "Yes"), ("saved", "No"), ("needs_you", "")]
    assert got[1]["bank_id"] == "b1" and "driving licence" in got[1]["because"]
    assert got[2]["kind"] == "fact" and got[2]["because"]
    assert got[3]["kind"] == "written" and got[3]["source"] == "drafted" and got[3]["flags"] == []
    # Contact details, salary, equality answers and the date of birth never reach the model.
    for value in PRIVATE_VALUES:
        assert value not in fake.prompts(), value


def test_the_very_question_answered_before_is_reused_without_a_model_call(model):
    fake = model()
    bank = [answers_entry("Do you require visa sponsorship? *", "No"),
            answers_entry("What is your notice period?", "One month")]
    got = ask([{"question": "Do you require visa sponsorship?", "options": ["Yes", "No"]},
               "What is your notice period"], bank=bank)
    assert [(a["source"], a["answer"]) for a in got] == [("saved", "No"), ("saved", "One month")]
    assert fake.seen == []


def answers_entry(question, answer, kind="fact", company="", id_="b1"):
    return {"id": id_, "question": question, "question_key": answers.question_key(question), "answer": answer,
            "kind": kind, "company": company}


def test_an_answer_saved_for_one_employer_is_not_reused_for_another(model):
    model(read={"Why do you want to work at Harbourline?": WRITTEN}, drafts=["A fresh draft about FastAPI."])
    bank = [answers_entry("Why do you want to work at Harbourline?", "Because of Acme's robots.", "written", "Acme")]
    got = ask(["Why do you want to work at Harbourline?"], bank=bank)
    assert got[0]["source"] == "drafted" and got[0]["answer"] == "A fresh draft about FastAPI."
    reused = ask(["Why do you want to work at Harbourline?"], bank=[{**bank[0], "company": "Harbourline"}])
    assert reused[0]["source"] == "saved"


def test_a_plain_field_is_answered_only_by_a_saved_answer_to_it(model):
    # DV Trading's School: the agent fills plain fields itself; one it couldn't takes the user's saved answer, and
    # without one it's left for them: no draft, no profile reading, no model call.
    fake = model(read={})
    options = ["University of Bristol", "Other"]
    bank = [answers_entry("School", "Other", company="Harbourline")]
    got = ask([{"question": "School", "options": options, "saved_only": True}], bank=bank)
    assert (got[0]["source"], got[0]["answer"]) == ("saved", "Other")
    got = ask([{"question": "School", "options": options, "saved_only": True}], bank=[])
    assert (got[0]["source"], got[0]["answer"]) == ("needs_you", "")
    assert fake.seen == []


def test_a_plain_fields_saved_answer_goes_as_saved_when_the_list_shows_only_its_first_results(model):
    # DV Trading's School list reads as its first 100 schools; "Other" is in it only once typed.
    model(read={"Which school did you attend?": fact()})
    first_hundred = [f"University {n}" for n in range(100)]
    bank = [answers_entry("School", "Other", company="Harbourline")]
    got = ask([{"question": "School", "options": first_hundred, "saved_only": True}], bank=bank)
    assert (got[0]["source"], got[0]["answer"]) == ("saved", "Other")
    # A question (not a plain field) still needs its saved answer among the options.
    got = ask([{"question": "Which school did you attend?", "options": first_hundred}],
              bank=[answers_entry("Which school did you attend?", "Other", company="Harbourline")])
    assert got[0]["source"] != "saved"


def test_a_question_is_read_with_what_the_form_says_with_it(model):
    # Catapult's bare "GDPR Statement" was answered from the saved consent on some runs and left on others: the
    # statement under it, which says what it asks, never reached the model.
    statement = "Your personal data will be processed for the purposes of managing Catapult's recruitment. " * 20
    fake = model(read={"GDPR Statement": fact("saved_1", answer="Yes")})
    bank = [answers_entry("I consent to my personal data being processed for recruitment purposes", "Yes")]
    got = ask([{"question": "GDPR Statement", "options": ["Yes", "No"], "details": statement}], bank=bank)
    assert (got[0]["source"], got[0]["answer"]) == ("saved", "Yes")
    shown = statement.strip()[:answers._MAX_DETAILS]
    assert f"1. GDPR Statement\n   the form says with it: {shown}\n   options: Yes | No" in fake.prompts()
    assert statement.strip()[:answers._MAX_DETAILS + 20] not in fake.prompts()       # capped
    # With the statement shown, the real model still took the saved consent only on some runs: it read
    # "a saved answer to it" as the very wording. The same consent in other words counts; one company's document
    # doesn't stand for another's.
    assert "or to the same consent in other words: a saved consent to their personal data being processed for "            "recruitment answers a privacy or GDPR statement" in answers._READ_SYSTEM
    assert "A saved acknowledgement of one named document (a company's disclosure or policy) answers only that "            "document." in answers._READ_SYSTEM


def test_when_the_questions_cant_be_read_nothing_is_stated(model):
    model(read=None)
    got = ask([{"question": "Do you have the right to work in the UK?", "options": ["Yes", "No"]}])
    assert got[0]["source"] == "needs_you" and got[0]["answer"] == ""


def test_a_draft_with_an_unsupported_claim_is_revised_and_the_fix_kept(model):
    model(read={"Tell us about a project you're proud of.": WRITTEN},
          drafts=["I built Pantry Planner with Kubernetes and served 9,000 users."],
          revisions=["I built Pantry Planner, which 300 people used each week in a university trial."])
    got = ask(["Tell us about a project you're proud of."])[0]
    assert got["answer"].startswith("I built Pantry Planner, which 300 people") and got["flags"] == []


def test_a_revision_that_doesnt_help_leaves_the_draft_and_its_flags(model):
    model(read={"Tell us about a project you're proud of.": WRITTEN},
          drafts=["I built Pantry Planner with Kubernetes."], revisions=["I built Pantry Planner with Kafka and Kubernetes."])
    got = ask(["Tell us about a project you're proud of."])[0]
    assert got["answer"] == "I built Pantry Planner with Kubernetes."
    assert any("Kubernetes" in flag for flag in got["flags"])


def test_a_written_answer_keeps_to_the_forms_limit(model):
    long = "I built Pantry Planner with FastAPI. " * 30
    model(read={"Why this role? (max 50 words)": WRITTEN, "Why us?": WRITTEN}, drafts=[long, long])
    got = ask(["Why this role? (max 50 words)", {"question": "Why us?", "max_length": 120}])
    assert len(got[0]["answer"].split()) <= 50 and got[0]["answer"].endswith(".")
    assert len(got[1]["answer"]) <= 120 and got[1]["answer"].endswith(".")


def test_a_word_limit_passed_as_the_box_limit_is_read_as_words(model):
    # A live run: the agent passed "(max 150 words)" on as max_length=150, which cut the draft to one sentence.
    draft = ("I want to build Harbourline's booking services. " * 4).strip()
    model(read={"Why Harbourline? (max 150 words)": WRITTEN}, drafts=[draft])
    got = ask([{"question": "Why Harbourline? (max 150 words)", "max_length": 150}])[0]
    assert got["answer"] == draft


def test_a_dropdowns_placeholder_is_not_an_option(model):
    fake = model(read={"Will you require sponsorship?": fact("require_sponsorship", answer="No")})
    got = ask([{"question": "Will you require sponsorship?", "options": ["Select...", "Yes", "No", "-- Please choose --"]}])
    assert got[0]["options"] == ["Yes", "No"] and got[0]["answer"] == "No"
    assert "Select..." not in fake.prompts()


def test_a_dropdowns_hint_doesnt_stop_a_saved_answer(model):
    # Seen on a live form: the only "option" read was the box's hint, so the saved "Python" wasn't used.
    model()
    question = "If you progress to interview stage, which of these languages would you prefer us to focus on?"
    got = ask([{"question": question, "options": ["You can choose more than one"]}],
              bank=[answers_entry(question, "Python")])
    assert (got[0]["source"], got[0]["answer"], got[0]["options"]) == ("saved", "Python", [])


def test_an_address_read_as_several_facts_is_put_together_without_the_model_seeing_it(model):
    persona = {**PERSONA, "core_info": {**PERSONA["core_info"], "address_line_1": "1 High Street",
                                        "postcode": "BS1 1AA"}}
    fake = model(read={"Address": fact("postcode", "address_line_1", "city")})
    got = ask(["Address"], persona=persona)
    assert (got[0]["source"], got[0]["answer"]) == ("profile", "1 High Street, Bristol, BS1 1AA")
    assert "1 High Street" not in fake.prompts() and "BS1 1AA" not in fake.prompts()


# ── The answer bank ───────────────────────────────────────────────────────────

def test_saving_replaces_the_answer_to_the_same_question(user):
    first = answers.save(user, "Do you hold a full UK driving licence? *", "No")
    second = answers.save(user, "do you hold a full UK driving licence", "Yes")
    assert second["id"] == first["id"] and second["answer"] == "Yes"
    assert [a["answer"] for a in tracker.list_answers(user)] == ["Yes"]


def test_an_answer_is_kept_for_one_employer_only_when_it_names_it(user):
    general = answers.save(user, "What interests you about this role?", "Building services.", "written", "Harbourline")
    specific = answers.save(user, "Why Harbourline?", "Ferries.", "written", "Harbourline")
    assert general["company"] == "" and specific["company"] == "Harbourline"
    with pytest.raises(ValueError):
        answers.save(user, "  ", "x")
    with pytest.raises(ValueError):
        answers.save(user, "Q", "x", kind="guess")


def test_the_answer_bank_api_is_per_user(client_for, make_user):
    me, other = make_user("me@example.com"), make_user("other@example.com")
    saved = client_for(me).post("/answers", json={"question": "Notice period?", "answer": "2 weeks"}).json()
    assert client_for(me).get("/answers").json()[0]["answer"] == "2 weeks"
    assert client_for(me).put(f"/answers/{saved['id']}", json={"answer": "1 month"}).json()["answer"] == "1 month"
    assert client_for(me).put(f"/answers/{saved['id']}", json={"answer": " "}).status_code == 400
    assert client_for(me).post("/answers", json={"question": "", "answer": "x"}).status_code == 400

    assert client_for(other).get("/answers").json() == []
    assert client_for(other).put(f"/answers/{saved['id']}", json={"answer": "x"}).status_code == 404
    assert client_for(other).delete(f"/answers/{saved['id']}").status_code == 404

    assert client_for(me).delete(f"/answers/{saved['id']}").status_code == 200
    assert client_for(me).get("/answers").json() == []


def test_draft_endpoint_answers_without_saving(client, model):
    model(read={"Do you have the right to work in the UK?": fact()})
    r = client.post("/answers/draft", json={"job": JOB, "questions": ["Do you have the right to work in the UK?"]})
    assert r.status_code == 200 and r.json()["answers"][0]["source"] == "needs_you"
    assert client.get("/answers").json() == []
    assert client.post("/answers/draft", json={"questions": []}).status_code == 400


# ── The apply agent ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("label, asks", [
    ("Do you need visa sponsorship?*", True),
    ("By checking this box, I consent to Catapult Sports collecting my responses", True),
    # A consent under a short label: DV Trading's was left unasked and unlisted, and fill_fields would have ticked it.
    ("Terms & Conditions*", True), ("GDPR Statement", True), ("Candidate Personal Data Disclosure", True),
    ("Privacy Policy", True), ("Declaration", True), ("I agree", True),
    ("School*", False), ("Country", False), ("Location (City)", False), ("Undergrad Discipline(s)", False),
    ("Confirm email", False), ("Notice period", False),
    ("Current location ✱No location found. Try entering a different locationLoading", False),        # Lever's
    ("Address (Optional)SVGs not supported by this browser.", False),                                  # Workable's
    ("Do you consent to a check? No results found. Try again", True),
])
def test_a_label_that_asks_or_states_something_is_told_from_a_plain_detail(label, asks):
    assert ba._asks_something(label) is asks


def test_answer_lines_tell_the_agent_what_to_fill_and_what_to_leave():
    assert ba._answer_line(1, {"question": "Sponsorship?", "options": ["Yes", "No"], "kind": "fact",
                               "source": "profile", "answer": "No"}) == '1. "Sponsorship?": choose "No"'
    assert ba._answer_line(2, {"question": "Notice?", "options": [], "kind": "fact", "source": "saved",
                               "answer": "2 weeks"}) == '2. "Notice?": enter "2 weeks"'
    written = ba._answer_line(3, {"question": "Why us?", "options": [], "kind": "written", "source": "drafted",
                                  "answer": "Because."})
    assert "fill_answer(index=<the text box's index>, answer=3)" in written and "Because." not in written
    assert "LEAVE BLANK" in ba._answer_line(4, {"question": "Convictions?", "options": [], "kind": "fact",
                                                "source": "needs_you", "answer": ""})


class _History:
    def is_successful(self):
        return True

    def final_result(self):
        return "Filled the form."


def _run_with_questions(monkeypatch, answerer, questions, commands=("skip",), fills=None):
    """apply_with_browser with browser-use faked: the fill agent calls answer_questions once, then stops; the
    review is answered with `commands`. Each review-fill agent's task and tools go into `fills`."""
    class FakeAgent:
        def __init__(self, **kwargs):
            self.task, self.tools = kwargs["task"], kwargs["tools"]

        async def run(self, max_steps):
            if self.task.startswith(ba._FILL_TASK):
                fills.append({"task": self.task, "tools": self.tools, "max_steps": max_steps})
                return _History()
            action = self.tools.registry.registry.actions["answer_questions"]
            await action.function(params=ba.AnswerQuestionsParams(questions=questions))
            return _History()

    class FakeSession:
        def __init__(self, **kwargs):
            pass

        async def kill(self):
            pass

    async def nothing(*args):
        return ""

    async def no_empty(session):
        return ["Have you ever been convicted of a criminal offence?", "Postcode"]

    monkeypatch.setattr(ba, "BROWSER_USE_AVAILABLE", True)
    monkeypatch.setattr(ba, "Agent", FakeAgent)
    monkeypatch.setattr(ba, "BrowserSession", FakeSession)
    monkeypatch.setattr(ba, "_browser_profile", lambda: None)
    monkeypatch.setattr(ba, "_make_browser_llm", lambda: None)
    monkeypatch.setattr(ba, "_has_page", lambda session: True)
    monkeypatch.setattr(ba, "_screenshot_b64", nothing)
    monkeypatch.setattr(ba, "_empty_required_fields", no_empty)

    async def run():
        queue: asyncio.Queue = asyncio.Queue()
        for command in commands:
            queue.put_nowait(command)
        return [e async for e in ba.apply_with_browser("https://jobs.example.com/1", {}, "", queue,
                                                       answerer=answerer)]
    return asyncio.run(run())


def test_the_review_lists_what_was_answered_and_leads_with_what_only_you_can_answer(monkeypatch, model):
    model(read={"Do you have the right to work in the UK?": fact("right_to_work_uk", answer="Yes"),
                "Have you ever been convicted of a criminal offence?": fact()})

    async def answerer(questions):
        return await answers.answer_questions(questions, PERSONA, [], JOB)
    events = _run_with_questions(monkeypatch, answerer, [
        ba.FormQuestion(question="Do you have the right to work in the UK?", options=["Yes", "No"]),
        ba.FormQuestion(question="Have you ever been convicted of a criminal offence?", options=["Yes", "No"])])

    review = next(e for e in events if e.get("interactive"))
    assert [(q["question"][:20], q["source"]) for q in review["questions"]] == [
        ("Do you have the righ", "profile"), ("Have you ever been c", "needs_you")]
    assert review["action"].startswith("Form filled, but 1 question only you can answer")
    # The conviction question isn't listed twice; the other empty field still is.
    assert review["notes"] == ("Questions only you can answer (left blank):\n"
                               "- Have you ever been convicted of a criminal offence?\n\n"
                               "Required fields still empty on the form:\n- Postcode\n\nFilled the form.")


def test_without_an_answerer_every_question_is_left_for_you(monkeypatch):
    events = _run_with_questions(monkeypatch, None, [ba.FormQuestion(question="Notice period?")])
    review = next(e for e in events if e.get("interactive"))
    assert review["questions"][0]["source"] == "needs_you"


def test_the_apply_stream_records_the_forms_questions_on_the_application(client, user, monkeypatch):
    async def public(url):
        return None
    monkeypatch.setattr(net_guard, "assert_public_url", public)
    asked = [{"question": "Notice period?", "options": [], "kind": "fact", "source": "profile", "answer": "2 weeks",
              "because": "Your profile: Notice period = 2 weeks", "bank_id": "", "flags": []}]
    seen = {}

    async def fake_apply_with_browser(*args, **kwargs):
        seen["answerer"] = kwargs.get("answerer")
        yield {"action": "Form filled", "screenshot": None, "blocked": True, "reason": "", "done": False,
               "interactive": True, "questions": asked}
        yield {"action": "Cancelled by user", "screenshot": None, "blocked": False, "reason": None, "done": True}
    monkeypatch.setattr(agent, "apply_with_browser", fake_apply_with_browser)

    r = client.post("/apply", data={"job_id": "j", "job_title": "T", "company": "C", "job_description": "Ad",
                                    "job_url": "https://jobs.example.com/1"})
    events = [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: ")]
    assert next(e for e in events if e["type"] == "browser_blocked")["questions"] == asked
    assert callable(seen["answerer"])
    assert tracker.list_applications(user)[0]["questions"] == asked


# ── Answers you give in the review go on the form ─────────────────────────────

def test_review_answers_are_checked_and_capped():
    raw = [{"question": "Convictions?", "answer": " No ", "options": ["Yes", "No", 3]},
           {"question": "", "answer": "x"}, {"question": "Blank?", "answer": "  "}, "nonsense",
           {"question": "Why us?", "answer": "Because.", "kind": "written"}]
    assert ba._review_answers(raw) == [
        {"question": "Convictions?", "answer": "No", "kind": "fact", "options": ["Yes", "No"]},
        {"question": "Why us?", "answer": "Because.", "kind": "written", "options": []}]
    assert ba._review_answers("not a list") == []
    many = [{"question": f"Q{i}", "answer": "a"} for i in range(50)]
    assert len(ba._review_answers(many)) == ba._MAX_REVIEW_ANSWERS


def test_answers_given_in_the_review_are_put_on_the_form_and_the_record_follows(monkeypatch, model):
    model(read={"Do you have the right to work in the UK?": fact("right_to_work_uk", answer="Yes"),
                "Have you ever been convicted of a criminal offence?": fact(),
                "Why do you want to join us?": fact()})

    async def answerer(questions):
        return await answers.answer_questions(questions, PERSONA, [], JOB)
    fills = []
    given = json.dumps({"type": "answers", "answers": [
        {"question": "Have you ever been convicted of a criminal offence?", "answer": "No", "kind": "fact",
         "options": ["Yes", "No"]},
        {"question": "Why do you want to join us?", "answer": "I build booking services.", "kind": "written"}]})
    events = _run_with_questions(monkeypatch, answerer, [
        ba.FormQuestion(question="Do you have the right to work in the UK?", options=["Yes", "No"]),
        ba.FormQuestion(question="Have you ever been convicted of a criminal offence?", options=["Yes", "No"]),
        ba.FormQuestion(question="Why do you want to join us?")], commands=(given, "skip"), fills=fills)

    # One short agent put both answers in, told exactly what to choose and to paste the written one.
    assert len(fills) == 1 and fills[0]["max_steps"] == 8
    task = fills[0]["task"]
    assert '1. "Have you ever been convicted of a criminal offence?": choose "No"' in task
    assert "fill_answer(index=<the text box's index>, answer=2)" in task and "do NOT submit" in task
    assert "fill_answer" in fills[0]["tools"].registry.registry.actions

    reviews = [e for e in events if e.get("interactive")]
    assert len(reviews) == 2
    after = reviews[1]
    assert after["action"].startswith("Filled in your 2 answers")
    by_question = {q["question"]: q for q in after["questions"]}
    convictions = by_question["Have you ever been convicted of a criminal offence?"]
    assert (convictions["source"], convictions["answer"]) == ("saved", "No")
    assert by_question["Why do you want to join us?"]["kind"] == "written"
    assert by_question["Do you have the right to work in the UK?"]["source"] == "profile"   # untouched
    # Nothing is left for you, so the notes no longer lead with it, and the first pass's summary (which still
    # listed these as needing you) gives way to what this pass did.
    assert not after["notes"].startswith("Questions only you can answer")
    assert after["notes"].endswith("From your review: Filled the form.")
    assert reviews[0]["notes"].endswith("Filled the form.") and "From your review" not in reviews[0]["notes"]


def test_a_fill_that_fails_says_so_and_the_review_carries_on(monkeypatch):
    async def failing(*args, **kwargs):
        return False, "Couldn't find the convictions question"
    monkeypatch.setattr(ba, "_fill_with_agent", failing)
    given = json.dumps({"type": "answers", "answers": [{"question": "Notice period?", "answer": "2 weeks"}]})
    events = _run_with_questions(monkeypatch, None, [ba.FormQuestion(question="Notice period?")],
                                 commands=(given, json.dumps({"type": "answers", "answers": []}), "skip"))
    reviews = [e for e in events if e.get("interactive")]
    assert reviews[1]["action"].startswith("Couldn't put every answer on the form: Couldn't find the convictions")
    assert reviews[2]["action"] == "There were no answers to fill in"
    assert events[-1]["action"] == "Cancelled by user"


def test_the_apply_stream_stores_the_questions_again_after_a_fill(client, user, monkeypatch):
    async def public(url):
        return None
    monkeypatch.setattr(net_guard, "assert_public_url", public)
    before = [{"question": "Notice period?", "options": [], "kind": "fact", "source": "needs_you", "answer": "",
               "because": "", "bank_id": "", "flags": []}]
    after = [{**before[0], "source": "saved", "answer": "2 weeks", "because": "Your answer in this review"}]

    async def fake_apply_with_browser(*args, **kwargs):
        yield {"action": "Form filled", "screenshot": None, "blocked": True, "reason": "", "done": False,
               "interactive": True, "questions": before}
        yield {"action": "Filled in your 1 answer", "screenshot": None, "blocked": True, "reason": "", "done": False,
               "interactive": True, "questions": after}
        yield {"action": "Cancelled by user", "screenshot": None, "blocked": False, "reason": None, "done": True}
    monkeypatch.setattr(agent, "apply_with_browser", fake_apply_with_browser)

    client.post("/apply", data={"job_id": "j", "job_title": "T", "company": "C", "job_url": "https://jobs.example.com/1"})
    assert tracker.list_applications(user)[0]["questions"] == after


def test_pick_option_takes_the_option_that_covers_the_value_and_refuses_lookalikes():
    ethnicity = ["Australian Aboriginal", "Black (including African American, African, Carribean, Black-British, etc.)",
                 "White / Caucasian", "Prefer not to say"]
    assert answers.pick_option("Black African", ethnicity) == ethnicity[1]
    uni = "The University of the West of England, Bristol"
    assert answers.pick_option(uni, ["City of Bristol College", "University of Bristol", "Bristol, UWE"]) == "Bristol, UWE"
    assert answers.pick_option(uni, ["University of Bristol", "Arizona State University - West"]) is None
    cities = ["Little Bristol, England, United Kingdom", "Bristol, England, United Kingdom"]
    assert answers.pick_option("Bristol, United Kingdom", cities) == "Bristol, England, United Kingdom"
    assert answers.pick_option("Bristol", cities + ["Bristol, Connecticut, United States"]) is None
    # As Greenhouse's city search lists Croydon: the same line twice is one option.
    towns = ["Croydon, England, United Kingdom", "South Croydon, England, United Kingdom",
             "Croydon, Pennsylvania, United States", "Croydon, England, United Kingdom"]
    assert answers.pick_option("Croydon, United Kingdom", towns) == "Croydon, England, United Kingdom"
    assert answers.pick_option("Croydon", towns) is None      # still two places
    assert answers.pick_option("White", ["White - British", "White - Irish"]) is None
    assert answers.pick_option("Online job search", ["Indeed", "LinkedIn", "Other"]) is None


# ── Unattended: what autopilot settles without the user ───────────────────────────────────────

def alone(questions, rules=None, bank=(), job=JOB):
    return asyncio.run(answers.answer_questions(questions, PERSONA, list(bank), job, unattended=rules or {}))


NOTICE_Q = "When could you start, counting your notice?"
PROUDEST = "What has been your favourite project or proudest accomplishment?"
HARDEST = "What is the hardest technical challenge you've faced?"


def written(question, answer, company=""):
    return {"id": "w", "question": question, "question_key": answers.question_key(question), "answer": answer, "kind": "written",
            "company": company}


def test_a_missed_reading_is_read_again_and_stands_only_when_two_agree(model):
    ask_q = "Which university did you go to?"
    degree = next(f for f in answers.profile_facts(PERSONA) if f.id.startswith("education"))
    name = next(p for p in answers._parts(degree.value) if "niversity" in p or "ollege" in p).strip()
    found, missed = {ask_q: fact(degree.id, answer=name)}, {ask_q: fact()}
    question = [{"question": ask_q, "options": [name, "Elsewhere"]}]
    model(read=missed, later=[found, found])
    assert alone(question)[0]["answer"] == name
    model(read=missed, later=[found, missed])
    assert alone(question)[0]["source"] == "needs_you"
    fake = model(read=missed, later=[found, found])
    assert ask(question)[0]["source"] == "needs_you"         # with the user there, one reading: they're asked
    assert len(fake.seen) == 1


def test_a_rule_settles_its_question_without_the_model_and_never_an_answered_one(model):
    contact = {"question": "Can Harbourline contact you about future job opportunities?", "options": ["Yes", "No"]}
    fake = model(read={})
    got = alone([contact], {"future_contact": "no"})[0]
    assert (got["source"], got["answer"], fake.seen) == ("saved", "No", [])
    saved = {**written(contact["question"], "Yes"), "kind": "fact"}
    assert alone([contact], {"future_contact": "no"}, bank=[saved])[0]["answer"] == "Yes"
    model(read={contact["question"]: fact()})
    assert ask([contact])[0]["source"] == "needs_you"        # the reviewed flow has no rules


def test_an_equality_rule_only_fills_in_for_a_missing_answer(model):
    gender = {"question": "What is your gender?", "options": ["Woman", "Man", "Prefer not to say"]}
    religion = {"question": "What is your religion?", "options": ["Any", "Prefer not to say"]}
    model(read={gender["question"]: fact("gender"), religion["question"]: fact()})
    got = alone([gender, religion], {"equality": "prefer_not"})
    assert [g["answer"] for g in got] == ["Woman", "Prefer not to say"]


def test_an_optional_catch_all_is_left_blank_and_not_drafted(model):
    fake = model(read={}, drafts=["Something nobody asked for."])
    got = alone(["Additional information"])[0]
    assert got["leave_blank"] and not got["answer"] and fake.seen == []
    model(read={"Additional information": WRITTEN}, drafts=["A draft."])
    assert ask(["Additional information"])[0]["source"] == "drafted"
    model(read={"Additional information": WRITTEN}, drafts=["A draft."])
    assert alone([{"question": "Additional information", "required": True}])[0]["source"] == "drafted"


def test_an_approved_answer_goes_word_for_word_to_the_same_question_in_other_words(model):
    bank = [written(PROUDEST, "I built a ferry tracker with Python.")]
    new = "Tell us about the project you're most proud of."
    match = [{"n": 1, "id": "w1"}]
    model(read={new: WRITTEN}, matches=[match, match])
    got = alone([new], bank=bank)[0]
    assert (got["source"], got["answer"], got["bank_id"]) == ("saved", bank[0]["answer"], "w")
    assert "word for word" in got["because"]


@pytest.mark.parametrize("new, entry, matches", [
    (HARDEST, written(PROUDEST, "A tracker."), [[{"n": 1, "id": "w1"}], [{"n": 1, "id": ""}]]),        # readings disagree
    (HARDEST, written(PROUDEST, "A tracker."), [[{"n": 1, "id": "w9"}]] * 2),                          # no such answer
    ("Your proudest project, in 10 words?", written(PROUDEST, "I built a ferry tracker that ten thousand people use every single day."), [[{"n": 1, "id": "w1"}]] * 2),
    ("Your proudest project, with a link?", written(PROUDEST, "A tracker."), [[{"n": 1, "id": "w1"}]] * 2),
    ("Why do you want to join us?", written(PROUDEST, "A tracker."), [[{"n": 1, "id": "w1"}]] * 2),    # about the employer
    ("Your proudest work, Harbourline aside?", written(PROUDEST, "A tracker."), [[{"n": 1, "id": "w1"}]] * 2),
    (HARDEST, written(PROUDEST, "A tracker.", "Acme"), [[{"n": 1, "id": "w1"}]] * 2),                  # another employer's
])
def test_anything_less_than_the_same_question_is_drafted_for_the_user_to_read(model, new, entry, matches):
    model(read={new: WRITTEN}, drafts=["A fresh draft."], matches=matches)
    assert alone([new], bank=[entry])[0]["source"] == "drafted"


VISA_TYPE = {"question": "Please select your current visa type", "options": ["Graduate", "Skilled Worker", "Other"], "required": False}
IF_OTHER = {"question": "If other, please share any additional context", "required": False}      # Blenheim Chalcot's


@pytest.mark.parametrize("before, follow_up, source, blank", [
    ("Graduate", IF_OTHER, "needs_you", True),                        # ruled out: nothing is written for it
    ("Other", IF_OTHER, "drafted", None),                             # it applies
    (None, IF_OTHER, "drafted", None),                                # unsure: nothing asked before it
    ("Graduate", {**IF_OTHER, "required": True}, "drafted", None),    # the form wants it anyway: theirs to read
])
def test_a_follow_up_that_doesnt_apply_is_never_drafted(model, before, follow_up, source, blank):
    fake = model(read={IF_OTHER["question"]: WRITTEN}, drafts=["Unread text."])
    bank = [{**written(VISA_TYPE["question"], before or ""), "kind": "fact"}]
    got = alone(([VISA_TYPE] if before else []) + [follow_up], bank=bank)[-1]
    assert (got["source"], got.get("leave_blank")) == (source, blank)
    assert ("write_answer" in [label for label, _ in fake.seen]) is (source == "drafted")


STUDYING = {"question": "Are you currently in full-time education?", "options": ["Yes", "No"], "required": True}     # ElevenLabs'


@pytest.mark.parametrize("change, source, answer", [
    ({"end_date": "06/2025"}, "profile", "No"),
    ({"end_date": "Present", "is_currently_enrolled": True}, "needs_you", ""),       # doesn't say full-time
    ({"end_date": ""}, "needs_you", ""),                                             # doesn't say it's over
])
def test_someone_who_has_finished_isnt_in_education(model, change, source, answer):
    fake = model(read={STUDYING["question"]: fact()})
    persona = {**PERSONA, "education": [{"institution": "Northfield University", "degree": "BSc", **change}]}
    got = asyncio.run(answers.answer_questions([STUDYING], persona, [], JOB, unattended={}))[0]
    assert (got["source"], got["answer"]) == (source, answer)
    assert bool(got.get("checked")) is (source == "profile")
    assert (fake.seen == []) is (source == "profile")                                # settled without the model


LEGAL = {"question": "Legal Name (if different than above)", "required": False}       # Cloudflare's
SELECTED = {"question": 'If you selected "Other" please specify', "required": False}  # ION's, after a plain field


@pytest.mark.parametrize("question, spare", [
    (LEGAL, True), (SELECTED, True), ({**SELECTED, "question": "If not listed, please give its name"}, True),
    ({**LEGAL, "required": True}, False), ({**SELECTED, "required": True}, False),
    ({"question": LEGAL["question"]}, False),                                         # not known to be optional
    ({**LEGAL, "answer": "Alex Doe"}, False), ({**LEGAL, "suggestion": "Alex Doe"}, False),
    ({"question": "Legal Name", "required": False}, False),
    ({"question": "What would you do differently (if different from today)?", "required": True}, False),
])
def test_an_optional_field_for_a_case_nothing_says_is_theirs_is_spare(question, spare):
    assert answers.spare([question], 0) is spare


def test_after_a_question_it_follows_it_goes_by_its_answer():
    before = {"question": "Degree type", "answer": "Other"}
    assert not answers.spare([before, SELECTED], 1) and answers.follow_up_applies([before, SELECTED], 1)
    assert not answers.follow_up_applies([{**before, "answer": "BSc"}, SELECTED], 1)
    yes = {"question": "If you have answered yes, please provide their full names:", "required": False}      # Starling's
    assert not answers.follow_up_applies([{"question": "Any to declare?", "answer": "No"}, yes], 1)
    assert answers.follow_up_applies([{"question": "Any to declare?", "answer": "Yes"}, yes], 1)
    assert answers.follow_up_applies([{"question": "Any to declare?", "answer": ""}, yes], 1)


def test_a_spare_field_is_left_blank(model):
    model(read={LEGAL["question"]: fact()})
    got = asyncio.run(answers.answer_questions([LEGAL], PERSONA, [], JOB, unattended={}))[0]
    assert got["leave_blank"] and not got["answer"] and got["because"].startswith("Optional")


def test_a_spare_field_they_have_an_answer_to_keeps_it(model):
    model()
    bank = [{"id": "b", "question": LEGAL["question"], "question_key": answers.question_key(LEGAL["question"]),
             "answer": "Alex Doe", "kind": "fact", "company": ""}]
    got = asyncio.run(answers.answer_questions([LEGAL], PERSONA, bank, JOB, unattended={}))[0]
    assert (got["source"], got["answer"]) == ("saved", "Alex Doe")


def test_a_stored_spare_field_is_shown_as_left_blank():
    stored = {**LEGAL, "options": [], "kind": "fact", "source": "needs_you", "answer": "", "because": ""}
    assert answers.presentable([stored])[0]["leave_blank"]


# ── Written answers: the whole question, one plan for the form, an answer for each job ─────────────

def wrote(fake, label="write_answer"):
    return [text for seen, text in fake.seen if seen == label]


def planned(evidence="", angle="", asks=(), ask_candidate=False, missing=""):
    return {"evidence": evidence, "angle": angle, "asks": list(asks), "ask_candidate": ask_candidate, "missing": missing}


ABOUT = {"question": "Tell us about yourself", "details": "Say why you want to join Harbourline, in 3-4 sentences."}


def test_the_text_a_form_shows_with_a_question_reaches_the_writer_and_the_check(model):
    fake = model(read={ABOUT["question"]: WRITTEN}, drafts=["I build services. They are tested."])
    assert ask([ABOUT])[0]["source"] == "drafted"
    for label in ("plan_answers", "write_answer", "check_claims"):
        assert wrote(fake, label) and all(ABOUT["details"] in text for text in wrote(fake, label))
    assert "at most 4 sentences" in wrote(fake)[0]


def test_an_answer_longer_than_the_sentences_asked_for_is_revised_then_cut(model):
    five = "One is here. Two is here. Three is here. Four is here. Five is here."
    fake = model(read={ABOUT["question"]: WRITTEN}, drafts=[five], revisions=[five])
    got = ask([ABOUT])[0]
    assert "it isn't the length the question asks for" in wrote(fake, "revise_answer")[0]
    assert got["answer"].endswith("Four is here.") and got["flags"] == []


@pytest.mark.parametrize("asked, words, chars, rule", [
    ({"question": "Why us?"}, None, None, "80-150 words"),
    ({"question": "Briefly, why us?"}, None, None, "50-90 words"),
    ({"question": "Why us?", "details": "Up to 200 words"}, 200, None, "at most 200 words"),
    ({"question": "Why us?", "details": "At least 100 words"}, None, None, "80-150 words"),
    ({"question": "Why us?", "details": "Maximum 500 characters"}, None, 500, "at most 500 characters"),
])
def test_length_limits_are_read_from_the_whole_question(asked, words, chars, rule):
    assert answers._limits(asked) == (words, chars)
    text = answers.in_full(asked)
    assert answers._length_rule(words, chars, answers.standing.sentence_limit(text), bool(answers._BRIEF.search(text))).startswith(rule)


def test_form_answers_are_written_in_the_letters_voice(model):
    fake = model(read={"Why us?": WRITTEN}, drafts=["I'd like to build the booking service."])
    ask([{"question": "Why us?"}])
    assert agent.VOICE in wrote(fake)[0]


def test_a_forms_answers_are_planned_together_and_told_what_the_others_tell(model):
    name = PERSONA["projects"][0]["name"]
    first, second = "What are you proud of?", "What was hard?"
    fake = model(read={first: WRITTEN, second: WRITTEN}, drafts=["First answer.", "Second answer."],
                 plan=[planned(name, "the first release", ["a thing", "why"]), planned("A Project Nobody Built", "lies")])
    assert [r["source"] for r in ask([first, second])] == ["drafted", "drafted"]
    assert len(wrote(fake, "plan_answers")) == 1
    one, two = wrote(fake)
    if f"QUESTION: {first}" not in one:
        one, two = two, one
    assert f"- tell: {name} (the first release)" in one and "- cover: a thing; why" in one
    assert f"{first}: tells {name} (the first release)" in two
    assert "A Project Nobody Built" not in one + two        # not in the candidate's data


def test_what_only_the_candidate_can_say_is_asked_not_drafted(model):
    hobby, work = "What do you know a lot about outside technology?", "What have you built?"
    fake = model(read={hobby: WRITTEN, work: WRITTEN}, drafts=["I built a tracker."],
                 plan=[planned(ask_candidate=True, missing="Say what you know a lot about outside work."), planned()])
    left, drafted = ask([hobby, work])
    assert (left["source"], left["answer"], left["because"]) == ("needs_you", "", "Say what you know a lot about outside work.")
    assert drafted["answer"] == "I built a tracker." and len(wrote(fake)) == 1


def test_a_form_that_couldnt_be_planned_is_still_drafted(model):
    model(read={"Why us?": WRITTEN}, drafts=["Because of the ferries."])
    assert ask([{"question": "Why us?"}])[0]["answer"] == "Because of the ferries."


@pytest.mark.parametrize("question, answer, kinds", [
    ("Why us?", "It took 3 days, 40 tests, 5 people, 12 calls and 9 forms.", {"figures"}),
    ("What results did it get?", "It took 3 days, 40 tests, 5 people, 12 calls and 9 forms.", set()),
    ("Why us?", "I haven't used Go.", {"gap"}), ("Have you used Go?", "I haven't used Go.", set()),
    ("Why us?", "The hardest part was time.", {"stock"}), ("What was your hardest project?", "The hardest part was time.", set()),
])
def test_the_letters_style_checks_apply_unless_the_question_asks_for_it(question, answer, kinds):
    found = answers._findings(answer, PERSONA, JOB, answer, {"question": question})
    assert {f["kind"] for f in found} & {"figures", "gap", "stock"} == kinds


def test_two_jobs_at_one_employer_keep_their_own_answers(user):
    proud = "What are you proudest of at Harbourline or before?"
    back = answers.save(user, proud, "The API.", "written", "Harbourline", job_id="j1", job_title="Back End")
    front = answers.save(user, proud, "The screens.", "written", "Harbourline", job_id="j2", job_title="Front End")
    assert back["id"] != front["id"] and back["job_title"] == "Back End"
    assert answers.save(user, proud, "The API, live.", "written", "Harbourline", job_id="j1")["id"] == back["id"]
    bank = tracker.list_answers(user)

    def match(job_id, company="Harbourline"):
        return (answers._saved_match({"question": proud}, bank, company, job_id) or {}).get("answer")
    assert match("j1") == "The API, live." and match("j2") == "The screens."
    assert match("j3") in ("The API, live.", "The screens.") and match("j3", "Acme") is None


def test_an_answer_about_one_job_isnt_reused_for_another(user):
    answers.save(user, "Why this role?", "The ferries.", "written", "Harbourline", job_id="j1")
    answers.save(user, "Do you drive?", "Yes", "fact", "Harbourline", job_id="j1")
    bank = tracker.list_answers(user)
    assert answers._saved_match({"question": "Why this role?"}, bank, "Harbourline", "j1")["answer"] == "The ferries."
    assert answers._saved_match({"question": "Why this role?"}, bank, "Harbourline", "j2") is None
    assert answers._saved_match({"question": "Do you drive?"}, bank, "Acme", "j2")["job_id"] == ""     # a fact is about them


def test_a_question_read_longer_the_next_time_still_finds_that_jobs_answer(user):
    short = "Give an example of something you built that shows at least one of these four competencies"
    answers.save(user, short, "The evaluation suite.", "written", "Harbourline", job_id="j1")
    bank, longer = tracker.list_answers(user), {"question": short + " (i) security (ii) data science"}
    assert answers._saved_match(longer, bank, "Harbourline", "j1")["answer"] == "The evaluation suite."
    assert answers._saved_match(longer, bank, "Harbourline", "j2") is None


def test_the_api_keeps_the_job_an_answer_was_approved_for(client):
    body = {"question": "Why us?", "answer": "Ferries.", "kind": "written", "company": "Harbourline", "job_id": "j1", "job_title": "Back End"}
    saved = client.post("/answers", json=body).json()
    assert (saved["job_id"], saved["job_title"]) == ("j1", "Back End")


def test_a_draft_the_model_turned_away_is_tried_again(model, monkeypatch):
    fake = model(read={"Why us?": WRITTEN}, drafts=["Because of the ferries."])
    turned_away = []

    async def busy(system, user, max_tokens=2048, label=""):
        if label == "write_answer" and not turned_away:
            turned_away.append(label)
            raise RuntimeError("429")
        return await fake(system, user, max_tokens, label)
    monkeypatch.setattr(agent, "_llm_json", busy)
    monkeypatch.setattr(answers, "_DRAFT_PAUSES_S", (0,))
    assert ask([{"question": "Why us?"}])[0]["answer"] == "Because of the ferries." and turned_away


APART = {"question": "Tell us about yourself", "details": "Tell us why you want to join Harbourline, and what you'd bring."}
RUN_ON = {**APART, "question": f"{APART['question']} {APART['details']}"}


@pytest.mark.parametrize("approved, read", [(APART, RUN_ON), (RUN_ON, APART)])
def test_an_approved_answer_is_found_when_the_form_runs_the_text_beside_a_question_on_to_it(user, approved, read):
    answers.save(user, approved["question"], "I like ferries, and Harbourline runs them.", "written", "Harbourline Ltd", job_id="j1")
    bank = tracker.list_answers(user)
    assert answers._saved_match(read, bank, "Harbourline Ltd", "j1")["answer"].startswith("I like ferries")
    assert answers._saved_match(read, bank, "Acme", "j9") is None
    other = {"question": "Tell us about yourself", "details": "In one line."}
    assert answers._label_alone(other) == "" and answers._label_alone({"question": "Tell us about yourself"}) == ""


def test_the_wording_the_form_used_this_time_comes_first(user):
    answers.save(user, RUN_ON["question"], "Harbourline, in full.", "written", "Harbourline", job_id="j1")
    answers.save(user, APART["question"], "Harbourline, in short.", "written", "Harbourline", job_id="j1")
    bank = tracker.list_answers(user)
    assert answers._saved_match(RUN_ON, bank, "Harbourline", "j1")["answer"] == "Harbourline, in full."
    assert answers._saved_match(APART, bank, "Harbourline", "j1")["answer"] == "Harbourline, in short."


def test_text_run_on_to_a_question_is_not_shown_twice():
    assert answers.in_full(RUN_ON) == RUN_ON["question"] == answers.in_full(APART)


@pytest.mark.parametrize("company, text, named", [
    ("Harbourline Ltd", "I'd like to join Harbourline.", True),
    ("Harbourline Ltd", "why harbourline?", True),
    ("Harbourline Technology Limited", "Harbourline's ferries", True),
    ("Mistral AI", "Why Mistral?", True),
    ("Aircall.io, Inc.", "I use Aircall at work.", True),
    ("TENEX.AI", "TENEX is hiring", True),
    ("The Voleon Group", "Voleon trades", True),
    ("Scale AI", "I like Scale.", True),
    ("Scale AI", "I want to work at scale.", False),
    ("Man Group", "a one-man project", False),
    ("Harbourline Ltd", "Harbourlines and harbour lines", False),
    ("DV Trading", "I like trading.", False),
    ("Ltd", "Acme Ltd", True),
    ("", "Anything", False),
])
def test_an_employer_is_named_by_the_name_people_use(company, text, named):
    assert answers.names_employer(company, text) is named


def test_an_answer_naming_the_employer_without_its_ltd_stays_with_that_employer(user):
    saved = answers.save(user, "Tell us about yourself", "I want to work on Harbourline's ferries.", "written", "Harbourline Ltd")
    assert saved["company"] == "Harbourline Ltd"
    assert answers._saved_match({"question": "Tell us about yourself"}, tracker.list_answers(user), "Acme") is None
    assert answers.without_company("Can Harbourline contact you?", "Harbourline Ltd") == "Can this company contact you?"
    with pytest.raises(ValueError):
        answers.save(user, "How did you hear of us?", "Harbourline's site", "fact", "Harbourline Ltd", every_employer=True)


# ── Sponsorship now, and later ────────────────────────────────────────────────────────────────

ON_A_VISA = {**PERSONA, "core_info": {**PERSONA["core_info"], "require_sponsorship": True, "require_sponsorship_now": False,
                                      "visa_expiry": "11/2027", "nationality": ""}}
NOT_SAID = {**ON_A_VISA, "core_info": {**ON_A_VISA["core_info"], "require_sponsorship_now": None}}


@pytest.mark.parametrize("question, when", [
    ("Will you now or in the future require sponsorship for employment visa status (e.g., H-1B, etc.)?", "later"),
    ("Do you or will you require sponsorship to work in the UK?", "later"),
    ("Do you require visa sponsorship either now, or at any point in the future, to work in the UK?", "later"),
    ("Would you require a visa sponsorship or visa transfer for this opportunity?", "later"),
    ("Will you require visa sponsorship?", "later"),
    ("Do you currently require sponsorship to work in the UK?", "now"),
    ("Do you require visa sponsorship to work at Affirm in the UK?", "unsaid"),
    ("Do you require UK Visa Sponsorship?", "unsaid"),
    ("Do you need sponsorship? We help build the future of money.", "unsaid"),
    ("Do you have the right to work in the UK?", ""),
])
def test_when_a_question_asks_about_sponsorship(question, when):
    from app import verify
    assert verify.sponsorship_when(question) == when


def _visa(question, persona=ON_A_VISA, read=None, bank=(), location="London, UK"):
    """The answer with nobody watching: from the profile, else from what a model that reads `read` says."""
    async def llm(system, user, max_tokens=0, label=""):
        if label == "read_questions":
            return {"answers": [{"n": 1, **(read or fact())}]}
        count = len(re.findall(r"^\d+\. QUESTION:", user, re.M))
        return {"items": [{"n": n, "verdict": "ok", "why": ""} for n in range(1, count + 1)]}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(agent, "_llm_json", llm)
        got, = asyncio.run(answers.answer_questions([{"question": question, "options": ["Yes", "No"]}], persona, list(bank),
                                                    {**JOB, "location": location}, unattended={}))
    return got


@pytest.mark.parametrize("question, answer", [
    ("Will you now or in the future require sponsorship to work in the UK?", "Yes"),
    ("Do you currently require sponsorship to work in the UK?", "No"),
])
def test_each_need_answers_the_question_about_its_own_time(question, answer):
    assert _visa(question)["answer"] == answer


@pytest.mark.parametrize("cited, said", [("require_sponsorship", "Yes"), ("require_sponsorship_now", "No")])
def test_a_question_that_doesnt_say_when_is_theirs_until_theyve_answered_one(cited, said):
    question = "Do you require visa sponsorship to work at Affirm in the UK?"
    got = _visa(question, read=fact(cited, answer=said))
    assert (got["source"], got["answer"]) == ("needs_you", "") and "without saying when" in got["because"]
    saved = answers_entry("Do you require visa sponsorship to work in the UK?", "No")
    assert _visa(question, read=fact("saved_1", answer="No"), bank=[saved])["answer"] == "No"
    # A saved answer about now doesn't settle it, and someone whose answers agree isn't asked.
    now = answers_entry("Do you currently require sponsorship to work in the UK?", "No")
    assert _visa(question, read=fact("saved_1", answer="No"), bank=[now])["answer"] == ""
    assert _visa(question, persona=PERSONA)["answer"] == "No"


def test_small_print_offering_sponsorship_isnt_a_question_about_needing_it():
    by_id = {f.id: f for f in answers.profile_facts(ON_A_VISA)}
    asked = {"question": "Do you have the right to work in the UK after graduation?", "details": "We are able to offer visa sponsorship."}
    assert answers.sponsorship_theirs(asked, by_id) == ""
    asked = {"question": "Sponsorship", "details": "Do you require sponsorship to work in the UK?"}
    assert "without saying when" in answers.sponsorship_theirs(asked, by_id, (), "London, UK")


def test_a_need_now_the_profile_doesnt_say_is_asked_for_and_their_saved_answer_stands():
    question = "Do you currently require sponsorship to work in the UK?"
    got = _visa(question, NOT_SAID, fact("require_sponsorship", answer="Yes"))
    assert got["answer"] == "" and "whether you need sponsorship now" in got["because"]
    assert _visa(question, NOT_SAID, bank=[answers_entry(question, "No")])["answer"] == "No"


def test_never_needing_sponsorship_settles_an_older_answer_about_now():
    changed = {**ON_A_VISA, "core_info": {**ON_A_VISA["core_info"], "require_sponsorship": False, "require_sponsorship_now": True}}
    for question in ("Do you currently require sponsorship to work in the UK?", "Do you require visa sponsorship to work in the UK?"):
        assert _visa(question, changed)["answer"] == "No"


def test_a_visa_that_ends_is_no_lasting_right_to_work():
    for question in ("Do you have the right to work in the UK for the next 5 years?",
                     "Do you have the right to work in the UK indefinitely?"):
        assert _visa(question, read=fact("right_to_work_uk", answer="Yes"))["answer"] == ""
    assert _visa("Do you have the right to work in the UK?")["answer"] == "Yes"


def test_the_whole_advert_reaches_the_planner_the_writer_and_the_check(model):
    end = "Our team looks after the harbour bridge sensors."
    fake = model(read={"Why this role?": {"kind": "written", "fact_ids": [], "answer": ""}}, drafts=["I'd like to work on sensors."],
                 plan=[{"asks": ["why"], "evidence": "", "angle": "", "ask_candidate": False, "missing": ""}])
    ask(["Why this role?"], job={**JOB, "description": "Python services. " * 420 + end})
    assert {label for label, text in fake.seen if end in text} >= {"plan_answers", "write_answer", "check_claims"}
