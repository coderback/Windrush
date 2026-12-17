"""The shared-browser settings that don't need a browser (the real-browser tests are in tests/browser)."""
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
