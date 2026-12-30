/* Shapes the API returns. Only the fields the frontend reads are listed. */

export interface Job {
  id?: string;
  job_id?: string;
  title: string;
  company: string;
  location: string;
  salary?: string;
  salary_min?: number | null;
  salary_max?: number | null;
  description?: string;
  url?: string;
  exposure_score?: number | null;
  exposure_occupation?: string | null;
  semantic_score?: number;
  fit_score?: number;              // the model's fit with this user's profile, read in the background (job_fit)
  fit_level?: string;              // "strong" | "ok" | "reach"
  fit_reason?: string;
  tags?: string | string[];
  source?: string;
  level?: string;
  posted_at?: string;
  created_at?: string;
  tracker_status?: string;
  /** An application this may be: a similar title at the same employer, or the same one long ago. */
  maybe_applied?: { title: string; status: string; date?: string | null } | null;
  sponsorship?: string;            // "offered" | "not_offered" | "" (the ad doesn't say)
  sponsorship_evidence?: string;
  clearance?: string;              // "DV" | "SC" | "NPPV" | "unspecified" | ""
  licensed_sponsor?: boolean;      // the employer is on the Home Office sponsor register
  sponsorship_mark?: string;       // the user's own call, which wins
  years_min?: number | null;       // minimum years of experience the ad asks for (LLM-read)
  degree?: string;                 // "required" | "preferred" | "not_mentioned" | ""
  students_only?: number | null;   // 1 when only current students may apply (LLM-read)
  study_evidence?: string;         // the ad's words that limit who may apply by when they study or graduate
  open_to_you?: boolean;           // false when those limits leave this user out
}

export interface StatusStep {
  status: string;
  source: "you" | "autopilot" | "email" | "earlier";
  changed_at: string;
}

export interface Application {
  id: string;
  history?: StatusStep[];
  job_id: string;
  job_title: string;
  company: string;
  location: string;
  job_url: string;
  status: string;
  date_applied: string | null;
  composite_score: number | null;
  exposure_score: number | null;
  fit_score: number | null;
  skill_gaps: string[];
  level_match: string;
  notes: string | null;
  tailored_cv?: string | null;
  /** The questions the agent met on the application form, with each answer and where it came from. */
  questions?: FormAnswer[];
  created_at: string;
  /** How an application made outside Windrush got its feed ad: "matched" by Windrush, "you" picked or marked it. */
  ad_link?: string | null;
}

/** A feed ad an application may have been made through (GET /applications/{id}/ads). */
export interface CandidateAd { id: string; title: string; location: string; url: string; created_at: string; opened: string; text_chars: number }

/* ── Application questions (mirrors api/app/answers.py) ─────────────── */

/** saved: your answer bank · profile: your persona · drafted: written for this job, for you to check ·
    needs_you: a fact nothing you've given states, so it was left blank. */
export type AnswerSource = "saved" | "profile" | "drafted" | "needs_you";

export interface FormAnswer {
  question: string;
  options: string[];
  kind: "fact" | "written";
  source: AnswerSource;
  answer: string;
  /** What the answer rests on, e.g. "Your profile: Notice period = 2 weeks". */
  because: string;
  bank_id: string;
  /** Claims the document check still flags in a drafted answer. */
  flags: string[];
  /** Several of its options may be chosen: the answer is them joined with "; ". */
  multi?: boolean;
  /** Whether the form requires an answer, when that's known. */
  required?: boolean;
  /** Left blank on purpose: it isn't waiting for you. */
  leave_blank?: boolean;
  /** What the form says with the question. */
  details?: string;
  /** The question before it and its answer, when this one's wording leans on them. */
  after?: { question: string; answer: string };
  /** Its list goes on past what could be read. */
  partial?: boolean;
  /** What the form asks couldn't be read. */
  unclear?: boolean;
  /** What autopilot would have answered, held back because a check didn't agree (`because` says why). */
  suggestion?: string;
  /** An inferred answer a second check agreed with. */
  checked?: boolean;
}

/** What one field of the filled form held when it was read back before sending. */
export interface ReceiptLine { label: string; value: string; status: "ok" | "mismatch" | "missing" | "unread"; why: string }

/** Something today's checks say about a past run (GET /autopilot/audit). */
export interface AuditFinding {
  run_id: string; company: string; title: string; outcome: AutopilotOutcome; question: string; answer: string;
  kind: "wrong" | "draft" | "question"; why: string;
}

export interface SavedAnswer {
  id: string;
  question: string;
  answer: string;
  kind: "fact" | "written";
  /** Set when the answer is about one employer: only that employer's forms reuse it. */
  company: string;
  /** The job a written answer was approved for ("" when it wasn't for one): that job gets it first. */
  job_id: string;
  job_title: string;
  created_at: string;
  updated_at: string;
}

export interface RoleExposure {
  title: string;
  kind: "target" | "past";
  occupation: string | null;
  exposure: number | null;
}

export interface TaskEvidence {
  task: string;
  handed_to_ai: number;
}

export interface OccupationEvidence {
  role: string;
  occupation: string;
  most_handed_to_ai: TaskEvidence[];
  least_handed_to_ai: TaskEvidence[];
  tasks_seen: number;
  tasks_listed: number;
  month: string;
}

export interface CareerExposure {
  roles: RoleExposure[];
  evidence: OccupationEvidence | null;
}

/** One skill the ads for the user's target roles ask for, and whether their profile shows it. */
export interface MarketSkill {
  name: string;
  key: string;
  ads: number;
  share: number;
  required: number;
  shown: boolean;
  where: string[];
}

export interface FunnelCounts { applied: number; replies: number; interviews: number; rejected: number }

export interface PlanGoal { id: string; goal: string; measure: string; by: string }
export interface PlanStep { id: string; text: string }
/** A resource the plan names; `checked` once a live search found a page for it (then `url` and `title` are that page). */
export interface PlanResource { name: string; url: string; checked: boolean; title?: string }
export interface PlanTrack {
  id: string;
  skill: string;
  why: string;
  market: { ads: number; of: number; shown: boolean } | null;
  study: PlanStep[];
  resources: PlanResource[];
  project: { id: string; title: string; brief: string; builds_on: string; done_when: string } | null;
  proof: { id: string; kind: string; target: string; why: string } | null;
  timeline: string;
}
/** An event, community, competition or course found by live search; `when` only if the result itself said so. */
export interface PlanVenue { id: string; name: string; url: string; kind: string; when: string; why: string }
export interface CareerPlanBody {
  diagnosis: string;
  strengths: string[];
  goals: PlanGoal[];
  tracks: PlanTrack[];
  applications: string[];
  venues: PlanVenue[];
  venues_searched?: boolean;
}
export interface SavedPlan { id: number; target: string; created_at: string; plan: CareerPlanBody; done: string[] }

/** GET /careers/market: counts over read ads and the user's applications; no model involved. */
export interface MarketDemand {
  roles: string[];
  ads: number;
  level: string;
  matched_ads: number;
  read_ads: number;
  waiting: number;
  skills: MarketSkill[];
  funnel: { total: FunnelCounts; by_role: (FunnelCounts & { role: string })[] };
  noted_gaps: string[];
}

export interface Analysis {
  /** The ad's text couldn't be read, so the job wasn't scored; reasoning says so. */
  no_text?: boolean;
  /** The ad as Windrush read it: a tracked job opens without its text. */
  ad_text?: string;
  fit_score?: number;
  level_match?: string;
  skill_gaps?: string[];
  matched_skills?: string[];
  reasoning?: string;
}

/* ── Persona (mirrors api/app/models.py) ─────────────────────────────── */

// Facts stated on applications. null = not answered: the browser agent leaves those for you.
export type YesNo = boolean | null;

export interface WorkExperience {
  employer: string;
  title: string;
  start_date: string;
  end_date: string;
  is_current: boolean;
  tech_stack: string[];
  achievements: string[];
  metrics: string;
  summary: string;
  /** A position of responsibility rather than a job: listed under Activities & Achievements on CVs. */
  is_activity?: boolean;
}

export interface Education {
  institution: string;
  degree: string;
  start_date: string;
  end_date: string;
  grade: string;
  is_currently_enrolled: boolean;
}

export interface Project {
  name: string;
  url?: string | null;
  problem_solved: string;
  technologies: string[];
  outcomes: string;
  summary: string;
  is_ongoing: boolean;
  not_in_opening?: boolean;
  /** Turned off: left out of CVs and cover letters (still in the profile, still used for job fit and form answers). */
  not_in_documents?: boolean;
}

/** The kinds of job a CV can be for (mirrors KINDS in api/app/cv_layout.py). */
export type CvKind = "software" | "ml" | "research" | "quant" | "scheme";

export interface Research {
  title: string;
  /** What and where it is, as the CV prints it: "SSRN working paper, 2026". */
  status: string;
  finding: string;
  url: string;
  /** The kinds of job it goes on CVs for; empty = any. */
  suits: CvKind[];
  /** The project in this profile that is the same work, so a CV never lists both. */
  project: string;
  not_in_documents: boolean;
}

export interface Achievement {
  text: string;
  kind: "competition" | "open_source" | "award";
  year: string;
  suits: CvKind[];
  project: string;
  not_in_documents: boolean;
}

export interface Certification {
  name: string;
  issuing_organization: string;
  issue_date: string;
  expiration_date: string;
  credential_id: string;
  credential_url: string;
}

export interface BehavioralStory {
  title: string;
  scenario: string;
  action: string;
  result: string;
  tags: string[];
}

export interface SkillCategory {
  category: string;
  skills: string[];
}

export interface CoreInfo {
  first_name: string;
  last_name: string;
  preferred_name: string;
  dob: string;
  email: string;
  phone: string;
  address_line_1: string;
  city: string;
  country: string;
  postcode: string;
  linkedin: string;
  github: string;
  twitter: string;
  portfolio: string;
  website: string;
  /** ORCID iD, e.g. "0009-0009-7786-8549"; shown on CVs as an "ORCID" link. */
  orcid?: string;
  /** The visa in the user's own words: what it is, when it ends, what it allows, sponsorship needed later. */
  visa_status: string;
  visa_type: string;
  /** Month/year it ends, e.g. "11/2027". */
  visa_expiry?: string;
  right_to_work_uk: YesNo;
  /** Now or at any later point. */
  require_sponsorship: YesNo;
  /** Today, to start a job: "no" on a visa that already allows work. */
  require_sponsorship_now?: YesNo;
  security_clearance: string;
  has_government_ties: YesNo;
  nationality: string;
  holds_other_nationality: YesNo;
  other_nationalities: string;
  held_other_nationality: YesNo;
  previous_nationalities: string;
  job_email: string;
  job_password: string;
}

export interface Diversity {
  gender: string;
  ethnicity: string;
  disability_status: string;
  veteran_status: string;
  sexual_orientation: string;
}

export interface Screening {
  why_this_role: string;
  why_this_company: string;
  greatest_strength: string;
  biggest_weakness: string;
  leadership_example: string;
  conflict_resolution: string;
  salary_canonical: string;
  notice_period_canonical: string;
}

export interface Preferences {
  target_titles: string[];
  min_salary?: number | null;
  expected_hourly_rate?: number | null;
  remote_preference: string;
  relocation_willingness: YesNo;
  preferred_locations: string[];
  industries: string[];
  companies_to_avoid: string[];
  company_size_preference: string;
  employment_type: string;
  notice_period: string;
  can_work_in_person: YesNo;
  can_start_immediately: YesNo;
  has_reliable_transportation: YesNo;
  needs_accommodations: YesNo;
}

export interface Persona {
  core_info: CoreInfo;
  diversity: Diversity;
  screening: Screening;
  preferences: Preferences;
  history: WorkExperience[];
  education: Education[];
  projects: Project[];
  certifications: Certification[];
  /** Missing from a profile saved before these existed. */
  research?: Research[];
  achievements?: Achievement[];
  story_bank: BehavioralStory[];
  custom_directives: string;
  skills: SkillCategory[];
  summary: string;
}

/* ── Autopilot (mirrors api/app/autopilot.py) ───────────────────────── */

export interface AutopilotSettings {
  /** Runs on its own every few hours. */
  enabled: boolean;
  /** Sends forms that pass every check; off = practice (fills, never sends). */
  live: boolean;
  min_fit: number;
  daily_cap: number;
  /** A question the form doesn't require and Windrush can't answer is left blank, instead of holding the form. */
  skip_optional: boolean;
  /** What you decided once for questions that come up everywhere; a missing one asks you each time. */
  rules: AutopilotRules;
}

export interface AutopilotRules { future_contact?: "yes" | "no"; ai_notes?: "yes" | "no"; equality?: "prefer_not"; heard?: "linkedin" | "job_board" | "company_site" }

export interface AutopilotStatus {
  settings: AutopilotSettings;
  running: boolean;
  /** Being stopped by the user. */
  stopping?: boolean;
  step: string;
  job: string;
  started_at: string | null;
  sent_last_day: number;
  last_run_at: string | null;
  next_run_at: string | null;
  last: { finished_at: string; live: boolean; counts: Partial<Record<AutopilotOutcome | "closed" | "parked", number>>; note: string } | null;
}

export type AutopilotOutcome =
  | "running" | "submitted" | "unconfirmed" | "ready" | "needs_you" | "awaiting_code" | "your_turn" | "skipped"
  | "failed" | "dismissed"
  /** Was waiting, and the user has applied to the job since: worked out by the API when the runs are read. */
  | "applied";

export interface AutopilotRun {
  id: string;
  job_id: string;
  job_title: string;
  company: string;
  location: string;
  job_url: string;
  outcome: AutopilotOutcome;
  /** Filled in practice mode, where nothing is sent. */
  practice: boolean;
  fit_score: number | null;
  /** Why it wasn't sent. */
  reasons: string[];
  questions: FormAnswer[];
  notes: string | null;
  cv_doc_id: string | null;
  letter_doc_id: string | null;
  application_id: string | null;
  /** What the ad requires that the persona doesn't show, for the user only: the letter leaves it out. */
  gaps?: string[];
  /** Why each project is on the CV, best first. */
  project_picks?: { name: string; reason: string }[];
  /** Kept screenshots: "form" (filled, before sending) and "confirm" (after). */
  screenshots: ("form" | "confirm")[];
  /** What kept the form back, comma-joined: questions, form, documents, cap, off, code, unopened, ai_rule, employer. */
  hold?: string | null;
  /** The filled form read back, field by field. */
  receipt?: ReceiptLine[];
  /** Other jobs at this employer: how many wait here, this one included, and which were applied to, latest first. */
  employer?: { waiting: number; applied: { title: string; date: string }[] };
  /** Why it's too soon to apply to this employer again, when it is. */
  too_soon?: string;
  /** Set when the submit button may have been clicked. */
  submit_clicked_at?: string | null;
  created_at: string;
  updated_at: string;
}

/** A question held forms are waiting on (GET /autopilot/blockers). */
export interface AutopilotBlocker {
  question: string;
  options: string[];
  kind: "fact" | "written";
  multi: boolean;
  draft: string;
  /** Claims the document check flags in the draft. */
  flags: string[];
  /** A written question about you rather than the employer: approved once, the answer is reused word for word. */
  reusable: boolean;
  /** The employer asking; "" when several do. */
  company: string;
  names_employer: boolean;
  jobs: { id: string; job_id: string; title: string; company: string }[];
  /** How many of those forms wait on nothing else. */
  unlocks: number;
  details?: string;
  after?: { question: string; answer: string };
  partial?: boolean;
  unclear?: boolean;
  suggestion?: string;
  because?: string;
  required?: boolean;
}

/* ── Gmail tracking (mirrors api/app/gmail.py) ──────────────────────── */

export interface GmailStatus {
  /** GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET are set. */
  configured: boolean;
  connected: boolean;
  email: string | null;
  /** Why it stopped (Google ended the access): connect again. */
  problem: string | null;
  last_sync_at: string | null;
  syncing: boolean;
  last: { finished_at: string; counts: Record<string, number>; error?: string } | null;
  redirect_uri: string;
  backfill?: Backfill | null;
}

export type BackfillPeriod = "6m" | "1y" | "2y";

export interface Backfill {
  period: BackfillPeriod;
  running: boolean;
  stop: boolean;
  /** How many emails it has to read; null until it has listed them. */
  to_read: number | null;
  read: number;
  counts: Record<string, number>;
  added: { added: number; linked: number; emails: number; left: number } | null;
  error: string | null;
  finished_at: string | null;
}

export type EmailKind = "received" | "assessment" | "interview" | "offer" | "rejected" | "other";
export type EmailDecision = "applied" | "suggested" | "unmatched" | "noted" | "confirmed" | "dismissed" | "undone";

export interface OpenAssessment {
  key: string;
  company: string;
  role: string;
  tracked: boolean;
  deadline: string | null;
  days_left: number | null;
  minutes: number | null;
  summary: string;
  gmail_id: string;
  emails: number;
}

export interface AssessmentRecord {
  done: number;
  moved_on: number;
  not_passed: number;
  waiting: number;
  missed: number;
}

export interface Assessments {
  open: OpenAssessment[];
  record: AssessmentRecord;
}

/** An interview or test the employer hasn't answered about yet. */
export interface AwaitedResult {
  key: string;
  stage: "interview" | "test";
  company: string;
  role: string;
  /** The day of the latest interview email, or the day the test was done. */
  since: string;
  happened_on: string | null;
  expected_on: string | null;
  remind_on: string;
  days_over: number;
  contact: { name: string; email: string; gmail_id: string } | null;
  job_url: string;
  message: string;
}

export interface Results {
  overdue: AwaitedResult[];
  waiting: AwaitedResult[];
  record: { sent: number; answered: number };
}

/** When the user can apply again to an employer that turned them down. */
export interface Reapply {
  company: string;
  rejected_on: string;
  date: string | null;
  /** Whose date it is: the user's own, or worked out from the employer's published rule. */
  from: "you" | "employer" | null;
  url: string;
  rule: { date: string; says: string; url: string; checked: string } | null;
  early: boolean;
}

export interface EmailEvent {
  id: string;
  gmail_id: string;
  received_at: string;
  sender: string;
  subject: string;
  snippet: string;
  kind: EmailKind;
  company: string;
  role: string;
  summary: string;
  application_id: string | null;
  /** The status the email points to. */
  proposed: string | null;
  decision: EmailDecision;
  status_before: string | null;
  app_title: string | null;
  app_company: string | null;
  app_status: string | null;
}

/* Profile suggestions (api/app/enrich.py): what GitHub, the website and a LinkedIn export would add to the persona. */

export type SuggestionSource = "github" | "website" | "linkedin";
export type SuggestionSection =
  | "core_info" | "summary" | "skills" | "history" | "education" | "projects" | "certifications";

export interface ProfileSuggestion {
  id: string;
  source: SuggestionSource;
  section: SuggestionSection;
  /** add: a new entry or skill · fill: empty fields of an existing entry (or a contact field) filled in. */
  action: "add" | "fill";
  /** The entry it adds or fills: a project's name, "Title at Employer", an institution, a skill, a field. */
  key: string;
  /** For a skill: the persona group it goes in. */
  category: string;
  /** add: the entry (or the skill's name) · fill: {field: value} for each field it fills. */
  value: string | Record<string, unknown>;
  evidence: { text?: string; url?: string; detail?: string };
  created_at: string;
}

export interface SourceRead {
  address: string;
  at?: string;
  added?: number;
  error?: string;
}

export interface ProfileSuggestions {
  suggestions: ProfileSuggestion[];
  /** The source being read now, or "". */
  reading: "" | "github" | "website";
  sources: Record<SuggestionSource, SourceRead>;
}

/** The last job collection, as GET /jobs reports it on page 1. */
export interface FeedCollection {
  running: boolean;
  started_at?: string;
  finished_at?: string | null;
  found?: number | null;
  added?: number | null;
  failed?: boolean;
  /** When the next scheduled one is due; null when collection is off. */
  next_at?: string | null;
}

/** What GET /jobs adds on page 1: how many match, what the filters hide, and when the feed was refreshed. */
export interface FeedSummary {
  total: number;
  hidden: { sponsorship: number; dealt_with: number; graduation?: number };
  collection: FeedCollection | null;
}
