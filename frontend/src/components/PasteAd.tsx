"use client";

import { useState } from "react";
import { buttonClass } from "./ui/kit";

const LEAST = 200;   // as the API: with less than this there's no ad to read (main._MIN_AD_TEXT)

/** The ad's text pasted in by the user, for a job whose page Windrush can't read (LinkedIn, a site that refuses it). */
export default function PasteAd({ busy, onAd }: { busy: boolean; onAd: (text: string) => void }) {
  const [text, setText] = useState("");
  const [short, setShort] = useState(false);
  return (
    <form aria-label="Paste the ad" className="flex flex-col gap-2 max-w-[72ch]"
      onSubmit={(e) => {
        e.preventDefault();
        const ad = text.trim();
        setShort(ad.length < LEAST);
        if (ad.length >= LEAST) onAd(ad);
      }}>
      <label className="flex flex-col gap-1 text-[12.5px] font-medium">Paste the ad
        <textarea required rows={5} value={text} onChange={(e) => setText(e.target.value)}
          placeholder="Open the posting, copy the whole job description and paste it here"
          className="w-full px-3 py-2 border border-border rounded-control bg-surface text-[13px] leading-[1.5] text-ink outline-none focus:border-accent" />
      </label>
      {short && <p role="alert" className="m-0 text-[13px] text-ink-2">That&apos;s too little to read the job from. Paste the whole ad.</p>}
      <button type="submit" disabled={busy} className={buttonClass("primary", "sm", "self-start")}>Use this ad</button>
    </form>
  );
}
