import { RUNS_URL } from "./autopilot";
import { load, mutate, peek, requestJson } from "./store";
import type { Analysis, Application, Job } from "./types";

const APPS = "/api/applications";

/** Autopilot's waiting lists leave out jobs you've applied to, so they're read again when an application changes. */
const refreshRuns = () => { load(RUNS_URL, { force: true }).catch(() => {}); };

function findTracked(apps: Application[] | undefined, job: Pick<Job, "company" | "title">): Application | undefined {
  const c = (job.company || "").toLowerCase(), t = (job.title || "").toLowerCase();
  return apps?.find((a) => a.company.toLowerCase() === c && a.job_title.toLowerCase() === t);
}

/** Bookmark a job (tracker status Saved). Returns the application id, also when it was already tracked. */
export async function saveJob(job: Job): Promise<string | null> {
  const res = await requestJson<{ id?: string; status: string }>("/api/jobs/save", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ job }),
  });
  const apps = await load<Application[]>(APPS, { force: true }).catch(() => peek<Application[]>(APPS));
  return res.id ?? findTracked(apps, job)?.id ?? null;
}

/** "I applied" on the employer's site: track this job as Applied with its ad and the page's fit check attached. */
export async function markApplied(job: Job, fit?: Analysis | null): Promise<{ id: string; status: string }> {
  const res = await requestJson<{ id: string; status: string }>("/api/jobs/applied", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      job,
      fit: fit && typeof fit.fit_score === "number"
        ? { fit_score: fit.fit_score, level_match: fit.level_match, skill_gaps: fit.skill_gaps ?? [] } : null,
    }),
  });
  await load<Application[]>(APPS, { force: true }).catch(() => undefined);
  refreshRuns();
  return res;
}

/** Note that the user opened this feed job's posting, so an emailed confirmation is matched to it first. */
export async function notePostingOpened(jobId: string) {
  try {
    await requestJson(`/api/jobs/${encodeURIComponent(jobId)}/opened`, { method: "POST" });
  } catch {}
}

export async function setStatus(appId: string, status: string, notes?: string) {
  await requestJson(`/api/applications/${encodeURIComponent(appId)}/status`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(notes === undefined ? { status } : { status, notes }),
  });
  mutate<Application[]>(APPS, (prev) => (prev ?? []).map((a) => {
    if (a.id !== appId) return a;
    const next: Application = { ...a, status, notes: notes === undefined ? a.notes : notes };
    if (status === "Applied" && a.status !== "Applied") next.date_applied = new Date().toISOString().slice(0, 10);
    return next;
  }));
  refreshRuns();
}

/** "Not for me": track the job as Discarded, which also keeps it out of the feed from now on. */
export async function discardJob(job: Job) {
  const id = await saveJob(job);
  if (!id) throw new Error("Couldn't find this job in your tracker.");
  await setStatus(id, "Discarded");
}

/** One of the user's applications this job is (certain) or may be (a similar title at the same employer). */
export interface JobMatch {
  kind: "same_posting" | "same_title" | "same_role" | "similar";
  certain: boolean;
  application: Pick<Application, "id" | "company" | "job_title" | "status" | "date_applied" | "created_at" | "job_url" | "location">;
}

/** Whether the user already has an application for this job, however its employer and title are spelt. */
export async function applicationFor(job: Job): Promise<JobMatch | null> {
  const res = await requestJson<{ match: JobMatch | null }>("/api/applications/match", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ job: { company: job.company, title: job.title, url: job.url, job_id: job.job_id } }),
  });
  return res.match;
}
