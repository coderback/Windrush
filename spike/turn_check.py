"""
Taking turns in the real Windrush Chrome, from the api container: the agent meets a check that you're a person,
stops, brings its tab to the front, and waits; "you" answer it (a click over DevTools), and it carries on.
Run: docker exec -e WINDRUSH_BROWSER_CDP=http://host.docker.internal:9222 -w /tmp/sb windrush-api-1 \
     python spike/turn_check.py
(with the worktree's api/ copied to /tmp/sb, spike/launch_chrome.ps1 running, and api/tests/browser/site served on
host port 8765). Fake data only.
"""
import asyncio
import json
import sys
import types
import urllib.request

sys.path[:0] = ["/tmp/sb", "/tmp/sb/tests/browser"]
# browser_support only uses pytest for fixture decorators; the api image has no pytest.
sys.modules.setdefault("pytest", types.SimpleNamespace(
    fixture=lambda *a, **k: a[0] if a and callable(a[0]) else (lambda f: f)))
import websockets  # noqa: E402
import app.browser_agent as ba  # noqa: E402
from app import shared_browser  # noqa: E402
from browser_support import ScriptedLLM  # noqa: E402

ba._BLOCK_IP_ADDRESSES = False          # the test page is on the host's loopback
ba._PROHIBITED_HOSTS = []
ba._make_browser_llm = lambda: ScriptedLLM()
PAGE = "http://127.0.0.1:8765/human_check.html?check=box"
CDP = shared_browser.cdp_url()


def pages():
    return [t for t in json.loads(urllib.request.urlopen(CDP + "/json/list").read()) if t["type"] == "page"]


async def answer_the_check():
    """You, in your browser: click "I'm a person" on the form's tab."""
    tab = next(t for t in pages() if "human_check.html" in t["url"])
    ws = tab["webSocketDebuggerUrl"].replace("ws://127.0.0.1:9222", CDP.replace("http://", "ws://"))
    async with websockets.connect(ws, max_size=None) as conn:
        await conn.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                                    "params": {"expression": "document.getElementById('person').click()"}}))
        await conn.recv()


async def main():
    before = [t["url"] for t in pages()]
    print("tabs before:", before)
    queue: asyncio.Queue = asyncio.Queue()
    async for event in ba.apply_with_browser(PAGE, {"core_info": {"first_name": "Ada"}}, "", queue):
        if event.get("your_turn"):
            print("YOUR TURN:", event["turn_kind"], "|", event["turn_detail"], "| reason:", event["reason"][:60])
            print("tab in front:", pages()[0]["url"])
            await asyncio.sleep(3)        # time to see it on screen
            await answer_the_check()
            await queue.put("resume")
        elif event.get("your_turn") is False:
            print("back to the agent")
        elif event.get("interactive"):
            print("review:", event["action"][:70])
            await queue.put("skip")
        if event.get("done"):
            print("ended:", event["action"], "| cancelled:", event.get("cancelled"))
            break
    await asyncio.sleep(1)
    print("tabs after:", [t["url"] for t in pages()], "| user's tabs untouched:",
          sorted(t["url"] for t in pages()) == sorted(before))


asyncio.run(main())
