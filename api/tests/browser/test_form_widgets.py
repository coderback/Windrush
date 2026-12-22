"""
Real headless-Chromium tests of form_widgets: filling every kind of field on a Greenhouse-style form.
Run with: pytest -m browser
"""
import asyncio
import json
import time

import pytest
from browser_support import assert_no_chromium_left, ba, site  # noqa: F401

from app import form_widgets

pytestmark = pytest.mark.browser


def _on_form(ba, site, check):
    """Open greenhouse.html and run `check(fill, read, held)` against it."""
    from browser_use import BrowserSession

    async def run():
        session = BrowserSession(browser_profile=ba._browser_profile())
        await session.start()
        try:
            await session.navigate_to(f"{site}/greenhouse.html")
            await asyncio.sleep(1.0)
            await session.get_browser_state_summary(include_screenshot=False)

            async def node(element_id):
                return await session.get_element_by_index(await session.get_index_by_id(element_id))

            async def fill(element_id, value):
                return await form_widgets.fill(session, await node(element_id), value)

            fill.session = session

            async def read(element_id):
                return await form_widgets.read_options(await form_widgets.Field(session, await node(element_id)).open())

            async def held(element_id):
                return await (await form_widgets.Field(session, await node(element_id)).open()).held()

            await check(fill, read, held)
        finally:
            await session.kill()

    asyncio.run(run())
    assert_no_chromium_left()


def test_every_kind_of_field_is_filled_and_checked(ba, site):
    async def check(fill, read, held):
        assert await fill("first_name", "Ada") == (True, "Ada")
        assert await fill("email", "ada@example.com") == (True, "ada@example.com")
        # searchable dropdowns: a dial-code list, yes/no, a long option the value's words are all in
        assert await fill("country", "United Kingdom") == (True, "United Kingdom +44")
        assert await fill("visa", "Yes") == (True, "Yes")
        ok, chosen = await fill("ethnicity", "Black African")
        assert ok and chosen.startswith("Black (including")
        # type-ahead boxes: nothing listed until typed; a city with its country; a university by its full name
        assert await fill("candidate-location", "Bristol, United Kingdom") == (True, "Bristol, England, United Kingdom")
        assert await fill("school", "The University of the West of England, Bristol") == \
            (True, "University of the West of England")
        assert await fill("notice", "Immediately") == (True, "Immediately")
        assert await fill("d2", "Computer Science") == (True, "Computer Science")
        assert await fill("consent", "Yes") == (True, "checked")
        letter = "I build data pipelines.\n\nAnd I'd like to build yours."
        assert await fill("why", letter) == (True, letter)

        assert await held("country") == ["+44"]                         # it shows only the dial code
        assert await held("candidate-location") == ["Bristol, England, United Kingdom"]
    _on_form(ba, site, check)


def test_a_greenhouse_form_reads_back_as_it_was_filled_and_a_changed_field_shows(ba, site):
    from app import verify
    answers = {"visa": ("Do you now or in the future require visa sponsorship to work in the UK?", "Yes"),
               "ethnicity": ("How would you describe your race / ethnicity? Please select more than one if applicable.", "Black African"),
               "school": ("School", "The University of the West of England, Bristol"), "notice": ("Notice period", "Immediately"),
               "candidate-location": ("Location (City)", "Bristol, United Kingdom"), "d2": ("Undergrad Discipline(s)", "Computer Science"),
               "consent": ("I consent to the processing of my data", "Yes"), "why": ("Why are you applying to this role?", "To build.")}
    persona = {"core_info": {"first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.com", "phone": "+44 7700 900456"}}

    async def check(fill, read, held):
        for field, value in [("first_name", "Ada"), ("last_name", "Lovelace"), ("email", "ada@example.com"), ("phone", "7700900456"),
                             *((f, a) for f, (_, a) in answers.items())]:
            assert (await fill(field, value))[0], field
        questions = [{"question": q, "answer": a, "source": "saved"} for q, a in answers.values()]

        async def back():
            fields = await form_widgets.filled_fields(fill.session)
            return [r for r in verify.read_back(fields, questions, persona, form_widgets.same_question) if r["status"] != "ok"]
        assert await back() == []
        assert (await fill("visa", "No"))[0] and (await fill("first_name", "Lovelace"))[0]
        assert {r["label"].split("*")[0] for r in await back()} == {answers["visa"][0], "First Name"}
    _on_form(ba, site, check)


def test_a_city_listed_twice_word_for_word_is_picked(ba, site):
    # Greenhouse's city search lists "Croydon, England, United Kingdom" twice; the box was left empty on live forms.
    async def check(fill, read, held):
        assert await fill("candidate-location", "Croydon, United Kingdom") == (True, "Croydon, England, United Kingdom")
        assert await held("candidate-location") == ["Croydon, England, United Kingdom"]
        assert not (await fill("candidate-location", "Croydon"))[0]     # two places it could be
    _on_form(ba, site, check)


def test_an_option_far_down_a_long_list_is_found_by_typing_it(ba, site):
    # Cambridge Consultants lists the University of the West of England 320th of 350, as "Bristol, UWE": typed,
    # not reached by 320 arrow presses (29.5s on the live form).
    async def check(fill, read, held):
        assert len(await read("university")) == 350
        started = time.monotonic()
        assert await fill("university", "The University of the West of England, Bristol") == (True, "Bristol, UWE")
        assert time.monotonic() - started < 10
        assert await held("university") == ["Bristol, UWE"]
        # Picked, a multi-select stops listing it; asked again (as on a live run), it's still an option and done.
        options = await read("university")
        assert len(options) == 350 and options[0] == "Bristol, UWE"
        assert await fill("university", "Bristol, UWE") == (True, "Bristol, UWE")
        assert await held("university") == ["Bristol, UWE"]
    _on_form(ba, site, check)


def test_the_agents_snapshot_shows_a_typed_phone_number(ba, site):
    # The value attribute stays empty when text is typed; the snapshot must show it all the same, or the agent
    # thinks the box is blank and types the number again (ten steps on a live Greenhouse form).
    from browser_use import BrowserSession

    async def run():
        session = BrowserSession(browser_profile=ba._browser_profile())
        await session.start()
        try:
            await session.navigate_to(f"{site}/greenhouse.html")
            await asyncio.sleep(1.0)
            await session.get_browser_state_summary(include_screenshot=False)
            node = await session.get_element_by_index(await session.get_index_by_id("phone"))
            assert await form_widgets.fill(session, node, "07700 900123") == (True, "07700 900123")
            state = await session.get_browser_state_summary(include_screenshot=False)
            line = next(l for l in state.dom_state.llm_representation().splitlines() if "id=phone" in l)
            assert "value=07700 900123" in line
        finally:
            await session.kill()

    asyncio.run(run())
    assert_no_chromium_left()


def test_options_are_read_from_the_dropdown_not_the_page(ba, site):
    async def check(fill, read, held):
        assert await read("visa") == ["Yes", "No"]                      # not the phone widget's 244 options
        assert await read("notice") == ["Select...", "Immediately", "1 month", "3 months"]
        assert await read("d1") == ["Mathematics", "Computer Science", "Physics"]
        assert await read("candidate-location") == []                   # type-ahead: nothing until typed
        assert await held("visa") == []                                 # reading chose nothing
    _on_form(ba, site, check)


def test_a_field_is_described_with_what_the_form_says_with_it(ba, site):
    """Catapult's "GDPR Statement" says what it asks only in the statement under it; DV Trading's disciplines have a
    hint. A field with nothing but its label and options has no details: not the label again, not "Select...", and a
    checkbox group's are its hint, never its checkboxes' labels."""
    from browser_use import BrowserSession

    async def run():
        session = BrowserSession(browser_profile=ba._browser_profile())
        await session.start()
        try:
            await session.navigate_to(f"{site}/greenhouse.html")
            await asyncio.sleep(1.0)
            await session.get_browser_state_summary(include_screenshot=False)
            details = {}
            for element_id in ("gdpr", "visa", "d1", "why"):
                node = await session.get_element_by_index(await session.get_index_by_id(element_id))
                details[element_id] = (await (await form_widgets.Field(session, node).open()).describe())["details"]
            return details
        finally:
            await session.kill()

    assert asyncio.run(run()) == {
        "gdpr": "Your personal data will be processed for the purposes of managing our recruitment related activities.",
        "visa": "", "d1": "If you have multiple disciplines, please select all that apply.", "why": ""}
    assert_no_chromium_left()


def test_a_value_no_option_matches_is_refused_and_says_what_there_is(ba, site):
    async def check(fill, read, held):
        ok, why = await fill("visa", "Maybe later")
        assert not ok and "“Yes”" in why and "“No”" in why
        assert await held("visa") == []
        ok, why = await fill("candidate-location", "Bristol")           # three Bristols: not guessed
        assert not ok and "Bristol, Connecticut" in why
        assert await held("candidate-location") == []
        ok, why = await fill("consent", "perhaps")
        assert not ok and "yes or no" in why
        ok, why = await fill("other", "x" * 41)                         # its maxlength is 40
        assert not ok and "at most 40 characters" in why and await held("other") == [""]
    _on_form(ba, site, check)


def test_best_option_and_same_question():
    opts = ["Black (including African American, African, Carribean)", "White / Caucasian", "Prefer not to say"]
    assert form_widgets.best_option("Black African", opts) == opts[0]
    assert form_widgets.best_option("I'd prefer not to say", opts) == "Prefer not to say"
    assert form_widgets.best_option("Asian", opts) is None
    assert form_widgets.best_option("Bristol", ["Bristol, England, United Kingdom", "Bristol, Connecticut, United States"]) is None
    assert form_widgets.best_option("Bristol, United Kingdom", ["Little Bristol, England, United Kingdom",
                                    "Bristol, England, United Kingdom", "Stockland Bristol, England, United Kingdom"]) ==         "Bristol, England, United Kingdom"
    assert form_widgets.same_question("First Name*", "First Name")
    assert form_widgets.same_question("Do you now or in the future require visa sponsorship to work in the UK? *",
                                      "Do you now or in the future require visa sponsorship to work in the UK?")
    uni = "The University of the West of England, Bristol"
    listed = ["City of Bristol College", "University of Bristol", "Bristol, UWE", "University of the West of Scotland"]
    assert form_widgets.best_option(uni, listed) == "Bristol, UWE"            # initials count
    assert form_widgets.best_option(uni, ["University of Bristol", "Arizona State University - West"]) is None
    assert form_widgets.best_option(uni, ["University of the West of England", "University of Bristol"]) ==         "University of the West of England"
    assert "UWE" in form_widgets._queries(uni)                                 # what a type-ahead box is sent
    assert not form_widgets.same_question("Last Name*", "First Name")
    assert not form_widgets.same_question("Do you hold SC clearance?", "Do you require visa sponsorship?")


def test_text_typed_into_a_searchable_dropdown_but_not_picked_counts_as_empty(ba, site):
    from browser_use import BrowserSession

    async def run():
        session = BrowserSession(browser_profile=ba._browser_profile())
        await session.start()
        try:
            await session.navigate_to(f"{site}/greenhouse.html")
            await asyncio.sleep(1.0)
            page, cdp = await ba._focused_page(session)
            await page.evaluate("() => { document.getElementById('school').focus(); return 1; }")
            await ba._insert_text(session, cdp, "University of the West of England")
            return await ba._empty_required_fields(session)
        finally:
            await session.kill()

    assert "School" in asyncio.run(run())
    assert_no_chromium_left()


def test_a_lever_question_is_named_by_its_heading_not_its_options(ba, site):
    """Palantir's Lever form: the question is in <div class="application-label"> and each option has its own <label>,
    so a checkbox group read as its first option ("English (ENG)"), a Yes/No question as "Yes" and a text box as its
    input name ("cards[…][field2]"). Each is named by its heading now, and found by it."""
    from browser_use import BrowserSession
    from app.answers import question_key

    async def run():
        session = BrowserSession(browser_profile=ba._browser_profile())
        await session.start()
        try:
            await session.navigate_to(f"{site}/lever.html")
            await asyncio.sleep(1.0)
            await session.get_browser_state_summary(include_screenshot=False)
            described = {}
            for element_id in ("lang-eng", "deadline-yes", "challenge"):
                node = await session.get_element_by_index(await session.get_index_by_id(element_id))
                info = await (await form_widgets.Field(session, node).open()).describe()
                described[element_id] = (question_key(info["group"] or info["label"]), info["options"], info["details"])
            found = {}
            for question in ("Language Skill(s) (Check all that apply)", "What is the hardest technical challenge you've faced?"):
                field = await form_widgets.find_by_label(session, question)
                found[question] = field is not None and (await (await field.open()).describe())["kind"]
            return described, found
        finally:
            await session.kill()

    described, found = asyncio.run(run())
    assert described["lang-eng"] == (question_key("Language Skill(s) (Check all that apply)"),
                                     ["English (ENG)", "Spanish (SPA)"], "")
    assert described["deadline-yes"][:2] == (question_key("Do you have any, or anticipate any upcoming offer deadlines?"),
                                             ["Yes", "No"])
    assert described["challenge"] == (question_key("What is the hardest technical challenge you've faced?"), [], "")
    assert found == {"Language Skill(s) (Check all that apply)": "checkbox",
                     "What is the hardest technical challenge you've faced?": "text"}
    assert_no_chromium_left()


def test_a_field_says_whether_it_must_be_answered_and_takes_several(ba, site):
    from browser_use import BrowserSession
    got = {}

    async def run():
        session = BrowserSession(browser_profile=ba._browser_profile())
        await session.start()
        try:
            await session.navigate_to(f"{site}/form.html")
            await asyncio.sleep(0.5)
            page, _ = await ba._focused_page(session)
            await page.evaluate("""() => { document.body.innerHTML = `
              <div><label>Name <input id="n" required></label></div>
              <div><label for="o">Anything else?</label><input id="o"></div>
              <fieldset><legend>Languages used *</legend>
                <label><input type="checkbox" name="l"> Python</label><label><input type="checkbox" name="l"> Rust</label>
              </fieldset>`; return '1'; }""")
            for label in ("Name", "Anything else?", "Languages used"):
                field = await form_widgets.find_by_label(session, label)
                got[label] = await (await field.open()).describe()
            # Every one of several saved choices is ticked.
            assert await form_widgets.fill_field(field, "Python; Rust") == (True, "Python, Rust")
        finally:
            await session.kill()

    asyncio.run(run())
    assert [info["required"] for info in got.values()] == [True, False, True]
    assert ba._takes(got["Languages used"]) == {"multi": True, "required": True}
    assert ba._takes(got["Anything else?"]) == {"multi": False, "required": False}
    assert_no_chromium_left()


def test_ashbys_yes_and_no_buttons_are_filled_read_back_and_noticed_when_unpressed(ba, site):
    from browser_use import BrowserSession

    from app import verify
    visa, office = "Do you require UK Visa Sponsorship?", "Are you comfortable with this arrangement?"
    contact, used = "Do you agree to allow Acme to contact you about job opportunities for up to 2 years?", "Which have you used?"

    async def run():
        session = BrowserSession(browser_profile=ba._browser_profile())
        await session.start()
        try:
            await session.navigate_to(f"{site}/ashby.html")
            await asyncio.sleep(1.0)
            await session.get_browser_state_summary(include_screenshot=False)
            assert set(await ba._empty_required_fields(session)) == {"Name", visa, "Acknowledge & Confirm", used}
            assert await form_widgets.filled_fields(session) == []

            field = await form_widgets.find_by_label(session, visa)
            info = await field.describe()
            assert (info["kind"], info["options"], info["group"], info["required"]) == ("radio", ["Yes", "No"], visa, True)
            assert info["details"] == ""
            assert await form_widgets.fill_field(field, "No") == (True, "No")
            assert await form_widgets.fill_field(field, "Yes") == (True, "Yes")         # changing it presses the other
            assert (await form_widgets.fill_field(field, "Maybe"))[0] is False
            # By the index of one of its buttons, as the agent may give it
            button = await session.get_element_by_index(await session.get_index_by_id("q2yes"))
            info = await (await form_widgets.Field(session, button).open()).describe()
            assert (info["group"], info["required"]) == (office, False)
            assert await form_widgets.fill(session, button, "No") == (True, "No")
            box = await form_widgets.find_by_label(session, "Acknowledge & Confirm")
            assert (await form_widgets.fill_field(box, "Acknowledge & Confirm"))[0]

            # A consent with no heading is named by its description; a group's boxes by its question, not their names.
            box = await form_widgets.find_by_label(session, contact)
            info = await box.describe()
            assert (info["group"], info["label"], info["options"], info["required"]) == (contact, "I agree", [], False)
            assert await form_widgets.fill_field(box, "I agree") == (True, "checked")
            group = await form_widgets.find_by_label(session, used)
            info = await group.describe()
            assert (info["group"], info["options"], info["required"]) == (used, ["Python", "Rust", "I agree"], True)
            assert await form_widgets.fill_field(group, "Python; Rust") == (True, "Python, Rust")

            fields = await form_widgets.filled_fields(session)
            assert [(f["label"].split(" *")[0], f["value"]) for f in fields] == [
                (visa, "Yes"), (office, "No"), ("Privacy Policy", "Acknowledge & Confirm"), (contact, "I agree"), (used, "Python, Rust")]
            asked = [{"question": q, "answer": a, "source": "saved"} for q, a in
                     ((visa, "Yes"), (office, "Yes"), ("Privacy Policy", "Yes"), (contact, "I agree"), (used, "Rust; Python"))]
            got = {r["label"]: r["status"] for r in verify.read_back(fields, asked, {}, form_widgets.same_question)}
            assert got == {visa: "ok", office: "mismatch", "Privacy Policy": "ok", contact: "ok", used: "ok"}
            assert await ba._empty_required_fields(session) == ["Name"]
            # Ticked from the user's own answer under its heading: not something the agent chose
            mine = {visa, office, "Privacy Policy", contact, used}
            assert await ba._answered_outside_tools(session, mine, {}) == []
            assert len(await ba._answered_outside_tools(session, mine - {"Privacy Policy"}, {"x": "acknowledge confirm"})) == 1
            assert len(await ba._answered_outside_tools(session, mine - {contact}, {"x": "i agree"})) == 1
        finally:
            await session.kill()
    asyncio.run(run())
    assert_no_chromium_left()


@pytest.mark.parametrize("held, value, same", [
    ("30,000", "£30,000", True), ("30000", "£30,000", True), ("£30,000", "£30,000", True), ("30,000.00", "30000", True),
    ("€30,000", "£30,000", False), ("£30,000", "30000", False), ("30,00", "£30,000", False), ("3,000", "£30,000", False),
    ("", "£30,000", False), ("30,00035,000", "£30,000 - £35,000", False), ("30,000", "£30,000 a year", False),
    ("7700900456", "07700900456", False),
])
def test_an_amount_kept_in_the_boxs_own_way_is_the_same(held, value, same):
    assert form_widgets.same_amount(held, value) is same


@pytest.mark.parametrize("value, month", [
    ("06/2021", (6, 2021)), ("6/2021", (6, 2021)), ("2021-06", (6, 2021)), ("2021-06-01", (6, 2021)),
    ("June 2021", (6, 2021)), ("Jun 2021", (6, 2021)), ("Sept 2021", None), ("Sep 2021", (9, 2021)),
    ("Ju 2021", None), ("Present", None), ("2021", None), ("13/2021", None), ("June 2021 - May 2022", None),
])
def test_a_month_is_read_from_how_its_written(value, month):
    assert form_widgets.month_year(value) == month


def test_workables_dropdown_and_box_groups_are_filled_without_escape(ba, site):
    from browser_use import BrowserSession
    source = "Where did you hear about this role?"
    ties = "Close Personal Relationship Declaration: do you have a relationship to disclose?"
    rtw = "Do you have the right to work in the UK without requiring sponsorship?"
    no_ties = "No, I do not have a close personal relationship to disclose."

    async def run():
        session = BrowserSession(browser_profile=ba._browser_profile())
        await session.start()
        try:
            await session.navigate_to(f"{site}/workable_choices.html")
            await asyncio.sleep(1.0)
            await session.get_browser_state_summary(include_screenshot=False)
            field = await form_widgets.find_by_label(session, source)
            assert field and (await field.describe())["kind"] == form_widgets.COMBOBOX
            assert await form_widgets.read_options(field) == ["Careers Page", "LinkedIn", "Agency", "Referral"]
            assert not (await form_widgets.fill_field(field, "A job fair"))[0]       # none of its options
            assert await form_widgets.fill_field(field, "Referral") == (True, "Referral")
            # The agent opened the list to look, then went elsewhere: it's still open, and Enter picks nothing from it.
            await field.call(form_widgets._FOCUS_JS)
            await field.key("ArrowDown")
            await field.call("function () { this.blur(); }")
            assert await field.call(form_widgets._OPEN_JS)
            assert await form_widgets.fill_field(field, "LinkedIn") == (True, "LinkedIn")
            assert not await field.call(form_widgets._OPEN_JS)
            assert await form_widgets.fill_field(field, "Referral") == (True, "Referral")
            assert await form_widgets.fill_field(await form_widgets.find_by_label(session, ties), "No") == (True, no_ties)
            assert await form_widgets.fill_field(await form_widgets.find_by_label(session, rtw), "Yes") == (True, "YES")
            fields = {f["label"]: f["value"] for f in await form_widgets.filled_fields(session)}
            assert fields == {source: "Referral", ties: no_ties, rtw: "YES"}
            # Escape there closes the whole application: it was never pressed.
            assert await form_widgets.label_count(session, source) == 1
        finally:
            await session.kill()
    asyncio.run(run())
    assert_no_chromium_left()


def test_workables_dates_location_and_current_box_are_filled(ba, site):
    from browser_use import BrowserSession

    from app import browser_agent

    async def run():
        session = BrowserSession(browser_profile=ba._browser_profile())
        await session.start()
        try:
            await session.navigate_to(f"{site}/workable_editor.html")
            await asyncio.sleep(1.0)
            await session.get_browser_state_summary(include_screenshot=False)
            address = await form_widgets.find_by_label(session, "Address")
            info = await address.describe()
            assert info["label"] == "Address (Optional)" and not browser_agent._asks_something(info["label"])
            assert await form_widgets.fill_field(address, "Northfield, United Kingdom") == (True, "Northfield, United Kingdom")
            start = await form_widgets.find_by_label(session, "Start date")
            assert await form_widgets.fill_field(start, "June 2021") == (True, "06/2021")
            assert await form_widgets.fill_field(start, "2019-11") == (True, "11/2019")       # back, then forward again
            assert not (await form_widgets.fill_field(start, "Present"))[0]
            end = await form_widgets.find_by_label(session, "End date")
            assert await form_widgets.fill_field(end, "03/2027") == (True, "03/2027")
            current = await form_widgets.find_by_label(session, "I currently work here")
            assert current and await form_widgets.fill_field(current, "Yes") == (True, "checked")
            # Named by its drawn box, as the agent sees it: the same.
            drawn = await session.get_browser_state_summary(include_screenshot=False)
            widget = next(n for n in drawn.dom_state.selector_map.values() if n.attributes.get("role") == "checkbox")
            assert await form_widgets.fill(session, widget, "No") == (True, "unchecked")
            fields = {f["label"]: f["value"] for f in await form_widgets.filled_fields(session)}
            assert fields == {"Address (Optional)": "Northfield, United Kingdom", "Start date (Optional)": "11/2019",
                              "End date (Optional)": "03/2027"}
        finally:
            await session.kill()
    asyncio.run(run())
    assert_no_chromium_left()


def test_workables_salary_box_is_filled_and_its_split_file_name_is_seen(ba, site):
    from browser_use import BrowserSession
    name = "Augusta_Ada_King_Lovelace_CV.pdf"

    async def run():
        session = BrowserSession(browser_profile=ba._browser_profile())
        await session.start()
        try:
            await session.navigate_to(f"{site}/workable_details.html")
            await asyncio.sleep(1.0)
            await session.get_browser_state_summary(include_screenshot=False)
            salary = "What is your annual gross salary expectation?"
            assert await form_widgets.fill_field(await form_widgets.find_by_label(session, salary), "£30,000") == (True, "30,000")
            assert not (await form_widgets.fill_field(await form_widgets.find_by_label(session, salary), "£30,000 to £32,000"))[0]
            await form_widgets.fill_field(await form_widgets.find_by_label(session, salary), "£30,000")
            assert name not in await form_widgets.page_text(session)
            asked = [{"question": salary, "answer": "£30,000", "source": "profile", "options": []}]
            for cv, status in ((name, "ok"), ("Augusta_Ada_King_Byron_CV.pdf", "missing")):
                got = await ba._receipt(session, asked, {}, {salary}, cv)
                assert [r["status"] for r in got] == ["ok", status]
            assert await ba._answered_outside_tools(session, {salary}, {}) == []
        finally:
            await session.kill()
    asyncio.run(run())
    assert_no_chromium_left()


def test_levers_location_and_consent_read_back_as_they_are(ba, site):
    from browser_use import BrowserSession

    from app import verify
    contact = "Harbourline has my consent to contact me about future job opportunities."

    async def run():
        session = BrowserSession(browser_profile=ba._browser_profile())
        await session.start()
        try:
            await session.navigate_to(f"{site}/lever_details.html")
            await asyncio.sleep(1.0)
            await session.get_browser_state_summary(include_screenshot=False)
            box = await form_widgets.find_by_label(session, contact)
            assert not (await form_widgets.fill_field(box, "Harbourline has my consent"))[0]           # only its own words
            assert await form_widgets.fill_field(box, "No") == (True, "unchecked")
            assert await form_widgets.fill_field(box, contact) == (True, "checked")
            assert (await form_widgets.fill_field(await form_widgets.find_by_label(session, "Current location"), "Northfield"))[0]
            fields = await form_widgets.filled_fields(session)
            assert "No location found" in fields[0]["label"] and [f["value"] for f in fields] == ["Northfield", "checked"]
            asked = [{"question": contact, "answer": contact, "source": "saved", "options": [contact]}]
            for city, status in (("Northfield", "ok"), ("Southfield", "mismatch")):
                got = verify.read_back(fields, asked, {"core_info": {"city": city}}, form_widgets.same_question)
                assert [r["status"] for r in got] == ["ok", status]
            # The location is from the profile, so not something the agent chose; a consent ticked without an answer is.
            persona = {"core_info": {"city": "Northfield"}}
            assert await ba._answered_outside_tools(session, {contact}, persona) == []
            assert len(await ba._answered_outside_tools(session, set(), persona)) == 1
            assert len(await ba._answered_outside_tools(session, {contact}, {})) == 1
        finally:
            await session.kill()
    asyncio.run(run())
    assert_no_chromium_left()
