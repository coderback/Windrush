# Shared browser: day-one test results (2026-12-16)

Setup: Windows 11, Docker Desktop 29.9.2, Google Chrome 147.0.7727.117, browser-use 0.11.13 and
Playwright 1.58.0 inside the running `windrush-api-1` container. Chrome started by
`spike/launch_chrome.ps1`: visible window, dedicated profile (`.spike/chrome-profile`, git-ignored),
`--remote-debugging-port=9222`, no `--enable-automation`, no masking flags. All agent runs used a
scripted model (no LLM calls). No real job site was touched.

| # | Test | Result |
|---|------|--------|
| 1 | Chrome with a dedicated profile opens a debugging port | **Pass.** Listens on 127.0.0.1:9222 only. User agent is plain `Chrome/147` (no "Headless"). No "controlled by automated test software" bar. |
| 2 | Container reaches the host's loopback-only port | **Pass.** `host.docker.internal` → 192.168.65.254, and Docker Desktop forwards it to the host's 127.0.0.1. |
| 3 | Chrome's Host-header check | **Confirmed.** `http://host.docker.internal:9222/json/version` → HTTP 500. By IP (`http://192.168.65.254:9222`) → OK, and the returned WebSocket URL uses the IP, so it connects. `Host: localhost` also passes but returns `ws://localhost/...` (unusable from the container). **Use the resolved IP.** |
| 4 | Playwright `connect_over_cdp` from the container | **Pass.** Opens and closes its own tab; the user's tab is untouched. |
| 5 | `navigator.webdriver` / user agent in the agent's tab | `webdriver = false`, UA `... Chrome/147.0.0.0 Safari/537.36`, with browser-use attached and nothing masked. |
| 6 | browser-use attaches with `BrowserProfile(cdp_url=..., keep_alive=True)` | **Pass.** Runs in a new tab. Tabs the user had open (a real page) stay open through attach, the run, `stop()` and `kill()`. An empty `about:blank` tab was taken over on the first run, so the agent may reuse a blank tab. |
| 7 | `stop()` and `kill()` on an attached Chrome | **Neither closes Chrome.** Chrome and all tabs survive both. But the agent's own tab is left open: Windrush must close its tab itself. |
| 8 | `Agent.pause()` / `resume()` on an attached browser | **Pass.** Paused after step 2; no model calls for 4 s; resumed and finished (5 steps). Pause lands between steps, as expected. browser-use prints a console "Press [Enter] to resume" banner when paused. |
| 9 | browser-use's own `upload_file` with a container path | **Silent failure.** Reports "Successfully uploaded file", but the page receives `spike-cv.pdf` with **0 bytes**: Windows Chrome can't read `/tmp/...` in the container. On a real form this would send an empty CV. |
| 10 | Playwright `set_input_files` over the same CDP connection | **Pass.** The page receives the full 48-byte file (bytes are sent from the container). |

## What this decides

- **The agent can stay in Docker for now.** Connect by resolved IP, never by hostname.
- **Uploads must not use browser-use's `upload_file` as-is.** Override the action to use Playwright
  `set_input_files` (byte injection), or a folder both sides can see. Also add a check that the
  uploaded file's size on the page is > 0, since the stock action reports success either way.
- **`kill()` in the run's `finally` is safe** on an attached browser, but replace it with
  close-own-tab + `stop()` so tabs don't pile up.
- **Security:** with the agent in Docker, Chrome's debugging port is reachable from *every*
  container on this Docker Desktop, not just the API. Acceptable for this spike; the native
  runner (phase 3) removes it. Only run the Windrush Chrome while Windrush is in use.

## Not tested yet

- Uploads on real ATS forms (Greenhouse, Workable, Ashby, Lever, Workday): this would send a file
  to a third-party site, so it needs your go-ahead, ideally with a practice posting.
- Whether real sites challenge this browser more or less than the old headless one.
- Telling the human's clicks apart from the agent's (phase 2).
