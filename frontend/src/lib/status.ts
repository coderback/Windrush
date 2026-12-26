/* Backend application status → label and colours (HANDOFF section 2). The statuses themselves
   stay as the API has them; only what the user sees changes. */

import { daysSince } from "./format";

export interface StatusMeta {
  label: string;
  dot: string;   // background class for the colour dot / bar
  chip: string;  // background + text classes for the chip
}

export const STATUS: Record<string, StatusMeta> = {
  Saved: { label: "Saved", dot: "bg-stone", chip: "bg-muted text-ink-2" },
  Evaluated: { label: "Saved", dot: "bg-stone", chip: "bg-muted text-ink-2" },
  "Pending Review": { label: "Needs review", dot: "bg-amber", chip: "bg-amber-soft text-amber-text" },
  Applied: { label: "Applied", dot: "bg-ink", chip: "bg-muted text-ink" },
  Responded: { label: "Responded", dot: "bg-blue", chip: "bg-blue-soft text-blue-text" },
  Interview: { label: "Interview", dot: "bg-violet", chip: "bg-violet-soft text-violet-text" },
  Offer: { label: "Offer", dot: "bg-green", chip: "bg-green-soft text-green-text" },
  Rejected: { label: "Rejected", dot: "bg-orange", chip: "bg-red-soft text-red" },
  Discarded: { label: "Discarded", dot: "bg-border-strong", chip: "bg-surface border border-border text-ink-3" },
};

export function statusMeta(status: string): StatusMeta {
  return STATUS[status] ?? { label: status, dot: "bg-stone", chip: "bg-muted text-ink-2" };
}

/** Board columns, in order. "Saved" also holds Evaluated; closed columns show on request. */
export const OPEN_STAGES = ["Saved", "Pending Review", "Applied", "Responded", "Interview", "Offer"] as const;
export const CLOSED_STAGES = ["Rejected", "Discarded"] as const;
export const CLOSED = new Set<string>(CLOSED_STAGES);

/** Which board column a status belongs in. */
export function stageOf(status: string): string {
  return status === "Evaluated" ? "Saved" : status;
}

/** Statuses offered in the status <select>, as backend values. */
export const STATUS_CHOICES = ["Saved", "Pending Review", "Applied", "Responded", "Interview", "Offer", "Rejected", "Discarded"];

/** Sent applications (for reply rates): everything that left the building. */
export const SENT = new Set(["Applied", "Responded", "Interview", "Offer", "Rejected"]);
export const REPLIED = new Set(["Responded", "Interview", "Offer"]);

/* An application with no answer: no reply yet, then gone quiet after two weeks. Neither is something to do. Chasing a
   submitted application has no evidence behind it and there's rarely anyone to ask; a late result from an interview or
   a test is different (see ResultsCard). */
export const QUIET_DAYS = 14;

/** Days the application has sat in Applied, or null when it isn't in Applied. */
export const appliedDays = (a: { status: string; date_applied?: string | null }) =>
  (a.status === "Applied" ? daysSince(a.date_applied) : null);

export const noReplyYet = (a: { status: string; date_applied?: string | null }) => {
  const d = appliedDays(a);
  return d != null && d < QUIET_DAYS;
};

export const goneQuiet = (a: { status: string; date_applied?: string | null }) => {
  const d = appliedDays(a);
  return d != null && d >= QUIET_DAYS;
};

/* AI exposure thresholds, matching the backend: Low < 35, Medium 35–65, High ≥ 65. */
export type RiskLevel = "Low" | "Medium" | "High";

export function riskLevel(score: number): RiskLevel {
  return score >= 65 ? "High" : score >= 35 ? "Medium" : "Low";
}

/* A job's published score as a percentage, or null for not enough data. A job saved in the browser before scores
   named their occupation may still carry the old placeholder 50%, so a score without an occupation doesn't count. */
export function jobExposure(job: { exposure_score?: number | null; exposure_occupation?: string | null }): number | null {
  return job.exposure_score != null && job.exposure_occupation ? Math.round(job.exposure_score * 100) : null;
}

/* Why a role or job has no score. */
export function noScoreReason(occupation?: string | null): string {
  return occupation
    ? `Matched to ${occupation}, but the index saw too little use to score it. That doesn't mean it's safe.`
    : "This title doesn't clearly belong to one occupation.";
}

export const RISK: Record<RiskLevel, { bar: string; text: string; chip: string }> = {
  Low: { bar: "bg-green", text: "text-green-text", chip: "bg-green-soft text-green-text" },
  Medium: { bar: "bg-amber", text: "text-amber-text", chip: "bg-amber-soft text-amber-text" },
  High: { bar: "bg-orange", text: "text-orange-text", chip: "bg-red-soft text-orange-text" },
};

/** Fit ring stroke: ≥ 80 accent (black on light, yellow on dark), 70–79 blue, < 70 orange. */
export function fitColor(value: number): string {
  return value >= 80 ? "var(--accent)" : value >= 70 ? "var(--blue)" : "var(--orange)";
}

export function fitVerdict(value: number): string {
  return value >= 80 ? "Strong match" : value >= 70 ? "Good match" : value >= 50 ? "Partial match" : "Weak match";
}
