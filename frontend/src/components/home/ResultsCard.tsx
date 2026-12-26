"use client";

import { useState } from "react";
import { buttonClass, Callout, Chip, DateTile, inputClass, labelClass, SectionTitle } from "@/components/ui/kit";
import { shortDate } from "@/lib/format";
import { requestJson, useResource } from "@/lib/store";
import type { AwaitedResult, Results } from "@/lib/types";

const URL = "/api/results";
const STAGE = { interview: "interview", test: "test" } as const;

const post = (path: string, body: object) =>
  requestJson(`${URL}/${path}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

/** The interview's day and the day they said they'd answer: what the reminder is counted from. */
function Dates({ result, busy, onSave }: {
  result: AwaitedResult; busy: boolean; onSave: (happened: string, expected: string) => void;
}) {
  const [happened, setHappened] = useState(result.happened_on ?? "");
  const [expected, setExpected] = useState(result.expected_on ?? "");
  const id = `${result.key}-${result.stage}`;
  return (
    <details className="text-[13px] text-ink-2">
      <summary className="cursor-pointer w-fit">{result.expected_on ? "Change the dates" : "When did they say you'd hear?"}</summary>
      <form className="flex flex-wrap items-end gap-3 pt-3" onSubmit={(e) => { e.preventDefault(); onSave(happened, expected); }}>
        <span className="flex flex-col gap-[6px]">
          <label htmlFor={`${id}-on`} className={labelClass}>Date of the {STAGE[result.stage]}</label>
          <input id={`${id}-on`} type="date" value={happened} onChange={(e) => setHappened(e.target.value)} className={inputClass} />
        </span>
        <span className="flex flex-col gap-[6px]">
          <label htmlFor={`${id}-by`} className={labelClass}>They said you&apos;d hear by</label>
          <input id={`${id}-by`} type="date" value={expected} onChange={(e) => setExpected(e.target.value)} className={inputClass} />
        </span>
        <button type="submit" disabled={busy} className={buttonClass("secondary", "md")}>Save dates</button>
      </form>
    </details>
  );
}

function Overdue({ result, busy, onMark, onDates }: {
  result: AwaitedResult; busy: boolean; onMark: (state: "sent" | "skipped" | "later") => void;
  onDates: (happened: string, expected: string) => void;
}) {
  const [copied, setCopied] = useState<"yes" | "no" | null>(null);
  const what = `${result.company} ${STAGE[result.stage]}`;
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(result.message);
      setCopied("yes");
    } catch {
      setCopied("no");
    }
  };
  return (
    <li className="flex flex-col gap-3 py-[14px] border-t border-divider">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-[14px] font-semibold">{result.company}</span>
        <Chip tone="warn" size="sm">{result.stage === "interview" ? "No answer since your interview" : "No result from your test"}</Chip>
        {result.role && <span className="text-[12.5px] text-ink-3">{result.role}</span>}
      </div>
      <p className="m-0 text-[13px] leading-[1.5] text-ink-2">
        {result.expected_on ? `They said you'd hear by ${shortDate(result.expected_on)}. `
          : result.stage === "interview" && !result.happened_on ? `Their interview email came on ${shortDate(result.since)}. `
          : `That was on ${shortDate(result.happened_on ?? result.since)}. `}
        {result.contact
          ? <>Reply to {result.contact.name === result.contact.email ? "" : `${result.contact.name}, `}{result.contact.email}.</>
          : "They've only written from addresses that don't take replies, so check their careers portal or help page for a contact."}
      </p>
      <p className="m-0 px-3 py-[10px] rounded-[10px] bg-subtle border border-track text-[13px] leading-[1.5] whitespace-pre-line">{result.message}</p>
      <div className="flex flex-wrap items-center gap-2">
        <button type="button" onClick={copy} className={buttonClass("primary", "sm")}>{copied === "yes" ? "Copied" : "Copy message"}</button>
        {result.contact && (
          <a href={`https://mail.google.com/mail/u/0/#all/${encodeURIComponent(result.contact.gmail_id)}`} target="_blank" rel="noopener noreferrer"
            className={buttonClass("secondary", "sm")}>Open their email<span className="sr-only"> (opens in a new tab)</span></a>
        )}
        <button type="button" disabled={busy} onClick={() => onMark("sent")} className={buttonClass("secondary", "sm")}
          aria-label={`I sent a message about the ${what}`}>I sent it</button>
        <button type="button" disabled={busy} onClick={() => onMark("later")} className={buttonClass("secondary", "sm")}
          aria-label={`Remind me about the ${what} in a week`}>Later</button>
        <button type="button" disabled={busy} onClick={() => onMark("skipped")} className={buttonClass("secondary", "sm")}
          aria-label={`Don't remind me about the ${what}`}>Not this one</button>
      </div>
      {copied === "no" && <p role="status" className="m-0 text-[12.5px] text-ink-2">Your browser wouldn&apos;t copy it. Select the text above instead.</p>}
      <Dates key={`${result.happened_on}|${result.expected_on}`} result={result} busy={busy} onSave={onDates} />
    </li>
  );
}

const MARKED = {
  sent: "marked as sent. You won't be reminded about it again",
  later: "put off for a week",
  skipped: "won't be brought up again",
} as const;

/* Interviews and tests with no answer yet: the overdue ones to ask about, then those still in good time. Hidden when
   there are none. */
export default function ResultsCard() {
  const results = useResource<Results>(URL);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [last, setLast] = useState<{ result: AwaitedResult; state: keyof typeof MARKED } | null>(null);

  const run = async (path: string, body: object) => {
    setBusy(true);
    setProblem(null);
    try {
      await post(path, body);
      await results.reload();
      return true;
    } catch (e) {
      setProblem(e instanceof Error ? e.message : "That didn't save. Try again.");
      return false;
    } finally {
      setBusy(false);
    }
  };
  const mark = async (result: AwaitedResult, state: keyof typeof MARKED) => {
    if (await run("mark", { key: result.key, stage: result.stage, state })) setLast({ result, state });
  };
  const dates = (result: AwaitedResult) => (happened: string, expected: string) =>
    run("dates", { key: result.key, stage: result.stage, happened_on: happened || null, expected_on: expected || null });

  if (results.error) return <Callout title="Couldn't load the results you're waiting for">{results.error}</Callout>;
  const { overdue = [], waiting = [], record } = results.data ?? {};
  if (!overdue.length && !waiting.length && !last) return null;

  return (
    <section aria-labelledby="results" className="bg-surface border border-border rounded-card px-5 pt-[18px] pb-2 flex flex-col">
      <div className="flex flex-wrap justify-between items-center gap-2 pb-[14px]">
        <SectionTitle id="results">{overdue.length ? "Result overdue" : "Waiting for a result"}</SectionTitle>
        {!!record?.sent && <span className="text-[13px] text-ink-3">{record.sent} asked about · {record.answered} answered</span>}
      </div>
      {problem && <div className="pb-3"><Callout>{problem}</Callout></div>}
      <ul className="list-none m-0 p-0">
        {overdue.map((r) => (
          <Overdue key={`${r.key}|${r.stage}`} result={r} busy={busy} onMark={(state) => mark(r, state)} onDates={dates(r)} />
        ))}
        {waiting.map((r) => (
          <li key={`${r.key}|${r.stage}`} className="flex items-start gap-[14px] py-3 border-t border-divider">
            <DateTile date={new Date(`${r.remind_on}T12:00:00`)} tint="sky" />
            <div className="flex-1 min-w-0 flex flex-col gap-[4px]">
              <span className="text-[14px] font-semibold">{r.company}</span>
              <span className="text-[12.5px] text-ink-3">
                {r.role ? `${r.role} · ` : ""}{r.stage === "interview" ? "interview" : "test done"}, reminder on {shortDate(r.remind_on)} if there&apos;s no answer
              </span>
              <Dates key={`${r.happened_on}|${r.expected_on}`} result={r} busy={busy} onSave={dates(r)} />
            </div>
          </li>
        ))}
      </ul>
      {last && (
        <p role="status" className="m-0 py-3 border-t border-divider text-[13px] text-ink-2">
          {last.result.company} {MARKED[last.state]}.{" "}
          <button type="button" disabled={busy} className="bg-transparent border-0 p-0 text-[13px] font-medium text-accent-deep underline underline-offset-2 cursor-pointer"
            onClick={async () => { if (await run("mark", { key: last.result.key, stage: last.result.stage, state: "open" })) setLast(null); }}>Undo</button>
        </p>
      )}
    </section>
  );
}
