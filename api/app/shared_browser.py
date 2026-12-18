"""
The shared browser: a real, visible browser on the user's machine (the Windrush desktop app's browser
pane, or a Chrome started for Windrush with its own profile) that the agent attaches to over CDP,
instead of a headless Chromium it launches inside this container. The user sees every step, can click
in at any time, and does sign-ins and "are you a person" checks themselves, as in any browser.

Turned on by WINDRUSH_BROWSER_CDP, the browser's DevTools address as seen from the API, e.g.
http://host.docker.internal:9222. Unset, the agent launches its own headless browser as before.

Also here: uploads that work when the browser is on another machine than the file. Chrome's
DOM.setFileInputFiles takes a PATH that the BROWSER opens, so a Windows Chrome given a container path
puts an EMPTY file on the form and reports success (measured: 0 bytes). For an attached browser the
file's bytes are sent instead, the way Playwright does for a remote browser, and in either mode the
page is read back to check it holds the whole file.
"""
from __future__ import annotations

import base64
import ipaddress
import logging
import mimetypes
import os
import socket
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

ENV = "WINDRUSH_BROWSER_CDP"
# What Playwright allows for a file sent to a remote browser; a CV or cover letter is far smaller.
MAX_UPLOAD_BYTES = 50 * 1024 * 1024


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def cdp_url() -> str | None:
    """
    The attached browser's DevTools address, or None to launch a headless browser. A host NAME is
    resolved to its IP: Chrome's DevTools HTTP endpoints refuse any Host header but an IP or
    "localhost" (measured: host.docker.internal gets HTTP 500, its IP works).
    """
    raw = os.environ.get(ENV, "").strip()
    if not raw:
        return None
    url = urlparse(raw)
    if url.scheme not in ("http", "https", "ws", "wss") or not url.hostname:
        raise ValueError(f"{ENV} must be a DevTools address like http://host.docker.internal:9222")
    host = url.hostname
    if host != "localhost" and not _is_ip(host):
        host = socket.gethostbyname(host)
    if ":" in host:          # an IPv6 literal goes back in brackets
        host = f"[{host}]"
    netloc = f"{host}:{url.port}" if url.port else host
    return url._replace(netloc=netloc).geturl()


# Runs with `this` = the <input type=file>. Builds the File from its bytes, puts it on the input and
# fires the events a person's pick fires, so the page's own upload code runs. Returns what the input holds.
_PUT_FILE_JS = r"""function (name, type, b64) {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  const dt = new DataTransfer();
  dt.items.add(new File([bytes], name, { type, lastModified: Date.now() }));
  this.files = dt.files;
  this.dispatchEvent(new Event('input', { bubbles: true, composed: true }));
  this.dispatchEvent(new Event('change', { bubbles: true }));
  return this.files && this.files.length ? this.files[0].size : -1;
}"""

_HELD_SIZE_JS = "function () { return this.files && this.files.length ? this.files[0].size : -1; }"


async def _call_on_input(cdp_client, session_id, backend_node_id: int, js: str, args: list) -> int:
    node = await cdp_client.send.DOM.resolveNode(params={"backendNodeId": backend_node_id}, session_id=session_id)
    object_id = node["object"]["objectId"]
    result = await cdp_client.send.Runtime.callFunctionOn(
        params={"objectId": object_id, "functionDeclaration": js, "arguments": [{"value": a} for a in args],
                "returnByValue": True, "awaitPromise": False},
        session_id=session_id)
    if result.get("exceptionDetails"):
        raise RuntimeError(str(result["exceptionDetails"].get("text") or "the page refused the file"))
    return int(result.get("result", {}).get("value", -1))


async def put_file_bytes(cdp_client, session_id, backend_node_id: int, path: str) -> int:
    """Puts the file at `path` (read here, not by the browser) on the file input; returns the size it holds."""
    with open(path, "rb") as f:
        data = f.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError("the file is over 50 MB")
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    return await _call_on_input(cdp_client, session_id, backend_node_id, _PUT_FILE_JS,
                                [os.path.basename(path), mime, base64.b64encode(data).decode("ascii")])


async def held_size(cdp_client, session_id, backend_node_id: int) -> int:
    """Size of the file the input holds now, -1 for none."""
    return await _call_on_input(cdp_client, session_id, backend_node_id, _HELD_SIZE_JS, [])


def status(timeout: float = 2.0) -> dict:
    """
    Which browser the agent uses, for the web app: {mode, connected, browser, detail}. mode "hidden" is the browser it
    launches itself (always there); "shared" is the user's Windrush browser, `connected` when its DevTools address
    answers now, with `browser` its name and version ("Chrome/131.0…"), else `detail` says why not.
    """
    import json
    import urllib.error
    import urllib.request
    if not os.environ.get(ENV, "").strip():
        return {"mode": "hidden", "connected": True, "browser": "", "detail": ""}
    try:
        cdp = cdp_url()
    except (ValueError, OSError) as exc:        # the setting itself is wrong, or its host name doesn't resolve
        return {"mode": "shared", "connected": False, "browser": "", "detail": f"Its address can't be used: {exc}"}
    try:
        with urllib.request.urlopen(cdp.rstrip("/") + "/json/version", timeout=timeout) as resp:
            version = json.loads(resp.read())
        return {"mode": "shared", "connected": True, "browser": str(version.get("Browser") or ""), "detail": ""}
    except urllib.error.HTTPError as exc:     # it answered, with an error
        detail = f"Something answered at its address, but not as a browser does (HTTP {exc.code})."
    except (urllib.error.URLError, OSError, TimeoutError):
        detail = "Nothing answered at its address: it isn't open, or was opened without Windrush's settings."
    except Exception as exc:                    # it answered, but not as a browser does
        detail = f"Something answered at its address, but not as a browser does ({type(exc).__name__})."
    return {"mode": "shared", "connected": False, "browser": "", "detail": detail}


def open_tab(cdp: str) -> str:
    """Opens a blank tab in the browser at `cdp` for the agent to work in; returns its id. Its own tab, because
    browser-use otherwise starts in the first open tab, which in the shared browser is the user's."""
    import json
    import urllib.request
    request = urllib.request.Request(cdp.rstrip("/") + "/json/new?about:blank", method="PUT")
    with urllib.request.urlopen(request, timeout=5) as resp:
        return json.loads(resp.read())["id"]


def install_quiet_blank_tabs() -> None:
    """
    browser-use draws a bouncing "loading" animation on every about:blank tab of the browser it drives. In the
    shared browser those can be the user's own tabs, so for an attached browser it draws nothing. Idempotent.
    """
    from browser_use.browser.watchdogs.aboutblank_watchdog import AboutBlankWatchdog

    original = AboutBlankWatchdog._show_dvd_screensaver_on_about_blank_tabs
    if getattr(original, "_windrush_quiet", False):
        return

    async def show(self) -> None:
        if self.browser_session.is_local:
            await original(self)

    show._windrush_quiet = True
    AboutBlankWatchdog._show_dvd_screensaver_on_about_blank_tabs = show


def install_upload_fix() -> None:
    """
    Swaps browser-use's upload handler (DefaultActionWatchdog.on_UploadFileEvent) for one that sends the
    bytes to an attached browser and, in every mode, fails unless the input then holds the whole file.
    Handlers are bound when a session starts, so this runs before any BrowserSession is made. Idempotent.
    """
    from browser_use.browser.views import BrowserError
    from browser_use.browser.watchdogs.default_action_watchdog import DefaultActionWatchdog

    original = DefaultActionWatchdog.on_UploadFileEvent
    if getattr(original, "_windrush_upload_fix", False):
        return

    async def on_UploadFileEvent(self, event) -> None:  # noqa: N802 (browser-use binds handlers by this name)
        session = self.browser_session
        node = event.node
        if not session.is_file_input(node):
            msg = "Upload failed - that element is not a file input."
            raise BrowserError(message=msg, long_term_memory=msg)
        if not os.path.isfile(event.file_path) or os.path.getsize(event.file_path) == 0:
            msg = "Upload failed - the file to upload is missing or empty."
            raise BrowserError(message=msg, long_term_memory=msg)
        expected = os.path.getsize(event.file_path)
        session_id = await self._get_session_id_for_element(node)
        cdp_client = session.cdp_client
        try:
            if session.is_local:
                await original(self, event)       # the browser runs here and opens the path itself
                held = await held_size(cdp_client, session_id, node.backend_node_id)
            else:
                held = await put_file_bytes(cdp_client, session_id, node.backend_node_id, event.file_path)
        except BrowserError:
            raise
        except Exception as exc:
            msg = f"Upload failed - {exc}"
            raise BrowserError(message=msg, long_term_memory=msg) from exc
        if held != expected:
            # Never the file's name or path in logs: it carries the candidate's name.
            logger.warning("upload: the input holds %d bytes, not %d", held, expected)
            msg = ("Upload failed - the page got an empty or partial file. Try the upload again on the box's own "
                   "upload button.")
            raise BrowserError(message=msg, long_term_memory=msg)

    on_UploadFileEvent._windrush_upload_fix = True
    DefaultActionWatchdog.on_UploadFileEvent = on_UploadFileEvent
