"use client";

import BrowserStatus, { useBrowserStatus } from "@/components/BrowserStatus";
import Link from "next/link";
import { useEffect, useMemo, useRef, useState } from "react";
import FormQuestions, { QuestionRow } from "@/components/FormQuestions";
import Icon from "@/components/ui/Icon";
import TopBar, { Page } from "@/components/ui/TopBar";
import { Segmented, TabPanel, UnderlineTabs } from "@/components/ui/Tabs";
import {
  buttonClass, Callout, Card, Chip, CompanyMark, cx, EmptyState, inputClass, labelClass, Skeleton, Spinner, Switch,
  type ChipTone,
} from "@/components/ui/kit";
import { load, useResource } from "@/lib/store";
import { documentFileName, jobKey, longAgo } from "@/lib/format";
import { jobHref, rememberJob } from "@/lib/jobs";
import {
  AUDIT_URL, BLOCKERS_URL, dismissRun, downloadDocument, downloadPack, retryRun, RUNS_URL, runNow, saveSettings, screenshotUrl,
  sendCode, STATUS_URL, stopRun, takeTurn,
} from "@/lib/autopilot";
import type {
  AuditFinding, AutopilotBlocker, AutopilotOutcome, AutopilotRules, AutopilotRun, AutopilotSettings, AutopilotStatus, FormAnswer, Job, Persona,
  ReceiptLine,
} from "@/lib/types";

type Tab = "queue" | "sent" | "practice" | "other";

const OUTCOME: Record<AutopilotOutcome, { label: string; tone: ChipTone }> = {
  running: { label: "Working on it", tone: "info" },
  submitted: { label: "Sent", tone: "positive" },
  unconfirmed: { label: "Check it went through", tone: "warn" },
  ready: { label: "Would have sent", tone: "info" },
  needs_you: { label: "Needs you", tone: "warn" },
  awaiting_code: { label: "Needs your code", tone: "warn" },
  your_turn: { label: "Your turn", tone: "warn" },
  skipped: { label: "Skipped", tone: "neutral" },
  failed: { label: "Didn't work", tone: "danger" },
  dismissed: { label: "Dismissed", tone: "neutral" },
  applied: { label: "You applied", tone: "positive" },
};

const TAB_OF: Record<AutopilotOutcome, Tab> = {
  needs_you: "queue", unconfirmed: "queue", running: "queue", awaiting_code: "queue", your_turn: "queue",
  submitted: "sent", ready: "practice",
  skipped: "other", failed: "other", dismissed: "other", applied: "other",
};
const RETRYABLE = new Set<AutopilotOutcome>(["needs_you", "failed", "skipped", "ready", "dismissed"]);
const DISMISSABLE = new Set<AutopilotOutcome>(["needs_you", "failed", "skipped", "ready", "unconfirmed"]);

const FIT_CHOICES = [50, 55, 60, 65, 70, 75, 80, 85, 90, 95];
const CAP_CHOICES = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10];

const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;

function whenNext(iso: string | null): string | null {
  if (!iso) return null;
  const mins = Math.round((new Date(iso).getTime() - Date.now()) / 60_000);
  if (mins <= 1) return "in the next few minutes";
  if (mins < 60) return `in ${mins} minutes`;
  return `in about ${Math.round(mins / 60)} hours`;
}

function lastRunLine(last: AutopilotStatus["last"]): string | null {
  if (!last) return null;
  const c = last.counts;
  const parts = [
    c.submitted && `${c.submitted} sent`,
    c.ready && `${c.ready} would have been sent`,
    c.needs_you && `${c.needs_you} need you`,
    c.unconfirmed && `${c.unconfirmed} to check`,
    c.skipped && `${c.skipped} skipped`,
    c.closed && `${c.closed} closed since`,
    c.failed && `${c.failed} didn't work`,
  ].filter(Boolean);
  const what = parts.length ? parts.join(", ") : "nothing new to apply to";
  return `Last run ${longAgo(last.finished_at) ?? ""}: ${what}.${last.note ? ` ${last.note}` : ""}`;
}

const RULES: { name: keyof AutopilotRules; label: string; choices: [string, string][] }[] = [
  { name: "future_contact", label: "Employers contacting you about other jobs", choices: [["yes", "Yes, they can"], ["no", "No"]] },
  { name: "ai_notes", label: "AI taking notes in your interviews", choices: [["yes", "Yes, I agree"], ["no", "No"]] },
  { name: "heard", label: "How you heard of a job autopilot found", choices: [["linkedin", "LinkedIn"], ["job_board", "Job board"], ["company_site", "Company website"]] },
  { name: "equality", label: "Equality questions you haven't answered", choices: [["prefer_not", "Prefer not to say, or left blank"]] },
];

/* ── Settings ──────────────────────────────────────────────────────────── */

function Settings({ settings }: { settings: AutopilotSettings }) {
  const [confirmLive, setConfirmLive] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const save = async (changes: Partial<AutopilotSettings>) => {
    setSaving(true);
    setError(null);
    try {
      await saveSettings(changes);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't save the setting.");
    } finally {
      setSaving(false);
    }
  };

  const mode = confirmLive ? "live" : settings.live ? "live" : "practice";

  return (
    <Card className="p-5 flex flex-col gap-5" aria-labelledby="autopilot-settings">
      <div className="flex flex-col gap-[3px]">
        <h2 id="autopilot-settings" className="m-0 text-[16px] font-semibold">Settings</h2>
        <span className="text-[13px] text-ink-3">Autopilot works down your job feed, best match first.</span>
      </div>

      <div className="flex flex-col gap-2">
        <span className={labelClass} id="mode-label">Mode</span>
        <Segmented label="Mode" value={mode}
          items={[{ key: "practice", label: "Practice" }, { key: "live", label: "Send applications" }]}
          onChange={(k) => {
            if (k === "practice") { setConfirmLive(false); if (settings.live) save({ live: false }); }
            else if (!settings.live) setConfirmLive(true);
          }} />
        <span className="text-[12.5px] leading-[1.5] text-ink-3">
          {settings.live
            ? "Forms that pass every check below are sent to the employer without asking you."
            : "Forms are filled in but never sent. You see what would have gone and what would have waited for you."}
        </span>
        {confirmLive && (
          <Callout tone="warn" title="Send applications without asking you?"
            action={
              <span className="flex flex-wrap gap-2 pt-1">
                <button type="button" disabled={saving} className={buttonClass("commit", "sm")}
                  onClick={async () => { await save({ live: true }); setConfirmLive(false); }}>
                  {saving ? <Spinner /> : null}Turn on sending
                </button>
                <button type="button" className={buttonClass("quiet", "sm")} onClick={() => setConfirmLive(false)}>Cancel</button>
              </span>
            }>
            An application can&apos;t be taken back once it&apos;s sent. Autopilot only sends a form when every answer on it
            came from your persona or your saved answers, and stops at your daily limit.
          </Callout>
        )}
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
        <label className="flex flex-col gap-[6px]">
          <span className={labelClass}>Lowest fit score to apply</span>
          <select className={inputClass} value={settings.min_fit} disabled={saving}
            onChange={(e) => save({ min_fit: Number(e.target.value) })}>
            {FIT_CHOICES.map((n) => <option key={n} value={n}>{n}</option>)}
          </select>
        </label>
        <label className="flex flex-col gap-[6px]">
          <span className={labelClass}>Most applications sent a day</span>
          <select className={inputClass} value={settings.daily_cap} disabled={saving}
            onChange={(e) => save({ daily_cap: Number(e.target.value) })}>
            {CAP_CHOICES.map((n) => <option key={n} value={n}>{n}</option>)}
          </select>
        </label>
      </div>

      <div className="flex flex-col gap-2">
        <Switch checked={settings.enabled} disabled={saving} label="Run on its own every 6 hours"
          onChange={(v) => save({ enabled: v })} />
        <span className="text-[12.5px] text-ink-3">
          {settings.enabled
            ? "It also carries on a held form a few minutes after you answer what it was waiting for."
            : "Off: it only runs when you press Run now."}
        </span>
      </div>

      <div className="flex flex-col gap-2">
        <Switch checked={settings.skip_optional} disabled={saving} label="Leave optional questions blank"
          onChange={(v) => save({ skip_optional: v })} />
        <span className="text-[12.5px] text-ink-3">
          Off: a question nobody has answered holds the form, even one the form doesn&apos;t require.
        </span>
      </div>

      <div className="flex flex-col gap-3">
        <div className="flex flex-col gap-[2px]">
          <span className="text-[13px] font-semibold text-ink">Decide once</span>
          <span className="text-[12.5px] leading-[1.5] text-ink-3">
            Questions many forms ask. Until you choose, each one waits for you. A question that asks for more than this,
            or about your social background, still does.
          </span>
        </div>
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
          {RULES.map(({ name, label, choices }) => (
            <label key={name} className="flex flex-col gap-[6px]">
              <span className={labelClass}>{label}</span>
              <select className={inputClass} value={settings.rules?.[name] ?? ""} disabled={saving}
                onChange={(e) => save({ rules: { ...settings.rules, [name]: e.target.value || undefined } as AutopilotRules })}>
                <option value="">Ask me each time</option>
                {choices.map(([value, text]) => <option key={value} value={value}>{text}</option>)}
              </select>
            </label>
          ))}
        </div>
      </div>

      {error && <Callout>{error}</Callout>}

      <div className="flex flex-col gap-2 pt-4 border-t border-track">
        <span className="text-[13px] font-semibold text-ink">A form is sent only when</span>
        <ul className="m-0 pl-5 list-disc marker:text-ink-3 flex flex-col gap-1 text-[12.5px] leading-[1.5] text-ink-2">
          <li>it&apos;s on Greenhouse, Lever, Ashby or Workable (never LinkedIn or Indeed);</li>
          <li>the fit is at least {settings.min_fit} and the level isn&apos;t a stretch;</li>
          <li>
            every answer came from your persona, your saved answers or a choice above: nothing drafted that you haven&apos;t
            approved, nothing
            {settings.skip_optional ? " required" : ""} left blank that asks for an answer;
          </li>
          <li>you haven&apos;t applied to the job since, and sending is still on when the form is ready;</li>
          <li>a second check agreed with every answer inferred for you, and the filled form read back as it should;</li>
          <li>no required field is empty, and the CV and cover letter say nothing your persona doesn&apos;t back;</li>
          <li>fewer than {settings.daily_cap} went out in the last 24 hours.</li>
        </ul>
        <span className="text-[12.5px] text-ink-3">
          Anything else waits for you under Needs you. Each sent form keeps a screenshot of the filled form and of the page after it went.
        </span>
      </div>
    </Card>
  );
}

/* ── Runs ──────────────────────────────────────────────────────────────── */

function Shot({ runId, which }: { runId: string; which: "form" | "confirm" }) {
  const [url, setUrl] = useState<string | null>(null);
  useEffect(() => {
    let alive = true;
    let made: string | null = null;
    screenshotUrl(runId, which).then((u) => { made = u; if (alive) setUrl(u); else if (u) URL.revokeObjectURL(u); });
    return () => { alive = false; if (made) URL.revokeObjectURL(made); };
  }, [runId, which]);
  const label = which === "form" ? "The filled form, before sending" : "The page after sending";
  return (
    <figure className="m-0 flex flex-col gap-[6px] min-w-0">
      {url ? (
        <a href={url} target="_blank" rel="noreferrer" className="block border border-border rounded-inner overflow-hidden bg-subtle">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img src={url} alt={label} className="block w-full h-auto" />
        </a>
      ) : (
        <Skeleton className="aspect-[16/10] rounded-inner" />
      )}
      <figcaption className="text-[12px] text-ink-3">{label}</figcaption>
    </figure>
  );
}

function asJob(run: AutopilotRun): Job {
  return { id: run.job_id, title: run.job_title, company: run.company, location: run.location, url: run.job_url };
}

/** The code a job site emailed you, typed in for the form autopilot holds open for it. */
function CodeForm({ runId }: { runId: string }) {
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [sent, setSent] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const send = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await sendCode(runId, code);
      setSent(true);
      setCode("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "That didn't work.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <form onSubmit={send} className="flex flex-col gap-[6px] max-w-[420px]">
      <label htmlFor={`code-${runId}`} className={labelClass}>Code from your email</label>
      <span className="flex gap-2">
        <input id={`code-${runId}`} className={cx(inputClass, "font-mono tracking-[0.15em]")} value={code}
          onChange={(e) => setCode(e.target.value)} autoComplete="one-time-code" spellCheck={false} maxLength={16} />
        <button type="submit" disabled={busy || code.trim().length < 4} className={buttonClass("primary", "sm")}>
          {busy ? <Spinner /> : null}Send code
        </button>
      </span>
      {sent && !error && <p className="m-0 text-[12.5px] text-ink-2">Entering it on the form and sending…</p>}
      {error && <p role="alert" className="m-0 text-[12.5px] text-red">{error}</p>}
    </form>
  );
}

/** A form waiting in the Windrush browser for something only you can do: carry on once you have, or leave the job. */
function TurnButtons({ runId }: { runId: string }) {
  const [busy, setBusy] = useState<"go" | "skip" | null>(null);
  const [error, setError] = useState<string | null>(null);

  const answer = async (go: boolean) => {
    setBusy(go ? "go" : "skip");
    setError(null);
    try {
      await takeTurn(runId, go);
    } catch (err) {
      setError(err instanceof Error ? err.message : "That didn't work.");
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="flex flex-col gap-[6px]">
      <span className="flex flex-wrap gap-2">
        <button type="button" onClick={() => answer(true)} disabled={busy !== null} className={buttonClass("primary", "sm")}>
          {busy === "go" ? <Spinner /> : <Icon name="play" size={13} />}I&apos;m done, resume
        </button>
        <button type="button" onClick={() => answer(false)} disabled={busy !== null} className={buttonClass("secondary", "sm")}>
          {busy === "skip" ? <Spinner /> : null}Skip this job
        </button>
      </span>
      {error && <p role="alert" className="m-0 text-[12.5px] text-red">{error}</p>}
    </div>
  );
}

/** Some of the questions held forms are waiting on, the ones that would free the most first. */
function WaitingOn({ id, title, about, list }: { id: string; title: string; about: string; list: AutopilotBlocker[] }) {
  const [all, setAll] = useState(false);
  if (list.length === 0) return null;
  const shown = all ? list : list.slice(0, 5);
  return (
    <section aria-labelledby={id} className="flex flex-col gap-3 p-4 rounded-inner bg-subtle">
      <div className="flex flex-col gap-[2px]">
        <h2 id={id} className="m-0 text-[14px] font-semibold">{title}</h2>
        <span className="text-[12.5px] text-ink-3">{about}</span>
      </div>
      <ul className="m-0 p-0 list-none flex flex-col">
        {shown.map((b) => {
          const q: FormAnswer = {
            question: b.question, options: b.options, kind: b.kind, multi: b.multi, answer: b.draft, bank_id: "",
            flags: b.flags ?? [], source: b.kind === "written" && b.draft ? "drafted" : "needs_you",
            details: b.details, after: b.after, partial: b.partial, unclear: b.unclear, suggestion: b.suggestion, required: b.required,
            because: [
              b.suggestion || b.kind === "written" && !b.draft ? b.because ?? "" : "",
              `Asked by ${Array.from(new Set(b.jobs.map((j) => j.company))).join(", ")}`,
              b.unlocks > 0 ? `the last thing ${plural(b.unlocks, "form")} ${b.unlocks === 1 ? "needs" : "need"}` : "",
              b.reusable ? "once approved, reused word for word" : "",
            ].filter(Boolean).join(" · "),
          };
          return (
            <QuestionRow key={`${b.question}|${b.jobs[0].id}`} q={q} company={b.company || b.jobs[0].company} approve="Approve"
              job={b.jobs.length === 1 ? { id: b.jobs[0].job_id, title: b.jobs[0].title } : undefined}
              savedNote={b.kind === "fact" || b.reusable ? "Saved, here and for later forms." : "Approved for this job."}
              onSaved={() => {}} />
          );
        })}
      </ul>
      {list.length > 5 && (
        <button type="button" onClick={() => setAll((a) => !a)} className={cx(buttonClass("quiet", "xs"), "self-start")}>
          {all ? "Show fewer" : `Show all ${list.length}`}
        </button>
      )}
    </section>
  );
}

const AUDIT_KIND: Record<AuditFinding["kind"], string> = {
  wrong: "Answers that don't hold up", draft: "Drafts to fix", question: "Questions put badly",
};

/** What today's checks say about past runs, sent or not. */
function Audit() {
  const audit = useResource<AuditFinding[]>(AUDIT_URL, { staleMs: 0 });
  const [open, setOpen] = useState(false);
  const list = audit.data ?? [];
  if (list.length === 0) return null;
  const kinds = (Object.keys(AUDIT_KIND) as AuditFinding["kind"][])
    .map((k) => [k, list.filter((f) => f.kind === k)] as const).filter(([, l]) => l.length > 0);
  const sent = list.filter((f) => f.outcome === "submitted" || f.outcome === "unconfirmed").length;
  return (
    <section aria-labelledby="audit" className="flex flex-col gap-3 p-4 rounded-inner bg-subtle">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="flex flex-col gap-[2px] max-w-[70ch]">
          <h2 id="audit" className="m-0 text-[14px] font-semibold">Past runs, checked again</h2>
          <span className="text-[12.5px] leading-[1.5] text-ink-3">
            {kinds.map(([k, l]) => `${AUDIT_KIND[k]}: ${l.length}`).join(" · ")}. {sent > 0 ? `${sent} on applications that were sent.`
              : "None of these was sent."} A run that carries on answers them afresh.
          </span>
        </div>
        <button type="button" onClick={() => setOpen((o) => !o)} aria-expanded={open} className={buttonClass("quiet", "xs")}>
          {open ? "Hide" : "Show"}
        </button>
      </div>
      {open && kinds.map(([k, l]) => (
        <div key={k} className="flex flex-col gap-1">
          <h3 className="m-0 text-[13px] font-semibold text-ink">{AUDIT_KIND[k]}</h3>
          <ul className="m-0 p-0 list-none flex flex-col">
            {l.map((f, i) => (
              <li key={`${f.run_id}${f.question}${i}`} className="flex flex-col gap-[2px] py-2 border-t border-track first:border-t-0 text-[12.5px] leading-[1.5]">
                <span className="text-ink-3">{f.company} · {f.title} · {OUTCOME[f.outcome].label}</span>
                <span className="text-ink">{f.question}{f.kind === "wrong" && f.answer ? `: “${f.answer.slice(0, 120)}”` : ""}</span>
                <span className="text-amber-text">{f.why.charAt(0).toUpperCase() + f.why.slice(1)}</span>
              </li>
            ))}
          </ul>
        </div>
      ))}
    </section>
  );
}

const RECEIPT: Record<ReceiptLine["status"], string> = { ok: "As it should be", mismatch: "Wrong", missing: "Not seen", unread: "Couldn't read" };

/** The filled form, read back field by field. */
function Receipt({ lines }: { lines: ReceiptLine[] }) {
  const [open, setOpen] = useState(false);
  if (lines.length === 0) return null;
  const bad = lines.filter((l) => l.status !== "ok");
  return (
    <section aria-label="What the form held" className="flex flex-col gap-2">
      <div className="flex flex-wrap items-center gap-2 text-[13px]">
        <Chip size="sm" tone={bad.length ? "warn" : "positive"}>
          {bad.length ? `${plural(bad.length, "field")} didn't read back right` : `${plural(lines.length, "field")} read back right`}
        </Chip>
        <button type="button" onClick={() => setOpen((o) => !o)} aria-expanded={open} className={buttonClass("quiet", "xs")}>
          {open ? "Hide what the form held" : "Show what the form held"}
        </button>
      </div>
      {(open ? lines : bad).length > 0 && (
        <ul className="m-0 p-0 list-none flex flex-col">
          {(open ? lines : bad).map((l, i) => (
            <li key={`${l.label}${i}`} className="grid grid-cols-1 sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto] gap-x-3 gap-y-[2px] py-[6px] border-t border-track first:border-t-0 text-[12.5px] leading-[1.45]">
              <span className="text-ink-2 break-words">{l.label}</span>
              <span className="text-ink break-words">{l.value.slice(0, 160)}</span>
              <span className={l.status === "ok" ? "text-accent-deep" : "text-amber-text"}>{RECEIPT[l.status]}{l.why ? `: ${l.why}` : ""}</span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

/** What held forms are waiting on: facts to answer, then drafts to read. */
function Blockers({ scheduled }: { scheduled: boolean }) {
  const blockers = useResource<AutopilotBlocker[]>(BLOCKERS_URL, { staleMs: 0 });
  const list = blockers.data ?? [];
  const next = scheduled ? "Autopilot carries those forms on a few minutes after you answer."
    : "Press Run now once you've answered and autopilot carries those forms on.";
  return (
    <>
      <WaitingOn id="blockers" title="Answer these first" list={list.filter((b) => b.kind === "fact" || !b.draft)}
        about={`The questions your held forms are waiting on. ${next}`} />
      <WaitingOn id="drafts" title="Drafts to read" list={list.filter((b) => b.kind === "written" && !!b.draft)}
        about="Written for these forms, and never sent until you've approved them." />
      <Audit />
    </>
  );
}

/** Several jobs at one employer: some limit how many one person can apply for, so which to send is worth choosing. */
function SameEmployer({ company, waiting, applied }: { company: string; waiting: number; applied: { title: string; date: string }[] }) {
  const parts = [
    waiting > 1 && `${waiting} jobs at ${company} are waiting`,
    applied.length > 0 && `you've applied to ${applied.length === 1 ? "one job" : `${applied.length} jobs`} there before`,
  ].filter(Boolean).join(" and ");
  return (
    <details className="text-[12.5px] text-ink-2">
      <summary className="cursor-pointer">{parts[0].toUpperCase() + parts.slice(1)}. Pick the ones you want most.</summary>
      <p className="m-0 mt-2 leading-[1.5]">Some employers limit how many jobs one person can apply for, and may not tell you when you&apos;ve reached it.</p>
      {applied.length > 0 && (
        <ul className="m-0 mt-1 pl-4 flex flex-col gap-[2px] leading-[1.5]">
          {applied.slice(0, 6).map((a, i) => <li key={`${a.title}|${i}`}>{a.title}{a.date && `, ${a.date}`}</li>)}
          {applied.length > 6 && <li>and {applied.length - 6} more</li>}
        </ul>
      )}
    </details>
  );
}

function RunRow({ run, running }: { run: AutopilotRun; running: boolean }) {
  const [open, setOpen] = useState(run.outcome === "needs_you" || run.outcome === "unconfirmed");
  const [busy, setBusy] = useState<"retry" | "dismiss" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const meta = OUTCOME[run.outcome];
  const job = asJob(run);
  const blank = run.questions.filter((q) => q.source === "needs_you").length;
  const unopened = run.outcome === "needs_you" && (run.hold ?? "").split(",").includes("unopened");
  const retryable = RETRYABLE.has(run.outcome) && !run.submit_clicked_at;

  const act = async (kind: "retry" | "dismiss") => {
    setBusy(kind);
    setError(null);
    try {
      await (kind === "retry" ? retryRun(run.id) : dismissRun(run.id));
    } catch (e) {
      setError(e instanceof Error ? e.message : "That didn't work.");
    } finally {
      setBusy(null);
    }
  };

  const persona = useResource<Persona>("/api/persona");
  const download = (docId: string, kind: "CV" | "Cover Letter") =>
    downloadDocument(docId, documentFileName(persona.data?.core_info, kind, run.company))
      .catch((e) => setError(e instanceof Error ? e.message : "Couldn't download it."));
  const downloadHandover = () =>
    downloadPack(run.id).catch((e) => setError(e instanceof Error ? e.message : "Couldn't download it."));

  return (
    <li className="flex flex-col gap-3 py-4 border-t border-track first:border-t-0 first:pt-0">
      <div className="flex flex-wrap items-start gap-3">
        <CompanyMark name={run.company} size={36} />
        <div className="flex-1 min-w-[200px] flex flex-col gap-[2px]">
          <span className="text-[14px] font-semibold text-ink leading-[1.3]">{run.job_title}</span>
          <span className="text-[12.5px] text-ink-3">
            {[run.company, run.location, longAgo(run.updated_at)].filter(Boolean).join(" · ")}
          </span>
        </div>
        <span className="flex flex-wrap items-center gap-[6px]">
          {run.fit_score != null && (
            <span className="font-mono text-[11.5px] font-semibold px-[7px] py-[2px] rounded-full bg-muted text-ink">
              {Math.round(run.fit_score)} fit
            </span>
          )}
          {run.practice && run.outcome !== "skipped" && <Chip size="sm" tone="outline">Practice</Chip>}
          {unopened && <Chip size="sm" tone="outline">Not filled in yet</Chip>}
          <Chip size="sm" tone={meta.tone} className="font-semibold">{meta.label}</Chip>
        </span>
      </div>

      {run.reasons.length > 0 && (
        <ul className="m-0 p-0 list-none flex flex-col gap-1">
          {run.reasons.map((r) => (
            <li key={r} className="flex gap-2 text-[13px] leading-[1.45] text-ink-2">
              <Icon name="alert" size={14} className="mt-[2px] shrink-0 text-amber-text" /><span>{r}</span>
            </li>
          ))}
        </ul>
      )}
      {/* Held for this, it's already among the reasons above */}
      {run.too_soon && !run.reasons.includes(run.too_soon) && <Callout tone="warn" title={`Too soon to apply to ${run.company} again`}>{run.too_soon}</Callout>}
      {run.employer && <SameEmployer company={run.company} {...run.employer} />}
      {run.outcome === "awaiting_code" && <CodeForm runId={run.id} />}
      {run.outcome === "your_turn" && <TurnButtons runId={run.id} />}

      <div className="flex flex-wrap gap-2">
        {(run.questions.length > 0 || run.screenshots.length > 0 || run.notes || !!run.gaps?.length || !!run.project_picks?.length) && (
          <button type="button" aria-expanded={open} onClick={() => setOpen((o) => !o)} className={buttonClass("secondary", "xs")}>
            <Icon name={open ? "chevronUp" : "chevronDown"} size={13} />{open ? "Hide details" : "Details"}
          </button>
        )}
        {retryable && (
          <button type="button" onClick={() => act("retry")} disabled={busy !== null || running} className={buttonClass("secondary", "xs")}
            title={running ? "Autopilot is running" : undefined}>
            {busy === "retry" ? <Spinner /> : <Icon name="refresh" size={13} />}
            {unopened ? "Fill it in now" : run.outcome === "needs_you" && blank > 0 ? "Try again with my answers" : "Try again"}
          </button>
        )}
        {run.outcome !== "submitted" && run.outcome !== "applied" && run.job_url && (
          <Link href={jobHref(jobKey(job))} onClick={() => rememberJob(job)} className={buttonClass("secondary", "xs")}>
            <Icon name="arrowRight" size={13} />Apply myself
          </Link>
        )}
        {run.cv_doc_id && run.letter_doc_id && (
          <button type="button" onClick={downloadHandover} className={buttonClass("secondary", "xs")}
            title="The CV and cover letter as autopilot uploads them, and the form's questions with your answers">
            <Icon name="download" size={13} />Handover pack
          </button>
        )}
        {run.cv_doc_id && (
          <button type="button" onClick={() => download(run.cv_doc_id!, "CV")} className={buttonClass("quiet", "xs")}>
            <Icon name="download" size={13} />CV
          </button>
        )}
        {run.letter_doc_id && (
          <button type="button" onClick={() => download(run.letter_doc_id!, "Cover Letter")} className={buttonClass("quiet", "xs")}>
            <Icon name="download" size={13} />Cover letter
          </button>
        )}
        {DISMISSABLE.has(run.outcome) && (
          <button type="button" onClick={() => act("dismiss")} disabled={busy !== null} className={buttonClass("quiet", "xs")}>
            {busy === "dismiss" ? <Spinner /> : null}Dismiss
          </button>
        )}
      </div>
      {error && <p role="alert" className="m-0 text-[12.5px] text-red">{error}</p>}

      {open && (
        <div className="flex flex-col gap-4">
          {run.screenshots.length > 0 && (
            <div className={cx("grid gap-3", run.screenshots.length > 1 ? "grid-cols-1 md:grid-cols-2" : "grid-cols-1 max-w-[640px]")}>
              {run.screenshots.map((w) => <Shot key={w} runId={run.id} which={w} />)}
            </div>
          )}
          <Receipt lines={run.receipt ?? []} />
          {run.questions.length > 0 && (
            <FormQuestions questions={run.questions} company={run.company} job={{ id: run.job_id, title: run.job_title }}
              savedNote={`Saved. Press ${unopened ? "Fill it in now" : "Try again"} and autopilot fills it in, here and on later forms.`} />
          )}
          {!!run.gaps?.length && (
            <p className="m-0 text-[13px] leading-[1.5] text-ink-2">
              The ad requires {run.gaps.join(", ")}, which your persona doesn&apos;t show. The letter doesn&apos;t point that out.
            </p>
          )}
          {!!run.project_picks?.length && (
            <details className="text-[12.5px] text-ink-2">
              <summary className="cursor-pointer text-ink-3">Why these projects are on the CV</summary>
              <ul className="m-0 mt-2 pl-4 flex flex-col gap-1 leading-[1.5]">
                {run.project_picks.map((p) => (
                  <li key={p.name}><span className="font-medium">{p.name.split(/[:·]/)[0].trim()}</span>{p.reason && `: ${p.reason}`}</li>
                ))}
              </ul>
            </details>
          )}
          {run.notes && (
            <details className="text-[12.5px] text-ink-2">
              <summary className="cursor-pointer text-ink-3">The agent&apos;s notes</summary>
              <p className="m-0 mt-2 whitespace-pre-wrap leading-[1.5]">{run.notes}</p>
            </details>
          )}
        </div>
      )}
    </li>
  );
}

/* ── Page ──────────────────────────────────────────────────────────────── */

export default function AutopilotPage() {
  const status = useResource<AutopilotStatus>(STATUS_URL, { staleMs: 0 });
  const browser = useBrowserStatus();
  const runs = useResource<AutopilotRun[]>(RUNS_URL, { staleMs: 0 });
  const [tab, setTab] = useState<Tab>("queue");
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const running = status.data?.running ?? false;

  // Follow a run while it goes, and pick up what it did once it ends.
  useEffect(() => {
    if (!running) return;
    const timer = setInterval(() => {
      load(STATUS_URL, { force: true }).catch(() => {});
      load(RUNS_URL, { force: true }).catch(() => {});
    }, 4000);
    return () => clearInterval(timer);
  }, [running]);
  const wasRunning = useRef(false);
  useEffect(() => {
    if (wasRunning.current && !running) load(RUNS_URL, { force: true }).catch(() => {});
    wasRunning.current = running;
  }, [running]);

  const all = useMemo(() => runs.data ?? [], [runs.data]);
  const byTab = useMemo(() => {
    const out: Record<Tab, AutopilotRun[]> = { queue: [], sent: [], practice: [], other: [] };
    for (const r of all) out[TAB_OF[r.outcome]].push(r);
    return out;
  }, [all]);

  const stop = async () => {
    setError(null);
    try {
      await stopRun();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't stop autopilot.");
    }
  };

  const start = async () => {
    setStarting(true);
    setError(null);
    try {
      await runNow();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't start autopilot.");
    } finally {
      setStarting(false);
    }
  };

  const s = status.data;
  const settings = s?.settings;
  const browserClosed = browser.data?.mode === "shared" && !browser.data.connected;
  const empty: Record<Tab, string> = {
    queue: "Nothing is waiting for you. Forms autopilot holds back show up here with the reasons.",
    sent: settings?.live ? "Nothing sent yet." : "Nothing is sent in practice mode. Switch to Send applications when you're ready.",
    practice: "Practice runs show here: forms that passed every check and would have been sent.",
    other: "Jobs autopilot skipped (fit too low, a stretch, closed since) or couldn't fill, and ones you've applied to yourself, show here.",
  };

  return (
    <>
      <TopBar crumbs={[{ label: "Workspace" }, { label: "Autopilot" }]}>
        {running && (
          <button type="button" onClick={stop} disabled={s?.stopping} className={buttonClass("secondary", "top")}>
            {s?.stopping ? <><Spinner />Stopping…</> : "Stop"}
          </button>
        )}
        <button type="button" onClick={start} disabled={!s || running || starting || browserClosed} className={buttonClass("primary", "top")}>
          {running || starting ? <Spinner /> : <Icon name="play" size={15} />}
          {running ? "Running…" : "Run now"}
        </button>
      </TopBar>
      <Page className="gap-5">
        <div className="flex flex-col gap-1">
          <h1 className="m-0 text-[24px] font-[650] tracking-[-0.02em]">Autopilot</h1>
          <p className="m-0 text-[14px] text-ink-2 max-w-[70ch]">
            Applies to jobs from your feed on its own: it writes the tailored CV and cover letter, fills in the form, and
            sends it only when nothing on it needs you.
          </p>
        </div>

        <BrowserStatus />
        {status.error && <Callout>{String(status.error)}</Callout>}
        {error && <Callout>{error}</Callout>}

        <div className="grid grid-cols-1 lg:grid-cols-[minmax(0,1fr)_380px] gap-5 items-start">
          <div className="flex flex-col gap-5 min-w-0">
            <Card className="p-5 flex flex-col gap-3" aria-live="polite">
              {!s ? (
                <Skeleton className="h-[60px] rounded-inner" />
              ) : (
                <>
                  <div className="flex flex-wrap items-center gap-2">
                    <Chip tone={s.settings.live ? "positive" : "info"} className="font-semibold">
                      {s.settings.live ? "Sending applications" : "Practice mode"}
                    </Chip>
                    <span className="text-[13px] text-ink-2">
                      {s.settings.live
                        ? `${s.sent_last_day} of ${s.settings.daily_cap} sent in the last 24 hours`
                        : "Nothing is sent"}
                    </span>
                  </div>
                  {running ? (
                    <div className="flex items-start gap-3 text-[13.5px] text-ink">
                      <Spinner className="mt-[3px]" />
                      <span className="flex flex-col gap-[2px] min-w-0">
                        <span className="font-semibold">{s.job || "Getting started"}</span>
                        <span className="text-ink-2 break-words">{s.step}</span>
                      </span>
                    </div>
                  ) : (
                    <span className="text-[13px] text-ink-2">
                      {lastRunLine(s.last) ?? (s.last_run_at ? `Last run ${longAgo(s.last_run_at)}.` : "Autopilot hasn't run yet.")}
                      {s.settings.enabled && s.next_run_at ? ` Next run ${whenNext(s.next_run_at)}.` : ""}
                    </span>
                  )}
                </>
              )}
            </Card>

            <Card className="p-5 flex flex-col gap-4">
              <UnderlineTabs idPrefix="autopilot" label="Autopilot runs" value={tab} onChange={setTab} items={[
                { key: "queue", label: `Needs you${byTab.queue.length ? ` (${byTab.queue.length})` : ""}` },
                { key: "sent", label: `Sent${byTab.sent.length ? ` (${byTab.sent.length})` : ""}` },
                { key: "practice", label: `Practice${byTab.practice.length ? ` (${byTab.practice.length})` : ""}` },
                { key: "other", label: `Skipped${byTab.other.length ? ` (${byTab.other.length})` : ""}` },
              ]} />
              {(["queue", "sent", "practice", "other"] as Tab[]).map((k) => (
                <TabPanel key={k} idPrefix="autopilot" k={k} active={tab === k}>
                  {runs.loading ? (
                    <Skeleton className="h-[120px] rounded-inner" />
                  ) : byTab[k].length === 0 ? (
                    <EmptyState>{empty[k]}</EmptyState>
                  ) : (
                    <>
                      {k === "queue" && !running && <Blockers key={runs.data?.[0]?.updated_at} scheduled={!!settings?.enabled} />}
                      {k === "other" && (
                        <p className="m-0 mb-3 text-[12.5px] text-ink-3">
                          {plural(byTab.other.length, "job")}. Try again on one to have autopilot apply to it anyway.
                        </p>
                      )}
                      <ul className="m-0 p-0 list-none flex flex-col">
                        {byTab[k].map((r) => <RunRow key={r.id} run={r} running={running} />)}
                      </ul>
                    </>
                  )}
                </TabPanel>
              ))}
            </Card>
          </div>

          {settings ? <Settings settings={settings} /> : <Skeleton className="h-[420px] rounded-card" />}
        </div>
      </Page>
    </>
  );
}
