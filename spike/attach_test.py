"""
Day-one spike, run inside the API container against a Chrome on the Windows host
(started by launch_chrome.ps1):

    docker exec -i windrush-api-1 python - < spike/attach_test.py

Checks, with a scripted LLM (no model calls):
  1. browser-use 0.11.13 attaches with cdp_url, works in its own tab, and stop() leaves
     Chrome and the user's tabs open.
  2. navigator.webdriver and the user agent in the agent's tab.
  3. Agent.pause()/resume() on the attached browser.
  4. CV upload: browser-use's own upload action (container path) vs Playwright byte injection.
"""
import asyncio
import json
import socket
import urllib.request

from browser_use import Agent, BrowserProfile, BrowserSession, Tools
from browser_use.llm.views import ChatInvokeCompletion

IP = socket.gethostbyname("host.docker.internal")
CDP = f"http://{IP}:9222"
PDF = "/tmp/spike-cv.pdf"
UPLOAD_PAGE = ("data:text/html,<title>upload</title><input type=file id=f "
               "onchange=\"document.title='got:'+this.files[0].name+':'+this.files[0].size\">")


def host_tabs() -> list[str]:
    raw = urllib.request.urlopen(f"{CDP}/json/list", timeout=5).read()
    return [t["url"][:60] for t in json.loads(raw) if t["type"] == "page"]


def _with_defaults(model_cls, data: dict):
    for name, field in model_cls.model_fields.items():
        if name not in data and field.is_required():
            ann = field.annotation
            data[name] = ([] if getattr(ann, "__origin__", None) is list
                          else "" if ann is str else False if ann is bool else None)
    return model_cls.model_validate(data)


class StepLLM:
    """Plays a fixed list of actions, one per step, then done."""
    model = "scripted"
    _verified_api_keys = True
    provider = property(lambda self: "scripted")
    name = property(lambda self: "scripted")
    model_name = property(lambda self: "scripted")

    def __init__(self, steps):
        self.steps = list(steps)
        self.calls = 0
        self.last_text = ""

    async def ainvoke(self, messages, output_format=None, **kwargs):
        self.last_text = "\n".join(str(getattr(m, "text", "") or getattr(m, "content", "")) for m in messages)
        if output_format is None:
            return ChatInvokeCompletion(completion="ok", usage=None)
        if "action" not in output_format.model_fields:
            return ChatInvokeCompletion(completion=_with_defaults(output_format, {}), usage=None)
        self.calls += 1
        step = self.steps.pop(0) if self.steps else {"done": {"text": "finished", "success": True}}
        if callable(step):
            step = step(self.last_text)
        return ChatInvokeCompletion(completion=_with_defaults(output_format, {"action": [step]}), usage=None)


def file_input_index(text: str):
    import re
    m = re.search(r"\[(\d+)\]<input[^\n]*type=file", text)
    return int(m.group(1)) if m else 0


async def main():
    with open(PDF, "wb") as f:
        f.write(b"%PDF-1.4\n% spike test file, not a real CV\n%%EOF\n")

    print("CDP", CDP)
    print("1. host tabs before:", host_tabs())

    session = BrowserSession(browser_profile=BrowserProfile(cdp_url=CDP, keep_alive=True))
    await session.start()

    # --- attach, own tab, pause/resume -------------------------------------------------
    llm = StepLLM([
        {"navigate": {"url": "https://example.com", "new_tab": True}},
        {"wait": {"seconds": 1}},
        {"evaluate": {"code": "(()=>JSON.stringify({webdriver: navigator.webdriver, ua: navigator.userAgent.slice(-45)}))()"}},
        {"wait": {"seconds": 1}},
    ])
    agent = Agent(task="spike", llm=llm, browser_session=session, use_vision=False, use_judge=False,
                  directly_open_url=False)
    run = asyncio.create_task(agent.run(max_steps=8))
    while llm.calls < 2:
        await asyncio.sleep(0.1)
    agent.pause()
    paused_at = llm.calls
    await asyncio.sleep(4)
    print("3. pause: model calls at pause", paused_at, "after 4s paused", llm.calls,
          "(no progress while paused)" if llm.calls <= paused_at + 1 else "(KEPT GOING)")
    agent.resume()
    history = await asyncio.wait_for(run, timeout=60)
    print("3. resume: finished =", history.is_done(), "steps =", len(history.history))
    for r in history.action_results():
        if r.extracted_content and "webdriver" in r.extracted_content:
            print("2. in agent tab:", r.extracted_content[-120:])
    print("1. host tabs while attached:", host_tabs())

    # --- upload with browser-use's own action (container path) -------------------------
    llm2 = StepLLM([
        {"navigate": {"url": UPLOAD_PAGE, "new_tab": False}},
        lambda text: {"upload_file": {"index": file_input_index(text), "path": PDF}},
        {"evaluate": {"code": "document.title"}},
    ])
    agent2 = Agent(task="spike upload", llm=llm2, browser_session=session, use_vision=False, use_judge=False,
                   directly_open_url=False, available_file_paths=[PDF])
    h2 = await asyncio.wait_for(agent2.run(max_steps=6), timeout=60)
    outs = [(r.error or r.extracted_content or "")[:140] for r in h2.action_results()]
    print("4a. browser-use upload_file:", outs)

    # --- detach ------------------------------------------------------------------------
    await session.stop()
    await asyncio.sleep(1)
    print("1. host tabs after stop():", host_tabs())

    # --- upload with Playwright byte injection over the same CDP -------------------------
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        b = await pw.chromium.connect_over_cdp(CDP)
        page = await b.contexts[0].new_page()
        await page.goto(UPLOAD_PAGE)
        await page.set_input_files("#f", PDF)
        await asyncio.sleep(0.5)
        print("4b. playwright set_input_files ->", await page.title())
        await page.close()
    print("1. host tabs at end:", host_tabs())


asyncio.run(main())
