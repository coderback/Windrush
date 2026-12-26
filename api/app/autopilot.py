"""
Autopilot: applies to jobs from the user's feed on its own, inside the guardrails the user set.

Each run first picks up what earlier runs left (_again): forms held on questions the user has since answered, forms
that only the daily limit held, jobs a lower threshold now takes, and tries that broke. Then it works down the feed,
best match first:
  1. only forms on Greenhouse, Lever, Ashby and Workable. LinkedIn and Indeed forbid automated applying, and
     sites that want an account per employer (Workday) are left to the user;
  2. the fit score must reach the user's threshold, and a stretch in seniority ('reach') is skipped;
  3. the form is read before anything is written or opened (form_preview): a job that has closed is dropped, and a
     form that asks something only the user can answer is parked with its questions, which costs no browser;
  4. the tailored CV and cover letter are written and fact-checked, as on the job page;
  5. a browser nobody watches fills the form, and it is sent only if nothing needs the user: every answer
     came from the answer bank or the profile (none drafted, none left blank), no required field is empty,
     neither document claims something the profile doesn't back, and fewer than the daily limit went out
     in the last 24 hours. In practice mode nothing is sent at all. The settings and the tracker are read again at
     that moment, not taken from the start of the run.
Whatever is held back goes to the queue with its reasons; the user's answers there are saved, so the next
form that asks is clean, and the held form carries on by itself. A sent form keeps two screenshots: the filled form,
and the page after sending.
"""
import asyncio
import base64
import hashlib
import io
import json
import logging
import os
import re
import time
import zipfile
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from . import (agent, ai_rules, answers, browser_agent, doc_check, doc_render, eligibility, form_preview, jobs_db, pdf_generator, reapply, same_job, semantic,
               shared_browser, standing, tracker, verify)

logger = logging.getLogger("windrush.autopilot")

# skip_optional: a question the form doesn't require and Windrush has no answer to is left blank, instead of holding it.
# rules: what the user decided once for questions that come up everywhere (standing.RULES); rules_at: when they last did.
DEFAULTS = {"enabled": False, "live": False, "min_fit": 75, "daily_cap": 3, "skip_optional": False, "rules": {},
            "rules_at": ""}
MIN_FIT = (50, 100)
DAILY_CAP = (1, 10)

# Applicant tracking systems whose forms take an application without an account: host (and its subdomains).
ATS_HOSTS = {"greenhouse.io": "Greenhouse", "lever.co": "Lever", "ashbyhq.com": "Ashby", "workable.com": "Workable"}

_FEED_DEPTH = 2000      # feed jobs looked through for ones autopilot can apply to. Most of the feed isn't on a
                        # supported tracker, and what's been tried stays in it: 60 left 10 of 269 in reach
_SCORE_PER_RUN = 15     # fit-scored at a time (one model call per 5, at once) …
_SCORE_MAX = 45         # … and per run, when too few of the first ones fit
_PREVIEWS_AT_ONCE = 6
_PARK_PER_RUN = 10      # forms parked on their questions without being opened, per run
_RECHECK_PER_RUN = 20   # held forms whose questions are asked again, per run
_PER_COMPANY = 2        # forms filled for one employer, per run
_MAX_TRIES = 3          # times autopilot works on a job by itself when tries break
_RETRY_AFTER = timedelta(hours=6)   # before the second try; twice that before the third
_TOO_MANY_YEARS = 4     # an ad asking a junior for this many is passed over without scoring
_EXTRA_FILLS = 2        # forms filled per run: the daily limit plus this many, for ones that get held back
_MAX_FILLS = 8
_EVERY = timedelta(hours=6)         # scheduled runs, while autopilot is on
_TICK_S = 60
_NUDGE_AFTER_S = 120                # a scheduled user's new answers are picked up once they've stopped for this long


# ── Settings ──────────────────────────────────────────────────────────────────────────────────

def settings(user_id: str) -> dict:
    return {**DEFAULTS, **clean_settings(tracker.get_autopilot_settings(user_id), strict=False)}


def clean_settings(raw: dict, strict: bool = True) -> dict:
    """The known settings in `raw`, checked. strict: a bad value raises ValueError, else it is dropped."""
    out: dict = {}
    for name in ("enabled", "live", "skip_optional"):
        if name in raw:
            if isinstance(raw[name], bool):
                out[name] = raw[name]
            elif strict:
                raise ValueError(f"{name} must be true or false")
    for name, (low, high) in (("min_fit", MIN_FIT), ("daily_cap", DAILY_CAP)):
        if name in raw:
            value = raw[name]
            if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high:
                out[name] = value
            elif strict:
                raise ValueError(f"{name} must be a whole number from {low} to {high}")
    if "rules" in raw:
        out["rules"] = standing.clean(raw["rules"], strict)
    if not strict and isinstance(raw.get("rules_at"), str):
        out["rules_at"] = raw["rules_at"]       # Windrush's own to set
    return out


def save_settings(user_id: str, changes: dict) -> dict:
    """Apply `changes` (validated) to the user's settings and return them all."""
    before = settings(user_id)
    merged = {**before, **clean_settings(changes)}
    if merged["rules"] != before["rules"]:
        merged["rules_at"] = datetime.now(timezone.utc).isoformat()
        nudge(user_id)      # forms held on what a rule now settles carry on
    tracker.save_autopilot_settings(user_id, merged)
    return merged


# ── Which jobs, and whether to send ───────────────────────────────────────────────────────────

def ats_of(url: str) -> str:
    """The applicant tracking system a job's form is on ('Greenhouse'…), or '' if autopilot doesn't apply there."""
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https":
        return ""
    return next((name for domain, name in ATS_HOSTS.items() if host == domain or host.endswith("." + domain)), "")


def _listed(items: list[str], limit: int = 4) -> str:
    shown = "; ".join(f"“{item}”" for item in items[:limit])
    return shown + (f" and {len(items) - limit} more" if len(items) > limit else "")


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def open_questions(questions: list[dict], skip_optional: bool = False) -> tuple[list[dict], list[dict], list[dict]]:
    """A form's questions that still need the user, as (blank, drafted, other): ones with no answer, written ones
    drafted for this job and unread, and answers that came from neither the answer bank nor the profile. A follow-up
    that doesn't apply needs nobody, nor does one deliberately left blank (leave_blank); with skip_optional, neither does
    a blank the form itself doesn't require."""
    unanswered = [(i, q) for i, q in enumerate(questions) if q.get("source") == "needs_you" or not q.get("answer")]
    blank = [q for i, q in unanswered if answers.follow_up_applies(questions, i)
             and not answers.spare(questions, i) and not (skip_optional and q.get("required") is False)
             and not (q.get("leave_blank") and q.get("required") is not True)]
    left_out = [q for _, q in unanswered if q not in blank]
    drafted = [q for q in questions if q not in blank and q.get("source") == "drafted"]
    # Anything else that isn't the answer bank or the profile isn't the user's own data either.
    other = [q for q in questions if q not in blank + drafted + left_out
             and (q.get("source") not in ("saved", "profile") or q.get("flags"))]
    return blank, drafted, other


# What the agent's notes say when the employer's site stopped it with a bot check rather than the form beating it
# ("Workday's security check prevented me from opening the form"): the user can open it in their own browser.
_SECURITY_CHECK = re.compile(r"security check|captcha|verify (?:that )?you(?:'re| are) (?:a )?human|human verification"
                             r"|bot (?:check|detection|protection)|(?:traffic|robot) check", re.I)


def blocked_by_security_check(notes: str) -> bool:
    """Whether the agent's notes say a security check on the site kept it from the form."""
    return bool(_SECURITY_CHECK.search(notes or ""))


def hold_reasons(filled: dict, document_problems: list[str], skip_optional: bool = False) -> list[str]:
    """
    Why a filled form must not go out without the user, as sentences for the queue; [] when it can.
    `filled` is what the fill left behind (browser_agent._finish_unattended): {ready, error, questions, empty}.
    """
    reasons = []
    if filled.get("error"):
        reasons.append(f"The agent hit a problem: {filled['error']}"[:300])
    elif not filled.get("ready") and blocked_by_security_check(filled.get("notes") or ""):
        reasons.append("A security check on the employer's site stopped the agent before it could fill the form: "
                       "open the job in your own browser to apply, or leave it for the next run to try again.")
    elif not filled.get("ready"):
        reasons.append("The agent couldn't finish the form.")
    blank, drafted, other = ([q["question"] for q in group]
                             for group in open_questions(filled.get("questions") or [], skip_optional))
    if blank:
        reasons.append(f"{_plural(len(blank), 'question')} only you can answer: {_listed(blank)}")
    if drafted:
        reasons.append(f"{_plural(len(drafted), 'written answer')} drafted for this job that you haven't read: "
                       f"{_listed(drafted)}")
    if other:
        reasons.append(f"{_plural(len(other), 'answer')} that didn't come from your saved answers or profile: "
                       f"{_listed(other)}")
    empty = filled.get("empty") or []
    if empty:
        reasons.append(f"{_plural(len(empty), 'required field')} still empty: {_listed(empty)}")
    self_answered = filled.get("self_answered") or []
    if self_answered:
        reasons.append(f"{_plural(len(self_answered), 'answer')} the agent chose itself, not from your saved "
                       f"answers or persona: {_listed(self_answered)}")
    wrong = verify.failures(filled.get("receipt") or [])
    if wrong:
        reasons.append(f"{_plural(len(wrong), 'field')} on the form didn't read back as it should: " + "; ".join(wrong[:4])
                       + (f" and {len(wrong) - 4} more" if len(wrong) > 4 else ""))
    return reasons + list(document_problems)


# What kept a form back, for deciding when it's worth another try (_again): questions - the user's to answer; form -
# the agent left it unfinished; documents - a claim the profile doesn't back; cap - the daily limit; off - sending was
# turned off meanwhile; code - the site wants a code it emailed the user; unopened - parked before it was filled in;
# ai_rule - the employer wants the candidate's own writing; employer - one of several jobs there, for the user to pick from.
HOLD_KINDS = ("questions", "form", "documents", "cap", "off", "code", "unopened", "ai_rule", "employer")
_THEIRS = {"ai_rule", "employer"}


def _hold_kinds(filled: dict, problems: list[str], skip_optional: bool) -> list[str]:
    kinds = []
    if any(open_questions(filled.get("questions") or [], skip_optional)):
        kinds.append("questions")
    blank = [q["question"] for q in filled.get("questions") or [] if q.get("source") == "needs_you"]
    # A question left for the user is usually a required field still empty too: that isn't the form's doing.
    left = [e for e in filled.get("empty") or [] if not any(browser_agent.form_widgets.same_question(e, b) for b in blank)]
    if filled.get("error") or not filled.get("ready") or filled.get("self_answered") or left \
            or verify.failures(filled.get("receipt") or []):
        kinds.append("form")
    if problems:
        kinds.append("documents")
    return kinds


def document_problems(cv: dict, letter: dict, persona: dict, job: dict, research: str = "") -> list[str]:
    """Claims in the tailored CV or cover letter that the profile doesn't back (doc_check), as sentences."""
    out = []
    for doc_type, doc, extra, name in (("cv", cv, "", "The tailored CV"),
                                       ("cover_letter", letter, research, "The cover letter")):
        findings = doc_check.check_facts(doc_type, doc, persona, job, extra)
        if findings:
            messages = list(dict.fromkeys(f["message"] for f in findings))
            out.append(f"{name} says something your profile doesn't back: " + "; ".join(messages[:3])
                       + (f" and {len(messages) - 3} more" if len(messages) > 3 else ""))
    uncredited = doc_check.check_credit(cv or {}, persona or {})
    if uncredited:
        out.append("The tailored CV leaves out something your profile is clear about: "
                   + "; ".join(f["message"] for f in uncredited) + ".")
    barred = agent.opening_names_barred_project(letter or {}, persona or {})
    if barred:
        out.append(f"The cover letter opens on {', '.join(barred)}, which you keep out of openings.")
    return out


def letter_text(letter: dict) -> str:
    """The letter as the form's text box takes it (as DocEditor.tsx letterToText does)."""
    parts = [letter.get("salutation"), letter.get("subject"), *(letter.get("paragraphs") or []), letter.get("signoff"),
             letter.get("candidate_name")]
    return "\n\n".join(str(p) for p in parts if p)


def _since_last_day() -> str:
    return (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()


def sent_last_day(user_id: str) -> int:
    return tracker.autopilot_sent_since(user_id, _since_last_day())


# ── Screenshots ───────────────────────────────────────────────────────────────────────────────

SCREENSHOTS = ("form", "confirm")


def screenshot_path(run: dict, which: str) -> str:
    """Where a run's screenshot is kept: one per job and kind, so a retry replaces the last one."""
    folder = os.path.join(os.environ.get("APP_DATA_PATH", "/tmp"), "autopilot")
    safe = lambda text: re.sub(r"[^A-Za-z0-9_-]", "_", str(text))[:80]
    return os.path.join(folder, f"{safe(run['user_id'])}-{safe(run['job_id'])}-{which}.jpg")


def _keep_screenshot(run: dict, which: str, b64: str) -> None:
    path = screenshot_path(run, which)
    try:
        if b64:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(base64.b64decode(b64))
        elif os.path.exists(path):
            os.remove(path)   # a retry didn't get this far: don't show the last attempt's
    except Exception as exc:
        logger.warning("couldn't keep the %s screenshot: %s", which, exc)


# ── A run ─────────────────────────────────────────────────────────────────────────────────────

@dataclass
class _Run:
    started_at: str
    live: bool
    step: str = "Starting"
    job: str = ""
    tried: int = 0
    counts: dict = field(default_factory=dict)
    task: asyncio.Task | None = None
    stopping: bool = False
    companies: dict = field(default_factory=dict)   # employer → forms filled this run


@dataclass
class _Candidate:
    job: dict
    verdict: dict            # score_job_fit's, or what an earlier run kept of it
    resumed: bool = False    # an earlier run's job, carried on
    chosen: bool = False     # the user picked it (a retry)
    cached: dict[str, dict] = field(default_factory=dict)   # question key → the answer the preview got for it


_runs: dict[str, _Run] = {}           # user id → the run in progress
_last: dict[str, dict] = {}           # user id → how the last run ended
_codes: dict[str, asyncio.Future] = {}   # run id → the code the user types in, while its form waits for one
_turns: dict[str, asyncio.Future] = {}   # run id → the user's word (go on or not), while its form waits for them
_DOCUMENTS_S = 10 * 60                # a CV and letter take a minute or two; past this the model isn't answering
_CODE_WAIT_S = 10 * 60                # how long a form held open for an emailed code waits for the user's
_TURN_WAIT_S = 15 * 60                # how long a form waits for the user to take their turn in their own browser


def take_turn(run_id: str, go: bool) -> bool:
    """The user's word on a form waiting for them in their own browser (a check that they're a person, a sign-in):
    True when they've done it and the agent carries on, False to give the job up. False when none is waiting."""
    waiting = _turns.get(run_id)
    if waiting is None or waiting.done():
        return False
    waiting.set_result(go)
    return True


def give_code(run_id: str, code: str) -> bool:
    """Hand the code the user typed into Windrush to the form waiting for it; False when none is waiting."""
    waiting = _codes.get(run_id)
    if waiting is None or waiting.done():
        return False
    waiting.set_result(code)
    return True


class _Stop(Exception):
    """Ends one job's attempt with a reason for the user."""


def _distinct(items) -> list[str]:
    seen, out = set(), []
    for item in items or []:
        norm = " ".join(str(item or "").lower().split())
        if norm and norm not in seen:
            seen.add(norm)
            out.append(str(item).strip())
    return out


def profile_key(persona: dict) -> str:
    """Which version of the profile something was judged against."""
    return hashlib.sha1(json.dumps(persona, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _names(job: dict) -> tuple[str, str]:
    """(company, title) as compared between listings: one ad can be in the feed twice, under two ids."""
    return tuple(" ".join(re.findall(r"[a-z0-9+#]+", str(job.get(k) or "").lower())) for k in ("company", "title"))


def _applied_before(user_id: str, job: dict, *, maybe: bool = False):
    """The user's own application for this job (see same_job) when they've got past applying, else None; with
    `maybe`, also one with a similar title at the same employer, which may be it (Match.certain says which)."""
    index = tracker.application_index(user_id, tracker.VALID_STATUSES - set(tracker._BEFORE_APPLYING))
    return index.find(job, certain_only=not maybe)


def _maybe_applied_reason(match) -> str:
    app = match.application
    when = str(app.get("date_applied") or app.get("created_at") or "")[:10]
    return (f"You may have applied to this job already: \"{app.get('job_title')}\" at {app.get('company')} is "
            f"{app.get('status')} in your applications{f' ({when})' if when else ''}. Check it isn't the same job.")


def _passed_over(job: dict, persona: dict) -> bool:
    """Whether a feed job is out without needing a model: an employer the user avoids, or plainly too senior."""
    avoid = (persona.get("preferences") or {}).get("companies_to_avoid") or []
    if any(answers.mentions(name, job.get("company", "")) for name in avoid):
        return True
    if agent.career_stage(persona) != "junior":
        return False
    years = job.get("years_min")
    return (job.get("level") or "").lower() == "senior" or isinstance(years, int) and years >= _TOO_MANY_YEARS


async def _feed(user_id: str, persona: dict, rows: list[dict], again: set[str]) -> list[dict]:
    """The feed as the user sees it by default (their locations, sponsorship needs, nothing they've already
    tracked), best match first, cut to jobs autopilot can apply to and hasn't dealt with. Jobs skipped against an
    older profile come last. `again` are the ids already being picked up."""
    prefs = persona.get("preferences") or {}
    core = persona.get("core_info") or {}
    vector = await semantic.get_embedding(semantic.vectorize_persona(persona), timeout=20.0)
    applications = tracker.application_index(user_id)
    tracked = lambda job: applications.find(job, certain_only=True) is not None  # noqa: E731
    needs_sponsorship = core.get("require_sponsorship") is True
    jobs, _ = await asyncio.to_thread(
        jobs_db.get_jobs, location=_distinct(prefs.get("preferred_locations")), persona_vector=vector,
        limit=_FEED_DEPTH, exclude=tracked, sponsorship="possible" if needs_sponsorship else "any",
        marks=tracker.get_job_marks(user_id), career_stage=agent.career_stage(persona),
        needs_sponsorship=needs_sponsorship,
        graduation=eligibility.graduation(persona))
    key = profile_key(persona)
    old_skips = {r["job_id"] for r in rows if r["outcome"] == "skipped" and r.get("profile_key") != key}
    dealt_with = {r["job_id"] for r in rows} - old_skips | again
    seen = {_names({"company": r["company"], "title": r["job_title"]}) for r in rows if r["job_id"] not in old_skips}
    fresh, later = [], []
    for job in jobs:
        job_id = str(job.get("id"))
        if not ats_of(job.get("url")) or job_id in dealt_with or _names(job) in seen or _passed_over(job, persona):
            continue
        seen.add(_names(job))       # the same ad under another id isn't a second application
        (later if job_id in old_skips else fresh).append(job)
    return fresh + later


async def _fit_scores(jobs: list[dict], persona: dict) -> dict[str, dict]:
    """job id → score_job_fit's verdict {fit_score, level_match, reasoning…}; jobs it couldn't score are missing."""
    from . import job_fit
    return await job_fit.fit_scores(jobs, persona)


# ── Carrying on with what earlier runs left ───────────────────────────────────────────────────

def _is_reach(row: dict) -> bool:
    # Rows from before the level was kept say it in their reason.
    return row.get("level_match") == "reach" or any(r.startswith("A stretch in seniority") for r in row["reasons"])


def _may_have_gone(row: dict) -> bool:
    return bool(row.get("submit_clicked_at")) or row["outcome"] in ("submitted", "unconfirmed")


def _rested(row: dict) -> bool:
    """Whether a try that broke has tries left and has waited long enough for the next."""
    last = _parse(row["updated_at"])
    attempts = max(1, row.get("attempts") or 1)
    return attempts < _MAX_TRIES and last is not None and datetime.now(timezone.utc) - last >= _RETRY_AFTER * attempts


async def _answered_since(user_id: str, row: dict, persona: dict, skip_optional: bool, rules: dict[str, str]) -> bool:
    """Ask a held form's open questions again: the user's answers, rules or profile have changed, or a while has passed.
    True when none is left; otherwise the row keeps what got answered and says what's left."""
    bank = tracker.list_answers(user_id)
    job = jobs_db.get_job(row["job_id"]) or {}
    about = {"title": row["job_title"], "company": row["company"], "location": row["location"] or "",
             "description": job.get("description") or "", "job_id": row["job_id"]}
    questions = [dict(q) for q in row["questions"]]
    blank, drafted, other = open_questions(questions, skip_optional)
    unread = []
    for q in drafted + other:
        # Read and saved by the user, or still theirs to read: never drafted again here.
        saved = answers._saved_match(q, bank, row["company"], row["job_id"])
        answer = answers.pick_answer(q, saved["answer"]) if saved and q.get("kind") == "fact" else (saved or {}).get("answer")
        if saved and answer:
            q.update(source="saved", answer=answer, because=f"Saved answer to “{saved['question']}”",
                     bank_id=saved["id"], flags=[])
        elif q.get("source") == "drafted" and standing.catch_all(q):
            q.update(answers._left_blank({**q, "options": []}, "written", "Optional, and it asks nothing in particular: left blank"))
        elif q.get("source") == "drafted":
            unread.append(q)
    if unread:
        try:
            approved = await answers.approved_answers(unread, bank, row["company"])
        except Exception as exc:
            logger.warning("autopilot: matching approved answers failed: %s", exc)
            approved = {}
        for q in unread:
            q.update(approved.get(answers.question_key(q["question"]), {}))
    asked = [q for q in blank if q.get("kind") != "written"] + [
        q for q in blank if q.get("kind") == "written" and answers._saved_match(q, bank, row["company"], row["job_id"])]
    if asked:
        try:
            results = await answers.answer_questions(asked, persona, bank, about, unattended=rules,
                                                     extra_facts=answers.history_facts(user_id, row["company"]))
        except Exception as exc:
            logger.warning("autopilot: asking held questions again failed: %s", exc)
            results = []
        by_key = {answers.question_key(r["question"]): r for r in results}
        for q in asked:
            got = by_key.get(answers.question_key(q["question"]))
            if got:
                q.update(got if got["answer"] or got.get("leave_blank")
                         else {k: got[k] for k in ("because", "suggestion") if k in got})
    for i, q in enumerate(questions):
        if q.get("source") == "drafted" and answers.ruled_out(questions, i):
            q.update(answers.left_out(q))
    reasons = hold_reasons({"ready": True, "questions": questions}, [], skip_optional)
    if reasons:
        kept = [r for r in row["reasons"] if "only you can answer" not in r and "you haven't read" not in r
                and "didn't come from your saved answers" not in r and "still empty" not in r]
        tracker.update_autopilot_run(row["id"], user_id=user_id, questions=questions, reasons=reasons + kept,
                                     profile_key=profile_key(persona))
    return not reasons


def _reread(questions: list[dict], preview: form_preview.Preview | None) -> list[dict]:
    """A held form's questions with their options as the form gives them now: what was stored may have been cut short, or
    have changed. An answer the form no longer offers is asked again."""
    now = {answers.question_key(q["question"]): q for q in preview.questions} if preview and preview.open else {}
    out = []
    for q in questions:
        fresh = now.get(answers.question_key(answers.clean_label(q["question"])))
        if fresh:
            q = {**{k: v for k, v in q.items() if k != "partial"}, **{k: fresh[k] for k in ("required", "multi", "details") if k in fresh},
                 "options": fresh["options"] or q.get("options") or []}
            parts = q["answer"].split("; ") if q.get("multi") else [q.get("answer") or ""]
            if q.get("kind") == "fact" and q.get("answer") and q["options"] \
                    and not all(answers._in_options(p, q["options"]) for p in parts):
                q.update(source="needs_you", answer="", because="The form no longer offers what was answered", bank_id="")
        out.append(q)
    return out


def _misreads_dropped(row: dict, questions: list[dict]) -> list[dict]:
    """A held form's questions without the ones that were misread, not asked: a question named only by one of its own
    options ("YES") is a field the fill couldn't name, and nobody can answer it. Filling the form again reads it anew,
    so it holds the form only while tries are left; after that it stays for the user to see on the form."""
    if (row.get("attempts") or 0) >= _MAX_TRIES:
        return questions
    return [q for q in questions if not (answers.unclear(q) and (q.get("source") == "needs_you" or not q.get("answer")))]


async def _again(user_id: str, persona: dict, cfg: dict, rows: list[dict]) -> list[_Candidate]:
    """The jobs earlier runs left that are worth another go now, in the order to take them."""
    key, answered_at = profile_key(persona), tracker.answers_changed_at(user_id)
    live = cfg["live"]
    first, then, last, rechecked = [], [], [], 0

    def due(row: dict) -> bool:
        # Asked again after a while even when nothing changed: a question the model once failed to read would hold it
        # for good.
        asked_at = _parse(row["updated_at"])
        return (row.get("profile_key") != key or max(answered_at, cfg["rules_at"]) > row["updated_at"]
                or asked_at is None or datetime.now(timezone.utc) - asked_at >= _RETRY_AFTER)
    held = [r for r in rows if r["outcome"] == "needs_you" and not _may_have_gone(r) and "code" not in (r.get("hold") or "")
            and any(open_questions(r["questions"], cfg["skip_optional"])) and due(r)][:_RECHECK_PER_RUN]
    forms = dict(zip((r["id"] for r in held), await form_preview.read_many([r["job_url"] for r in held])))
    for row in rows:
        outcome, kinds = row["outcome"], set((row.get("hold") or "").split(",")) - {""}
        if _may_have_gone(row) or outcome not in ("ready", "needs_you", "failed", "skipped"):
            continue
        into = None
        if outcome == "ready":
            into = first if live and row["practice"] else None
        elif outcome == "failed":
            into = last if _rested(row) else None
        elif outcome == "skipped":
            into = then if row["fit_score"] is not None and row["fit_score"] >= cfg["min_fit"] \
                and not _is_reach(row) else None
        elif "code" in kinds:
            continue            # every try emails the user another code: theirs to start
        elif kinds and kinds <= {"cap", "off"}:
            into = first if live else None
        elif any(open_questions(row["questions"], cfg["skip_optional"])):
            if row["id"] in forms and rechecked < _RECHECK_PER_RUN:
                rechecked += 1
                row = {**row, "questions": _misreads_dropped(row, _reread(row["questions"], forms[row["id"]]))}
                into = first if await _answered_since(user_id, row, persona, cfg["skip_optional"], cfg["rules"]) else None
        elif kinds & _THEIRS:
            continue            # nothing Windrush does changes it: theirs to start
        elif "unopened" in kinds or not kinds & {"form", "documents"}:
            into = first
        else:
            into = last if _rested(row) or live and row["practice"] else None
        if into is None:
            continue
        job = jobs_db.get_job(row["job_id"])
        if not job or not ats_of(job.get("url")) or jobs_db.has_expired(job) or _applied_before(user_id, job):
            continue
        verdict = {"fit_score": row["fit_score"], "level_match": row.get("level_match") or "ok"}
        into.append(_Candidate(job, verdict, resumed=True))
    return first + then + last


_DETAIL_LABEL = re.compile(
    r"^\W*(?:(?:full|first|last|middle|legal|preferred|your|given|family)\s+)*(?:name|surname|e-?mail|phone|mobile|telephone|address|city|"
    r"town|county|postcode|zip|state|country|location|current location|linked\s?in|git\s?hub|gitlab|portfolio|website|personal site|"
    r"resume|cv|cover letter|school|university|college|degree|discipline)\b", re.I)


async def _preflight(user_id: str, job: dict, persona: dict, preview: form_preview.Preview,
                     skip_optional: bool, rules: dict[str, str]) -> tuple[list[dict], list[str]]:
    """(the form's questions answered, why it can't go without the user) from its preview alone. ([], []) when the
    questions couldn't be read: the filled form will tell."""
    # A short label the form requires is asked too ("Last bonus", "Non-compete"): only the applicant's own details are the
    # fill agent's to put in.
    asked = [q for q in preview.questions if browser_agent._asks_something(q["question"])
             or q.get("required") and not _DETAIL_LABEL.search(q["question"])]
    if not asked:
        return [], []
    about = {"title": job.get("title", ""), "company": job.get("company", ""), "location": job.get("location", ""),
             "description": job.get("description", ""), "job_id": str(job.get("id", ""))}
    earlier = tracker.autopilot_documents(user_id, about["job_id"])
    try:
        results = await answers.answer_questions(asked, persona, tracker.list_answers(user_id), about,
                                                 letter_text(earlier["letter"]) if earlier else "", unattended=rules,
                                                 extra_facts=answers.history_facts(user_id, about["company"]))
    except Exception as exc:
        logger.warning("autopilot: answering a previewed form failed: %s", exc)
        return [], []
    if any(r["because"] == answers.UNREAD for r in results):
        return [], []
    return results, hold_reasons({"ready": True, "questions": results}, [], skip_optional)


def _from_preview(cached: dict[str, dict], question: dict) -> dict | None:
    """The answer the preview got for a question the form is now asking, when it still fits what the form shows."""
    got = None if question.get("saved_only") else cached.get(answers.question_key(question.get("question", "")))
    if got and got.get("leave_blank") and not got["options"] and not question.get("options") and question.get("required") is not True:
        return got      # a follow-up is ruled out by the question before it, which may not be asked with it again
    if not got or not got["answer"] or got["source"] == "needs_you":
        return None
    options = [" ".join(str(o).split()) for o in question.get("options") or []]
    if options and got["kind"] == "fact" and not all(
            part in options for part in (got["answer"].split("; ") if got.get("multi") else [got["answer"]])):
        return None
    limit = question.get("max_length")
    if isinstance(limit, int) and 0 < limit < len(got["answer"]):
        return None
    return {**got, "question": " ".join(str(question["question"]).split())[:500], "options": options or got["options"]}


def _skip_reason(verdict: dict, min_fit: int) -> str:
    if verdict.get("level_match") == "reach":
        return f"A stretch in seniority for you. {verdict.get('reasoning') or ''}".strip()[:300]
    if verdict["fit_score"] < min_fit:
        return f"Fit {round(verdict['fit_score'])} is under your threshold of {min_fit}. {verdict.get('reasoning') or ''}".strip()[:300]
    return ""


def _pdf(doc_id: str) -> str:
    path = pdf_generator.get_pdf_path(doc_id) if re.fullmatch(r"[a-f0-9]{32}", doc_id or "") else ""
    return path if path and os.path.exists(path) else ""


def _earlier_documents(user_id: str, job: dict, persona: dict) -> dict | None:
    """The CV and cover letter the last run for this job wrote, when both PDFs are still there and neither names a
    project the candidate has since turned off for documents."""
    docs = tracker.autopilot_documents(user_id, str(job.get("id", "")))
    if not (docs and _pdf(docs["cv_doc_id"]) and _pdf(docs["letter_doc_id"])):
        return None
    names = agent.off_project_names(persona)
    if (doc_check.check_off_projects("cv", docs.get("cv") or {}, names)
            or doc_check.check_off_projects("cover_letter", docs.get("letter") or {}, names)
            or agent._drop_off_projects((docs.get("cv") or {}).get("projects"), persona)
            != ((docs.get("cv") or {}).get("projects") or [])):
        return None
    return docs


async def _write_documents(state: _Run, job: dict, persona: dict, reason: str = "") -> dict:
    """A tailored CV and cover letter for the job, rendered: {cv, template_id, letter, research, gaps, project_choice,
    cv_doc_id, letter_doc_id}. `reason` is why the user wants the job, in their own words."""
    state.step = "Writing the tailored CV"
    cv_result = await agent.execute_tool("generate_tailored_cv", {"job": job, "persona": persona})
    cv, template_id = cv_result.get("cv"), cv_result.get("template_id")
    if not cv:
        raise _Stop("Couldn't write the tailored CV.")
    state.step = "Writing the cover letter"
    letter_result = await agent.execute_tool("generate_cover_letter", {
        "job": job, "persona": persona, "reason": reason, "projects": [p.get("name") for p in cv.get("projects") or []]})
    letter = letter_result.get("letter") or {}
    if not letter.get("paragraphs"):
        raise _Stop("Couldn't write the cover letter.")
    return {"cv": cv, "template_id": template_id, "letter": letter, "research": letter_result.get("research") or "",
            "gaps": letter_result.get("gaps") or [], "project_choice": cv_result.get("project_choice"),
            "cv_doc_id": await doc_render.render_pdf("cv", cv, template_id),
            "letter_doc_id": await doc_render.render_pdf("cover_letter", letter, template_id)}


def handover_pack(user_id: str, run: dict, persona: dict) -> tuple[str, bytes]:
    """
    (file name, ZIP) for applying to the run's job yourself: its CV and cover letter under the names autopilot
    uploads them as, and a sheet with the job's link, why it was held, each question the form asked with its
    answer, and the letter as text for a form that wants it pasted. Raises LookupError when the PDFs are gone.
    """
    cv, letter = _pdf(run.get("cv_doc_id") or ""), _pdf(run.get("letter_doc_id") or "")
    if not cv or not letter:
        raise LookupError("This run's CV and cover letter aren't there any more.")
    cv_name = browser_agent.upload_name(persona, "CV")
    letter_name = browser_agent.upload_name(persona, "Cover Letter")
    plain = lambda text: " ".join(re.sub(r"[^A-Za-z0-9 .&-]+", " ", str(text or "")).split())[:60]  # noqa: E731
    company = plain(run.get("company")) or "Job"

    lines = [f"{run.get('job_title') or ''} at {run.get('company') or ''}", run.get("job_url") or "", ""]
    if run.get("reasons"):
        lines += ["Held because:", *[f"- {reason}" for reason in run["reasons"]], ""]
    lines += ["Upload:", f"- CV: {cv_name}", f"- Cover letter: {letter_name}", ""]
    if run.get("questions"):
        lines += ["The form's questions and your answers:", ""]
        for q in run["questions"]:
            lines += [f"Q: {q.get('question') or ''}", f"A: {q.get('answer') or '(left for you to answer)'}", ""]
    written = (tracker.autopilot_documents(user_id, run.get("job_id") or "") or {}).get("letter")
    if written:
        lines += ["The cover letter as text, for a form that wants it pasted:", "", letter_text(written), ""]

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as pack:
        pack.write(cv, cv_name)
        pack.write(letter, letter_name)
        pack.writestr(f"{company} - answers.txt", "\n".join(lines))
    return f"Windrush - {company} - {plain(run.get('job_title')) or 'application'}.zip", buf.getvalue()


def _keep_documents(run_id: str, user_id: str, docs: dict) -> None:
    tracker.update_autopilot_run(run_id, user_id=user_id, cv_doc_id=docs["cv_doc_id"],
                                 letter_doc_id=docs["letter_doc_id"],
                                 documents={k: docs.get(k) for k in ("cv", "template_id", "letter", "research", "gaps",
                                                                     "project_choice")})


def _park(user_id: str, job: dict, verdict: dict, live: bool, persona: dict, questions: list[dict],
          reasons: list[str]) -> str:
    """Leave a form that asks something only the user can answer in the queue, without opening it."""
    run_id = tracker.start_autopilot_run(user_id, job, "needs_you", practice=not live,
                                         fit_score=verdict.get("fit_score"), reasons=reasons,
                                         level_match=verdict.get("level_match") or "", profile_key=profile_key(persona))
    tracker.update_autopilot_run(run_id, user_id=user_id, questions=questions, hold="questions,unopened",
                                 notes="Read from the job's own form before opening it: nothing has been filled in "
                                       "yet. Once these are answered, autopilot fills it in on its next run.")
    return "needs_you"


_SCHOOL = re.compile(r"^\W*(?:school|university|college|institution)\b", re.I)


async def _whole_lists(questions: list[dict], url: str) -> list[dict]:
    """The questions, with a school list the form shows only the start of read in full."""
    out = []
    for q in questions:
        if _SCHOOL.search(q.get("question") or "") and answers.cut_short(q.get("options") or []):
            schools = await form_preview.greenhouse_schools(url)
            if schools:
                q = {**q, "options": schools, "partial": False}
        out.append(q)
    return out


_SENDING = ("The submit button was being clicked when this was last seen. Check whether it went through before applying "
            "again.")


def _clicked_now() -> str:
    return datetime.now(timezone.utc).isoformat()


async def _apply(state: _Run, user_id: str, candidate: _Candidate, cfg: dict, persona: dict) -> str:
    """Try one job: documents, then the form, then send or hold. Returns the run's outcome."""
    live = cfg["live"]
    job, verdict = candidate.job, candidate.verdict
    # A live send uses the CV and cover letter the last run for this job wrote (the practice run the user looked
    # at), so what goes out is what they saw. A practice run the user starts writes them afresh; one that carries on
    # by itself has the last ones to use, unless they are what held it.
    row = tracker.autopilot_row(user_id, str(job.get("id", ""))) or {}
    reuse = live or candidate.resumed and "documents" not in (row.get("hold") or "")
    earlier = _earlier_documents(user_id, job, persona) if reuse else None
    run_id = tracker.start_autopilot_run(user_id, job, practice=not live, fit_score=verdict.get("fit_score"),
                                         level_match=verdict.get("level_match") or "", profile_key=profile_key(persona))
    if earlier:
        _keep_documents(run_id, user_id, earlier)   # at once, so a retry after a failure still has them
    run = tracker.get_autopilot_run(user_id, run_id)
    clicked = False          # whether the submit button may have been clicked
    kinds: list[str] = []
    state.job = f"{job.get('title', '')} at {job.get('company', '')}"
    held: list[str] = []
    given: list[str] = []   # codes the user typed in for this form
    final: dict = {}
    questions: list[dict] = []
    try:
        job = await jobs_db.ensure_full_description(job)
        if earlier and not live and document_problems(earlier["cv"], earlier["letter"], persona, job, earlier.get("research") or ""):
            # They say something the profile no longer backs (a project taken out since): written again, for the user to
            # look at. Live, they stay, and hold the form: what goes out is what the user saw.
            earlier = None
        if earlier:
            state.step = "Using the CV and cover letter from the last run"
            docs = earlier
        else:
            reason = tracker.letter_reason(user_id, str(job.get("id", "")))
            docs = await asyncio.wait_for(_write_documents(state, job, persona, reason), _DOCUMENTS_S)
            _keep_documents(run_id, user_id, docs)
        cv, letter = docs["cv"], docs["letter"]
        cv_doc_id, letter_doc_id = docs["cv_doc_id"], docs["letter_doc_id"]
        problems = document_problems(cv, letter, persona, job, docs.get("research") or "")

        text = letter_text(letter)
        answer_job = {"title": job.get("title", ""), "company": job.get("company", ""),
                      "location": job.get("location", ""), "description": job.get("description", ""),
                      "job_id": str(job.get("id", ""))}

        history = answers.history_facts(user_id, job.get("company", ""))

        async def answerer(asked: list[dict]) -> list[dict]:
            asked = await _whole_lists(asked, job.get("url", ""))
            # What the preview already answered is used again: asking the model twice can get two answers.
            known = [_from_preview(candidate.cached, q) for q in asked]
            rest = [q for q, k in zip(asked, known) if k is None]
            fresh = await answers.answer_questions(rest, persona, tracker.list_answers(user_id), answer_job, text,
                                                   extra_facts=history, unattended=cfg["rules"]) if rest else []
            return [k for k in known if k] + fresh

        async def decide(filled: dict) -> bool:
            nonlocal clicked
            # As things stand now: the user may have turned sending off, changed the limit, or applied themselves
            # in the minutes the form took.
            now = settings(user_id)
            held[:] = hold_reasons(filled, problems, now["skip_optional"])
            kinds[:] = _hold_kinds(filled, problems, now["skip_optional"])
            rule = await ai_rules.rule_for(job, filled.get("questions") or [])
            if rule and rule.strict:
                held.append(rule.for_documents())
                kinds.append("ai_rule")
            maybe = _applied_before(user_id, job, maybe=True)
            if maybe and not maybe.certain:     # a similar title at the same employer: theirs to say
                held.append(_maybe_applied_reason(maybe))
                kinds.append("form")
            if live and not held:
                if not now["live"] or state.stopping:
                    held.append("Sending was turned off while this form was being filled in.")
                    kinds.append("off")
                elif now["rules"] != cfg["rules"]:
                    # What the form says may rest on a rule they've just withdrawn.
                    held.append("Your standing rules changed while this form was being filled in.")
                    kinds.append("off")
                elif maybe and maybe.certain:
                    held.append(f"You've applied to this job already: it's {maybe.application['status']} in your "
                                f"applications.")
                    kinds.append("form")
                elif not candidate.chosen and (again := reapply.at(user_id, job.get("company", ""))) and again["early"]:
                    held.append(reapply.warning(again))
                    kinds.append("employer")
                elif not candidate.chosen and (there := _employers(
                        user_id, tracker.list_autopilot_runs(user_id, limit=100_000)).get(str(job.get("id", "")))):
                    # An employer may take only so many from one person, and turn the rest away unread.
                    held.append(_several_reason(job.get("company", ""), there))
                    kinds.append("employer")
                elif sent_last_day(user_id) >= now["daily_cap"]:
                    held.append(f"Your limit of {now['daily_cap']} a day was reached before this one could go.")
                    kinds.append("cap")
            if not live or held:
                return False
            # Before the click, so whatever breaks from here on, it's on record that this may have gone.
            clicked = True
            tracker.update_autopilot_run(run_id, user_id=user_id, outcome="unconfirmed", reasons=[_SENDING],
                                         submit_clicked_at=_clicked_now())
            return True

        async def ask_code(asked: str, attempt: int) -> str | None:
            # The site emailed the user a code to confirm a person is applying: the form waits, open, for them to
            # type it into Windrush (give_code). It never comes from anywhere else (see browser_agent.CodeAsker).
            again = " The last code didn't work: check it's the newest one." if attempt > 1 else ""
            tracker.update_autopilot_run(run_id, user_id=user_id, outcome="awaiting_code", submit_clicked_at=None, reasons=[
                f"The job site emailed you a code: “{asked}”{again} Type it in here within {_CODE_WAIT_S // 60} "
                f"minutes and Windrush will enter it and send the application."[:600]])
            waiting = asyncio.get_running_loop().create_future()
            _codes[run_id] = waiting
            try:
                code = await asyncio.wait_for(waiting, _CODE_WAIT_S)
            except asyncio.TimeoutError:
                return None
            finally:
                _codes.pop(run_id, None)
            given.append(code)
            tracker.update_autopilot_run(run_id, user_id=user_id, outcome="unconfirmed", reasons=[_SENDING],
                                         submit_clicked_at=_clicked_now())
            return code

        async def your_turn(kind: str, detail: str) -> bool:
            # The page wants what only the user can do, in their own browser: the run waits for them (take_turn).
            heading = browser_agent.TURN_HEADINGS.get(kind, "The agent needs you")
            what = heading if detail == heading else f"{heading}: {detail}"
            tracker.update_autopilot_run(run_id, user_id=user_id, outcome="your_turn", reasons=[
                f"{what}. Do it in the Windrush browser, then press Resume here within {_TURN_WAIT_S // 60} minutes, "
                f"or Skip to leave this job."[:600]])
            waiting = asyncio.get_running_loop().create_future()
            _turns[run_id] = waiting
            try:
                go = await asyncio.wait_for(waiting, _TURN_WAIT_S)
            except asyncio.TimeoutError:
                go = False
            finally:
                _turns.pop(run_id, None)
            tracker.update_autopilot_run(run_id, user_id=user_id, outcome="running", reasons=[])
            return go

        state.step = "Filling in the form"
        core = persona.get("core_info") or {}
        async with aclosing(browser_agent.apply_with_browser(
            job["url"], persona, text, asyncio.Queue(), None,
            job_email=core.get("job_email", ""), job_password=tracker.get_job_password(user_id),
            cv_path=_pdf(cv_doc_id), cover_letter_path=_pdf(letter_doc_id), answerer=answerer, decide=decide,
            ask_code=ask_code if live else None, your_turn=your_turn,
        )) as steps:
            async for step in steps:
                if step.get("done"):
                    final = step
                    break
                state.step = str(step.get("action") or state.step)[:160]
        if "form_screenshot" not in final:
            raise _Stop(str(final.get("action") or "The browser stopped before the form was filled."))
    except asyncio.CancelledError:
        if not clicked:
            tracker.update_autopilot_run(run_id, user_id=user_id, outcome="failed",
                                         reasons=["You stopped autopilot before this was finished. Nothing was sent."])
        raise
    except Exception as exc:
        if not isinstance(exc, _Stop):
            logger.exception("autopilot: %s failed", state.job)
        why = str(exc) if isinstance(exc, _Stop) else f"Something went wrong: {type(exc).__name__}: {exc}"
        if clicked:
            tracker.update_autopilot_run(run_id, user_id=user_id, outcome="unconfirmed", reasons=[
                f"The submit button was clicked, then: {why} Check whether it went through before applying again."[:400]])
            return "unconfirmed"
        tracker.update_autopilot_run(run_id, user_id=user_id, outcome="failed", reasons=[why[:300]])
        return "failed"

    questions = final.get("questions") or []
    _keep_screenshot(run, "form", final.get("form_screenshot") or "")
    _keep_screenshot(run, "confirm", final.get("confirm_screenshot") or "")
    if final.get("submitted"):
        outcome, reasons = "submitted", []
    elif final.get("code_asked"):
        kinds[:] = ["code"]
        # The site emailed the candidate a code to prove a person is applying (Catapult, on Greenhouse: "enter the
        # 8-character code to confirm you're a human"), and no code they gave got it through: nothing went.
        why = ("the code you typed in didn't take" if given else
               f"no code was typed in within {_CODE_WAIT_S // 60} minutes")
        outcome, reasons = "needs_you", [f"The job site emailed you a code to confirm a person is applying, and "
                                         f"{why}, so this wasn't sent. It says: “{final['code_asked']}” Apply on the "
                                         f"job's page with this run's handover pack."[:600]]
    elif final.get("submit_attempted"):
        detail = final.get("submit_detail") or "no confirmation shown"
        outcome, reasons = "unconfirmed", [f"The submit button was clicked, but the page didn't confirm it ({detail}). "
                                           f"Check whether it went through before applying again."[:400]]
    elif held:
        outcome, reasons = "needs_you", held
    else:
        outcome, reasons = "ready", []   # practice mode: it would have gone

    app_id = None
    if live:
        status = "Applied" if outcome == "submitted" else "Pending Review"
        tracked = {"job_id": job.get("id"), "title": job.get("title", ""), "company": job.get("company", ""),
                   "location": job.get("location", ""), "url": job.get("url", "")}
        app_id = (tracker.add_application(user_id, tracked, {}, text, {"fit_score": verdict.get("fit_score"),
                                                                       "level_match": verdict.get("level_match", "ok"),
                                                                       "skill_gaps": verdict.get("skill_gaps") or []},
                                          tailored_cv=json.dumps(cv), status=status, source="autopilot")
                  or tracker.find_application_id(user_id, job.get("company", ""), job.get("title", ""),
                                                 job.get("url") or "", str(job.get("job_id") or "")))
        # The user's own application for this job (applied to by hand meanwhile): a held run doesn't move it back.
        if app_id and status != "Applied" and (tracker.application_row(user_id, app_id) or {}).get("status") \
                not in (None, *tracker._BEFORE_APPLYING):
            app_id = None
        if app_id:
            note = {"submitted": "Sent by autopilot.", "unconfirmed": "Autopilot clicked submit but saw no confirmation.",
                    "needs_you": "Autopilot filled this in and held it for you."}[outcome]
            if final.get("code_asked"):
                note = "Autopilot filled this in, but the job site asked for a code it emailed you: apply on its page."
            tracker.update_status(app_id, status, note, user_id=user_id, source="autopilot")
            tracker.set_application_questions(app_id, questions, user_id=user_id)
    reused = (f"Used the CV and cover letter from the {'practice ' if earlier['practice'] else ''}run of "
              f"{earlier['updated_at'][:10]}. " if earlier else "")
    if given and outcome == "submitted":
        reused += "Sent after you typed in the code the job site emailed you. "
    tracker.update_autopilot_run(run_id, user_id=user_id, outcome=outcome, reasons=reasons, questions=questions,
                                 notes=(reused + str(final.get("notes") or ""))[:2000], application_id=app_id,
                                 receipt=final.get("receipt") or [],
                                 hold=",".join(kinds) if outcome == "needs_you" else None,
                                 # A site still waiting for its code took nothing.
                                 submit_clicked_at=_clicked_now() if outcome in ("submitted", "unconfirmed") else None)
    logger.info("autopilot: %s -> %s (%d reasons)", state.job, outcome, len(reasons))
    return outcome


async def _chosen(user_id: str, job_id: str) -> tuple[_Candidate | None, str]:
    """The job the user picked (a retry from the queue), or why it can't be tried."""
    job = jobs_db.get_job(job_id)
    if not job or not ats_of(job.get("url")):
        return None, "Autopilot can't apply to that job: its form isn't on Greenhouse, Lever, Ashby or Workable."
    if _applied_before(user_id, job):
        return None, "You've already applied to that job."
    row = tracker.autopilot_row(user_id, job_id) or {}
    if _may_have_gone({"outcome": "", **row}):
        return None, ("The submit button was clicked for that job before, so it may have gone through. Apply on its own "
                      "page if it didn't.")
    # Theirs to judge, so it isn't screened, and a score that can't be had doesn't stop it.
    verdict = {"fit_score": row["fit_score"], "level_match": row.get("level_match") or "ok"} \
        if row.get("fit_score") is not None else {}
    return _Candidate(job, verdict, chosen=True), ""


async def browser_away() -> str:
    """Why no form can be filled now, when the agent works in the user's own browser and it isn't open; else "". Asked
    first, because a try with no browser would only fail and use up one of the job's tries."""
    if (await asyncio.to_thread(shared_browser.status))["connected"]:
        return ""
    return "Your Windrush browser isn't open. Open it, then run autopilot again."


async def run(user_id: str, job_id: str = "") -> dict:
    """One autopilot run for the user (or for one job, when `job_id` is given). Returns what it did."""
    cfg = settings(user_id)
    state = _runs.get(user_id) or _Run(started_at=datetime.now(timezone.utc).isoformat(), live=cfg["live"])
    tracker.mark_autopilot_run(user_id)
    counts = state.counts
    note = ""
    try:
        if cfg["live"] and sent_last_day(user_id) >= cfg["daily_cap"]:
            note = f"Your limit of {cfg['daily_cap']} a day is reached; nothing was tried."
            return {"note": note, "counts": counts}
        persona = tracker.get_user_persona(user_id)
        if job_id:
            candidate, note = await _chosen(user_id, job_id)
            if candidate:
                if not candidate.verdict:
                    state.step = "Scoring the fit"
                    candidate.verdict = (await _fit_scores([candidate.job], persona)).get(str(candidate.job["id"]), {})
                note = await _work(state, user_id, [candidate], cfg, persona, 1)
            return {"note": note, "counts": counts}

        state.step = "Looking through your feed"
        rows = tracker.list_autopilot_runs(user_id, limit=100_000)
        again = await _again(user_id, persona, cfg, rows)
        rows = tracker.list_autopilot_runs(user_id, limit=100_000)
        feed = await _feed(user_id, persona, rows, {str(c.job["id"]) for c in again})
        if not again and not feed:
            note = "No new jobs in your feed that autopilot can apply to."
            return {"note": note, "counts": counts}

        wanted = min(cfg["daily_cap"] + _EXTRA_FILLS, _MAX_FILLS)
        note = await _work(state, user_id, again, cfg, persona, wanted)
        scored = 0
        # Most of a feed can be a stretch: keep going until enough forms have been filled, or enough ads read.
        while not note and feed and state.tried < wanted and scored < _SCORE_MAX \
                and counts.get("needs_you", 0) < wanted + _PARK_PER_RUN:
            batch, feed = feed[:_SCORE_PER_RUN], feed[_SCORE_PER_RUN:]
            scored += len(batch)
            state.step = f"Scoring the fit of {_plural(len(batch), 'job')}"
            verdicts = await _fit_scores(batch, persona)
            good = []
            for job in batch:
                verdict = verdicts.get(str(job["id"]))
                if verdict is None:
                    continue   # couldn't score it: try again next run
                reason = _skip_reason(verdict, cfg["min_fit"])
                if reason:
                    tracker.start_autopilot_run(user_id, job, "skipped", fit_score=verdict["fit_score"], reasons=[reason],
                                                level_match=verdict.get("level_match") or "",
                                                profile_key=profile_key(persona))
                    counts["skipped"] = counts.get("skipped", 0) + 1
                else:
                    good.append(_Candidate(job, verdict))
            good.sort(key=lambda c: c.verdict["fit_score"], reverse=True)
            note = await _work(state, user_id, good, cfg, persona, wanted)
        return {"note": note, "counts": counts}
    except asyncio.CancelledError:
        note = "You stopped this run."
        raise
    except Exception as exc:
        note = f"The run stopped on a problem: {type(exc).__name__}: {exc}"[:300]
        raise
    finally:
        _last[user_id] = {"finished_at": datetime.now(timezone.utc).isoformat(), "live": cfg["live"],
                          "counts": dict(counts), "note": note}


async def _work(state: _Run, user_id: str, candidates: list[_Candidate], cfg: dict, persona: dict, wanted: int) -> str:
    """Try the candidates in order, until `wanted` forms have been filled this run. Returns a note when the run should
    end there."""
    counts = state.counts
    previews: list[form_preview.Preview | None] = []
    for i, candidate in enumerate(candidates):
        job = candidate.job
        if state.tried >= wanted:
            return ""
        if i == len(previews):      # a few at a time: most runs end long before the list does
            state.step = "Reading the application forms"
            previews += await form_preview.read_many([c.job["url"] for c in candidates[i:i + _PREVIEWS_AT_ONCE]])
        preview = previews[i]
        now = settings(user_id)
        if cfg["live"] and not now["live"]:
            return "Sending was turned off, so the run stopped."
        if cfg["live"] and sent_last_day(user_id) >= now["daily_cap"]:
            return f"Stopped at your limit of {now['daily_cap']} a day."
        if _applied_before(user_id, job):
            continue        # applied to since the run began
        company = _names(job)[0]
        if not candidate.chosen and state.companies.get(company, 0) >= _PER_COMPANY:
            continue        # next run's
        state.job = f"{job.get('title', '')} at {job.get('company', '')}"
        if preview is not None and not preview.open:
            jobs_db.expire_job(str(job["id"]))
            counts["closed"] = counts.get("closed", 0) + 1
            if candidate.resumed or candidate.chosen:
                tracker.start_autopilot_run(user_id, job, "skipped", fit_score=candidate.verdict.get("fit_score"),
                                            reasons=["The job has closed."], level_match="closed",
                                            profile_key=profile_key(persona))
            continue
        if preview is not None and not candidate.chosen:
            state.step = "Checking what the form asks"
            job = candidate.job = await jobs_db.ensure_full_description(job)
            questions, reasons = await _preflight(user_id, job, persona, preview, now["skip_optional"], now["rules"])
            if reasons:
                if counts.get("parked", 0) >= _PARK_PER_RUN and not candidate.resumed:
                    continue        # enough new ones waiting for the user: left for another run
                _park(user_id, job, candidate.verdict, cfg["live"], persona, questions, reasons)
                for name in ("parked", "needs_you"):
                    counts[name] = counts.get(name, 0) + 1
                continue
            candidate.cached = {answers.question_key(q["question"]): q for q in questions}
        away = await browser_away()
        if away:        # closed since the run began
            return away
        outcome = await _apply(state, user_id, candidate, {**cfg, "rules": now["rules"]}, persona)
        counts[outcome] = counts.get(outcome, 0) + 1
        state.companies[company] = state.companies.get(company, 0) + 1
        state.tried += 1
    return ""


def start(user_id: str, job_id: str = "") -> bool:
    """Start a run in the background; False if one is already going for this user."""
    if user_id in _runs:
        return False
    state = _Run(started_at=datetime.now(timezone.utc).isoformat(), live=settings(user_id)["live"])
    _runs[user_id] = state
    _nudged.pop(user_id, None)

    async def go():
        try:
            await run(user_id, job_id)
        except asyncio.CancelledError:
            logger.info("autopilot run stopped")
        except Exception:
            logger.exception("autopilot run failed")
        finally:
            _runs.pop(user_id, None)

    state.task = asyncio.create_task(go())
    return True


def stop(user_id: str) -> bool:
    """Stop the run in progress; False when there's none. The browser closes with it, and a form whose submit hasn't
    been clicked isn't sent."""
    state = _runs.get(user_id)
    if state is None or state.task is None:
        return False
    state.stopping = True       # seen by a decision being made right now
    state.task.cancel()
    return True


_nudged: dict[str, float] = {}      # user id → when their answers or profile last changed


def nudge(user_id: str) -> None:
    """The user's answers or profile changed: with autopilot scheduled, held forms they unblock are picked up soon
    rather than at the next scheduled run."""
    _nudged[user_id] = time.monotonic()


# ── What's holding applications up ────────────────────────────────────────────────────────────

_APPLIED = tracker.VALID_STATUSES - {*tracker._BEFORE_APPLYING, "Discarded"}


def _applied_to(user_id: str, runs: list[dict]) -> set[str]:
    """The ids of the waiting runs (held, or practice runs that would have gone) whose job the user has applied to since.
    Worked out each time rather than kept, so it follows their applications: one moved back to Saved waits again."""
    index = tracker.application_index(user_id, _APPLIED)
    return {r["id"] for r in runs if r["outcome"] in ("needs_you", "ready")
            and index.find({"title": r["job_title"], "company": r["company"], "url": r["job_url"]}, certain_only=True)}


def _employers(user_id: str, runs: list[dict]) -> dict[str, dict]:
    """For each job waiting at an employer that others are waiting at, or that the user has applied to: {waiting: how many
    are, this one included, applied: [{title, date}], latest first}, by job id. {job id: …} only for those."""
    applied = [(same_job.employer_key(a.get("company", "")), a) for a in tracker.applications_at(user_id, _APPLIED)]
    waiting = {r["job_id"]: same_job.employer_key(r["company"]) for r in runs if r["outcome"] in ("ready", "needs_you", "running")}
    out = {}
    for job_id, key in waiting.items():
        here = sum(same_job.same_key(key, k) for k in waiting.values()) if key else 1
        past = sorted(({"title": a.get("job_title") or "", "date": (a.get("date_applied") or "")[:10]}
                       for k, a in applied if same_job.same_key(key, k)), key=lambda a: a["date"], reverse=True)
        if here > 1 or past:
            out[job_id] = {"waiting": here, "applied": past}
    return out


def _several_reason(company: str, there: dict) -> str:
    parts = ([f"{there['waiting']} jobs there are waiting"] if there["waiting"] > 1 else []) + (
        [f"you've already applied to {_plural(len(there['applied']), 'job')} there"] if there["applied"] else [])
    return (f"This is one of several at {company or 'this employer'}: {' and '.join(parts)}. Some employers limit how many one "
            f"person can apply for, so pick the ones you want most and press Try again on those.")


async def shown_runs(user_id: str) -> list[dict]:
    """The user's runs as the page shows them: questions with their context, and lists in full on forms still held. One
    whose job they've applied to is "applied", an outcome only shown, never kept."""
    runs = tracker.list_autopilot_runs(user_id)
    applied = _applied_to(user_id, runs)
    for run in runs:
        if run["id"] in applied:
            run["outcome"], run["reasons"] = "applied", []
    there = _employers(user_id, [r for r in tracker.list_autopilot_runs(user_id, limit=100_000) if r["id"] not in applied])
    can_reapply = reapply.lookup(user_id)
    for run in runs:
        if run["outcome"] in ("ready", "needs_you") and run["job_id"] in there:
            run["employer"] = there[run["job_id"]]
        if run["outcome"] in ("ready", "needs_you") and (again := can_reapply(run["company"])) and again["early"]:
            run["too_soon"] = reapply.warning(again)
        if run["outcome"] == "needs_you":
            run["questions"] = await _whole_lists(run["questions"], run["job_url"])
        run["questions"] = answers.presentable(run["questions"])
    return runs


def audit(user_id: str) -> list[dict]:
    """
    What the checks of today say about what past runs answered, sent or not: [{run_id, company, title, outcome, question,
    answer, kind, why}], kind wrong (an answer that isn't true or isn't an answer), draft (a draft to fix before it's
    used) or question (one that was put badly). Plain rules only, so it's the same every time.
    """
    persona, bank = tracker.get_user_persona(user_id), {e["id"]: e for e in tracker.list_answers(user_id)}
    facts = {f"Your profile: {f.label}": f for f in answers.profile_facts(persona)}
    out = []
    for run in tracker.list_autopilot_runs(user_id, limit=100_000):
        questions = run["questions"]

        def found(q, kind, why):
            out.append({"run_id": run["id"], "company": run["company"], "title": run["job_title"], "outcome": run["outcome"],
                        "question": answers.clean_label(q["question"])[:200], "answer": q.get("answer") or "", "kind": kind,
                        "why": why})

        for i, q in enumerate(questions):
            answer, options, text = q.get("answer") or "", q.get("options") or [], q["question"]
            if answers.unclear(q):
                found(q, "question", "the form's question wasn't read: this is one of its options")
            elif q.get("source") == "needs_you" and not q.get("leave_blank") and answers.ruled_out(questions, i):
                found(q, "question", "it was put to you though the answer before it rules it out")
            if answers.cut_short(options):
                found(q, "question", f"its list was cut short, at “{options[-1]}”")
            if not answer:
                continue
            if q.get("kind") == "written":
                if q.get("source") == "drafted":
                    for f in verify.unasked(text, answer):
                        found(q, "draft", f["message"])
                    if answers.ruled_out(questions, i):
                        found(q, "draft", "it was drafted for a follow-up that doesn't apply")
                continue
            why = verify.contradiction(text, answer, answers._polarity(answer), persona, answers.about_uk(text, run["location"] or ""))
            if why:
                found(q, "wrong", why)
                continue
            parts = answer.split("; ") if q.get("multi") else [answer]
            if options and not answers.cut_short(options) and not all(answers._in_options(p, options) for p in parts):
                found(q, "wrong", "it isn't one of the form's options")
                continue
            if not options:
                _, why = verify.in_format(text, answer)
                if why or answer != verify.in_format(text, answer)[0]:
                    found(q, "wrong", why or "the form asks for a month and a year")
                    continue
            rests_on = [f for label, f in facts.items() if label in (q.get("because") or "")]
            if q.get("source") == "profile" and answers._polarity(answer) is not None:
                why = answers.sponsorship_theirs(q, {f.id: f for f in facts.values()}, rests_on, run["location"] or "")
                if why and not (answers._polarity(answer) is False and verify.asks_lasting_right(text)):
                    found(q, "wrong", why[0].lower() + why[1:])
                    continue
            if answers._SPOKEN.search(text) and any(f.id == "skills" for f in rests_on):
                found(q, "wrong", "it rests on your skills list, which doesn't say what your first language is")
            elif options and answers._INSTITUTION.search(answer) and any(f.id.startswith("education") for f in rests_on):
                mine = [answers.pick_option(p, options) for f in rests_on for p in answers._runs(answers._parts(f.value)[1:])]
                mine = [m for m in mine if m]
                if mine and answer not in mine:
                    found(q, "wrong", f"your profile's university is “{mine[0]}” on this list")
            elif answers._HEARD.search(text) and q.get("source") == "saved" and not (bank.get(q.get("bank_id")) or {}).get("company"):
                found(q, "wrong", "it was saved for another employer, and says nothing about this one")
    order = {"wrong": 0, "draft": 1, "question": 2}
    return sorted(out, key=lambda f: order[f["kind"]])


async def shown_blockers(user_id: str) -> list[dict]:
    """blockers(), with school lists in full."""
    listed = blockers(user_id)
    urls = {r["id"]: r["job_url"] for r in tracker.list_autopilot_runs(user_id, limit=100_000)}
    return [(await _whole_lists([b], urls.get(b["jobs"][0]["id"], "")))[0] for b in listed]


def blockers(user_id: str) -> list[dict]:
    """
    The questions held forms are waiting on, most useful first: {question, options, kind, multi, company, jobs, unlocks,
    draft, flags, reusable}. `jobs` are the forms that ask it ([{id, job_id, title, company}]), `unlocks` how many of them wait on nothing
    else. One question asked under several employers' names is one entry (company "" then), answered for all of them.
    """
    cfg, bank = settings(user_id), tracker.list_answers(user_id)
    skip_optional = cfg["skip_optional"]
    found: dict[tuple, dict] = {}
    rows = tracker.list_autopilot_runs(user_id, limit=100_000)
    applied = _applied_to(user_id, rows)
    for row in rows:
        if row["outcome"] != "needs_you" or row["id"] in applied:
            continue
        row["questions"] = answers.presentable(row["questions"])
        blank, drafted, other = open_questions(row["questions"], skip_optional)
        # One answered since is waiting on autopilot's next run, not on the user.
        waiting = [q for q in blank + drafted + other
                   if not answers._saved_match(q, bank, row["company"], row["job_id"]) and standing.settle(q, cfg["rules"]) is None
                   and not (q in blank and standing.settle_equality(q, cfg["rules"])) and not standing.catch_all(q)
                   and not (q in drafted and answers.ruled_out(row["questions"], row["questions"].index(q)))]
        others = set((row.get("hold") or "").split(",")) & {"form", "documents", "code", *_THEIRS}
        for q in waiting:
            general = answers.without_company(q["question"], row["company"])
            # A written answer is about its own employer, unless the question is only about the candidate: then one
            # approved answer goes wherever it's asked.
            written = q.get("kind") == "written"
            reusable = written and general == q["question"] and standing.about_candidate(q["question"])
            key = (answers.question_key(general), tuple(sorted(q.get("options") or [])[:50]),
                   row["id"] if written and not reusable else "")
            entry = found.setdefault(key, {"question": q["question"], "options": q.get("options") or [],
                                           "kind": q.get("kind") or "fact", "multi": bool(q.get("multi")),
                                           "draft": q.get("answer") or "", "jobs": [], "unlocks": 0,
                                           "flags": q.get("flags") or [], "reusable": reusable,
                                           **{k: q[k] for k in ("details", "after", "partial", "unclear", "suggestion", "because",
                                                                "required") if q.get(k)},
                                           "names_employer": general != q["question"], "company": row["company"]})
            entry["jobs"].append({"id": row["id"], "job_id": row["job_id"], "title": row["job_title"], "company": row["company"]})
            entry["unlocks"] += int(len(waiting) == 1 and not others)
    for entry in found.values():
        if len({j["company"] for j in entry["jobs"]}) > 1:
            entry["company"] = ""
    return sorted(found.values(), key=lambda e: (-e["unlocks"], -len(e["jobs"]), e["question"]))[:30]


def status(user_id: str) -> dict:
    cfg = settings(user_id)
    state = _runs.get(user_id)
    last_run_at = next((last for uid, _, last in tracker.autopilot_schedules() if uid == user_id), None)
    next_run_at = None
    if cfg["enabled"] and not state:
        last = _parse(last_run_at)
        next_run_at = (last + _EVERY).isoformat() if last else datetime.now(timezone.utc).isoformat()
    return {
        "settings": cfg,
        "running": bool(state),
        "step": state.step if state else "",
        "job": state.job if state else "",
        "stopping": bool(state and state.stopping),
        "started_at": state.started_at if state else None,
        "sent_last_day": sent_last_day(user_id),
        "last_run_at": last_run_at,
        "next_run_at": next_run_at,
        "last": _last.get(user_id),
    }


def _parse(stamp: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(stamp) if stamp else None
    except ValueError:
        return None


async def keep_running() -> None:
    """Scheduled runs: every user with autopilot on gets a run every few hours, and soon after they answer something a
    held form was waiting for."""
    tracker.finish_stale_autopilot_runs()
    while True:
        await asyncio.sleep(_TICK_S)
        try:
            now = datetime.now(timezone.utc)
            for user_id, raw, last_run_at in tracker.autopilot_schedules():
                if not {**DEFAULTS, **clean_settings(raw, strict=False)}["enabled"]:
                    _nudged.pop(user_id, None)
                    continue
                last = _parse(last_run_at)
                nudged = _nudged.get(user_id)
                if last is None or now - last >= _EVERY or \
                        nudged is not None and time.monotonic() - nudged >= _NUDGE_AFTER_S and \
                        any(r["outcome"] == "needs_you" for r in tracker.list_autopilot_runs(user_id)):
                    if not await browser_away():        # still due when their browser is back
                        start(user_id)
        except Exception:
            logger.exception("autopilot scheduler tick failed")
