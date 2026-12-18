"use client";

import { useEffect } from "react";
import { load, useResource } from "@/lib/store";
import { buttonClass, cx, Spinner } from "./ui/kit";

/** As shared_browser.status: which browser the agent works in, and whether yours can be reached now. */
export interface BrowserState {
  mode: "hidden" | "shared";
  connected: boolean;
  browser: string;
  detail: string;
}

const STATUS_URL = "/api/browser/status";
const RECHECK_MS = 5_000;

/** The agent's browser, rechecked every few seconds while your Windrush browser can't be reached. */
export function useBrowserStatus() {
  const status = useResource<BrowserState>(STATUS_URL, { staleMs: RECHECK_MS });
  const waiting = status.data?.mode === "shared" && !status.data.connected;
  useEffect(() => {
    if (!waiting) return;
    const timer = setInterval(() => { load(STATUS_URL, { force: true }).catch(() => {}); }, RECHECK_MS);
    return () => clearInterval(timer);
  }, [waiting]);
  return status;
}

/** "Chrome/131.0.6778.86" → "Chrome 131". */
function shortName(browser: string): string {
  const [name, version] = browser.split("/");
  return version ? `${name} ${version.split(".")[0]}` : name;
}

export default function BrowserStatus({ className }: { className?: string }) {
  const { data, refreshing, reload } = useBrowserStatus();
  if (!data) return null;              // still asking, or the check itself failed: nothing to say yet

  const { mode, connected, browser, detail } = data;
  const tone = mode === "hidden" ? "neutral" : connected ? "ok" : "warn";
  const title = mode === "hidden" ? "Hidden browser"
    : connected ? "Your Windrush browser · Connected" : "Your Windrush browser isn't open";
  const about = mode === "hidden"
    ? "The agent works in a private browser of its own. You watch it here and can click in on the live view."
    : connected
      ? `${browser ? `${shortName(browser)}. ` : ""}The agent opens the form in a tab of its own there. Sign-ins and "are you a person" checks are yours to do in that window.`
      : `${detail} Start it with spike\\launch_chrome.ps1; this updates by itself.`;

  return (
    <div role="status" aria-live="polite" className={cx(
      "flex items-start gap-3 px-[14px] py-3 rounded-inner border text-[13px] max-w-[620px]",
      tone === "ok" && "border-border bg-surface",
      tone === "neutral" && "border-border bg-subtle",
      tone === "warn" && "border-amber-line-3 bg-amber-wash-2",
      className)}>
      <span aria-hidden="true" className={cx("mt-[5px] w-[9px] h-[9px] rounded-full shrink-0",
        tone === "ok" && "bg-accent", tone === "neutral" && "bg-stone", tone === "warn" && "bg-amber")} />
      <span className="flex-1 min-w-0 flex flex-col gap-[2px]">
        <span className={cx("font-semibold", tone === "warn" ? "text-amber-ink" : "text-ink")}>{title}</span>
        <span className={cx("leading-[1.5]", tone === "warn" ? "text-amber-ink" : "text-ink-2")}>{about}</span>
      </span>
      {tone === "warn" && (
        <button type="button" onClick={() => { reload().catch(() => {}); }} disabled={refreshing}
          className={buttonClass("secondary", "xs", "shrink-0")}>
          {refreshing ? <Spinner /> : null}Check again
        </button>
      )}
    </div>
  );
}
