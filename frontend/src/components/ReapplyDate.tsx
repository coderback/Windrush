"use client";

import { useState } from "react";
import { buttonClass, Callout, inputClass, labelClass } from "@/components/ui/kit";
import { shortDate } from "@/lib/format";
import { requestJson, useResource } from "@/lib/store";
import type { Reapply } from "@/lib/types";

const urlFor = (company: string) => `/api/reapply?company=${encodeURIComponent(company)}`;

function Source({ found }: { found: Reapply }) {
  if (!found.url) return null;
  return (
    <a href={found.url} target="_blank" rel="noopener noreferrer" className="text-accent-deep underline underline-offset-2 w-fit">
      {found.from === "employer" ? `${found.company}'s rule` : "The page you saved"}<span className="sr-only"> (opens in a new tab)</span>
    </a>
  );
}

/** On a job's page: a warning when its employer turned the user down too recently to apply again. */
export function ReapplyWarning({ company }: { company: string }) {
  const { data } = useResource<{ found: Reapply | null }>(company ? urlFor(company) : null);
  const found = data?.found;
  if (!found?.early || !found.date) return null;
  return (
    <Callout tone="warn" title={`Too soon to apply to ${company} again`}>
      They turned you down on {shortDate(found.rejected_on)}. You can reapply from {shortDate(found.date)}.{" "}
      {found.from === "employer" && found.rule ? `${found.rule.says} ` : "That's the date you saved. "}
      <Source found={found} />
    </Callout>
  );
}

/** On a rejected application: when the user can apply to that employer again, theirs to set. */
export default function ReapplyDate({ company }: { company: string }) {
  const { data, error, reload } = useResource<{ found: Reapply | null }>(company ? urlFor(company) : null);
  const found = data?.found;
  if (error) return <Callout title="Couldn't load the reapply date">{error}</Callout>;
  if (!found) return null;
  return <Editor key={`${found.from}|${found.date}|${found.url}`} company={company} found={found} reload={reload} />;
}

function Editor({ company, found, reload }: { company: string; found: Reapply; reload: () => Promise<unknown> }) {
  const [day, setDay] = useState(found.date ?? "");
  const [link, setLink] = useState(found.url);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);

  const save = async (date: string | null, url: string) => {
    setBusy(true);
    setProblem(null);
    try {
      await requestJson("/api/reapply", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ company, date, url }) });
      await reload();
    } catch (e) {
      setProblem(e instanceof Error ? e.message : "That didn't save. Try again.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <section aria-label="When you can reapply" className="flex flex-col gap-[10px]">
      <span className="text-[13px] font-semibold">
        {found.date ? `You can reapply from ${shortDate(found.date)}` : "When can you reapply?"}
      </span>
      <div className="flex flex-col gap-1 text-[13px] leading-[1.5] text-ink-2">
        {found.from === "employer" && found.rule ? (
          <span>{found.rule.says} Checked {shortDate(found.rule.checked)}.</span>
        ) : found.from === "you" ? <span>You saved this date.</span>
          : <span>Windrush doesn&apos;t know {company}&apos;s rule. If their careers page gives a waiting time, save the date here and you&apos;ll be warned before applying too soon.</span>}
        <Source found={found} />
      </div>
      <details className="text-[13px] text-ink-2">
        <summary className="cursor-pointer w-fit">{found.date ? "Change the date" : "Add a date"}</summary>
        <form className="flex flex-col gap-3 pt-3" onSubmit={(e) => { e.preventDefault(); save(day || null, day ? link : ""); }}>
          <span className="flex flex-col gap-[6px]">
            <label htmlFor="reapply-from" className={labelClass}>You can reapply from</label>
            <input id="reapply-from" type="date" required value={day} onChange={(e) => setDay(e.target.value)} className={inputClass} />
          </span>
          <span className="flex flex-col gap-[6px]">
            <label htmlFor="reapply-link" className={labelClass}>Link to the employer&apos;s own page (optional)</label>
            <input id="reapply-link" type="url" value={link} onChange={(e) => setLink(e.target.value)} placeholder="https://" className={inputClass} />
          </span>
          <span className="flex flex-wrap gap-2">
            <button type="submit" disabled={busy} className={buttonClass("secondary", "sm")}>Save date</button>
            {found.from === "you" && (
              <button type="button" disabled={busy} onClick={() => save(null, "")} className={buttonClass("quiet", "sm")}>Remove my date</button>
            )}
          </span>
        </form>
      </details>
      {problem && <Callout>{problem}</Callout>}
    </section>
  );
}
