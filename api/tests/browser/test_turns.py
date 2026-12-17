"""
Taking turns, for real: the agent stops at a check that the visitor is a person, waits for the user, and carries
on when they say so. Run with: pytest -m browser
"""
import asyncio
import json

import pytest
from browser_support import ScriptedLLM, ba, site  # noqa: F401
from test_shared_browser import _tabs, users_browser  # noqa: F401

pytestmark = pytest.mark.browser


def test_only_a_check_the_page_shows_counts(ba, site):
    expected = {
        "box": "reCAPTCHA", "puzzle": "picture puzzle", "turnstile": "Cloudflare", "cloudflare": "Cloudflare",
        "solved": "", "invisible": "", "hidden": "", "none": "",
    }

    async def run():
        session = ba._browser_session()
        await session.start()
        found = {}
        try:
            for check in expected:
                await session.navigate_to(f"{site}/human_check.html?check={check}")
                await asyncio.sleep(0.5)
                found[check] = await ba._human_check(session)
        finally:
            await session.kill()
        return found

    found = asyncio.run(run())
    for check, words in expected.items():
        assert (words in found[check]) if words else found[check] == "", (check, found[check])


async def _flow(ba, url, answer, **kwargs) -> list[dict]:
    """apply_with_browser, answering each event with await answer(event) (a command, or None)."""
    queue: asyncio.Queue = asyncio.Queue()
    for command in kwargs.pop("first", []):
        queue.put_nowait(command)
    events = []
    async for event in ba.apply_with_browser(url, {"core_info": {"first_name": "Ada"}}, "", queue, **kwargs):
        events.append(event)
        command = await answer(event)
        if command:
            await queue.put(command)
        if event.get("done"):
            break
    return events


async def _answer_the_check(cdp: str) -> None:
    """The user, in their own browser: clicks "I'm a person" on the form's tab (over a DevTools connection of its own,
    which leaves the browser running when it goes)."""
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(cdp)
        page = next(p for c in browser.contexts for p in c.pages if "human_check.html" in p.url)
        await page.click("#person")


def test_the_agent_stops_at_a_check_and_carries_on_once_the_user_has_done_it(ba, site, users_browser, monkeypatch):
    monkeypatch.setattr(ba, "_make_browser_llm", lambda: ScriptedLLM())

    async def answer(event):
        if event.get("your_turn"):
            await _answer_the_check(users_browser)
            return "resume"
        return "skip" if event.get("interactive") else None

    events = asyncio.run(_flow(ba, f"{site}/human_check.html?check=box", answer))

    turns = [e for e in events if e.get("your_turn")]
    assert len(turns) == 1 and turns[0]["turn_kind"] == "human_check" and "reCAPTCHA" in turns[0]["turn_detail"]
    assert "Windrush browser" in turns[0]["reason"] and not turns[0]["interactive"]
    assert any(e.get("your_turn") is False for e in events)            # "Back to the agent"
    review = next(e for e in events if e.get("interactive"))
    assert review["action"].startswith("Form filled")                 # it went on and finished the form
    assert events.index(review) > events.index(turns[0])
    assert events[-1].get("cancelled")


def test_a_resume_before_the_check_is_done_hands_it_straight_back(ba, site, users_browser, monkeypatch):
    monkeypatch.setattr(ba, "_make_browser_llm", lambda: ScriptedLLM())
    seen = []

    async def answer(event):
        if event.get("your_turn"):
            seen.append(event)
            if len(seen) == 2:          # the second time round, they do it
                await _answer_the_check(users_browser)
            return "resume"
        return "skip" if event.get("interactive") else None

    events = asyncio.run(_flow(ba, f"{site}/human_check.html?check=turnstile", answer))

    assert [e["turn_kind"] for e in seen] == ["human_check", "human_check"]
    assert next(e for e in events if e.get("interactive"))["action"].startswith("Form filled")


def test_with_the_hidden_browser_the_check_is_done_on_the_live_view(ba, site, monkeypatch):
    monkeypatch.setattr(ba, "_make_browser_llm", lambda: ScriptedLLM())
    clicked = []

    async def answer(event):
        if event.get("your_turn"):
            assert event["interactive"] and "screenshot" in event["reason"]
            if not clicked:
                clicked.append(True)
                return json.dumps({"type": "click", "x": 100, "y": 30})    # "I'm a person"
            return "resume"
        return "skip" if event.get("interactive") else None

    events = asyncio.run(_flow(ba, f"{site}/human_check.html?check=puzzle", answer))

    assert any(e.get("your_turn") and e["action"] == "Executed: click" for e in events)
    assert next(e for e in events if e.get("interactive") and not e.get("your_turn"))["action"].startswith("Form filled")


def test_skipping_at_the_users_turn_ends_the_run_and_closes_its_tab(ba, site, users_browser, monkeypatch):
    monkeypatch.setattr(ba, "_make_browser_llm", lambda: ScriptedLLM())
    before = _tabs(users_browser)

    async def answer(event):
        return "skip" if event.get("your_turn") else None

    events = asyncio.run(_flow(ba, f"{site}/human_check.html?check=puzzle", answer))

    assert events[-1]["done"] and events[-1].get("cancelled")
    assert not any(e.get("interactive") for e in events)              # it never got to the review
    assert _tabs(users_browser) == before


def test_the_user_can_pause_the_agent_and_resume_it(ba, site, users_browser, monkeypatch):
    monkeypatch.setattr(ba, "_make_browser_llm", lambda: ScriptedLLM())

    async def answer(event):
        if event.get("your_turn"):
            return "resume"
        return "skip" if event.get("interactive") else None

    events = asyncio.run(_flow(ba, f"{site}/human_check.html", answer, first=["pause"]))

    paused = next(e for e in events if e.get("your_turn"))
    assert paused["turn_kind"] == "paused" and paused["action"] == "Your turn: You paused the agent"
    assert next(e for e in events if e.get("interactive"))["action"].startswith("Form filled")


@pytest.mark.parametrize("go", [True, False])
def test_an_unattended_run_in_the_users_browser_waits_for_them(ba, site, users_browser, monkeypatch, go):
    monkeypatch.setattr(ba, "_make_browser_llm", lambda: ScriptedLLM())
    asked = []

    async def your_turn(kind, detail):
        asked.append((kind, detail))
        if go:
            await _answer_the_check(users_browser)
        return go

    async def nothing(event):
        return None

    url = f"{site}/human_check.html?check=turnstile"
    events = asyncio.run(_flow(ba, url, nothing, decide=lambda filled: asyncio.sleep(0, result=False),
                               your_turn=your_turn))

    final = events[-1]
    assert asked == [("human_check", "a Cloudflare check")]
    if go:
        assert final["ready"] and not final["error"]
    else:
        assert "it waited for you and stopped" in final["error"] and "Cloudflare" in final["error"]
    assert not final["submit_attempted"]
    assert url in _tabs(users_browser)                                 # the form is left for the user


def test_an_unattended_run_nobody_can_see_stops_at_a_check_without_trying_it(ba, site, monkeypatch):
    llm = ScriptedLLM()
    monkeypatch.setattr(ba, "_make_browser_llm", lambda: llm)

    async def nothing(event):
        return None

    # As autopilot decides (autopilot.hold_reasons): a form the agent couldn't finish is held.
    events = asyncio.run(_flow(ba, f"{site}/human_check.html?check=box", nothing,
                               decide=lambda filled: asyncio.sleep(0, result=not filled["error"])))

    final = events[-1]
    assert "only you can do" in final["error"] and not final["ready"]
    assert not final["submit_attempted"]                               # held, so never sent
    assert llm.tasks == ["fill"]       # its one step was stopped before it acted, and it took no other
