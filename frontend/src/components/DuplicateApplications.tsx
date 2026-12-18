"use client";

import { useState } from "react";
import SlideOver from "@/components/ui/SlideOver";
import { buttonClass, Callout, Spinner, StatusChip } from "@/components/ui/kit";
import { load, requestJson, useResource } from "@/lib/store";
import { shortDate } from "@/lib/format";
import type { Application } from "@/lib/types";

const GROUPS = "/api/applications/duplicates";

type Row = Pick<Application, "id" | "company" | "job_title" | "job_url" | "status" | "date_applied" | "created_at" | "location">;

/** Applications that are one job tracked more than once (GET /applications/duplicates). */
interface DuplicateGroup {
  key: string;
  why: string;
  keep: string;
  applications: Row[];
}

function host(url: string | null | undefined): string {
  try {
    return url ? new URL(url).hostname.replace(/^www\./, "") : "";
  } catch {
    return "";
  }
}

/** One job tracked more than once: the user picks the one to keep and the others are merged into it (their history,
    emails and documents go with it), or says they're different jobs. Nothing is merged without them. */
export default function DuplicateApplications({ onChanged }: { onChanged: () => void }) {
  const groups = useResource<{ groups: DuplicateGroup[] }>(GROUPS);
  const [open, setOpen] = useState(false);
  const list = groups.data?.groups ?? [];
  if (!list.length) return null;
  const extra = list.reduce((n, g) => n + g.applications.length - 1, 0);

  const changed = async () => {
    await load(GROUPS, { force: true }).catch(() => undefined);
    onChanged();
  };

  return (
    <>
      <Callout tone="warn" title={`${list.length} ${list.length === 1 ? "job is" : "jobs are"} in your applications more than once`}
        action={
          <span>
            <button type="button" onClick={() => setOpen(true)} className={buttonClass("secondary", "sm")}>Review them</button>
          </span>
        }>
        {extra} {extra === 1 ? "entry is" : "entries are"} the same job as another: the same posting, or the same title at the
        same employer spelt differently. Merge them so each job is tracked once.
      </Callout>
      <SlideOver open={open} onClose={() => setOpen(false)} label="Applications tracked more than once"
        header={
          <div className="flex flex-col gap-1">
            <span className="text-[17px] font-semibold">Tracked more than once</span>
            <span className="text-[13px] text-ink-2">Choose the one to keep: the others are merged into it, with their history, emails and documents.</span>
          </div>
        }>
        {list.map((g) => <Group key={g.key} group={g} onDone={changed} />)}
      </SlideOver>
    </>
  );
}

function Group({ group, onDone }: { group: DuplicateGroup; onDone: () => Promise<void> }) {
  const [keep, setKeep] = useState(group.keep);
  const [busy, setBusy] = useState<"merge" | "different" | null>(null);
  const [error, setError] = useState<string | null>(null);

  const act = async (what: "merge" | "different") => {
    setBusy(what);
    setError(null);
    try {
      const ids = group.applications.map((a) => a.id);
      await requestJson(what === "merge" ? "/api/applications/merge" : "/api/applications/duplicates/dismiss", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(what === "merge" ? { keep, drop: ids.filter((id) => id !== keep) } : { ids }),
      });
      await onDone();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't do that.");
      setBusy(null);
    }
  };

  return (
    <fieldset className="m-0 p-0 border-0 flex flex-col gap-2">
      <legend className="text-[12px] font-medium text-ink-3 uppercase tracking-[0.04em] mb-1">{group.why}</legend>
      {group.applications.map((a) => (
        <label key={a.id} className="flex gap-3 items-start p-3 border border-border rounded-card bg-surface cursor-pointer has-[:checked]:border-accent">
          <input type="radio" name={`keep-${group.key}`} checked={keep === a.id} onChange={() => setKeep(a.id)} className="mt-1" />
          <span className="flex-1 min-w-0 flex flex-col gap-1">
            <span className="text-[13.5px] font-medium text-ink">{a.job_title}</span>
            <span className="text-[12.5px] text-ink-2">
              {a.company}{a.location ? ` · ${a.location}` : ""}{host(a.job_url) ? ` · ${host(a.job_url)}` : ""}
            </span>
            <span className="flex flex-wrap items-center gap-2 text-[12px] text-ink-3">
              <StatusChip status={a.status} size="sm" />
              {shortDate(a.date_applied ?? a.created_at)}
            </span>
          </span>
        </label>
      ))}
      {error && <Callout>{error}</Callout>}
      <span className="flex flex-wrap gap-2">
        <button type="button" disabled={!!busy} onClick={() => act("merge")} className={buttonClass("primary", "sm")}>
          {busy === "merge" ? <Spinner /> : null}Keep the one chosen, merge the others
        </button>
        <button type="button" disabled={!!busy} onClick={() => act("different")} className={buttonClass("quiet", "sm")}>
          {busy === "different" ? <Spinner /> : null}They&apos;re different jobs
        </button>
      </span>
    </fieldset>
  );
}
