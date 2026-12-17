"""
Day-one spike, part 2 (run like attach_test.py):
  a. Does attaching close tabs the user has open? Opens two "user" tabs (a real page and a
     blank tab) before attaching, and lists tabs after each stage.
  b. browser-use's own upload_file action with a container path, on a served page.
"""
import asyncio
import json
import re
import socket
import urllib.request

from browser_use import Agent, BrowserProfile, BrowserSession
from browser_use.llm.views import ChatInvokeCompletion

IP = socket.gethostbyname("host.docker.internal")
CDP = f"http://{IP}:9222"
PDF = "/tmp/spike-cv.pdf"
UPLOAD_PAGE = "http://localhost:8765/upload.html"


def host_tabs() -> list[str]:
    raw = urllib.request.urlopen(f"{CDP}/json/list", timeout=5).read()
    return [t["url"][:50] for t in json.loads(raw) if t["type"] == "page"]


def open_user_tab(url: str):
    req = urllib.request.Request(f"{CDP}/json/new?{url}", method="PUT")
    urllib.request.urlopen(req, timeout=5).read()


def _with_defaults(model_cls, data: dict):
    for name, field in model_cls.model_fields.items():
        if name not in data and field.is_required():
            ann = field.annotation
            data[name] = ([] if getattr(ann, "__origin__", None) is list
                          else "" if ann is str else False if ann is bool else None)
    return model_cls.model_validate(data)


class StepLLM:
    model = "scripted"
    _verified_api_keys = True
    provider = property(lambda self: "scripted")
    name = property(lambda self: "scripted")
    model_name = property(lambda self: "scripted")

    def __init__(self, steps):
        self.steps = list(steps)

    async def ainvoke(self, messages, output_format=None, **kwargs):
        text = "\n".join(str(getattr(m, "text", "") or getattr(m, "content", "")) for m in messages)
        if output_format is None:
            return ChatInvokeCompletion(completion="ok", usage=None)
        if "action" not in output_format.model_fields:
            return ChatInvokeCompletion(completion=_with_defaults(output_format, {}), usage=None)
        step = self.steps.pop(0) if self.steps else {"done": {"text": "finished", "success": True}}
        if callable(step):
            step = step(text)
        return ChatInvokeCompletion(completion=_with_defaults(output_format, {"action": [step]}), usage=None)


def upload_step(text: str):
    lines = [ln for ln in text.splitlines() if "file" in ln.lower() and "[" in ln]
    print("   DOM lines mentioning file:", [ln.strip()[:90] for ln in lines][:4])
    m = re.search(r"\[(\d+)\]<input[^\n]*file", text) or re.search(r"\[(\d+)\][^\n]*(?:type=file|id=f\b)", text)
    return {"upload_file": {"index": int(m.group(1)) if m else 1, "path": PDF}}


async def main():
    with open(PDF, "wb") as f:
        f.write(b"%PDF-1.4\n% spike test file, not a real CV\n%%EOF\n")
    open_user_tab("https://example.org/")
    await asyncio.sleep(2)
    print("a. user tabs before attach:", host_tabs())

    session = BrowserSession(browser_profile=BrowserProfile(cdp_url=CDP, keep_alive=True))
    await session.start()
    await asyncio.sleep(1)
    print("a. after attach:", host_tabs())

    llm = StepLLM([
        {"navigate": {"url": UPLOAD_PAGE, "new_tab": True}},
        upload_step,
        {"evaluate": {"code": "document.title"}},
    ])
    agent = Agent(task="spike upload", llm=llm, browser_session=session, use_vision=False, use_judge=False,
                  directly_open_url=False, available_file_paths=[PDF])
    h = await asyncio.wait_for(agent.run(max_steps=6), timeout=90)
    print("b. browser-use upload_file:", [(r.error or r.extracted_content or "")[:160] for r in h.action_results()])
    print("a. during run:", host_tabs())

    await session.stop()
    await asyncio.sleep(1)
    print("a. after stop():", host_tabs())


asyncio.run(main())
