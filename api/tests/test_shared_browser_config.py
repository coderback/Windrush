"""The shared-browser settings that don't need a browser (the real-browser tests are in tests/browser)."""
import asyncio
import json

import pytest
from browser_use.utils import match_url_with_domain_pattern

import app.browser_agent as ba
from app import shared_browser


def test_unset_means_the_agent_launches_its_own_browser(monkeypatch):
    monkeypatch.delenv(shared_browser.ENV, raising=False)
    assert shared_browser.cdp_url() is None
    profile = ba._browser_profile()
    assert profile.cdp_url is None and profile.headless is True


def test_a_host_name_is_resolved_to_its_ip(monkeypatch):
    # Chrome's DevTools HTTP endpoints refuse a Host header that isn't an IP or "localhost".
    monkeypatch.setattr(shared_browser.socket, "gethostbyname", lambda host: "192.168.65.254")
    monkeypatch.setenv(shared_browser.ENV, "http://host.docker.internal:9222")
    assert shared_browser.cdp_url() == "http://192.168.65.254:9222"


@pytest.mark.parametrize("given", ["http://localhost:9222", "http://127.0.0.1:9222", "ws://10.0.0.5:9333/devtools/browser/x"])
def test_localhost_and_ips_are_kept(monkeypatch, given):
    monkeypatch.setattr(shared_browser.socket, "gethostbyname", lambda host: pytest.fail("no lookup needed"))
    monkeypatch.setenv(shared_browser.ENV, given)
    assert shared_browser.cdp_url() == given


@pytest.mark.parametrize("given", ["host.docker.internal:9222", "file:///tmp/x", "http://"])
def test_a_malformed_address_is_refused(monkeypatch, given):
    monkeypatch.setenv(shared_browser.ENV, given)
    with pytest.raises(ValueError):
        shared_browser.cdp_url()


def test_attached_profile_keeps_the_users_browser_as_it_is(monkeypatch):
    monkeypatch.setenv(shared_browser.ENV, "http://127.0.0.1:9222")
    profile = ba._browser_profile()
    assert profile.cdp_url == "http://127.0.0.1:9222"
    assert profile.keep_alive is True          # ending a run never closes it
    assert profile.headless is False
    assert profile.viewport is None            # no override: it would resize the user's window
    assert profile.args == []                  # nothing launched, so no flags, masking or otherwise


@pytest.mark.parametrize("url", ["https://mail.google.com/mail/u/0/", "https://outlook.live.com/mail/",
                                 "https://www.linkedin.com/jobs/view/1", "https://linkedin.com/feed"])
def test_the_shared_browser_keeps_the_agent_out_of_inboxes_and_linkedin(monkeypatch, url):
    monkeypatch.setenv(shared_browser.ENV, "http://127.0.0.1:9222")
    blocked = ba._browser_profile().prohibited_domains
    assert any(match_url_with_domain_pattern(url, pattern) for pattern in blocked)


def test_the_headless_browser_is_not_given_the_shared_browsers_extra_blocks(monkeypatch):
    monkeypatch.delenv(shared_browser.ENV, raising=False)
    assert not any("linkedin" in p for p in ba._browser_profile().prohibited_domains)


def test_the_loading_animation_is_kept_off_an_attached_browsers_tabs():
    from browser_use.browser.watchdogs.aboutblank_watchdog import AboutBlankWatchdog
    show = AboutBlankWatchdog._show_dvd_screensaver_on_about_blank_tabs
    assert getattr(show, "_windrush_quiet", False)
    shared_browser.install_quiet_blank_tabs()
    assert AboutBlankWatchdog._show_dvd_screensaver_on_about_blank_tabs is show


def test_the_upload_fix_is_installed_once():
    from browser_use.browser.watchdogs.default_action_watchdog import DefaultActionWatchdog
    handler = DefaultActionWatchdog.on_UploadFileEvent
    assert getattr(handler, "_windrush_upload_fix", False)
    assert handler.__name__ == "on_UploadFileEvent"   # browser-use binds handlers by name
    shared_browser.install_upload_fix()
    assert DefaultActionWatchdog.on_UploadFileEvent is handler


def test_an_attached_session_is_not_taken_for_one_the_agent_launched(monkeypatch):
    # browser-use takes a session given no address of its own as launched by it: uploads by path, forgets the address.
    monkeypatch.setenv(shared_browser.ENV, "http://127.0.0.1:9222")
    session = ba._browser_session()
    assert session.is_local is False and session.cdp_url == "http://127.0.0.1:9222"
    monkeypatch.delenv(shared_browser.ENV)
    assert ba._browser_session().is_local is True


def test_the_task_says_what_is_never_the_agents_to_do():
    import app.browser_agent as ba
    watched = ba._build_task("https://x.example/job", {}, "", "", "", "", can_hand_over=True)
    assert "call hand_over_to_user" in watched and "a check that you're a person" in watched
    alone = ba._build_task("https://x.example/job", {}, "", "", "", "")
    assert "hand_over_to_user" not in alone
    assert "Never try to get past a check that you're a person" in alone and "success=false" in alone


def _answering(body: bytes, status: int = 200) -> str:
    """A local server answering /json/version with `body`, as a browser's DevTools port does; returns its address."""
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}"


def test_status_without_the_setting_is_the_hidden_browser(monkeypatch):
    monkeypatch.delenv(shared_browser.ENV, raising=False)
    assert shared_browser.status() == {"mode": "hidden", "connected": True, "browser": "", "detail": ""}


def test_status_of_a_browser_that_answers(monkeypatch):
    monkeypatch.setenv(shared_browser.ENV, _answering(b'{"Browser": "Chrome/131.0.6778.86"}'))
    assert shared_browser.status() == {"mode": "shared", "connected": True, "browser": "Chrome/131.0.6778.86",
                                       "detail": ""}


def test_status_of_a_browser_that_isnt_open(monkeypatch):
    import socket
    with socket.socket() as s:                  # a port nothing listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setenv(shared_browser.ENV, f"http://127.0.0.1:{port}")
    found = shared_browser.status()
    assert found["mode"] == "shared" and not found["connected"] and "Nothing answered" in found["detail"]


@pytest.mark.parametrize("answer", [(b"not json", 200), (b"{}", 500)])
def test_status_of_something_else_at_the_address(monkeypatch, answer):
    monkeypatch.setenv(shared_browser.ENV, _answering(*answer))
    found = shared_browser.status()
    assert not found["connected"] and found["detail"].startswith("Something answered at its address")


def test_status_of_a_wrong_setting(monkeypatch):
    monkeypatch.setenv(shared_browser.ENV, "host.docker.internal:9222")
    found = shared_browser.status()
    assert not found["connected"] and found["detail"].startswith("Its address can't be used") and "DevTools address" in found["detail"]


def test_the_status_endpoint(client, monkeypatch):
    monkeypatch.setenv(shared_browser.ENV, _answering(b'{"Browser": "Chrome/131.0.6778.86"}'))
    assert client.get("/browser/status").json()["connected"] is True
    monkeypatch.delenv(shared_browser.ENV)
    assert client.get("/browser/status").json()["mode"] == "hidden"


def _browser_closing_slowly(monkeypatch, lists_until_gone: int) -> list[str]:
    """A browser that says "Target is closing" at once but lists the tab for a while longer; returns what it's asked."""
    asked: list[str] = []

    def http(cdp, path):
        asked.append(path)
        if path.startswith("/json/close/"):
            return b"Target is closing"
        tabs = ["users"] + (["agents"] if asked.count("/json/list") <= lists_until_gone else [])
        return json.dumps([{"id": t, "type": "page"} for t in tabs]).encode()

    monkeypatch.setattr(ba, "_devtools_http", http)
    return asked


def test_closing_the_agents_tab_waits_until_it_has_gone(monkeypatch):
    asked = _browser_closing_slowly(monkeypatch, lists_until_gone=3)
    asyncio.run(ba._close_tabs("http://127.0.0.1:9222", {"agents"}))
    assert asked == ["/json/close/agents"] + ["/json/list"] * 4      # never the user's tab, and not after it's gone


def test_a_tab_that_wont_close_doesnt_hold_the_run_up(monkeypatch, caplog):
    monkeypatch.setattr(ba, "_TAB_CLOSE_S", 0.2)
    _browser_closing_slowly(monkeypatch, lists_until_gone=10_000)
    asyncio.run(asyncio.wait_for(ba._close_tabs("http://127.0.0.1:9222", {"agents"}), 5))
    assert "still open" in caplog.text


def test_with_no_tab_to_close_the_browser_isnt_asked(monkeypatch):
    asked = _browser_closing_slowly(monkeypatch, lists_until_gone=0)
    asyncio.run(ba._close_tabs("http://127.0.0.1:9222", set()))
    assert asked == []
