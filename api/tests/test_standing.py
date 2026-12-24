"""Standing rules: what autopilot settles without asking, and everything close to it that it must not."""
import pytest

from app import standing

YES_NO = ["Yes", "No"]
ALL = {"future_contact": "yes", "ai_notes": "yes", "equality": "prefer_not"}


def q(text, options=(), **extra):
    return {"question": text, "options": list(options), **extra}


@pytest.mark.parametrize("question", [
    q("Palantir Technologies has my consent to contact me about future job opportunities.", YES_NO),
    q("Do you agree to allow Abound to contact you about job opportunities for up to 2 years?", ["I agree"]),
    q("Yes, Bloom & Wild Group can contact me about future job opportunities for up to 1 year", ["Yes"]),
    q("Do you agree to let Acme contact you about other jobs?", YES_NO),
])
def test_a_plain_consent_to_hear_about_other_jobs_takes_the_rule(question):
    answer, why = standing.settle(question, ALL)
    assert answer in question["options"] and not answer.startswith("No") and "contact about future jobs" in why
    assert standing.settle(question, {}) is None                                    # unset: theirs to answer
    assert standing.settle(question, {"future_contact": "no"})[0] in ("No", "")     # a lone box is left unticked


@pytest.mark.parametrize("question", [
    q("May we contact you about future roles and send you marketing emails?", YES_NO),
    q("Can we contact you about job opportunities and share your details with our partners?", YES_NO),
    q("I agree to the privacy policy and to be contacted about future job opportunities", ["I agree"]),
    q("May we keep your details and contact you about future roles?", YES_NO),
    q("Please do not contact me about future job opportunities", ["I agree"]),
    q("May we contact your current employer about this role or other positions?", YES_NO),
    q("How did you hear about our job opportunities?", ["LinkedIn", "Other"]),
    q("Which future roles should we contact you about?", YES_NO),
    q("Can we contact you about future job opportunities?", ["Maybe", "Later", "Never mind"]),
    q("Can we contact you about future job opportunities?"),
    q("Can we contact you about future job opportunities?", YES_NO, details="We may also share your data with third parties."),
])
def test_a_consent_to_more_than_that_is_still_asked(question):
    assert standing.settle(question, ALL) is None


def test_a_lone_box_the_form_requires_isnt_left_unticked():
    box = q("Do you agree to let us contact you about job opportunities?", ["I agree"], required=True)
    assert standing.settle(box, {"future_contact": "no"}) is None
    assert standing.settle(box, {"future_contact": "yes"})[0] == "I agree"


def test_ai_notes_are_the_rules_but_recording_or_training_isnt():
    palantir = q("As part of our interview process, we may use AI notetakers to transcribe conversations for accuracy and "
                 "efficiency. Please see our candidate privacy policy.", ["Yes, I consent", "No, I do not consent"])
    assert standing.settle(palantir, ALL)[0] == "Yes, I consent"
    assert standing.settle(palantir, {"ai_notes": "no"})[0] == "No, I do not consent"
    for text in ("We use BrightHire to record and transcribe interviews. Do you consent?",
                 "May an AI notetaker transcribe your interview, and may we use it for training?",
                 "May an AI transcribe and assess your interview?",
                 "AI Policy for Application: did you use AI note taking in your application?"):
        assert standing.settle(q(text, YES_NO), ALL) is None


@pytest.mark.parametrize("text, options, answer", [
    ("What gender do you identify as?", ["Female", "Male", "Prefer not to say"], "Prefer not to say"),
    ("Please identify your race", ["Asian", "White", "Decline To Self Identify"], "Decline To Self Identify"),
    ("Do you have a disability or long-term condition?", ["Yes", "No", "I don't wish to answer"], "I don't wish to answer"),
    ("Which age group do you belong to?", ["18-24", "25-34", "Prefer not to say"], "Prefer not to say"),
    ("What is your age range?", ["18-21", "22-29"], ""),                           # Theodo's: none offered, not required
])
def test_equality_questions_take_prefer_not_to_say(text, options, answer):
    assert standing.settle_equality(q(text, options), ALL)[0] == answer
    assert standing.settle_equality(q(text, options), {}) is None


@pytest.mark.parametrize("question", [
    q("What was the occupation of your main household earner when you were aged 14?", ["1. Professional", "Prefer not to say"]),
    q("Did you receive free school meals?", ["Yes", "No", "Prefer not to say"]),
    q("What gender were your parents' occupations dominated by?", ["Male", "Prefer not to say"]),
    q("Do you have a disability we need to make adjustments for?", ["Yes", "No", "Prefer not to say"]),
    q("What is your age range?", ["18-21", "22-29"], required=True),
    q("Are you at least 18?", ["Yes", "No", "Prefer not to say"]),
    q("What is your gender?"),
])
def test_background_support_and_required_questions_stay_the_users(question):
    assert standing.settle_equality(question, ALL) is None


@pytest.mark.parametrize("text, blank", [
    ("Additional information", True), ("Additional Information✱", True), ("Provide any further context on preference.", True),
    ("Please provide additional detail if appropriate.", True), ("Is there anything else you'd like us to know?", True),
    ("Please feel free to use this space if there is anything else you'd like to note.", True),
    ("Please provide further details of your visa / permit", False),
    ("Is there any additional information on your visa status or requirements that you wish to share?", False),
    ("Additional languages", False), ("Why do you want to join us?", False), ("Other salary components", False),
])
def test_only_boxes_that_ask_nothing_in_particular_are_left_blank(text, blank):
    assert standing.catch_all(q(text)) is blank
    assert not standing.catch_all(q(text, required=True)) and not standing.catch_all(q(text, YES_NO))


@pytest.mark.parametrize("text, own", [
    ("What is the hardest technical challenge you've faced?", True),
    ("Tell us one thing that's not on your resume that you're proud of.", True),
    ("What has been your favorite project or proudest accomplishment? Why?", True),
    ("Why Anthropic?", True),            # the employer's name is checked beside this (answers.mentions)
    ("Why do you want to join us?", False), ("What interests you about this role?", False),
    ("What would you bring to our team?", False), ("Why are you applying?", False),
])
def test_which_written_questions_are_only_about_the_candidate(text, own):
    assert standing.about_candidate(text) is own


def test_an_approved_answer_that_speaks_to_an_employer_isnt_reusable():
    entry = {"kind": "written", "company": "", "question": "Your proudest project?", "answer": "I built a ferry tracker."}
    assert standing.reusable(entry)
    assert not standing.reusable({**entry, "company": "Acme"})
    assert not standing.reusable({**entry, "kind": "fact"})
    assert not standing.reusable({**entry, "answer": "I built a tracker, which is why this role suits me."})
    assert not standing.reusable({**entry, "answer": "Your platform reminds me of it."})
    assert not standing.reusable({**entry, "question": "Why us?"})


def test_an_answer_keeps_to_the_sentences_and_link_asked_for():
    two = "I built a tracker. It is live."
    assert standing.fits_as_asked("In a couple of sentences, what have you built?", two)
    assert not standing.fits_as_asked("In one sentence, what have you built?", two)
    assert not standing.fits_as_asked("What have you built? Include a link.", two)
    assert standing.fits_as_asked("What have you built? Include a link.", two + " https://example.com")


@pytest.mark.parametrize("text, most", [
    ("In 1-2 sentences, what have you built?", 2), ("Please share 3-4 sentences on why", 4), ("briefly (2–4 sentences) describe", 4),
    ("In three or four sentences", 4), ("In a sentence or two", 2), ("In a few short sentences", 4), ("Write 10 sentences", 10),
    ("At least 3 sentences please", None), ("Two sentences or more", None), ("Tell us about yourself", None),
])
def test_how_many_sentences_a_question_allows(text, most):
    assert standing.sentence_limit(text) == most


def test_rules_are_checked_before_theyre_kept():
    assert standing.clean({"ai_notes": "no", "equality": ""}) == {"ai_notes": "no"}
    for bad in ({"ai_notes": "maybe"}, {"salary": "yes"}, ["ai_notes"]):
        with pytest.raises(ValueError):
            standing.clean(bad)
        assert standing.clean(bad, strict=False) == {}
