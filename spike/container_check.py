"""
The built shared-browser code, run in the api container against a real Chrome on the host.
Run: docker exec -e WINDRUSH_BROWSER_CDP=http://host.docker.internal:9222 -w /tmp/sb windrush-api-1 python spike/container_check.py
(with the worktree's api/ copied to /tmp/sb, spike/launch_chrome.ps1 running, and spike/site served on host port 8765).
Fake data only.
"""
import asyncio
import json
import os
import sys
import tempfile
import urllib.request

sys.path[:0] = ["/tmp/sb", "/tmp/sb/tests/browser"]
import types  # noqa: E402
# browser_support only uses pytest for fixture decorators; the api image has no pytest.
sys.modules.setdefault("pytest", types.SimpleNamespace(
    fixture=lambda *a, **k: a[0] if a and callable(a[0]) else (lambda f: f)))
import app.browser_agent as ba  # noqa: E402
from app import shared_browser  # noqa: E402
from browser_support import ScriptedLLM, run_apply_flow  # noqa: E402

# The test page is on the host's loopback, which the agent is normally barred from.
ba._BLOCK_IP_ADDRESSES = False
ba._PROHIBITED_HOSTS = []
PAGE = "http://127.0.0.1:8765/upload.html"
CDP = shared_browser.cdp_url()
PDF = b"%PDF-1.4\n% fake CV for a spike\n" + b"0" * 30000 + b"\n%%EOF\n"


def pages():
    return [(t["id"], t["url"]) for t in json.loads(urllib.request.urlopen(CDP + "/json/list").read())
            if t["type"] == "page"]


async def upload_check():
    from browser_use.browser.events import UploadFileEvent
    path = os.path.join(tempfile.mkdtemp(), "Alex_Morgan_CV.pdf")
    with open(path, "wb") as f:
        f.write(PDF)
    tab = shared_browser.open_tab(CDP)
    session = ba._browser_session()
    await session.start()
    await session.get_or_create_cdp_session(tab, focus=True)
    try:
        await session.navigate_to(PAGE)
        await asyncio.sleep(1.0)
        await session.get_browser_state_summary()
        node = next(n for n in (await session.get_selector_map()).values() if session.is_file_input(n))
        event = session.event_bus.dispatch(UploadFileEvent(node=node, file_path=path))
        await event
        await event.event_result(raise_if_any=True, raise_if_none=False)
        page = await session.get_current_page()
        title = await page.evaluate("() => document.title")
        return session.is_local, title
    finally:
        mine = await ba._agent_tabs(session, set(), {tab})
        await session.stop()
        await ba._close_tabs(CDP, mine)


before = pages()
print("cdp:", CDP)
print("tabs before:", [u for _, u in before])
is_local, title = asyncio.run(upload_check())
print("is_local:", is_local, "| page says:", title, "| expected size:", len(PDF))
print("tabs after upload check:", [u for _, u in pages()])

ba._make_browser_llm = lambda: ScriptedLLM()
events = asyncio.run(run_apply_flow(ba, PAGE, ["skip"]))
print("run:", [e["action"][:60] for e in events][-3:])
print("tabs after run:", [u for _, u in pages()])
print("user's tabs untouched:", pages() == before)

# An unattended fill that isn't sent (practice, or held): its form stays open for the user.
final = asyncio.run(run_apply_flow(ba, PAGE, [], decide=lambda filled: asyncio.sleep(0, result=False)))
print("unattended, not sent:", final[-1]["action"])
after = pages()
print("tabs after unsent fill:", [u for _, u in after])
print("form left open:", sorted(u for _, u in after) == sorted([u for _, u in before] + [PAGE]))
