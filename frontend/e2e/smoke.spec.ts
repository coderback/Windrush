import { expect, test } from "@playwright/test";
import { mockApi, signIn } from "./api";

const JOBS = [
  {
    id: "1", title: "Graduate Software Engineer", company: "Acme Robotics", location: "Cambridge, UK",
    level: "junior", source: "greenhouse", url: "https://jobs.example.com/1",
    sponsorship: "offered", sponsorship_evidence: "We can sponsor Skilled Worker visas.",
    years_min: 0, degree: "required",
  },
  {
    id: "2", title: "Junior Data Engineer", company: "Beta Systems", location: "London, UK",
    level: "junior", source: "lever", url: "https://jobs.example.com/2",
    licensed_sponsor: true, clearance: "SC", years_min: 2, degree: "preferred",
  },
];

const PERSONA = {
  core_info: { first_name: "Sam", last_name: "Okafor", email: "sam@example.com" },
  preferences: { target_titles: [], preferred_locations: [], employment_type: "full-time" },
  diversity: {}, screening: {}, history: [], education: [], projects: [], certifications: [],
  story_bank: [], skills: [], summary: "", custom_directives: "",
};

const app = (id: string, status: string, extra: object = {}) => ({
  id, job_id: `job-${id}`, job_title: `Role ${id}`, company: `Company ${id}`, location: "London",
  job_url: `https://jobs.example.com/${id}`, status, date_applied: null, composite_score: 0, exposure_score: 0.4,
  fit_score: 80, skill_gaps: [], level_match: "strong", notes: "", created_at: new Date().toISOString(), ...extra,
});

/** What every signed-in page asks for: the sidebar reads the persona, the applications, autopilot's runs, the inbox
    and the profile suggestions; Applications asks for jobs tracked twice, and a job page whether it's been applied to.
    Job pages and Autopilot say which browser the agent works in. */
const NO_SUGGESTIONS = { suggestions: [], reading: "", sources: { github: { address: "" }, website: { address: "" },
                                                                 linkedin: { address: "" } } };
const SHELL = { "GET /api/persona": PERSONA, "GET /api/applications": [], "GET /api/autopilot/runs": [],
                "GET /api/gmail/events": [], "GET /api/profile/suggestions": NO_SUGGESTIONS,
                "GET /api/applications/duplicates": { groups: [] }, "POST /api/applications/match": { match: null },
                "GET /api/browser/status": { mode: "hidden", connected: true, browser: "", detail: "" },
                "GET /api/results": { overdue: [], waiting: [], record: { sent: 0, answered: 0 } }, "GET /api/reapply": { found: null } };

test("a signed-out visitor is sent to the login page", async ({ page }) => {
  const api = await mockApi(page, {});
  await page.goto("/");
  await expect(page).toHaveURL(/\/login$/);
  await expect(page.getByRole("heading", { name: "Welcome back" })).toBeVisible();
  api.expectAllMocked();
});

test("logging in keeps the token and opens the dashboard", async ({ page }) => {
  let form = "";
  const api = await mockApi(page, {
    ...SHELL,
    "POST /api/login": (request) => {
      form = request.postData() ?? "";
      return { access_token: "fresh-token", token_type: "bearer" };
    },
    "GET /api/onboarding/status": { complete: true },
    "GET /api/careers/exposure": { roles: [], evidence: null },
    "GET /api/jobs": { jobs: [], has_more: false, discovering: false, sponsorship: "any" },
    "GET /api/assessments": { open: [], record: { done: 0, moved_on: 0, not_passed: 0, waiting: 0, missed: 0 } },
  });
  await page.goto("/login");
  await page.getByLabel("Email").fill("sam@example.com");
  await page.getByLabel("Password").fill("correct horse");
  await page.getByRole("button", { name: /sign in/i }).click();

  await expect(page).toHaveURL(/\/dashboard$/);
  await expect(page.getByRole("heading", { level: 1 })).toContainText("Sam");
  expect(form).toContain("sam@example.com");
  expect(await page.evaluate(() => localStorage.getItem("windrush_token"))).toBe("fresh-token");
  api.expectAllMocked();
});

test("a wrong password shows the server's message", async ({ page }) => {
  const api = await mockApi(page, {
    "POST /api/login": { status: 401, json: { detail: "Incorrect email or password" } },
  });
  await page.goto("/login");
  await page.getByLabel("Email").fill("sam@example.com");
  await page.getByLabel("Password").fill("wrong");
  await page.getByRole("button", { name: /sign in/i }).click();
  await expect(page.getByText("Incorrect email or password")).toBeVisible();
  await expect(page).toHaveURL(/\/login$/);
  api.expectAllMocked();
});

test("the feed shows each job's badges and sends the filters to the API", async ({ page }) => {
  await signIn(page);
  const api = await mockApi(page, {
    ...SHELL,
    // The server picks "possible" for a profile that needs sponsorship and says so.
    "GET /api/jobs": { jobs: JOBS, has_more: false, discovering: false, sponsorship: "possible" },
  });
  await page.goto("/jobs");

  const card = (job: (typeof JOBS)[number]) =>
    page.getByRole("region", { name: "Roles" }).getByRole("button").filter({ hasText: job.title });
  await expect(page.getByText("2 jobs")).toBeVisible();
  for (const text of ["Visa sponsorship", "No experience needed", "Degree required"]) {
    await expect(card(JOBS[0]).getByText(text, { exact: true })).toBeVisible();
  }
  for (const text of ["Licensed sponsor", "SC clearance", "2+ yrs exp"]) {
    await expect(card(JOBS[1]).getByText(text, { exact: true })).toBeVisible();
  }
  await expect(card(JOBS[1]).getByText("Degree required")).toHaveCount(0);   // only preferred

  // Below 1440px the filters sit behind the Filters button, so the list and preview get the room.
  await page.getByRole("button", { name: /^Filters/ }).click();
  await expect(page.getByRole("checkbox", { name: "Possible" })).toBeChecked();

  await page.getByLabel("Experience asked").selectOption({ label: "No experience required" });
  await expect.poll(() => api.params("/api/jobs").at(-1)?.get("max_years")).toBe("0");

  await page.getByRole("checkbox", { name: "No degree needed" }).check();
  await expect.poll(() => api.params("/api/jobs").at(-1)?.get("no_degree")).toBe("true");
  expect(api.params("/api/jobs").at(-1)?.get("max_years")).toBe("0");      // filters combine

  await page.getByRole("button", { name: "Clear all" }).click();
  await expect.poll(() => api.params("/api/jobs").at(-1)?.has("no_degree")).toBe(false);
  const last = api.params("/api/jobs").at(-1)!;
  expect([last.has("max_years"), last.has("sponsorship"), last.get("page")]).toEqual([false, false, "1"]);
  api.expectAllMocked();
});

test("a job the model has scored shows its fit and why; one it hasn't, how closely it reads like you", async ({ page }) => {
  await signIn(page);
  const scored = { ...JOBS[0], semantic_score: 0.69, fit_score: 88, fit_level: "strong",
                   fit_reason: "Robotics and Python match your projects." };
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/jobs": { jobs: [scored, { ...JOBS[1], semantic_score: 0.71 }], has_more: false, discovering: false },
  });
  await page.goto("/jobs");

  const roles = page.getByRole("region", { name: "Roles" });
  await expect(roles.getByRole("button").filter({ hasText: JOBS[0].title }).getByRole("img", { name: "Fit 88 of 100" }))
    .toBeVisible();
  await expect(roles.getByRole("button").filter({ hasText: JOBS[1].title }).getByRole("img", { name: "Match 71 of 100" }))
    .toBeVisible();
  // The first job is open beside the list: its fit, the model's reason, and the way to its skills and gaps.
  await expect(page.getByText("Robotics and Python match your projects.")).toBeVisible();
  await expect(page.getByRole("button", { name: "See matched skills and gaps" })).toBeVisible();
  api.expectAllMocked();
});

test("the feed says how many match, what the filters hide and when it was refreshed", async ({ page }) => {
  await signIn(page);
  const finished = new Date(Date.now() - 23 * 60_000).toISOString();
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/jobs": (request) => {
      const any = new URL(request.url()).searchParams.get("sponsorship") === "any";
      return { jobs: JOBS, has_more: false, discovering: false, sponsorship: any ? "any" : "possible",
               total: any ? 14 : 2, hidden: { sponsorship: any ? 0 : 12, dealt_with: 3 },
               collection: { running: false, started_at: finished, finished_at: finished, found: 40, added: 6,
                             failed: false, next_at: finished } };
    },
    "POST /api/jobs/refresh": { status: 429, json: { detail: "The feed was refreshed 23 min ago. You can refresh again in 7 min." } },
  });
  await page.goto("/jobs");

  await expect(page.getByText("2 jobs")).toBeVisible();
  await expect(page.getByText("updated 23 min ago")).toBeVisible();
  await expect(page.getByText(/12 more roles are hidden by the sponsorship filter/)).toBeVisible();
  await expect(page.getByText(/3 roles you've applied to or discarded aren't shown/)).toBeVisible();

  await page.getByRole("button", { name: "Refresh" }).click();
  await expect(page.getByRole("status").filter({ hasText: "You can refresh again in 7 min." })).toBeVisible();

  await page.getByRole("button", { name: "Show them" }).click();
  await expect.poll(() => api.params("/api/jobs").at(-1)?.get("sponsorship")).toBe("any");
  await expect(page.getByText("14 jobs")).toBeVisible();
  await expect(page.getByText(/hidden by the sponsorship filter/)).toHaveCount(0);
  api.expectAllMocked();
});

test("roles for students or other graduation years are hidden until asked for, then say why", async ({ page }) => {
  await signIn(page);
  const closed = { ...JOBS[0], id: "closed", job_id: "closed", title: "Data Intern", open_to_you: false, students_only: 1,
                   study_evidence: "You must be a penultimate-year student" };
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/jobs": (request) => {
      const all = new URL(request.url()).searchParams.get("all_graduation_years") === "true";
      return { jobs: all ? [closed, ...JOBS] : JOBS, has_more: false, discovering: false, sponsorship: "any",
               total: all ? 3 : 2, hidden: { sponsorship: 0, dealt_with: 0, graduation: all ? 0 : 1 }, collection: null };
    },
  });
  await page.goto("/jobs");
  await expect(page.getByText(/1 role is hidden because the ad is only for current\s+students/)).toBeVisible();
  await expect(page.getByText("Current students only")).toHaveCount(0);

  await page.getByRole("button", { name: "Show this role" }).click();
  await expect(page.getByText("Current students only")).toBeVisible();
  await expect(page.getByTitle(/You must be a penultimate-year student/)).toBeVisible();
  await expect(page.getByText(/hidden because the ad is only/)).toHaveCount(0);
  api.expectAllMocked();
});

test("a role you may have applied for already says which application", async ({ page }) => {
  await signIn(page);
  const maybe = { ...JOBS[0], maybe_applied: { title: "Software Engineer, Early Careers", status: "Applied", date: "2026-12-13" } };
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/jobs": { jobs: [maybe, JOBS[1]], has_more: false, discovering: false, sponsorship: "any", total: 2,
                       hidden: { sponsorship: 0, dealt_with: 0, graduation: 0 }, collection: null },
  });
  await page.goto("/jobs");
  await expect(page.getByText("You may have applied for this")).toHaveCount(1);
  await expect(page.getByTitle(/You applied for "Software Engineer, Early Careers" at this employer on 13 Dec/)).toBeVisible();
  api.expectAllMocked();
});

test("an expired session sends you back to the login page", async ({ page }) => {
  const expired = { status: 401, json: { detail: "Could not validate credentials" } };
  const api = await mockApi(page, {
    "GET /api/jobs": expired, "GET /api/persona": expired, "GET /api/applications": expired,
    "GET /api/autopilot/runs": expired, "GET /api/gmail/events": expired, "GET /api/profile/suggestions": expired,
  });
  await page.goto("/login");
  await page.evaluate(() => localStorage.setItem("windrush_token", "expired-token"));
  await page.goto("/jobs");
  await expect(page).toHaveURL(/\/login$/);
  expect(await page.evaluate(() => localStorage.getItem("windrush_token"))).toBeNull();
  api.expectAllMocked();
});

test("target titles and locations typed with commas are saved as lists", async ({ page }) => {
  await signIn(page);
  let saved: typeof PERSONA | null = null;
  const api = await mockApi(page, {
    ...SHELL,
    "PUT /api/persona": (request) => {
      saved = request.postDataJSON();
      return { status: "ok" };
    },
  });
  await page.goto("/profile");
  await page.getByRole("button", { name: /^Job preferences/ }).click();
  await expect(page).toHaveURL(/#prefs$/);

  // Typed key by key: a comma or a space must survive until the next word is typed.
  await page.getByLabel("Target job titles").pressSequentially("Graduate Software Engineer, Junior ML Engineer");
  await page.getByLabel("Preferred locations").pressSequentially("London, New York");

  // Saved on its own, a moment after the typing stops.
  await expect.poll(() => saved?.preferences.preferred_locations).toEqual(["London", "New York"]);
  expect(saved!.preferences.target_titles).toEqual(["Graduate Software Engineer", "Junior ML Engineer"]);
  expect(saved!.core_info.first_name).toBe("Sam");                       // the rest of the profile is kept
  await expect(page.getByText("All changes saved")).toBeVisible();
  api.expectAllMocked();
});

test("needing sponsorship now is asked apart from needing it later", async ({ page }) => {
  await signIn(page);
  let saved: { core_info: Record<string, unknown> } | null = null;
  const api = await mockApi(page, {
    ...SHELL,
    "PUT /api/persona": (request) => {
      saved = request.postDataJSON();
      return { status: "ok" };
    },
  });
  await page.goto("/profile");
  const later = page.getByRole("group", { name: "Need visa sponsorship, now or in the future" });
  const now = page.getByRole("group", { name: "Need it now, to start a job today" });
  await expect(later).toBeVisible();
  await later.getByRole("button", { name: "No", exact: true }).click();
  await expect(now).toHaveCount(0);
  await later.getByRole("button", { name: "Yes" }).click();
  await now.getByRole("button", { name: "No", exact: true }).click();
  await expect.poll(() => saved?.core_info).toMatchObject({ require_sponsorship: true, require_sponsorship_now: false });
  api.expectAllMocked();
});

test("a project switched off for CVs and cover letters is saved that way", async ({ page }) => {
  await signIn(page);
  const project = { name: "Windrush", url: "", problem_solved: "Reads job ads", technologies: ["FastAPI"], outcomes: "",
                    summary: "", is_ongoing: false };
  let saved: typeof PERSONA | null = null;
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/persona": { ...PERSONA, projects: [project] },
    "PUT /api/persona": (request) => {
      saved = request.postDataJSON();
      return { status: "ok" };
    },
  });
  await page.goto("/profile#projects");
  const use = page.getByRole("checkbox", { name: "Use Windrush on CVs and cover letters" });
  await expect(use).toBeChecked();
  await use.uncheck();
  await expect.poll(() => (saved?.projects[0] as { not_in_documents?: boolean } | undefined)?.not_in_documents).toBe(true);
  await expect(page.getByText("Not on CVs or letters")).toBeVisible();
  await use.check();
  await expect.poll(() => (saved?.projects[0] as { not_in_documents?: boolean } | undefined)?.not_in_documents).toBe(false);
  api.expectAllMocked();
});

test("a paper, a competition result and a society role are saved for CVs", async ({ page }) => {
  await signIn(page);
  const role = { employer: "Robotics Society", title: "Sponsorship Officer", start_date: "2023-09", end_date: "2025-05", is_current: false,
                 tech_stack: [], achievements: [], metrics: "", summary: "" };
  type Saved = { history: { is_activity?: boolean }[]; research?: object[]; achievements?: object[] };
  let saved: Saved | null = null;
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/persona": { ...PERSONA, history: [role], projects: [{ name: "Chess Engine", url: "", problem_solved: "", technologies: [],
                          outcomes: "", summary: "", is_ongoing: false }] },     // saved before research existed: no such fields
    "PUT /api/persona": (request) => {
      saved = request.postDataJSON();
      return { status: "ok" };
    },
  });
  await page.goto("/profile#achievements");
  await page.getByRole("button", { name: "Add paper" }).click();
  await page.getByLabel("Title").fill("Sleep and Grades");
  await page.getByLabel("What it is").fill("Working paper, 2026");
  await page.getByLabel("What it found, in one line").fill("No test held.");
  await page.getByRole("checkbox", { name: "AI, ML and data" }).check();
  await expect.poll(() => saved?.research).toEqual([{ title: "Sleep and Grades", status: "Working paper, 2026", finding: "No test held.",
    url: "", suits: ["ml"], project: "", not_in_documents: false }]);
  await page.getByRole("button", { name: "Add achievement" }).click();       // opens its form and closes the paper's
  await page.getByLabel("The line on your CV").fill("82nd of 485 in a chess engine contest.");
  await page.getByLabel("The same work as one of your projects?").selectOption("Chess Engine");
  await expect.poll(() => saved?.achievements).toEqual([{ text: "82nd of 485 in a chess engine contest.", kind: "competition", year: "",
    suits: [], project: "Chess Engine", not_in_documents: false }]);

  await page.goto("/profile#work");
  await page.getByRole("button", { name: /edit/i }).first().click();
  await page.getByRole("checkbox", { name: /society or volunteer role/ }).check();
  await expect.poll(() => saved?.history[0].is_activity).toBe(true);
  api.expectAllMocked();
});

test("a job whose ad can't be read isn't scored, and the reading can be reported", async ({ page }) => {
  await signIn(page);
  const job = { id: "77", title: "Careers List", company: "Quantcast", location: "", level: "", source: "user-url",
                url: "https://www.quantcast.com/careers-list?id=1", description: "" };
  await page.addInitScript((j) => sessionStorage.setItem("job_77", JSON.stringify(j)), job);
  let reported: { job: { title: string; url: string }; note: string } | null = null;
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/jobs/77/letter-reason": { reason: "" },
    "GET /api/jobs/77/sponsorship": { sponsorship: "not_stated", evidence: "", clearance: "", licensed_sponsor: false, sponsor_name: "", mark: "" },
    "POST /api/jobs/analyze": { sse: [{ type: "no_text", message: "Windrush couldn't read this ad's text, so it can't judge the fit." },
                                      { type: "done" }] },
    "POST /api/jobs/report": (request) => {
      reported = request.postDataJSON();
      return { id: 1 };
    },
  });
  await page.goto("/jobs/77");
  await expect(page.getByText("Windrush couldn't read this ad", { exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Fit not scored" })).toBeVisible();
  await page.getByRole("button", { name: "Report a bad reading" }).click();
  await page.getByLabel("What did Windrush get wrong? (optional)").fill("It's a Machine Learning Engineer job");
  await page.getByRole("button", { name: "Send report" }).click();
  await expect(page.getByText("Reported, with what Windrush read for this job.")).toBeVisible();
  expect(reported).toMatchObject({ job: { title: "Careers List", url: job.url }, note: "It's a Machine Learning Engineer job" });
  api.expectAllMocked();
});

test("changing a status in the application panel saves it, and Esc closes the panel", async ({ page }) => {
  await signIn(page);
  const patches: unknown[] = [];
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/applications": [app("a1", "Applied"), app("a2", "Saved")],
    "PATCH /api/applications/a1/status": (request) => {
      patches.push(request.postDataJSON());
      return { updated: true };
    },
  });
  await page.goto("/applications");
  await page.getByRole("button", { name: /Role a1 at Company a1/ }).click();
  const panel = page.getByRole("dialog", { name: "Application details" });
  await expect(panel).toBeVisible();

  await panel.getByLabel("Status").selectOption({ label: "Interview" });
  await expect.poll(() => patches).toEqual([{ status: "Interview" }]);
  await expect(page.getByRole("region", { name: "Interview, 1" })).toBeVisible();   // moved columns

  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);
  api.expectAllMocked();
});

test("applications show the last 6 months until you widen the range, with how each one got here", async ({ page }) => {
  await signIn(page);
  const daysAgo = (n: number) => new Date(Date.now() - n * 86400000).toISOString();
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/applications": [
      app("new", "Applied", { date_applied: daysAgo(10).slice(0, 10), history: [
        { status: "Applied", source: "email", changed_at: daysAgo(10) },
      ] }),
      app("old", "Applied", { date_applied: daysAgo(300).slice(0, 10) }),
    ],
  });
  await page.goto("/applications");
  await expect(page.getByRole("button", { name: /Role new at Company new/ })).toBeVisible();
  await expect(page.getByRole("button", { name: /Role old at Company old/ })).toHaveCount(0);
  await expect(page.getByText("1 older not shown", { exact: false })).toBeVisible();

  await page.getByRole("group", { name: "Applied within" }).getByRole("button", { name: "1 year" }).click();
  await expect(page.getByRole("button", { name: /Role old at Company old/ })).toBeVisible();

  await page.getByRole("button", { name: /Role new at Company new/ }).click();
  await expect(page.getByRole("dialog", { name: "Application details" }).getByText("Applied from an email")).toBeVisible();
  api.expectAllMocked();
});

test("older job emails are counted before they're read, and the run can be stopped", async ({ page }) => {
  await signIn(page);
  const gmail = { configured: true, connected: true, email: "ada@example.com", problem: null, last_sync_at: null,
    syncing: false, last: null, redirect_uri: "", backfill: null as object | null };
  const started: unknown[] = [];
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/gmail": () => gmail,
    "GET /api/gmail/events": [],
    "GET /api/gmail/backfill/count": { total: 310, to_read: 280 },
    "POST /api/gmail/backfill": (request) => {
      started.push(request.postDataJSON());
      gmail.backfill = { period: "1y", running: true, stop: false, to_read: 280, read: 12, counts: {}, added: null,
        error: null, finished_at: null };
      return { started: true };
    },
    "DELETE /api/gmail/backfill": () => {
      gmail.backfill = { period: "1y", running: false, stop: true, to_read: 280, read: 12, counts: { ignored: 5 },
        added: { added: 3, linked: 0, emails: 4, left: 0 }, error: null, finished_at: new Date().toISOString() };
      return { stopping: true };
    },
  });
  await page.goto("/inbox");
  await expect(page.getByText("310 job emails in this period; 30 already read.", { exact: false })).toBeVisible();

  await page.getByRole("group", { name: "How far back" }).getByRole("button", { name: "1 year" }).click();
  await page.getByRole("button", { name: "Read 280 emails" }).click();
  await expect.poll(() => started).toEqual([{ period: "1y" }]);
  await expect(page.getByText("Read 12 of 280 emails.")).toBeVisible();

  await page.getByRole("button", { name: "Stop" }).click();
  await expect(page.getByText("3 applications added", { exact: false })).toBeVisible();
  api.expectAllMocked();
});

test("the chart shows how applications went, with no reply only after 4 weeks of silence", async ({ page }) => {
  await signIn(page);
  const daysAgo = (n: number) => new Date(Date.now() - n * 86400000).toISOString();
  const sent = (id: string, status: string, applied: number, steps: [string, number][] = []) => app(id, status, {
    date_applied: daysAgo(applied).slice(0, 10),
    history: [["Applied", applied] as [string, number], ...steps].map(([s, d]) => ({ status: s, source: "email", changed_at: daysAgo(d) })),
  });
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/applications": [
      sent("waiting", "Applied", 10),
      sent("silent", "Applied", 60),
      sent("no", "Rejected", 50, [["Rejected", 40]]),
      sent("far", "Rejected", 90, [["Responded", 80], ["Interview", 70], ["Rejected", 60]]),
      sent("yes", "Offer", 40, [["Interview", 30], ["Offer", 20]]),
      sent("old", "Rejected", 300, [["Rejected", 280]]),
      app("unsent", "Saved"),
    ],
  });
  await page.goto("/applications");
  await page.getByRole("group", { name: "View" }).getByRole("button", { name: "How they went" }).click();
  await expect(page.getByText("5 applied, 3 heard back (60%), 1 offer.")).toBeVisible();

  await page.getByText("Show as a table").click();
  const row = (from: string, to: string, n: string) => page.getByRole("row", { name: `${from} ${to} ${n}`, exact: true });
  for (const [from, to, n] of [["Applied", "No reply", "1"], ["Applied", "Still waiting", "1"], ["Applied", "Rejected", "1"],
    ["Applied", "Responded", "1"], ["Responded", "Interview", "1"], ["Interview", "Rejected", "1"], ["Applied", "Interview", "1"],
    ["Interview", "Offer", "1"]]) {
    await expect(row(from, to, n)).toBeVisible();
  }

  await page.getByRole("group", { name: "Chart range" }).getByRole("button", { name: "1 year" }).click();
  await expect(page.getByText("6 applied, 4 heard back (67%), 1 offer.")).toBeVisible();
  await page.getByRole("img", { name: /Sankey chart/ }).screenshot({ path: "test-results/sankey.png" });
  api.expectAllMocked();
});

test("the review queue lists paused applications and records one you sent yourself", async ({ page }) => {
  await signIn(page);
  const patches: unknown[] = [];
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/applications": [app("a1", "Pending Review"), app("a2", "Pending Review"), app("a3", "Applied")],
    "PATCH /api/applications/a1/status": (request) => {
      patches.push(request.postDataJSON());
      return { updated: true };
    },
  });
  await page.goto("/review");
  await expect(page.getByRole("tab")).toHaveCount(2);
  await expect(page.getByRole("link", { name: /Agent review/ })).toContainText("2");      // sidebar badge
  await expect(page.getByRole("heading", { name: "Role a1 · Company a1" })).toBeVisible();

  await page.getByRole("button", { name: "I submitted it myself" }).click();
  await expect.poll(() => patches).toEqual([{ status: "Applied" }]);
  await expect(page.getByRole("heading", { name: "Role a2 · Company a2" })).toBeVisible();
  await expect(page.getByRole("tab")).toHaveCount(1);
  api.expectAllMocked();
});

test("the review queue shows applications the sidebar's request brings in just after it renders", async ({ page }) => {
  await signIn(page);
  const api = await mockApi(page, SHELL);
  // Answer the page's two requests the moment its loading skeletons reach the DOM. That is after React commits the page
  // but before its effects run, so the data lands while the page isn't listening yet. Both have to land there: either
  // one arriving later would re-render the page and hide a missed update.
  await page.addInitScript((replies: Record<string, unknown>) => {
    let commit = () => {};
    const committed = new Promise<void>((resolve) => { commit = resolve; });
    new MutationObserver((_, observer) => {
      if (!document.querySelector("main .skeleton")) return;
      observer.disconnect();
      commit();
    }).observe(document, { childList: true, subtree: true });
    const realFetch = window.fetch;
    window.fetch = async (input, init) => {
      if (typeof input !== "string" || !(input in replies)) return realFetch(input, init);
      await committed;
      return { ok: true, status: 200, json: async () => replies[input] } as Response;
    };
  }, { "/api/applications": [app("a1", "Pending Review"), app("a2", "Pending Review")], "/api/autopilot/runs": [] });
  await page.goto("/review");
  await expect(page.getByRole("link", { name: /Agent review/ })).toContainText("2");      // sidebar badge
  await expect(page.getByRole("tab")).toHaveCount(2);
  await expect(page.getByRole("heading", { name: "Role a1 · Company a1" })).toBeVisible();
  api.expectAllMocked();
});

test("the theme switch applies dark mode and remembers it", async ({ page }) => {
  await signIn(page);
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/jobs": { jobs: [], has_more: false, discovering: false, sponsorship: "any" },
  });
  await page.goto("/jobs");
  await page.getByRole("button", { name: "Dark" }).click();
  await expect(page.locator("html")).toHaveClass(/\bdark\b/);
  expect(await page.evaluate(() => localStorage.getItem("windrush_theme"))).toBe("dark");

  await page.reload();
  await expect(page.locator("html")).toHaveClass(/\bdark\b/);       // applied before paint, from storage
  await page.getByRole("button", { name: "Light" }).click();
  await expect(page.locator("html")).not.toHaveClass(/\bdark\b/);
  api.expectAllMocked();
});

test("the job workspace tailors a CV and checks it against the persona", async ({ page }) => {
  await signIn(page);
  const job = { ...JOBS[0], description: "Python and FastAPI services on PostgreSQL. Docker a plus." };
  await page.addInitScript((j) => sessionStorage.setItem("job_1", JSON.stringify(j)), job);
  const cv = {
    name: "Sam Okafor", contact: { email: "sam@example.com" }, summary: "Graduate who builds Python services.",
    skills: [{ category: "Backend", items: ["Python", "FastAPI"] }],
    experience: [{ title: "Intern", employer: "Brightwave", bullets: ["Cut latency by 35%."] }],
    education: [], projects: [], certifications: [],
  };
  const checked: unknown[] = [];
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/jobs/1/letter-reason": { reason: "" },
    "GET /api/jobs/1/sponsorship": { sponsorship: "offered", evidence: "", clearance: "", licensed_sponsor: false, sponsor_name: "", mark: "" },
    "POST /api/jobs/analyze": { sse: [{ type: "job_fit", ranked_jobs: [{ fit_score: 84, level_match: "strong",
      matched_skills: ["Python"], skill_gaps: ["Kubernetes"], reasoning: "Strong backend overlap." }] }] },
    "POST /api/jobs/tailored-cv": { sse: [{ type: "tailored_cv", cv,
      review: { issues: ["Summary didn't name FastAPI"], kept: true } }] },
    "POST /api/documents/preview": { html: "<html><body>CV</body></html>" },
    "POST /api/documents/check": (request) => {
      checked.push(request.postDataJSON());
      return {
        keywords: { matched: ["FastAPI", "Python"], missing_have: ["Docker"], gaps: ["PostgreSQL"], in_ad: 4, score: 67 },
        facts: [{ kind: "number", field: "experience.0.bullets.0", label: "Experience: Intern at Brightwave",
                  value: "35%", message: "“35%” isn't in your persona" }],
        style: [], ats: { pages: 1, checks: [{ check: "Text can be read", ok: true, detail: "212 words" }] },
      };
    },
  });
  await page.goto("/jobs/1");
  await expect(page.getByRole("heading", { name: "Strong fit" })).toBeVisible();
  await page.getByRole("button", { name: "Continue to tailored CV" }).click();

  const checks = page.getByRole("button", { name: /^Checks/ });
  await expect(checks).toContainText("1 thing to check");
  await expect(checks).toContainText("Keywords 2 of 3 you have");
  await expect(checks).toContainText("Reviewed for this ad: 1 fix");
  await checks.click();
  await expect(page.getByText("Summary didn't name FastAPI")).toBeVisible();
  await expect(page.getByText("“35%” isn't in your persona")).toBeVisible();
  await expect(page.getByText("Docker", { exact: true })).toBeVisible();
  expect(checked[0]).toMatchObject({ type: "cv", doc: { name: "Sam Okafor" }, job: { title: job.title } });

  // A saved CV is named after the person and the employer
  await page.route("**/api/documents/pdf", (route) => route.fulfill({ status: 200, json: { doc_id: "e".repeat(32) } }));
  await page.route("**/api/documents/*/download", (route) => route.fulfill({
    status: 200, body: "%PDF-1.4", headers: { "content-type": "application/pdf" } }));
  const saved = page.waitForEvent("download");
  await page.getByRole("button", { name: "Download PDF" }).first().click();
  expect((await saved).suggestedFilename()).toBe("Sam_Okafor_CV_Acme_Robotics.pdf");
  api.expectAllMocked();
});

test("the CV step says why each project is there and swaps one", async ({ page }) => {
  await signIn(page);
  const job = { ...JOBS[0], description: "Python and FastAPI services on PostgreSQL." };
  await page.addInitScript((j) => sessionStorage.setItem("job_1", JSON.stringify(j)), job);
  const cv = { name: "Sam Okafor", contact: {}, summary: "Graduate.", skills: [], experience: [], education: [],
    projects: [{ name: "Ledger: Accounts tool" }, { name: "Pantry: Meal planner" }], certifications: [], layout: "software",
    research: [{ title: "Sleep and Grades", status: "Working paper, 2026", text: "No test held." }] };
  const pick = (name: string, reason: string) => ({ name, reason });
  const asked: { projects: string[] }[] = [];
  const letters: { projects: string[] }[] = [];
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/jobs/1/letter-reason": { reason: "" },
    "GET /api/jobs/1/sponsorship": { sponsorship: "offered", evidence: "", clearance: "", licensed_sponsor: false, sponsor_name: "", mark: "" },
    "POST /api/jobs/analyze": { sse: [{ type: "job_fit", ranked_jobs: [{ fit_score: 84, level_match: "strong",
      matched_skills: ["Python"], skill_gaps: [], reasoning: "Strong backend overlap." }] }] },
    "POST /api/jobs/tailored-cv": (request) => {
      asked.push(request.postDataJSON());
      const swapped = asked.length > 1;
      return { sse: [{ type: "tailored_cv", cv, project_choice: swapped
        ? { picks: [pick("Ledger: Accounts tool", ""), pick("Chess: Engine", "")], others: [pick("Pantry: Meal planner", "")] }
        : { picks: [pick("Ledger: Accounts tool", "Queues writes to Postgres, as this role does."),
                    pick("Pantry: Meal planner", "A tested FastAPI service.")],
            others: [pick("Chess: Engine", "Speeds up slow Python.")] } }] };
    },
    "POST /api/jobs/cover-letter": (request) => {
      letters.push(request.postDataJSON());
      return { sse: [{ type: "cover_letter", letter: { candidate_name: "Sam", salutation: "Dear", paragraphs: ["Hi"], signoff: "Bye" }, gaps: [] }] };
    },
    "POST /api/documents/preview": { html: "<html><body>CV</body></html>" },
    "POST /api/documents/check": { keywords: { matched: [], missing_have: [], gaps: [], in_ad: 0, score: null }, facts: [], style: [], ats: null },
  });
  await page.goto("/jobs/1");
  await page.getByRole("button", { name: "Continue to tailored CV" }).click();
  const why = page.getByRole("button", { name: /^Why these projects/ });
  await expect(why).toContainText("Ledger, Pantry");
  await page.getByRole("button", { name: /^Research/ }).click();
  await expect(page.getByLabel("What it found")).toHaveValue("No test held.");
  await why.click();
  await expect(page.getByText("Queues writes to Postgres, as this role does.")).toBeVisible();
  const again = page.getByRole("button", { name: "Write the CV with these" });
  await expect(again).toBeDisabled();
  await page.getByLabel("Project 2").selectOption({ label: "Chess" });
  await expect(page.getByText("edits you've made to it are lost")).toBeVisible();
  await again.click();
  await expect(why).toContainText("Ledger, Chess");
  await why.click();
  await expect(page.getByText("Speeds up slow Python.")).toBeVisible();       // the reason stays with its project
  expect(asked.map((a) => a.projects)).toEqual([[], ["Ledger: Accounts tool", "Chess: Engine"]]);

  await page.getByRole("button", { name: /write the cover letter/ }).click();
  await expect.poll(() => letters.map((l) => l.projects)).toEqual([["Ledger: Accounts tool", "Pantry: Meal planner"]]);
  api.expectAllMocked();
});

const answered = (question: string, source: string, answer: string, extra: object = {}) => ({
  question, options: [], kind: "fact", source, answer, because: "", bank_id: "", flags: [], ...extra,
});

test("the review shows where each answer came from and saves the one only you can answer", async ({ page }) => {
  await signIn(page);
  const posted: unknown[] = [];
  const questions = [
    answered("Do you have the right to work in the UK?", "profile", "Yes",
      { options: ["Yes", "No"], because: "Your profile: Right to work / work authorisation in the UK = Yes" }),
    answered("Why do you want to join Company a1?", "drafted", "I want to build your booking services.",
      { kind: "written", flags: ["Paragraph 1: Kafka isn't in your persona"] }),
    answered("Have you ever been convicted of a criminal offence?", "needs_you", "", { options: ["Yes", "No"] }),
  ];
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/applications": [app("a1", "Pending Review", { questions })],
    "POST /api/answers": (request) => {
      posted.push(request.postDataJSON());
      return { id: "b1", question: "q", answer: "No", kind: "fact", company: "", created_at: "", updated_at: "" };
    },
  });
  await page.goto("/review");
  const panel = page.getByRole("region", { name: "Questions on this form" });
  await expect(panel).toContainText("1 only you can answer");
  await expect(panel).toContainText("1 drafted, check it");
  await expect(panel).toContainText("Your profile: Right to work / work authorisation in the UK = Yes");
  await expect(panel).toContainText("Kafka isn't in your persona");

  // The question nothing answered comes first, with the form's own options.
  await panel.getByLabel("Have you ever been convicted of a criminal offence?").selectOption("No");
  await panel.getByRole("button", { name: "Save answer" }).click();
  await expect.poll(() => posted).toEqual([{ question: "Have you ever been convicted of a criminal offence?",
    answer: "No", kind: "fact", company: "Company a1" }]);
  await expect(panel).toContainText("it fills this in from your saved answers");
  api.expectAllMocked();
});

test("saved answers can be edited and deleted from your persona", async ({ page }) => {
  await signIn(page);
  const saved = { id: "b1", question: "Do you hold a full UK driving licence?", answer: "No", kind: "fact",
                  company: "", created_at: "2026-10-16T10:00:00Z", updated_at: "2026-10-16T10:00:00Z" };
  const puts: unknown[] = [];
  let deleted = false;
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/answers": [saved],
    "PUT /api/answers/b1": (request) => {
      puts.push(request.postDataJSON());
      return { ...saved, answer: "Yes", updated_at: "2026-10-16T11:00:00Z" };
    },
    "DELETE /api/answers/b1": () => {
      deleted = true;
      return { deleted: "b1" };
    },
  });
  await page.goto("/profile");
  await page.getByRole("button", { name: /^Saved answers/ }).click();
  await expect(page).toHaveURL(/#answers$/);
  await expect(page.getByText("Do you hold a full UK driving licence?")).toBeVisible();

  await page.getByRole("button", { name: "Edit" }).click();
  await page.getByLabel("Do you hold a full UK driving licence?").fill("Yes");
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect.poll(() => puts).toEqual([{ answer: "Yes" }]);
  await expect(page.getByText("Yes", { exact: true })).toBeVisible();

  await page.getByRole("button", { name: "Delete", exact: true }).click();
  await page.getByRole("button", { name: "Delete it" }).click();
  await expect.poll(() => deleted).toBe(true);
  await expect(page.getByText("Nothing saved yet.", { exact: false })).toBeVisible();
  api.expectAllMocked();
});

test("an answer given in the live review is put on the form by the agent", async ({ page }) => {
  await signIn(page);
  const job = { ...JOBS[0], description: "Python and FastAPI services." };
  await page.addInitScript((j) => sessionStorage.setItem("job_1", JSON.stringify(j)), job);
  // The apply stream stays open for the whole review, which a mocked route can't do: stub it in the page,
  // with window.__pushApply(event) sending the agent's next event.
  await page.addInitScript(() => {
    const realFetch = window.fetch.bind(window);
    window.fetch = (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (!url.includes("/api/apply")) return realFetch(input, init);
      const encode = (ev: object) => new TextEncoder().encode(`data: ${JSON.stringify(ev)}\n\n`);
      const w = window as unknown as { __pushApply: (ev: object) => void; __applyBody: string };
      w.__applyBody = init?.body instanceof FormData ? Array.from(init.body.keys()).join(",") : "";
      return Promise.resolve(new Response(new ReadableStream({
        start(controller) { w.__pushApply = (ev) => controller.enqueue(encode(ev)); },
      }), { status: 200, headers: { "content-type": "text/event-stream" } }));
    };
  });
  const cv = { name: "Sam Okafor", contact: {}, summary: "Graduate.", skills: [], experience: [], education: [],
               projects: [], certifications: [] };
  const letter = { candidate_name: "Sam Okafor", salutation: "Dear Hiring Manager,", paragraphs: ["I build services."],
                   signoff: "Yours faithfully," };
  const check = { keywords: { matched: [], missing_have: [], gaps: [], in_ad: 0, score: null }, facts: [], style: [], ats: null };
  const inputs: { instruction: string }[] = [];
  const saved: unknown[] = [];
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/jobs/1/letter-reason": { reason: "" },
    "GET /api/jobs/1/sponsorship": { sponsorship: "offered", evidence: "", clearance: "", licensed_sponsor: false, sponsor_name: "", mark: "" },
    "POST /api/jobs/analyze": { sse: [{ type: "job_fit", ranked_jobs: [{ fit_score: 84, level_match: "strong",
      matched_skills: ["Python"], skill_gaps: [], reasoning: "Strong backend overlap." }] }] },
    "POST /api/jobs/tailored-cv": { sse: [{ type: "tailored_cv", cv }] },
    "POST /api/jobs/cover-letter": { sse: [{ type: "cover_letter", letter }] },
    "POST /api/documents/preview": { html: "<html><body>Doc</body></html>" },
    "POST /api/documents/check": check,
    "POST /api/documents/pdf": { doc_id: "0".repeat(32) },
    "GET /api/browser-stream/sid": { sse: [] },
    "POST /api/answers": (request) => {
      saved.push(request.postDataJSON());
      return { id: "b1", question: "q", answer: "No", kind: "fact", company: "", created_at: "", updated_at: "" };
    },
    "POST /api/browser-input/sid": (request) => {
      inputs.push(request.postDataJSON());
      return { queued: true };
    },
  });
  await page.goto("/jobs/1");
  await page.getByRole("button", { name: "Continue to tailored CV" }).click();
  await page.getByRole("button", { name: /write the cover letter/ }).click();
  await page.getByRole("button", { name: /set up the agent/ }).click();
  await page.getByRole("button", { name: "Start the agent" }).click();

  const blank = { question: "Do you have any unspent criminal convictions?", options: ["Yes", "No"], kind: "fact",
                  source: "needs_you", answer: "", because: "Nothing you've saved says this", bank_id: "", flags: [] };
  await page.waitForFunction(() => "__pushApply" in window);
  expect(await page.evaluate(() => (window as unknown as { __applyBody: string }).__applyBody)).toContain("job_description");
  await page.evaluate((q) => {
    const push = (window as unknown as { __pushApply: (ev: object) => void }).__pushApply;
    push({ type: "start", session_id: "sid", timestamp: 1 });
    push({ type: "browser_blocked", action: "Form filled, but 1 question only you can answer", interactive: true,
           reason: "Answer it", questions: [q], timestamp: 2 });
  }, blank);

  const panel = page.getByRole("region", { name: "Questions on this form" });
  await panel.getByLabel("Do you have any unspent criminal convictions?").selectOption("No");
  await panel.getByRole("button", { name: "Save answer" }).click();
  await expect.poll(() => saved.length).toBe(1);
  await panel.getByRole("button", { name: "Fill it in on the form" }).click();
  await expect.poll(() => inputs.length).toBe(1);
  expect(JSON.parse(inputs[0].instruction)).toEqual({ type: "answers", answers: [
    { question: blank.question, answer: "No", kind: "fact", options: ["Yes", "No"] }] });
  await expect(panel).toContainText("The agent is putting your answer on the form");

  // The agent reports back with the record updated: the prompt to fill it goes away.
  await page.evaluate((q) => {
    const push = (window as unknown as { __pushApply: (ev: object) => void }).__pushApply;
    push({ type: "browser_blocked", action: "Filled in your 1 answer — check them on the page before you submit",
           interactive: true, reason: "", timestamp: 3,
           questions: [{ ...q, source: "saved", answer: "No", because: "Your answer in this review" }] });
  }, blank);
  await expect(panel).toContainText("Your answer in this review");
  await expect(panel.getByRole("button", { name: /Fill it in on the form/ })).toHaveCount(0);
  api.expectAllMocked();
});

test("your reason for wanting a job is kept and used in its letter, and gaps are shown to you only", async ({ page }) => {
  await signIn(page);
  const job = { ...JOBS[0], description: "Python and Kafka services." };
  await page.addInitScript((j) => sessionStorage.setItem("job_1", JSON.stringify(j)), job);
  const cv = { name: "Sam Okafor", contact: {}, summary: "Graduate.", skills: [], experience: [], education: [],
               projects: [], certifications: [] };
  const letter = { candidate_name: "Sam Okafor", salutation: "Dear Hiring Manager", subject: "Application for Engineer",
                   paragraphs: ["I build services."], signoff: "Kind Regards," };
  const kept: unknown[] = [];
  const asked: { reason?: string }[] = [];
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/jobs/1/letter-reason": { reason: "I saw your talk" },
    "PUT /api/jobs/1/letter-reason": (request) => { kept.push(request.postDataJSON()); return request.postDataJSON(); },
    "GET /api/jobs/1/sponsorship": { sponsorship: "offered", evidence: "", clearance: "", licensed_sponsor: false, sponsor_name: "", mark: "" },
    "POST /api/jobs/analyze": { sse: [{ type: "job_fit", ranked_jobs: [{ fit_score: 84, level_match: "strong",
      matched_skills: ["Python"], skill_gaps: [], reasoning: "Strong backend overlap." }] }] },
    "POST /api/jobs/tailored-cv": { sse: [{ type: "tailored_cv", cv }] },
    "POST /api/jobs/cover-letter": (request) => {
      asked.push(request.postDataJSON());
      return { sse: [{ type: "cover_letter", letter, gaps: ["Kafka"] }] };
    },
    "POST /api/documents/preview": { html: "<html><body>Doc</body></html>" },
    "POST /api/documents/check": { keywords: { matched: [], missing_have: [], gaps: [], in_ad: 0, score: null }, facts: [], style: [], ats: null },
  });
  await page.goto("/jobs/1");
  await page.getByRole("button", { name: "Continue to tailored CV" }).click();
  const box = page.getByLabel("Why do you want this job?");
  await expect(box).toHaveValue("I saw your talk");
  await box.fill("I use your app every week");
  await page.getByRole("button", { name: /write the cover letter/ }).click();

  await expect(page.getByLabel("Subject line")).toHaveValue("Application for Engineer");
  await expect(page.getByText(/The ad requires Kafka, which your persona doesn't show/)).toBeVisible();
  expect(kept).toEqual([{ reason: "I use your app every week" }]);
  expect(asked[0].reason).toBe("I use your app every week");
  await expect(box).toHaveValue("I use your app every week");
  api.expectAllMocked();
});

test("autopilot: the questions holding forms up, and stopping a run", async ({ page }) => {
  await signIn(page);
  const ask = "Do you agree to let Acme contact you about other jobs?";
  const used = "Where have you used Python? Select all that apply.";
  const hard = "What's the hardest technical challenge you've faced?";
  const job = (id: string, company: string) => ({ id, job_id: `j${id}`, title: `Engineer ${id}`, company });
  const saved: object[] = [];
  let running = false;
  let stopped = 0;
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/autopilot/runs": [{
      id: "1", job_id: "j1", job_title: "Engineer 1", company: "Acme", location: "London",
      job_url: "https://boards.greenhouse.io/acme/jobs/1", outcome: "needs_you", practice: true, fit_score: 90,
      reasons: [`1 question only you can answer: “${ask}”`], questions: [], notes: "", cv_doc_id: null, letter_doc_id: null,
      application_id: null, screenshots: [], hold: "questions,unopened", submit_clicked_at: null,
      created_at: new Date().toISOString(), updated_at: new Date().toISOString(),
    }],
    "GET /api/autopilot/audit": [
      { run_id: "1", company: "Acme", title: "Engineer 1", outcome: "needs_you", question: "Which university?",
        answer: "University of the West", kind: "wrong", why: "your profile's university is “UWE”" },
      { run_id: "1", company: "Acme", title: "Engineer 1", outcome: "needs_you", question: "School", answer: "", kind: "question",
        why: "its list was cut short" },
    ],
    "GET /api/autopilot/blockers": [
      { question: ask, options: ["Yes", "No"], kind: "fact", multi: false, draft: "", company: "", names_employer: true,
        jobs: [job("1", "Acme Ltd"), job("2", "Beta")], unlocks: 2 },
      { question: used, options: ["Projects", "Study", "Work"], kind: "fact", multi: true, draft: "", company: "Beta",
        names_employer: false, jobs: [job("2", "Beta")], unlocks: 0 },
      { question: "If so, what are the dates?", options: ["August", "September"], kind: "fact", multi: false, draft: "", flags: [],
        company: "Beta", names_employer: false, reusable: false, jobs: [job("2", "Beta")], unlocks: 0,
        after: { question: "Any offer deadlines?", answer: "Yes" }, details: "Pick the nearest", suggestion: "August",
        because: "Not trusted: nothing says which" },
      { question: "What do you know about outside technology?", options: [], kind: "written", multi: false, draft: "", flags: [],
        company: "Beta", names_employer: false, reusable: false, jobs: [job("2", "Beta")], unlocks: 0,
        because: "Say what you know a lot about outside work." },
      { question: "School", options: Array.from({ length: 100 }, (_, i) => `A${i} University`), kind: "fact", multi: false, draft: "",
        flags: [], company: "Beta", names_employer: false, reusable: false, jobs: [job("2", "Beta")], unlocks: 0, partial: true },
      { question: hard, options: [], kind: "written", multi: false, draft: "Moving a live database.", flags: [], company: "Beta",
        names_employer: false, reusable: true, jobs: [job("2", "Beta")], unlocks: 1 },
    ],
    "GET /api/autopilot": () => ({ settings: { enabled: true, live: false, min_fit: 75, daily_cap: 3, skip_optional: false, rules: {} },
                                   running, step: "Filling in the form", job: "Engineer 1 at Acme", started_at: null,
                                   sent_last_day: 0, last_run_at: null, next_run_at: null, last: null }),
    "POST /api/autopilot/run": () => { running = true; return { status: 202, json: { started: true } }; },
    "POST /api/autopilot/stop": () => { stopped += 1; running = false; return { status: 202, json: { stopping: true } }; },
    "POST /api/answers": (request) => {
      saved.push(request.postDataJSON());
      return { id: `b${saved.length}`, ...request.postDataJSON(), created_at: "", updated_at: "" };
    },
  });
  await page.goto("/autopilot");

  const first = page.getByRole("region", { name: "Answer these first" });
  await expect(first).toContainText("Asked by Acme Ltd, Beta · the last thing 2 forms need");
  await first.getByLabel(ask).selectOption("No");
  await first.getByLabel("Use this answer when any employer asks").check();      // "Acme" is Acme Ltd
  await first.getByRole("button", { name: "Save answer" }).first().click();
  await expect.poll(() => saved).toEqual([{ question: ask, answer: "No", kind: "fact", company: "Acme Ltd", every_employer: true }]);

  // A question that takes several choices is answered with several
  await first.getByRole("checkbox", { name: "Work" }).check();
  await first.getByRole("checkbox", { name: "Projects" }).check();
  await first.getByRole("button", { name: "Save answer" }).first().click();
  await expect.poll(() => saved[1]).toEqual({ question: used, answer: "Projects; Work", kind: "fact", company: "Beta" });

  // A question says what it follows and what the form adds, and offers what autopilot wasn't sure enough to use
  await expect(first).toContainText("Follows “Any offer deadlines?”, answered “Yes”");
  await expect(first).toContainText("The form adds: Pick the nearest");
  await expect(first).toContainText("Not trusted: nothing says which");
  await first.getByRole("button", { name: "That's right, save it" }).click();
  await expect.poll(() => saved[2]).toMatchObject({ question: "If so, what are the dates?", answer: "August" });

  // A list that goes on past what could be read is typed into, not cut off at A
  await first.getByRole("combobox", { name: "School" }).fill("Zephyr University");
  await expect(first).toContainText("goes on past what could be read");
  await first.getByRole("button", { name: "Save answer" }).last().click();
  await expect.poll(() => saved[3]).toMatchObject({ question: "School", answer: "Zephyr University" });

  // A written question only you can answer says what to tell
  await expect(first).toContainText("Say what you know a lot about outside work.");

  // What today's checks say about past runs
  const audit = page.getByRole("region", { name: "Past runs, checked again" });
  await expect(audit).toContainText("None of these was sent");
  await audit.getByRole("button", { name: "Show" }).click();
  await expect(audit).toContainText("Which university?: “University of the West”");

  // Drafts have their own list, approved as they stand
  const drafts = page.getByRole("region", { name: "Drafts to read" });
  await expect(drafts).toContainText("once approved, reused word for word");
  await expect(first).not.toContainText(hard);
  await drafts.getByRole("button", { name: "Approve" }).click();
  await expect.poll(() => saved[4]).toEqual({ question: hard, answer: "Moving a live database.", kind: "written", company: "Beta",
    job_id: "j2", job_title: "Engineer 2" });

  const queue = page.getByRole("tabpanel");
  await expect(queue).toContainText("Not filled in yet");
  await expect(queue.getByRole("button", { name: "Fill it in now" })).toBeVisible();

  await page.getByRole("button", { name: "Run now" }).click();
  await page.getByRole("button", { name: "Stop", exact: true }).click();
  await expect(page.getByRole("button", { name: "Run now" })).toBeEnabled();
  expect(stopped).toBe(1);
  api.expectAllMocked();
});

test("autopilot: practice runs, the queue, answering a held question and turning on sending", async ({ page }) => {
  await signIn(page);
  const blank = { question: "Do you hold SC clearance?", options: ["Yes", "No"], kind: "fact", source: "needs_you",
                  answer: "", because: "", bank_id: "", flags: [] };
  const run = (id: string, outcome: string, extra: object = {}) => ({
    id, job_id: `job-${id}`, job_title: `Graduate Engineer ${id}`, company: `Company ${id}`, location: "London",
    job_url: `https://boards.greenhouse.io/co/jobs/${id}`, outcome, practice: false, fit_score: 82, reasons: [],
    questions: [], notes: "", cv_doc_id: null, letter_doc_id: null, application_id: null, screenshots: [],
    created_at: new Date().toISOString(), updated_at: new Date().toISOString(), ...extra,
  });
  const runs = [
    run("1", "needs_you", { reasons: ["1 question only you can answer: “Do you hold SC clearance?”"], questions: [blank],
                            cv_doc_id: "c".repeat(32), letter_doc_id: "d".repeat(32),
                            employer: { waiting: 3, applied: [{ title: "Office Manager", date: "2026-11-02" }] } }),
    run("2", "ready", { practice: true, screenshots: [], receipt: [
      { label: "Email", value: "sam@example.com", status: "ok", why: "" },
      { label: "Visa", value: "Yes", status: "mismatch", why: "it should say “No”" }] }),
    run("3", "skipped", { reasons: ["Fit 60 is under your threshold of 75."] }),
    run("4", "awaiting_code", { reasons: ["The job site emailed you a code: “A verification code was sent to "
                                          + "sam@example.com.” Type it in here within 10 minutes and Windrush will "
                                          + "enter it and send the application."] }),
    run("5", "applied", { practice: true }),
  ];
  let settings = { enabled: false, live: false, min_fit: 75, daily_cap: 3, skip_optional: false, rules: {} };
  const puts: object[] = [];
  const posts: string[] = [];
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/autopilot/runs": runs,
    "GET /api/autopilot/blockers": [],
    "GET /api/autopilot/audit": [],
    "GET /api/autopilot": () => ({ settings, running: false, step: "", job: "", started_at: null, sent_last_day: 0,
                                   last_run_at: null, next_run_at: null, last: null }),
    "PUT /api/autopilot/settings": (request) => {
      puts.push(request.postDataJSON());
      settings = { ...settings, ...request.postDataJSON() };
      return settings;
    },
    "POST /api/autopilot/run": () => { posts.push("run"); return { status: 202, json: { started: true } }; },
    "POST /api/autopilot/runs/1/retry": () => { posts.push("retry 1"); return { status: 202, json: { started: true } }; },
    "POST /api/autopilot/runs/4/code": (request) => {
      posts.push(`code 4 ${request.postDataJSON().code}`);
      return { status: 202, json: { accepted: true } };
    },
    "POST /api/answers": { id: "b1", question: blank.question, answer: "No", kind: "fact", company: "", created_at: "",
                           updated_at: "" },
  });
  await page.goto("/autopilot");

  await expect(page.getByText("Practice mode", { exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: /Autopilot/ })).toContainText("2");          // the sidebar badge
  const queue = page.getByRole("tabpanel");
  await expect(queue).toContainText("Graduate Engineer 1");
  await expect(queue).toContainText("only you can answer");
  const several = queue.getByText("3 jobs at Company 1 are waiting and you've applied to one job there before.");
  await expect(several).toHaveCount(1);
  await expect(queue.getByText("Office Manager, 2026-11-02")).toBeHidden();
  await several.click();
  await expect(queue.getByText("Office Manager, 2026-11-02")).toBeVisible();

  // Applying yourself: the handover pack downloads under the name the API gives it. A ZIP isn't JSON, so this
  // route sits on top of mockApi's (Playwright tries the last-registered route first).
  await page.route("**/api/autopilot/runs/1/pack", (route) => route.fulfill({
    status: 200, body: "PK", headers: { "content-type": "application/zip",
      "content-disposition": 'attachment; filename="Windrush - Company 1 - Graduate Engineer 1.zip"' } }));
  const download = page.waitForEvent("download");
  await queue.getByRole("button", { name: "Handover pack" }).click();
  expect((await download).suggestedFilename()).toBe("Windrush - Company 1 - Graduate Engineer 1.zip");

  // The CV and letter on their own are named after the person and the employer
  await page.route("**/api/documents/*/download", (route) => route.fulfill({
    status: 200, body: "%PDF-1.4", headers: { "content-type": "application/pdf" } }));
  for (const [button, name] of [["CV", "Sam_Okafor_CV_Company_1.pdf"], ["Cover letter", "Sam_Okafor_Cover_Letter_Company_1.pdf"]]) {
    const saved = page.waitForEvent("download");
    await queue.getByRole("button", { name: button, exact: true }).click();
    expect((await saved).suggestedFilename()).toBe(name);
  }

  await queue.getByLabel(blank.question).selectOption("No");
  await queue.getByRole("button", { name: "Save answer" }).click();
  await expect(queue).toContainText("Press Try again");
  await queue.getByRole("button", { name: "Try again with my answers" }).click();
  await expect.poll(() => posts).toEqual(["retry 1"]);

  // A form held open for the code a job site emailed: the code typed here goes to it.
  await expect(queue).toContainText("Needs your code");
  await queue.getByLabel("Code from your email").fill("AB12CD34");
  await queue.getByRole("button", { name: "Send code" }).click();
  await expect.poll(() => posts).toEqual(["retry 1", "code 4 AB12CD34"]);
  await expect(queue).toContainText("Entering it on the form and sending");

  await page.getByRole("tab", { name: /Practice/ }).click();
  await expect(page.getByRole("tabpanel")).toContainText("Would have sent");
  await page.getByRole("tab", { name: /Skipped/ }).click();
  await expect(page.getByRole("tabpanel")).toContainText("under your threshold");
  // One you've since applied to is here, out of the queue and the practice list, with nothing left to do.
  const applied = page.getByRole("listitem").filter({ hasText: "Graduate Engineer 5" });
  await expect(applied).toContainText("You applied");
  await expect(applied.getByRole("button", { name: "Dismiss" })).toHaveCount(0);

  // Sending asks first.
  await page.getByRole("button", { name: "Send applications" }).click();
  await expect(page.getByText("Send applications without asking you?")).toBeVisible();
  expect(puts).toEqual([]);
  await page.getByRole("button", { name: "Turn on sending" }).click();
  await expect.poll(() => puts).toEqual([{ live: true }]);
  await expect(page.getByText("Sending applications", { exact: true })).toBeVisible();

  await page.getByLabel("Most applications sent a day").selectOption("5");
  await expect.poll(() => puts.at(-1)).toEqual({ daily_cap: 5 });
  await page.getByLabel("AI taking notes in your interviews").selectOption("no");
  await expect.poll(() => puts.at(-1)).toEqual({ rules: { ai_notes: "no" } });

  await page.getByRole("button", { name: "Run now" }).click();
  await expect.poll(() => posts).toEqual(["retry 1", "code 4 AB12CD34", "run"]);
  api.expectAllMocked();
});

test("inbox: setup steps when not configured, then email updates you can confirm, link and undo", async ({ page }) => {
  await signIn(page);
  const status = { configured: false, connected: false, email: null, problem: null, last_sync_at: null, syncing: false,
                   last: null, redirect_uri: "http://localhost/api/gmail/callback" };
  const event = (id: string, decision: string, extra: object = {}) => ({
    id, gmail_id: `g${id}`, received_at: new Date().toISOString(), sender: "Talent <jobs@acme.com>", subject: `Subject ${id}`,
    snippet: "Hi Sam", kind: "interview", company: "Company a1", role: "", summary: `Summary ${id}`, application_id: "a1",
    proposed: "Interview", decision, status_before: "Applied", app_title: "Role a1", app_company: "Company a1",
    app_status: "Applied", ...extra,
  });
  let current: object = status;
  const posts: { path: string; body: unknown }[] = [];
  const record = (path: string) => (request: { postDataJSON: () => unknown }) => {
    posts.push({ path, body: request.postDataJSON() });
    return { id: path };
  };
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/applications": [app("a1", "Applied"), app("a2", "Applied")],
    "GET /api/gmail": () => current,
    "GET /api/gmail/backfill/count": { total: 0, to_read: 0 },
    "GET /api/gmail/events": [
      event("1", "suggested"),
      event("2", "unmatched", { application_id: null, app_title: null, app_company: null, app_status: null,
                                kind: "rejected", proposed: "Rejected", company: "Globex" }),
      event("3", "applied", { proposed: "Interview" }),
      event("4", "applied", { proposed: "Applied", status_before: null, kind: "received" }),
    ],
    "POST /api/gmail/events/1/confirm": record("confirm 1"),
    "POST /api/gmail/events/2/confirm": record("confirm 2"),
    "POST /api/gmail/events/3/undo": record("undo 3"),
    "POST /api/gmail/events/2/track": record("track 2"),
    "POST /api/gmail/events/track-all": () => { posts.push({ path: "track all", body: null });
                                                return { added: 1, linked: 0, emails: 1, left: 0 }; },
  });
  await page.goto("/inbox");
  await expect(page.getByText("Gmail tracking isn't set up yet")).toBeVisible();
  await expect(page.getByText("http://localhost/api/gmail/callback")).toBeVisible();

  current = { ...status, configured: true, connected: true, email: "sam@gmail.com", last_sync_at: new Date().toISOString() };
  await page.goto("/inbox?gmail=connected");
  await expect(page.getByText("Connected as")).toContainText("sam@gmail.com");
  await expect(page.getByText("Gmail is connected.")).toBeVisible();
  await expect(page.getByRole("link", { name: /Inbox/ })).toContainText("2");       // two wait for you

  const panel = page.getByRole("tabpanel");
  await panel.getByRole("button", { name: "Mark Role a1 as Interview" }).click();
  await expect.poll(() => posts.map((p) => p.path)).toEqual(["confirm 1"]);
  await panel.getByLabel("Which application is this about?").selectOption({ label: "Company a2: Role a2" });
  await panel.getByRole("button", { name: "Link and mark as Rejected" }).click();
  await expect.poll(() => posts.at(-1)).toEqual({ path: "confirm 2", body: { application_id: "a2" } });

  // An email about an application that isn't tracked can be added, with the company and role corrected first.
  await panel.getByRole("button", { name: "Add to my applications" }).click();
  await panel.getByLabel("Role").fill("Graduate Data Engineer");
  await panel.getByRole("button", { name: "Add as Rejected" }).click();
  await expect.poll(() => posts.at(-1)).toEqual({ path: "track 2", body: { company: "Globex", role: "Graduate Data Engineer" } });

  // Or all of them at once, after a confirmation.
  await panel.getByRole("button", { name: "Add them all" }).click();
  await panel.getByRole("button", { name: "Add them", exact: true }).click();
  await expect.poll(() => posts.at(-1)?.path).toBe("track all");
  await expect(panel.getByText("Added 1 application from 1 emails.")).toBeVisible();

  await page.getByRole("tab", { name: /Updated/ }).click();
  await expect(page.getByText("Added to your applications as")).toBeVisible();      // the one an email added
  await page.getByRole("tabpanel").getByRole("button", { name: "Undo" }).first().click();
  await expect.poll(() => posts.at(-1)?.path).toBe("undo 3");
  api.expectAllMocked();
});

test("persona suggestions: read GitHub, then add or dismiss what it found", async ({ page }) => {
  const suggestion = (id: string, extra: object) => ({
    id, source: "github", category: "", evidence: { text: "Card fraud detection", url: `https://github.com/sam/${id}` },
    created_at: new Date().toISOString(), ...extra,
  });
  let pending = [
    suggestion("p1", { section: "projects", action: "add", key: "Fraud Detector",
                       value: { name: "Fraud Detector", url: "https://github.com/sam/fraud", problem_solved: "Finds card fraud.",
                                technologies: ["Python", "XGBoost"], outcomes: "" } }),
    suggestion("p2", { section: "projects", action: "fill", key: "Olimpia", value: { url: "https://github.com/sam/olimpia" } }),
    suggestion("s1", { section: "skills", action: "add", key: "Rust", value: "Rust", category: "Languages" }),
  ];
  let reading = "";
  const posts: { path: string; body: unknown }[] = [];
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/persona": { ...PERSONA, core_info: { ...PERSONA.core_info, github: "https://github.com/sam" } },
    "GET /api/profile/suggestions": () => ({
      suggestions: pending, reading,
      sources: { github: { address: "https://github.com/sam" }, website: { address: "" }, linkedin: { address: "" } },
    }),
    "PUT /api/persona": { ok: true },
    "POST /api/profile/suggestions/read": (r: { postDataJSON: () => unknown }) => {
      posts.push({ path: "read", body: r.postDataJSON() });
      return { status: 202, json: { started: true } };
    },
    "POST /api/profile/suggestions/accept": (r: { postDataJSON: () => { ids: string[] } }) => {
      const { ids } = r.postDataJSON();
      posts.push({ path: "accept", body: { ids } });
      pending = pending.filter((s) => !ids.includes(s.id));
      return { accepted: ids.length, outdated: 0,
               persona: { ...PERSONA, projects: [{ name: "Fraud Detector", url: "", problem_solved: "", technologies: [], outcomes: "",
                                                   summary: "", is_ongoing: false }] } };
    },
    "POST /api/profile/suggestions/dismiss": (r: { postDataJSON: () => { ids: string[] } }) => {
      const { ids } = r.postDataJSON();
      posts.push({ path: "dismiss", body: { ids } });
      pending = pending.filter((s) => !ids.includes(s.id));
      return { dismissed: ids.length };
    },
  });
  await signIn(page);
  await page.goto("/profile#suggestions");
  await expect(page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Persona 3 new" })).toBeVisible();
  await expect(page.getByText("New project: Fraud Detector")).toBeVisible();
  await expect(page.getByText("Add to “Olimpia”")).toBeVisible();

  await page.getByRole("button", { name: "Read github" }).click();
  await expect.poll(() => posts.at(-1)).toEqual({ path: "read", body: { source: "github" } });

  await page.getByRole("button", { name: "Add New project: Fraud Detector" }).click();
  await expect.poll(() => posts.at(-1)).toEqual({ path: "accept", body: { ids: ["p1"] } });
  await expect(page.getByText("Added 1 change to your persona.")).toBeVisible();
  await expect(page.getByText("New project: Fraud Detector")).toHaveCount(0);

  await page.getByRole("button", { name: "Dismiss Rust" }).click();
  await expect.poll(() => posts.at(-1)).toEqual({ path: "dismiss", body: { ids: ["s1"] } });
  await expect(page.getByText("Add to “Olimpia”")).toBeVisible();
  api.expectAllMocked();
});

test("AI exposure shows each role's published score, or says there isn't enough data", async ({ page }) => {
  await signIn(page);
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/careers/exposure": {
      roles: [
        { title: "Graduate Software Engineer", kind: "target", occupation: "Software Developers", exposure: 29 },
        { title: "Graduate Program", kind: "target", occupation: null, exposure: null },
        { title: "Chef", kind: "past", occupation: "Chefs and Head Cooks", exposure: null },
      ],
      evidence: {
        role: "Graduate Software Engineer", occupation: "Software Developers", tasks_seen: 6, tasks_listed: 19, month: "2026-05",
        most_handed_to_ai: [{ task: "Modify existing software to correct errors.", handed_to_ai: 69 }],
        least_handed_to_ai: [{ task: "Design and develop software systems.", handed_to_ai: 42 }],
      },
    },
    "GET /api/careers/plan": { plan: null },
    "GET /api/careers/market": { roles: [], ads: 0, level: "", matched_ads: 0, read_ads: 0, waiting: 0, skills: [],
                                 funnel: { total: { applied: 0, replies: 0, interviews: 0, rejected: 0 }, by_role: [] },
                                 noted_gaps: [] },
  });
  await page.goto("/careers");

  await expect(page.getByText("29% · Low")).toBeVisible();
  await expect(page.getByText("Published figure for Software Developers.")).toBeVisible();
  await expect(page.getByText("This title doesn't clearly belong to one occupation.")).toBeVisible();
  await expect(page.getByText(/Matched to Chefs and Head Cooks, but the index saw too little use/)).toBeVisible();
  await expect(page.getByText("Not enough data")).toHaveCount(2);
  await expect(page.getByRole("heading", { name: "What people hand to AI in Software Developers" })).toBeVisible();
  await expect(page.getByText("May 2026", { exact: false })).toBeVisible();
  await expect(page.getByText("Skill by skill")).toHaveCount(0);
  api.expectAllMocked();
});

test("the careers page shows what employers ask for, what the profile shows, and the application funnel", async ({ page }) => {
  await signIn(page);
  const skill = (name: string, ads: number, shown: boolean, where: string[] = []) =>
    ({ name, key: name.toLowerCase(), ads, share: ads / 40, required: ads, shown, where });
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/careers/exposure": { roles: [], evidence: null },
    "GET /api/careers/plan": { plan: null },
    "GET /api/careers/market": {
      roles: ["Software Engineer"], ads: 40, level: "junior", matched_ads: 55, read_ads: 900, waiting: 12,
      skills: [skill("Python", 30, true, ["your skills", "RootLayer"]), skill("Kubernetes", 18, false)],
      funnel: { total: { applied: 20, replies: 2, interviews: 1, rejected: 6 },
                by_role: [{ role: "Software Engineer", applied: 20, replies: 2, interviews: 1, rejected: 6 }] },
      noted_gaps: [],
    },
  });
  await page.goto("/careers");

  const panel = page.getByRole("region", { name: "What employers ask for" });
  await expect(panel.getByText("Counted over 40 junior-level ads for Software Engineer")).toBeVisible();
  await expect(panel.getByText("1 of the 2 most asked-for skills aren't in your profile yet.", { exact: false })).toBeVisible();
  await expect(panel.getByText("12 more ads are still being read.", { exact: false })).toBeVisible();
  await expect(panel.getByText("You show it: your skills, RootLayer")).toBeVisible();
  await expect(panel.getByRole("listitem").filter({ hasText: "Kubernetes" }).getByText("Not in your profile yet")).toBeVisible();
  await expect(panel.getByText("18 of 40 ads")).toBeVisible();
  const all = panel.getByRole("row", { name: /^All/ });
  await expect(all.getByRole("cell").last()).toHaveText("10%");
  api.expectAllMocked();
});

const NO_MARKET = { roles: [], ads: 0, level: "", matched_ads: 0, read_ads: 0, waiting: 0, skills: [],
                    funnel: { total: { applied: 0, replies: 0, interviews: 0, rejected: 0 }, by_role: [] }, noted_gaps: [] };
const PLAN = {
  id: 7, target: "ML Engineer", created_at: "2026-11-23T10:00:00Z", done: [],
  plan: {
    diagnosis: "Strong research ML; little production infrastructure.",
    strengths: ["Reproducible GPU training (Cambium)"],
    goals: [{ id: "g1", goal: "Ship a model service", measure: "Deployed with CI and a rollback", by: "60 days" }],
    tracks: [{
      id: "t1", skill: "Kubernetes", why: "Platform teams ask for it.", market: { ads: 18, of: 40, shown: false },
      study: [{ id: "t1.s1", text: "Pods, deployments and services" }, { id: "t1.s2", text: "Helm charts" }],
      resources: [{ name: "Kubernetes Up & Running", url: "", checked: false }],
      project: { id: "t1.p", title: "Serve Cambium on k8s", brief: "Package the scorer.", builds_on: "Cambium",
                 done_when: "A rolling deploy passes its health check" },
      proof: { id: "t1.r", kind: "certification", target: "CKAD", why: "Employers can check it." },
      timeline: "2 months",
    }],
    applications: ["Most replies came from ML roles: focus there."],
    venues: [],
  },
};

test("the career plan is made, kept on the server, and its items ticked off", async ({ page }) => {
  await signIn(page);
  const marks: unknown[] = [];
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/careers/exposure": { roles: [], evidence: null },
    "GET /api/careers/market": NO_MARKET,
    "GET /api/careers/plan": { plan: null },
    "POST /api/careers/plan": { sse: [{ type: "start", message: "Counting what employers ask for…" }, { type: "plan", ...PLAN },
                                      { type: "done" }] },
    "PUT /api/careers/plan/items": (request) => {
      const body = request.postDataJSON();
      marks.push(body);
      return { done: body.done ? [body.item_id] : [] };
    },
  });
  await page.goto("/careers");
  await page.getByRole("button", { name: "Make my plan" }).click();

  await expect(page.getByRole("heading", { name: "Your plan for ML Engineer" })).toBeVisible();
  await expect(page.getByText("Strong research ML; little production infrastructure.")).toBeVisible();
  await expect(page.getByText("Reproducible GPU training (Cambium)")).toBeVisible();
  await expect(page.getByText("within 60 days")).toBeVisible();
  await expect(page.getByText("Asked for in 18 of 40 ads")).toBeVisible();
  await expect(page.getByText("Builds on Cambium")).toBeVisible();
  await expect(page.getByText("Aim for (Certification): CKAD")).toBeVisible();
  await expect(page.getByText("(not checked: search for it before relying on it)")).toBeVisible();
  await expect(page.getByText("Most replies came from ML roles: focus there.")).toBeVisible();
  await expect(page.getByText("0 of 5 done", { exact: false })).toBeVisible();

  await page.getByRole("checkbox", { name: "Kubernetes step 2" }).check();
  await expect.poll(() => marks.at(-1)).toEqual({ plan_id: 7, item_id: "t1.s2", done: true });
  await expect(page.getByText("1 of 5 done", { exact: false })).toBeVisible();
  await expect(page.getByRole("button", { name: "Make a new plan" })).toBeVisible();
  api.expectAllMocked();
});

test("a saved plan is shown on arrival", async ({ page }) => {
  await signIn(page);
  await mockApi(page, {
    ...SHELL,
    "GET /api/careers/exposure": { roles: [], evidence: null },
    "GET /api/careers/market": NO_MARKET,
    "GET /api/careers/plan": { ...PLAN, done: ["g1"] },
  });
  await page.goto("/careers");
  await expect(page.getByRole("checkbox", { name: "Ship a model service" })).toBeChecked();
  await expect(page.getByText("1 of 5 done", { exact: false })).toBeVisible();
});

test("a plan's looked-up resources link to their page, and its venues come with where they were found", async ({ page }) => {
  await signIn(page);
  const track = { ...PLAN.plan.tracks[0], resources: [
    { name: "Kubernetes Up & Running", url: "https://www.oreilly.com/library/view/kubernetes-up-and/9781098110192/",
      title: "Kubernetes: Up and Running, 3rd Edition", checked: true },
    { name: "A Missing Book", url: "", checked: false },
  ] };
  await mockApi(page, {
    ...SHELL,
    "GET /api/careers/exposure": { roles: [], evidence: null },
    "GET /api/careers/market": NO_MARKET,
    "GET /api/careers/plan": { ...PLAN, plan: { ...PLAN.plan, tracks: [track], venues_searched: true, venues: [
      { id: "v1", name: "PyData London", url: "https://www.meetup.com/pydata-london-meetup/", kind: "meetup",
        when: "9 December 2026", why: "Monthly ML talks." },
      { id: "v2", name: "ML hackathons in London", url: "https://www.hackathonradar.com/discover/london/ai/2026",
        kind: "listing", when: "", why: "Hackathons to enter." },
    ] } },
  });
  await page.goto("/careers");

  await expect(page.getByRole("link", { name: "Kubernetes Up & Running" })).toHaveAttribute("href", /oreilly\.com/);
  await expect(page.getByText("A Missing Book (not checked", { exact: false })).toBeVisible();
  const venues = page.getByRole("region", { name: "Where to show up" });
  await expect(venues.getByRole("link", { name: "PyData London" })).toHaveAttribute("href", "https://www.meetup.com/pydata-london-meetup/");
  await expect(venues.getByText("9 December 2026")).toBeVisible();
  await expect(venues.getByText("Listing", { exact: true })).toBeVisible();
  await expect(page.getByText("0 of 7 done", { exact: false })).toBeVisible();
  await expect(venues.getByRole("checkbox", { name: "Went to or joined PyData London" })).toBeVisible();
});

test("a job page never shows the old placeholder score", async ({ page }) => {
  await signIn(page);
  // Saved in this browser before scores named their occupation
  const job = { ...JOBS[0], description: "Python services.", exposure_score: 0.5 };
  await page.addInitScript((j) => sessionStorage.setItem("job_1", JSON.stringify(j)), job);
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/jobs/1/letter-reason": { reason: "" },
    "GET /api/jobs/1/sponsorship": { sponsorship: "offered", evidence: "", clearance: "", licensed_sponsor: false, sponsor_name: "", mark: "" },
    "POST /api/jobs/analyze": { sse: [{ type: "job_fit", ranked_jobs: [{ fit_score: 84, level_match: "strong",
      matched_skills: ["Python"], skill_gaps: [], reasoning: "Strong backend overlap." }] }] },
  });
  await page.goto("/jobs/1");

  const section = page.getByRole("region", { name: "AI exposure of this role" });
  await expect(section.getByText("Not enough data")).toBeVisible();
  await expect(section.getByText(/50%/)).toHaveCount(0);
  api.expectAllMocked();
});

test("coming back from a job's posting asks whether you applied, and yes tracks it with the ad and its fit", async ({ page }) => {
  await signIn(page);
  const job = { ...JOBS[0], description: "Python services." };
  await page.addInitScript((j) => sessionStorage.setItem("job_1", JSON.stringify(j)), job);
  await page.context().route("https://jobs.example.com/**", (route) => route.fulfill({ body: "<html>posting</html>" }));
  const posts: unknown[] = [];
  let opened = 0;
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/jobs/1/letter-reason": { reason: "" },
    "GET /api/jobs/1/sponsorship": { sponsorship: "offered", evidence: "", clearance: "", licensed_sponsor: false, sponsor_name: "", mark: "" },
    "POST /api/jobs/analyze": { sse: [{ type: "job_fit", ranked_jobs: [{ fit_score: 84, level_match: "strong",
      matched_skills: ["Python"], skill_gaps: ["Go"], reasoning: "Strong backend overlap." }] }] },
    "POST /api/jobs/1/opened": () => { opened += 1; return { ok: true }; },
    "POST /api/jobs/applied": (request) => { posts.push(request.postDataJSON()); return { id: "a9", status: "Applied" }; },
  });
  await page.goto("/jobs/1");
  await expect(page.getByText("Strong backend overlap.")).toBeVisible();

  const [posting] = await Promise.all([page.waitForEvent("popup"), page.getByRole("link", { name: /View posting/ }).click()]);
  await posting.close();
  await expect.poll(() => opened).toBe(1);
  await page.bringToFront();
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await page.getByRole("button", { name: "Yes, I applied" }).click();

  await expect.poll(() => posts.length).toBe(1);
  expect(posts[0]).toMatchObject({ job: { id: "1", title: "Graduate Software Engineer", company: "Acme Robotics" },
                                   fit: { fit_score: 84, level_match: "strong", skill_gaps: ["Go"] } });
  await expect(page.getByRole("button", { name: "Applied", exact: true })).toBeDisabled();
  await expect(page.getByText("Did you apply on Acme Robotics's site?")).toHaveCount(0);
  api.expectAllMocked();
});

test("an application tracked from email can be linked to the ad it was made through", async ({ page }) => {
  await signIn(page);
  let linked = false;
  const fromEmail = () => app("e1", "Applied", linked
    ? { job_id: "wd-1", job_url: "https://jobs.example.com/wd-1", ad_link: "you" }
    : { job_id: "email:abc", job_url: "", ad_link: null });
  const picks: unknown[] = [];
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/applications": () => [fromEmail()],
    "GET /api/applications/e1/ads": { linked: "", ads: [
      { id: "j1", title: "Graduate Software Engineer, London", location: "London", url: "https://jobs.example.com/wd-1",
        created_at: "2026-10-02T00:00:00Z", opened: "2026-10-03T00:00:00Z", text_chars: 4000 },
      { id: "j2", title: "Graduate Software Engineer, Leeds", location: "Leeds", url: "https://jobs.example.com/wd-2",
        created_at: "2026-10-01T00:00:00Z", opened: "", text_chars: 3000 },
    ] },
    "POST /api/applications/e1/ad": (request) => { picks.push(request.postDataJSON()); linked = true; return { ok: true }; },
  });
  await page.goto("/applications");
  await page.getByRole("button", { name: /Role e1 at Company e1/ }).click();
  const panel = page.getByRole("dialog", { name: "Application details" });
  const ads = panel.getByRole("list", { name: "Ads from Company e1" });
  await expect(ads.getByRole("listitem")).toHaveCount(2);
  await expect(ads.getByText("you opened it", { exact: false })).toHaveCount(1);

  await panel.getByRole("button", { name: "This one: Graduate Software Engineer, London" }).click();
  await expect.poll(() => picks).toEqual([{ job_id: "j1" }]);
  await expect(panel.getByRole("heading", { name: "Which ad was this?" })).toHaveCount(0);
  await expect(panel.getByRole("link", { name: /View the original posting/ })).toBeVisible();
  api.expectAllMocked();
});

test("a saved job whose ad can't be read takes the ad pasted in, and shows it", async ({ page }) => {
  await signIn(page);
  const job = { id: "linkedin-1", title: "Graduate Engineer", company: "Reply", location: "London", url: "https://www.linkedin.com/jobs/view/1/" };
  await page.addInitScript((j) => sessionStorage.setItem("job_linkedin-1", JSON.stringify(j)), job);
  const ad = "You will build cloud systems with our London team. ".repeat(20).trim();
  const read: string[] = [];
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/jobs/linkedin-1/letter-reason": { reason: "" },
    "GET /api/jobs/linkedin-1/sponsorship": { sponsorship: "not_stated", evidence: "", clearance: "", licensed_sponsor: false, sponsor_name: "", mark: "" },
    "POST /api/jobs/analyze": (request) => {
      const text = request.postDataJSON().job.description ?? "";
      read.push(text);
      return { sse: text
        ? [{ type: "ad", description: text }, { type: "job_fit", ranked_jobs: [{ fit_score: 78, level_match: "strong", reasoning: "Suits you." }] }, { type: "done" }]
        : [{ type: "ad", description: "" }, { type: "no_text", message: "No text." }, { type: "done" }] };
    },
  });
  await page.goto("/jobs/linkedin-1");
  const form = page.getByRole("form", { name: "Paste the ad" });
  await form.getByLabel("Paste the ad").fill("Too short");
  await form.getByRole("button", { name: "Use this ad" }).click();
  await expect(form.getByRole("alert")).toContainText("too little");
  await form.getByLabel("Paste the ad").fill(ad);
  await form.getByRole("button", { name: "Use this ad" }).click();
  await expect(page.getByText("Suits you.")).toBeVisible();
  await expect(page.getByText(ad)).toBeVisible();
  await expect(form).toHaveCount(0);
  expect(read[read.length - 1]).toBe(ad);
  api.expectAllMocked();
});

test("a link the site refuses can be analysed from the ad pasted instead, keeping the link", async ({ page }) => {
  await signIn(page);
  const link = "https://fca.wd3.myworkdayjobs.com/en-US/FCA_earlycareers/job/London/Graduate_JR0022847";
  const sent: unknown[] = [];
  await mockApi(page, {
    ...SHELL,
    "GET /api/jobs": { jobs: [], has_more: false, discovering: false, sponsorship: "any" },
    "POST /api/jobs/from-url": { status: 400, json: { detail: "Couldn't read that listing — try a direct job-posting link." } },
    "POST /api/jobs/from-text": (request) => {
      sent.push(request.postDataJSON());
      return { job: { id: "t1", job_id: "t1", title: "Data Graduate Programme", company: "Financial Conduct Authority",
                      location: "London", url: link, description: "The ad.", source: "user-text" } };
    },
  });
  await page.goto("/jobs");
  await page.getByLabel("Paste a job link").fill(link);
  await page.getByRole("button", { name: "Analyse", exact: true }).click();
  await expect(page.getByRole("alert").filter({ hasText: "Couldn't read that listing" })).toBeVisible();

  await page.getByRole("button", { name: "Paste the ad instead" }).click();
  const form = page.getByRole("form", { name: "Paste the ad" });
  await form.getByLabel("Job title").fill("Data Graduate Programme");
  await form.getByLabel("Employer").fill("Financial Conduct Authority");
  await form.getByLabel("The ad").fill("You'll rotate through data, software and cyber teams.");
  await form.getByRole("button", { name: "Analyse this ad" }).click();

  await expect.poll(() => sent).toEqual([{ title: "Data Graduate Programme", company: "Financial Conduct Authority",
                                           location: "", description: "You'll rotate through data, software and cyber teams.",
                                           url: link }]);
  await expect(page).toHaveURL(/\/jobs\/t1$/);
});

test("Home lists assessments by deadline, and marking one done can be undone", async ({ page }) => {
  await signIn(page);
  const open = [
    { key: "app:1", company: "Optiver", role: "Graduate Software Engineer", tracked: true, deadline: "2030-01-08", days_left: 1, minutes: 102,
      summary: "Asks you to complete assessments.", gmail_id: "abc", emails: 2 },
    { key: "co:bank", company: "Bank of England", role: "", tracked: false, deadline: null, days_left: null, minutes: null,
      summary: "Asks you to take a test.", gmail_id: "def", emails: 1 },
  ];
  const record = { done: 0, moved_on: 0, not_passed: 0, waiting: 0, missed: 0 };
  const marks: unknown[] = [];
  let current = { open, record };
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/careers/exposure": { roles: [], evidence: null },
    "GET /api/jobs": { jobs: [], has_more: false, discovering: false, sponsorship: "any" },
    "GET /api/assessments": () => current,
    "POST /api/assessments/mark": (request) => {
      const body = request.postDataJSON();
      marks.push(body);
      current = body.state === "open" ? { open, record } : { open: [open[1]], record: { ...record, done: 1, waiting: 1 } };
      return current;
    },
  });
  await page.goto("/dashboard");

  const card = page.getByRole("region", { name: "Assessments to do" });
  await expect(card.getByRole("listitem")).toHaveCount(2);
  await expect(card.getByRole("listitem").first()).toContainText("Optiver");
  await expect(card.getByText("Due tomorrow")).toBeVisible();
  await expect(card.getByText("about 1 h 42 min")).toBeVisible();
  await expect(card.getByText("No deadline given")).toBeVisible();
  await expect(card.getByRole("link", { name: "Open email" }).first()).toHaveAttribute("href", /#all\/abc$/);

  await card.getByRole("button", { name: "Mark the Optiver test as done" }).click();
  await expect(card.getByRole("listitem")).toHaveCount(1);
  await expect(card.getByText("1 done (1 waiting)")).toBeVisible();
  expect(marks.at(-1)).toEqual({ key: "app:1", state: "done" });

  await card.getByRole("button", { name: "Undo" }).click();
  await expect(card.getByRole("listitem")).toHaveCount(2);
  expect(marks.at(-1)).toEqual({ key: "app:1", state: "open" });
  api.expectAllMocked();
});

const HOME = {
  ...SHELL,
  "GET /api/careers/exposure": { roles: [], evidence: null },
  "GET /api/jobs": { jobs: [], has_more: false, discovering: false, sponsorship: "any" },
  "GET /api/assessments": { open: [], record: { done: 0, moved_on: 0, not_passed: 0, waiting: 0, missed: 0 } },
};

test("Home brings up an overdue result once, with a message to copy and who to send it to", async ({ page, context }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await signIn(page);
  const late = { key: "a1", stage: "interview", company: "Acme Robotics", role: "Graduate Engineer", since: "2026-11-09", happened_on: null,
    expected_on: null, remind_on: "2026-11-23", days_over: 3, contact: { name: "Dana Reed", email: "dana@example.com", gmail_id: "abc" },
    job_url: "", message: "Hello Dana,\n\nIs there any update?" };
  const early = { ...late, key: "a2", stage: "test", company: "Beta Systems", remind_on: "2030-01-08", days_over: -5, contact: null };
  const record = { sent: 0, answered: 0 };
  const posts: unknown[] = [];
  let current: object = { overdue: [late], waiting: [early], record };
  const api = await mockApi(page, {
    ...HOME,
    "GET /api/results": () => current,
    "POST /api/results/dates": (request) => {
      posts.push(request.postDataJSON());
      current = { overdue: [{ ...late, happened_on: "2026-11-16", expected_on: "2026-11-20" }], waiting: [early], record };
      return current;
    },
    "POST /api/results/mark": (request) => {
      const body = request.postDataJSON();
      posts.push(body);
      current = body.state === "open" ? { overdue: [late], waiting: [early], record } : { overdue: [], waiting: [early], record: { sent: 1, answered: 0 } };
      return current;
    },
  });
  await page.goto("/dashboard");

  const card = page.getByRole("region", { name: "Result overdue" });
  await expect(card.getByText("No answer since your interview")).toBeVisible();
  await expect(card.getByText("Reply to Dana Reed, dana@example.com.")).toBeVisible();
  await expect(card.getByRole("link", { name: "Open their email" })).toHaveAttribute("href", /#all\/abc$/);
  await expect(card.getByText(/test done, reminder on 8 Jan 2030/)).toBeVisible();
  await card.getByRole("button", { name: "Copy message" }).click();
  await expect(card.getByRole("button", { name: "Copied" })).toBeVisible();
  expect((await page.evaluate(() => navigator.clipboard.readText())).replace(/\r/g, "")).toBe(late.message);

  await card.getByText("When did they say you'd hear?").first().click();
  await card.getByLabel("Date of the interview").fill("2026-11-16");
  await card.getByLabel("They said you'd hear by").first().fill("2026-11-20");
  await card.getByRole("button", { name: "Save dates" }).first().click();
  await expect(card.getByText(/They said you'd hear by 20 Nov/)).toBeVisible();
  expect(posts.at(-1)).toEqual({ key: "a1", stage: "interview", happened_on: "2026-11-16", expected_on: "2026-11-20" });

  await card.getByRole("button", { name: "I sent a message about the Acme Robotics interview" }).click();
  const after = page.getByRole("region", { name: "Waiting for a result" });
  await expect(after.getByText(/Acme Robotics marked as sent/)).toBeVisible();
  await expect(after.getByText("1 asked about · 0 answered")).toBeVisible();
  await after.getByRole("button", { name: "Undo" }).click();
  await expect(card.getByText("No answer since your interview")).toBeVisible();
  expect(posts.at(-1)).toEqual({ key: "a1", stage: "interview", state: "open" });
  api.expectAllMocked();
});

test("an application with no answer yet is only labelled, never a follow-up to do", async ({ page }) => {
  await signIn(page);
  const ago = (days: number) => new Date(Date.now() - days * 86400000).toISOString();
  const api = await mockApi(page, { ...HOME, "GET /api/applications": [
    app("1", "Applied", { date_applied: ago(2) }), app("2", "Applied", { date_applied: ago(9) }), app("3", "Applied", { date_applied: ago(20) })] });
  await page.goto("/dashboard");
  await expect(page.getByRole("heading", { name: "Application pipeline" })).toBeVisible();
  await expect(page.getByText(/follow.?up/i)).toHaveCount(0);
  await page.goto("/applications");
  await page.getByRole("button", { name: /^No reply yet/ }).click();
  await expect(page.getByText("Company 1").first()).toBeVisible();
  await expect(page.getByText("Company 2").first()).toBeVisible();
  await expect(page.getByText("Company 3")).toHaveCount(0);
  await expect(page.getByText(/follow.?up/i)).toHaveCount(0);
  api.expectAllMocked();
});

const REAPPLY = { company: "Acme Robotics", rejected_on: "2026-09-22", date: "2030-05-22", from: "employer", url: "https://example.com/rule", early: true,
  rule: { date: "2030-05-22", says: "Acme asks for 8 months between applications.", url: "https://example.com/rule", checked: "2026-12-25" } };

test("a rejected application says when you can reapply, and the date can be yours", async ({ page }) => {
  await signIn(page);
  const saved: unknown[] = [];
  let found: object = REAPPLY;
  const api = await mockApi(page, { ...HOME,
    "GET /api/applications": [app("1", "Rejected", { company: "Acme Robotics", date_applied: new Date().toISOString() })],
    "GET /api/reapply": () => ({ found }),
    "POST /api/reapply": (request) => {
      saved.push(request.postDataJSON());
      found = { ...REAPPLY, date: "2031-01-31", from: "you", url: "" };
      return { found };
    },
  });
  await page.goto("/applications");
  await page.getByRole("button", { name: "Show closed (1)" }).click();
  await page.getByRole("button", { name: /Role 1/ }).first().click();
  const box = page.getByRole("region", { name: "When you can reapply" });
  await expect(box.getByText("You can reapply from 22 May 2030")).toBeVisible();
  await expect(box.getByRole("link", { name: /Acme Robotics's rule/ })).toHaveAttribute("href", "https://example.com/rule");
  await box.getByText("Change the date").click();
  await box.getByLabel("You can reapply from").fill("2031-01-31");
  await box.getByLabel(/Link to the employer's own page/).fill("");
  await box.getByRole("button", { name: "Save date" }).click();
  await expect(box.getByText("You can reapply from 31 Jan 2031").first()).toBeVisible();
  expect(saved).toEqual([{ company: "Acme Robotics", date: "2031-01-31", url: "" }]);
  api.expectAllMocked();
});

test("a job at an employer that turned you down too recently says so", async ({ page }) => {
  await signIn(page);
  await page.addInitScript((j) => sessionStorage.setItem("job_1", JSON.stringify(j)), { ...JOBS[0], description: "Python services." });
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/jobs/1/letter-reason": { reason: "" },
    "GET /api/jobs/1/sponsorship": { sponsorship: "offered", evidence: "", clearance: "", licensed_sponsor: false, sponsor_name: "", mark: "" },
    "POST /api/jobs/analyze": { sse: [{ type: "job_fit", ranked_jobs: [{ fit_score: 84, level_match: "strong", matched_skills: ["Python"], skill_gaps: [], reasoning: "Fits." }] }] },
    "GET /api/reapply": { found: REAPPLY },
  });
  await page.goto("/jobs/1");
  await expect(page.getByText("Too soon to apply to Acme Robotics again")).toBeVisible();
  await expect(page.getByText(/You can reapply from 22 May 2030/)).toBeVisible();
  expect(api.params("/api/reapply")[0].get("company")).toBe("Acme Robotics");
  api.expectAllMocked();
});

test("Home shows no assessments card when there is nothing to do or report", async ({ page }) => {
  await signIn(page);
  await mockApi(page, {
    ...SHELL,
    "GET /api/careers/exposure": { roles: [], evidence: null },
    "GET /api/jobs": { jobs: [], has_more: false, discovering: false, sponsorship: "any" },
    "GET /api/assessments": { open: [], record: { done: 0, moved_on: 0, not_passed: 0, waiting: 0, missed: 0 } },
  });
  await page.goto("/dashboard");
  await expect(page.getByRole("heading", { name: "AI exposure" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Assessments to do" })).toHaveCount(0);
});

test("autopilot can't be started while your Windrush browser is closed, and can once it's back", async ({ page }) => {
  await signIn(page);
  let connected = false;
  const api = await mockApi(page, {
    ...SHELL,
    "GET /api/autopilot/blockers": [],
    "GET /api/autopilot/audit": [],
    "GET /api/autopilot": { settings: { enabled: false, live: false, min_fit: 75, daily_cap: 3, skip_optional: false, rules: {} },
                            running: false, step: "", job: "", started_at: null, sent_last_day: 0, last_run_at: null,
                            next_run_at: null, last: null },
    "GET /api/browser/status": () => connected
      ? { mode: "shared", connected: true, browser: "Chrome/147.0.7727.117", detail: "" }
      : { mode: "shared", connected: false, browser: "", detail: "Nothing answered at its address." },
  });
  await page.goto("/autopilot");
  await expect(page.getByText("Your Windrush browser isn't open")).toBeVisible();
  await expect(page.getByRole("button", { name: "Run now" })).toBeDisabled();

  connected = true;                                               // it's rechecked every few seconds by itself
  await expect(page.getByText("Your Windrush browser · Connected")).toBeVisible({ timeout: 10_000 });
  await expect(page.getByRole("button", { name: "Run now" })).toBeEnabled();
  api.expectAllMocked();
});
