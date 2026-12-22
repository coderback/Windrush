"use client";

import { useId } from "react";

/** As many characters as the server keeps (tracker.LETTER_REASON_CHARS). */
const MAX = 500;

/** The one thing Windrush can't know about a job: why you want it. The cover letter's first paragraph is built on it. */
export default function LetterReason({ value, onChange, onSave, failed, hint }: {
  value: string; onChange: (v: string) => void; onSave: () => void; failed: boolean; hint: string;
}) {
  const id = useId();
  return (
    <div className="flex flex-col gap-[6px] px-5 py-[14px] border-b border-track">
      <label htmlFor={id} className="text-[13px] font-semibold">
        Why do you want this job? <span className="font-normal text-ink-3">Optional</span>
      </label>
      <textarea id={id} rows={2} maxLength={MAX} value={value} aria-describedby={`${id}-hint`}
        onChange={(e) => onChange(e.target.value)} onBlur={onSave}
        placeholder="A line in your own words, such as a talk you went to or a product of theirs you use"
        className="w-full min-w-0 px-[10px] py-2 border border-border-strong rounded-[9px] bg-surface text-[13px] leading-[1.55] text-ink placeholder:text-ink-3 focus:outline-none focus:border-accent resize-y" />
      <span id={`${id}-hint`} className="text-[12.5px] text-ink-3">{hint}</span>
      {failed && <span role="alert" className="text-[12.5px] text-red">This couldn&apos;t be saved, so autopilot won&apos;t see it.</span>}
    </div>
  );
}
