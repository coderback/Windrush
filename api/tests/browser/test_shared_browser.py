"""
The shared browser, for real: a Chromium started OUTSIDE browser-use with a DevTools port (as the user's
browser is), which the agent attaches to. Run with: pytest -m browser
"""
import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request

import pytest
from browser_support import ScriptedLLM, assert_no_chromium_left, ba, run_apply_flow, site  # noqa: F401

pytestmark = pytest.mark.browser

PDF = b"%PDF-1.4\n% not a real CV, but not empty either\n" + b"0" * 4000 + b"\n%%EOF\n"


@pytest.fixture
def users_browser(monkeypatch):
    """A browser the agent didn't launch, with one tab of the user's open; yields its DevTools address."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        executable = pw.chromium.executable_path
    profile = tempfile.mkdtemp(prefix="windrush-users-browser-")
    proc = subprocess.Popen([executable, "--headless=new", f"--user-data-dir={profile}", "--remote-debugging-port=0",
                             "--no-first-run", "--no-sandbox", "about:blank"],
                            stderr=subprocess.PIPE, text=True)
    try:
        for line in proc.stderr:
            found = re.search(r"DevTools listening on ws://127\.0\.0\.1:(\d+)/", line)
            if found:
                break
        else:
            pytest.fail("the browser printed no DevTools address")
        # Keep reading its output: a full pipe blocks the browser, and every DevTools call to it hangs.
        threading.Thread(target=lambda: [None for _ in proc.stderr], daemon=True).start()
        cdp =f"http://127.0.0.1:{found.group(1)}"
        for _ in range(50):                 # the user's tab: open before any run starts
            if _tabs(cdp):
                break
            time.sleep(0.1)
        else:
            pytest.fail("the browser opened no tab")
        monkeypatch.setenv("WINDRUSH_BROWSER_CDP", cdp)
        yield cdp
    finally:
        proc.kill()
        proc.wait(timeout=10)
        shutil.rmtree(profile, ignore_errors=True)


def _tabs(cdp: str) -> list[str]:
    with urllib.request.urlopen(f"{cdp}/json/list", timeout=5) as resp:
        return [t["url"] for t in json.loads(resp.read()) if t["type"] == "page"]


async def _upload(session, site, path) -> str:
    """Uploads `path` into workable_uploads.html's Resume box the way the agent's action does; returns what
    the page then shows."""
    from browser_use.browser.events import UploadFileEvent
    await session.navigate_to(f"{site}/workable_uploads.html")
    await asyncio.sleep(1.0)
    await session.get_browser_state_summary()
    node = next(n for n in (await session.get_selector_map()).values()
                if session.is_file_input(n) and n.attributes.get("id") == "cv")
    event = session.event_bus.dispatch(UploadFileEvent(node=node, file_path=str(path)))
    await event
    await event.event_result(raise_if_any=True, raise_if_none=False)
    page = await session.get_current_page()
    return await page.evaluate("() => { const f = document.getElementById('cv').files[0];"
                               " return f.name + ':' + f.size + ':' + document.getElementById('cv_state').textContent }")


def test_an_attached_browser_gets_the_files_bytes_not_a_path_it_cant_open(ba, site, users_browser, tmp_path):
    """A Windows Chrome given a container path put an EMPTY file on the form and reported success."""
    cv = tmp_path / "Ada_Lovelace_CV.pdf"
    cv.write_bytes(PDF)

    async def run():
        session = ba._browser_session()
        await session.start()
        try:
            assert session.is_local is False
            name, size, state = (await _upload(session, site, cv)).split(":", 2)
            assert name == "Ada_Lovelace_CV.pdf" and int(size) == len(PDF)
            assert state.strip()                # the page's own change handler ran
        finally:
            await session.stop()
    asyncio.run(run())


def test_a_launched_browser_still_uploads_by_path_and_is_checked(ba, site, monkeypatch, tmp_path):
    monkeypatch.delenv("WINDRUSH_BROWSER_CDP", raising=False)
    cv = tmp_path / "Ada_Lovelace_CV.pdf"
    cv.write_bytes(PDF)

    async def run():
        session = ba._browser_session()
        await session.start()
        try:
            assert session.is_local is True
            assert (await _upload(session, site, cv)).startswith(f"Ada_Lovelace_CV.pdf:{len(PDF)}:")
        finally:
            await session.kill()
    asyncio.run(run())
    assert_no_chromium_left()


def test_an_empty_file_is_refused_not_reported_as_uploaded(ba, site, users_browser, tmp_path):
    empty = tmp_path / "Ada_Lovelace_CV.pdf"
    empty.write_bytes(b"")

    async def run():
        session = ba._browser_session()
        await session.start()
        try:
            with pytest.raises(Exception, match="missing or empty"):
                await _upload(session, site, empty)
        finally:
            await session.stop()
    asyncio.run(run())


def test_a_run_the_user_cancels_closes_its_tab_and_leaves_the_users_browser_open(ba, site, users_browser,
                                                                                    monkeypatch):
    monkeypatch.setattr(ba, "_make_browser_llm", lambda: ScriptedLLM())
    before = _tabs(users_browser)

    events = asyncio.run(run_apply_flow(ba, f"{site}/form.html", ["skip"]))

    assert events[-1]["done"] and events[-1].get("cancelled") and not events[-1].get("submitted")
    assert any(e.get("interactive") for e in events)       # it filled, in a tab of its own, and paused for review
    # Its tab is closed; the user's tab and browser are not. run_apply_flow leaves without closing the run, so
    # the run's CDP connection is already cancelled when its cleanup runs: the tab is closed all the same.
    assert before == ["about:blank"] and _tabs(users_browser) == before


def test_closing_a_tab_waits_until_it_has_gone(ba, users_browser):
    # A page that takes a while to let go, as any does on a busy computer: Chrome has agreed to close it by then.
    slow = ("data:text/html,<title>slow</title><script>addEventListener('pagehide',()=>"
            "{const t=Date.now();while(Date.now()-t<700);})</script>")
    before = _tabs(users_browser)
    request = urllib.request.Request(f"{users_browser}/json/new?{urllib.parse.quote(slow, safe='')}", method="PUT")
    with urllib.request.urlopen(request, timeout=5) as resp:
        tab = json.loads(resp.read())["id"]
    for _ in range(50):
        with urllib.request.urlopen(f"{users_browser}/json/list", timeout=5) as resp:
            if any(t["id"] == tab and t["title"] == "slow" for t in json.loads(resp.read())):
                break
        time.sleep(0.1)
    else:
        pytest.fail("the slow page didn't load")

    asyncio.run(ba._close_tabs(users_browser, {tab}))

    assert _tabs(users_browser) == before


def test_a_client_that_disconnects_mid_review_leaves_the_filled_form_for_the_user(ba, site, users_browser, monkeypatch):
    monkeypatch.setattr(ba, "_make_browser_llm", lambda: ScriptedLLM())
    before = _tabs(users_browser)

    async def run():
        gen = ba.apply_with_browser(f"{site}/form.html", {}, "", asyncio.Queue())
        async for event in gen:
            if event.get("interactive"):
                assert len(_tabs(users_browser)) == len(before) + 1
                break
        await gen.aclose()

    asyncio.run(run())
    assert sorted(_tabs(users_browser)) == sorted(before + [f"{site}/form.html"])


def test_an_unsent_unattended_fill_leaves_the_form_open_and_a_sent_one_closes(ba, site, users_browser, monkeypatch):
    monkeypatch.setattr(ba, "_make_browser_llm", lambda: ScriptedLLM())
    before = _tabs(users_browser)

    def fill(send: bool) -> dict:
        async def flow():
            return [event async for event in ba.apply_with_browser(
                f"{site}/form.html", {"core_info": {"first_name": "Ada"}}, "", asyncio.Queue(),
                decide=lambda filled: asyncio.sleep(0, result=send))]
        return asyncio.run(flow())[-1]

    final = fill(send=False)               # practice, or held for the user: the form waits for them
    assert not final["submit_attempted"]
    assert sorted(_tabs(users_browser)) == sorted(before + [f"{site}/form.html"])
    final = fill(send=True)                # sent and confirmed: nothing left for them to do in it
    assert final["submitted"]
    assert sorted(_tabs(users_browser)) == sorted(before + [f"{site}/form.html"])


def test_a_shared_browser_that_isnt_open_ends_the_run_with_a_plain_message(ba, monkeypatch):
    import socket
    with socket.socket() as s:                 # a port nothing listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setenv("WINDRUSH_BROWSER_CDP", f"http://127.0.0.1:{port}")
    monkeypatch.setattr(ba, "_make_browser_llm", lambda: ScriptedLLM())
    events = asyncio.run(run_apply_flow(ba, "https://example.com/job", []))
    assert events[-1]["done"] and "is the Windrush browser open?" in events[-1]["action"]
