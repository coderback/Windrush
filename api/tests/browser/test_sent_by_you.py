"""
A form the user sends themselves, for real: on the page in the review, or in their own browser. Windrush reads the
page for a confirmation rather than taking "done" on trust. Run with: pytest -m browser
"""
import asyncio
import json

import pytest
from browser_support import ScriptedLLM, assert_no_chromium_left, ba, run_apply_flow, site  # noqa: F401
from test_shared_browser import _tabs, users_browser  # noqa: F401
from test_turns import _flow

pytestmark = pytest.mark.browser

SEND = json.dumps({"type": "click", "x": 200, "y": 420})        # form.html's "Submit application" button


@pytest.mark.parametrize("then", [None, "done"])
def test_a_form_you_send_on_the_page_ends_the_review_as_sent(ba, site, monkeypatch, then):
    llm = ScriptedLLM()
    monkeypatch.setattr(ba, "_make_browser_llm", lambda: llm)
    commands = [SEND] + ([then] if then else [])      # with nothing more, the review sees it for itself

    events = asyncio.run(run_apply_flow(ba, f"{site}/form.html", commands))

    final = events[-1]
    assert final["done"] and final["submitted"] and final["confirmed"]
    assert "Application received" in final["confirmation"] and final["action"].startswith("Sent: the page says")
    assert llm.tasks == ["fill"]                       # the submit agent never ran: the user sent it
    assert_no_chromium_left()


def test_done_on_a_form_that_still_looks_unsent_asks_once(ba, site, monkeypatch):
    monkeypatch.setattr(ba, "_make_browser_llm", lambda: ScriptedLLM())
    events = asyncio.run(run_apply_flow(ba, f"{site}/form.html", ["done", "done"]))
    warned = [e for e in events if "still looks unsent" in e["action"]]
    assert len(warned) == 1 and warned[0]["interactive"] and "press Done again" in warned[0]["warning"]
    assert events[-1]["submitted"] and events[-1]["action"] == "Marked as submitted by you"
    assert not events[-1].get("confirmed")
    assert_no_chromium_left()


async def _send_it_yourself(cdp: str) -> None:
    """The user, in their own browser: presses the form's own Submit button (over a DevTools connection of its own)."""
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(cdp)
        page = next(p for c in browser.contexts for p in c.pages if "form.html" in p.url)
        await page.click("#submit")


def test_in_your_own_browser_a_form_you_send_yourself_is_seen(ba, site, users_browser, monkeypatch):
    monkeypatch.setattr(ba, "_make_browser_llm", lambda: ScriptedLLM())
    before = _tabs(users_browser)

    async def answer(event):
        if event.get("interactive"):
            await _send_it_yourself(users_browser)
        return None                                     # no word to Windrush: it reads the page

    events = asyncio.run(_flow(ba, f"{site}/form.html", answer))

    final = events[-1]
    assert final["submitted"] and final["confirmed"] and "Application received" in final["confirmation"]
    assert sorted(_tabs(users_browser)) == sorted(before)  # sent, so its tab is closed; the user's tabs stay
