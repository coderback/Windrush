"""
SQLite-backed application tracker for Windrush.
DB path: APP_DATA_PATH env var (default /tmp) + /applications.db
"""
import json
import logging
import os
import sqlite3
import uuid
from datetime import datetime, timezone

from . import crypto, same_job

logger = logging.getLogger("windrush.tracker")

_DB_PATH: str = ""

VALID_STATUSES = {
    "Saved", "Pending Review", "Evaluated", "Applied", "Responded", "Interview", "Offer", "Rejected", "Discarded"
}

_CREATE_USERS_TABLE = """
CREATE TABLE IF NOT EXISTS users (
    id                  TEXT PRIMARY KEY,
    email               TEXT UNIQUE NOT NULL,
    password_hash       TEXT NOT NULL,
    persona             TEXT DEFAULT '{}',
    onboarding_complete INTEGER DEFAULT 0,
    created_at          TEXT NOT NULL
);
"""

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS applications (
    id              TEXT PRIMARY KEY,
    user_id         TEXT NOT NULL,
    job_id          TEXT NOT NULL,
    job_title       TEXT NOT NULL,
    company         TEXT NOT NULL,
    location        TEXT,
    job_url         TEXT,
    status          TEXT NOT NULL DEFAULT 'Evaluated',
    date_applied    TEXT,
    cv_profile      TEXT,
    cover_letter    TEXT,
    tailored_cv     TEXT,
    composite_score REAL,
    exposure_score  REAL,
    fit_score       REAL,
    skill_gaps      TEXT,
    level_match     TEXT,
    notes           TEXT,
    created_at      TEXT NOT NULL,
    FOREIGN KEY(user_id) REFERENCES users(id)
);
"""

# Every status an application has been at. source: you, autopilot, email, or earlier (rebuilt from what was stored
# before this log began, so its dates are the best known rather than the moment it happened).
_CREATE_STATUS_HISTORY_TABLE = """
CREATE TABLE IF NOT EXISTS status_history (
    id             TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL,
    application_id TEXT NOT NULL,
    status         TEXT NOT NULL,
    source         TEXT NOT NULL,
    changed_at     TEXT NOT NULL
);
"""

_CREATE_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_dedup
    ON applications(user_id, lower(company), lower(job_title));
"""

# A user's own call on whether a job sponsors visas ('offered' / 'not_offered'), which wins over
# what the ad and the sponsor register suggest. job_id is the jobs.db row id.
_CREATE_JOB_MARKS_TABLE = """
CREATE TABLE IF NOT EXISTS job_marks (
    user_id     TEXT NOT NULL,
    job_id      TEXT NOT NULL,
    sponsorship TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (user_id, job_id)
);
"""
JOB_MARKS = ("offered", "not_offered")

# Why the user wants a job, in their own words, for its cover letter (see agent's generate_cover_letter).
_CREATE_LETTER_REASONS_TABLE = """
CREATE TABLE IF NOT EXISTS letter_reasons (
    user_id    TEXT NOT NULL,
    job_id     TEXT NOT NULL,
    reason     TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, job_id)
);
"""
LETTER_REASON_CHARS = 500

# The answer bank: the user's own answers to application-form questions, reused on later forms (see
# answers.py). question_key is the question as answers.question_key() normalises it, for exact matches;
# company is set when the answer is about one employer, so only that employer's forms reuse it. job_id (jobs.db) is the job a
# written answer was approved for: two jobs at one employer can ask the same question and get different answers.
_CREATE_ANSWER_BANK_TABLE = """
CREATE TABLE IF NOT EXISTS answer_bank (
    id           TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL,
    question     TEXT NOT NULL,
    question_key TEXT NOT NULL,
    answer       TEXT NOT NULL,
    kind         TEXT NOT NULL,
    company      TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    job_id       TEXT NOT NULL DEFAULT '',
    job_title    TEXT NOT NULL DEFAULT ''
);
"""
ANSWER_KINDS = ("fact", "written")

# Autopilot (see autopilot.py): each user's settings, and one row per job it has tried. job_id is the
# jobs.db row id; a job is tried once, so a retry replaces its row. practice is 1 when the run filled the
# form without being allowed to send it. reasons (a JSON list of sentences) says why it wasn't sent.
_CREATE_AUTOPILOT_SETTINGS_TABLE = """
CREATE TABLE IF NOT EXISTS autopilot_settings (
    user_id     TEXT PRIMARY KEY,
    settings    TEXT NOT NULL DEFAULT '{}',
    last_run_at TEXT
);
"""
_CREATE_AUTOPILOT_RUNS_TABLE = """
CREATE TABLE IF NOT EXISTS autopilot_runs (
    id             TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL,
    job_id         TEXT NOT NULL,
    job_title      TEXT NOT NULL,
    company        TEXT NOT NULL,
    location       TEXT,
    job_url        TEXT,
    outcome        TEXT NOT NULL,
    practice       INTEGER NOT NULL DEFAULT 0,
    fit_score      REAL,
    reasons        TEXT NOT NULL DEFAULT '[]',
    questions      TEXT NOT NULL DEFAULT '[]',
    notes          TEXT,
    cv_doc_id      TEXT,
    letter_doc_id  TEXT,
    application_id TEXT,
    documents      TEXT,
    level_match    TEXT,
    attempts       INTEGER NOT NULL DEFAULT 0,
    hold           TEXT,
    profile_key    TEXT,
    submit_clicked_at TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
"""
# attempts: times autopilot has worked on the job. hold: what kept the form back, as autopilot.HOLD_KINDS, comma-joined.
# profile_key: which version of the profile it was judged against. submit_clicked_at: when the application may have
# gone; it outlives dismissing the run or trying again, so the daily limit counts it and the job isn't sent twice.
# running   - being worked on now
# submitted - sent, and the page confirmed it
# unconfirmed - the submit button was clicked but the page didn't confirm it: the user checks
# ready     - practice mode: everything checked out, and it would have been sent
# needs_you - filled in but held back (see reasons)
# awaiting_code - the form is open on a page wanting a code the site emailed the user; it waits for them to type it in
# your_turn - the form is open in the user's own browser on a page only they can deal with (a check that they're a
#             person, a sign-in); it waits for them to say they're done
# skipped   - not tried: the fit was too low, say
# failed    - something broke before the form was filled
# dismissed - the user cleared it from the queue
AUTOPILOT_OUTCOMES = ("running", "submitted", "unconfirmed", "ready", "needs_you", "awaiting_code", "your_turn",
                      "skipped", "failed", "dismissed")


def init_db(db_path: str = "") -> None:
    global _DB_PATH
    if not db_path:
        data_dir = os.environ.get("APP_DATA_PATH", "/tmp")
        db_path = os.path.join(data_dir, "applications.db")
    _DB_PATH = db_path
    try:
        con = sqlite3.connect(_DB_PATH)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute(_CREATE_USERS_TABLE)
        con.execute(_CREATE_TABLE)
        con.execute(_CREATE_JOB_MARKS_TABLE)
        con.execute(_CREATE_ANSWER_BANK_TABLE)
        con.execute("CREATE INDEX IF NOT EXISTS idx_answer_bank_user ON answer_bank(user_id)")
        con.execute(_CREATE_AUTOPILOT_SETTINGS_TABLE)
        con.execute(_CREATE_AUTOPILOT_RUNS_TABLE)
        con.execute(_CREATE_LETTER_REASONS_TABLE)
        _gmail_tables(con)
        _suggestion_tables(con)
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_autopilot_job ON autopilot_runs(user_id, job_id)")
        con.execute(_CREATE_STATUS_HISTORY_TABLE)
        con.execute("CREATE INDEX IF NOT EXISTS idx_status_history_user ON status_history(user_id, changed_at)")
        # Each user's fit with feed jobs, read by the model in the background (see job_fit): `profile_key` is the
        # version of the profile the score was judged against, `tries` the reads that failed against `tried_key`'s.
        con.execute("CREATE TABLE IF NOT EXISTS job_fits (user_id TEXT NOT NULL, job_id TEXT NOT NULL, "
                    "profile_key TEXT NOT NULL DEFAULT '', fit_score INTEGER, level_match TEXT, reasoning TEXT, "
                    "matched_skills TEXT, skill_gaps TEXT, tries INTEGER NOT NULL DEFAULT 0, tried_key TEXT, "
                    "scored_at TEXT, "
                    "PRIMARY KEY (user_id, job_id))")
        # The titles a collection also searches for each user, suggested from their profile (search_plan.py), and
        # the version of the profile they were suggested for.
        con.execute("CREATE TABLE IF NOT EXISTS search_titles (user_id TEXT PRIMARY KEY, profile_key TEXT NOT NULL, "
                    "titles TEXT NOT NULL DEFAULT '[]', made_at TEXT)")
        # Groups of applications the user said aren't one job (see duplicate_groups): ids_key is their sorted ids.
        con.execute("CREATE TABLE IF NOT EXISTS duplicate_dismissals (user_id TEXT NOT NULL, ids_key TEXT NOT NULL, "
                    "dismissed_at TEXT NOT NULL, PRIMARY KEY (user_id, ids_key))")
        # Migrations — safe to run on existing DBs
        for stmt in [
            "ALTER TABLE users ADD COLUMN persona TEXT DEFAULT '{}'",
            "ALTER TABLE users ADD COLUMN onboarding_complete INTEGER DEFAULT 0",
            "ALTER TABLE applications ADD COLUMN tailored_cv TEXT",
            "ALTER TABLE applications ADD COLUMN user_id TEXT",
            "ALTER TABLE users ADD COLUMN job_password_enc TEXT",
            # The questions the agent met on the application's form, with each answer and its source.
            "ALTER TABLE applications ADD COLUMN questions TEXT",
            # The ad's text, kept with the application so it's still there once the ad closes, and when it was last
            # looked for (ad_match.read_saved_ads).
            "ALTER TABLE applications ADD COLUMN ad_text TEXT",
            "ALTER TABLE applications ADD COLUMN ad_read TEXT",
            # The CV and cover letter a run wrote, so a live send uses the ones the practice run showed.
            "ALTER TABLE autopilot_runs ADD COLUMN documents TEXT",
            "ALTER TABLE autopilot_runs ADD COLUMN level_match TEXT",
            "ALTER TABLE autopilot_runs ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE autopilot_runs ADD COLUMN hold TEXT",
            "ALTER TABLE answer_bank ADD COLUMN job_id TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE answer_bank ADD COLUMN job_title TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE autopilot_runs ADD COLUMN profile_key TEXT",
            "ALTER TABLE autopilot_runs ADD COLUMN submit_clicked_at TEXT",
            # What each field of the filled form held when it was read back (verify.read_back).
            "ALTER TABLE autopilot_runs ADD COLUMN receipt TEXT",
            # Sent before the column was there: they count towards the limit, and aren't sent again.
            "UPDATE autopilot_runs SET submit_clicked_at=updated_at WHERE submit_clicked_at IS NULL "
            "AND outcome IN ('submitted', 'unconfirmed')",
            # How an application tracked from email got its feed ad (see ad_match.py): "matched" by Windrush, "you"
            # chose or marked it; when matching was tried; and when its fit check ran.
            "ALTER TABLE applications ADD COLUMN ad_link TEXT",
            "ALTER TABLE applications ADD COLUMN ad_checked TEXT",
            "ALTER TABLE applications ADD COLUMN fit_checked TEXT",
        ]:
            try:
                con.execute(stmt)
            except sqlite3.OperationalError:
                pass
        _migrate_plaintext_job_passwords(con)
        if con.execute("PRAGMA user_version").fetchone()[0] < 1:
            _clear_default_eligibility_answers(con)
            con.execute("PRAGMA user_version = 1")
        # Create index after migrations so user_id column is guaranteed to exist
        try:
            con.execute(_CREATE_INDEX)
        except sqlite3.OperationalError:
            pass
        _start_status_history(con)
        con.commit()
        con.close()
        logger.info("Tracker DB initialised at %s", _DB_PATH)
    except Exception as exc:
        logger.error("Failed to initialise tracker DB: %s", exc)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def create_user(email: str, password_hash: str) -> str:
    user_id = uuid.uuid4().hex
    con = sqlite3.connect(_DB_PATH)
    con.execute(
        "INSERT INTO users (id, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
        (user_id, email.lower(), password_hash, _now()),
    )
    con.commit()
    con.close()
    return user_id


def get_user_by_email(email: str) -> dict | None:
    con = sqlite3.connect(_DB_PATH)
    con.row_factory = sqlite3.Row
    row = con.execute("SELECT * FROM users WHERE email=?", (email.lower(),)).fetchone()
    con.close()
    return dict(row) if row else None


def get_user_by_id(user_id: str) -> dict | None:
    con = sqlite3.connect(_DB_PATH)
    con.row_factory = sqlite3.Row
    row = con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    con.close()
    return dict(row) if row else None


def get_user_persona(user_id: str) -> dict:
    con = sqlite3.connect(_DB_PATH)
    row = con.execute("SELECT persona FROM users WHERE id=?", (user_id,)).fetchone()
    con.close()
    if row and row[0]:
        try:
            return json.loads(row[0])
        except json.JSONDecodeError:
            return {}
    return {}


def _users_preferences() -> list[dict]:
    con = sqlite3.connect(_DB_PATH)
    rows = con.execute("SELECT persona FROM users").fetchall()
    con.close()
    out = []
    for (raw,) in rows:
        try:
            persona = json.loads(raw or "{}")
        except json.JSONDecodeError:
            persona = {}
        prefs = persona.get("preferences") if isinstance(persona, dict) else None
        out.append(prefs if isinstance(prefs, dict) else {})
    return out


def _distinct_text(items) -> list[str]:
    seen, out = set(), []
    for item in items or []:
        text = " ".join(str(item or "").split())
        if text and text.lower() not in seen:
            seen.add(text.lower())
            out.append(text)
    return out


# ── Fit with feed jobs (see job_fit) ──────────────────────────────────────────

def users_with_profiles() -> list[str]:
    """Ids of the users whose profile says enough to judge a job's fit by: target titles, experience or skills."""
    if not _DB_PATH:
        init_db()
    con = sqlite3.connect(_DB_PATH)
    rows = con.execute("SELECT id, persona FROM users").fetchall()
    con.close()
    out = []
    for user_id, raw in rows:
        try:
            persona = json.loads(raw or "{}")
        except json.JSONDecodeError:
            continue
        if isinstance(persona, dict) and (persona.get("history") or persona.get("skills")
                                          or (persona.get("preferences") or {}).get("target_titles")):
            out.append(user_id)
    return out


def job_fits(user_id: str) -> dict[str, dict]:
    """{job id: {fit_score, level_match, reasoning, matched_skills, skill_gaps, profile_key, tries, tried_key}}
    for the user; fit_score is None for a job only tried."""
    if not _DB_PATH:
        init_db()
    con = sqlite3.connect(_DB_PATH)
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT * FROM job_fits WHERE user_id = ?", (user_id,)).fetchall()
    con.close()
    out = {}
    for r in rows:
        fit = dict(r)
        for key in ("matched_skills", "skill_gaps"):
            try:
                fit[key] = json.loads(fit[key] or "[]")
            except json.JSONDecodeError:
                fit[key] = []
        out[fit.pop("job_id")] = fit
    return out


def store_job_fits(user_id: str, profile_key: str, verdicts: dict[str, dict], missed: list[str] = ()) -> None:
    """Keep the model's verdicts ({job id: score_job_fit's verdict}) against this version of the profile; `missed`
    are jobs it gave none for, counted so a job it can't read isn't tried for ever."""
    if not _DB_PATH:
        init_db()
    now = datetime.now(timezone.utc).isoformat()
    con = sqlite3.connect(_DB_PATH)
    with con:
        for job_id, v in verdicts.items():
            score = v.get("fit_score")
            con.execute(
                "INSERT INTO job_fits (user_id, job_id, profile_key, fit_score, level_match, reasoning, matched_skills, "
                "skill_gaps, tries, scored_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?) ON CONFLICT(user_id, job_id) DO "
                "UPDATE SET profile_key = excluded.profile_key, fit_score = excluded.fit_score, "
                "level_match = excluded.level_match, reasoning = excluded.reasoning, "
                "matched_skills = excluded.matched_skills, skill_gaps = excluded.skill_gaps, tries = 0, "
                "tried_key = NULL, scored_at = excluded.scored_at",
                (user_id, job_id, profile_key, max(0, min(100, int(score))), str(v.get("level_match") or "")[:20],
                 str(v.get("reasoning") or "")[:500], json.dumps([str(x) for x in v.get("matched_skills") or []][:12]),
                 json.dumps([str(x) for x in v.get("skill_gaps") or []][:12]), now))
        for job_id in missed:
            # A miss against a newer profile starts its count again, and keeps any older score to show meanwhile.
            con.execute(
                "INSERT INTO job_fits (user_id, job_id, tries, tried_key) VALUES (?, ?, 1, ?) "
                "ON CONFLICT(user_id, job_id) DO UPDATE SET tries = CASE WHEN job_fits.tried_key = excluded.tried_key "
                "THEN job_fits.tries + 1 ELSE 1 END, tried_key = excluded.tried_key",
                (user_id, job_id, profile_key))
    con.close()


def application_links() -> list[str]:
    """Every application's job link, of every user: the boards they're on are worth reading (board_harvest)."""
    if not _DB_PATH:
        init_db()
    con = sqlite3.connect(_DB_PATH)
    rows = con.execute("SELECT DISTINCT job_url FROM applications WHERE coalesce(job_url, '') != ''").fetchall()
    con.close()
    return [r[0] for r in rows]


def collection_targets() -> tuple[list[str], list[str]]:
    """(titles, preferred locations) of every user together, without repeats: what a scheduled collection
    searches for. Every user's target titles come first, then the titles suggested from their profiles
    (search_titles), so a cap on searches drops suggestions before targets."""
    prefs = _users_preferences()
    con = sqlite3.connect(_DB_PATH)
    suggested = [json.loads(raw or "[]") for (raw,) in con.execute(
        "SELECT titles FROM search_titles WHERE user_id IN (SELECT id FROM users)").fetchall()]
    con.close()
    return (_distinct_text([*(t for p in prefs for t in p.get("target_titles") or []),
                            *(t for titles in suggested for t in titles if isinstance(t, str))]),
            _distinct_text(l for p in prefs for l in p.get("preferred_locations") or []))


def search_titles(user_id: str) -> dict | None:
    """The titles suggested from this user's profile ({profile_key, titles, made_at}), or None."""
    con = sqlite3.connect(_DB_PATH)
    row = con.execute("SELECT profile_key, titles, made_at FROM search_titles WHERE user_id = ?", (user_id,)).fetchone()
    con.close()
    return None if row is None else {"profile_key": row[0], "titles": json.loads(row[1] or "[]"), "made_at": row[2]}


def store_search_titles(user_id: str, profile_key: str, titles: list[str]) -> None:
    con = sqlite3.connect(_DB_PATH)
    with con:
        con.execute("INSERT INTO search_titles (user_id, profile_key, titles, made_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET profile_key = excluded.profile_key, titles = excluded.titles, "
                    "made_at = excluded.made_at",
                    (user_id, profile_key, json.dumps(titles), datetime.now(timezone.utc).isoformat()))
    con.close()


def feed_locations() -> list[str] | None:
    """Every user's preferred locations together: the places some feed can show jobs from. None when a
    user has none, since their feed isn't limited to a place."""
    places = [_distinct_text(p.get("preferred_locations")) for p in _users_preferences()]
    if not places or not all(places):
        return None
    return _distinct_text(l for user in places for l in user)


def _strip_job_password(persona: dict) -> str:
    """Remove core_info.job_password from a persona dict in place; return what was there."""
    core = persona.get("core_info")
    if isinstance(core, dict):
        return core.pop("job_password", "") or ""
    return ""


def _migrate_plaintext_job_passwords(con: sqlite3.Connection) -> None:
    """One-off: move job passwords that older versions stored in the persona JSON into job_password_enc."""
    rows = con.execute("SELECT id, persona FROM users WHERE persona LIKE '%job_password%'").fetchall()
    for user_id, raw in rows:
        try:
            persona = json.loads(raw or "{}")
        except json.JSONDecodeError:
            continue
        plaintext = _strip_job_password(persona)
        if plaintext:
            con.execute("UPDATE users SET job_password_enc=? WHERE id=?", (crypto.encrypt(plaintext), user_id))
        con.execute("UPDATE users SET persona=? WHERE id=?", (json.dumps(persona), user_id))
    if rows:
        logger.info("Moved job passwords for %d user(s) out of persona JSON into encrypted storage", len(rows))


# No version of the UI could set these, so any stored value is an old model default
# (right to work: yes, sponsorship: no, in person: yes) rather than the user's answer.
_NEVER_USER_SET = (("core_info", "right_to_work_uk"), ("core_info", "require_sponsorship"),
                   ("preferences", "can_work_in_person"))

# Settable in the UI, but every save stored the full model, so these old defaults were written for
# everyone. A value still equal to its default can't be told apart from one never answered; any
# other value was chosen by the user and is kept.
_OLD_DEFAULTS = (("core_info", "has_government_ties", False), ("preferences", "relocation_willingness", False),
                 ("preferences", "can_start_immediately", False), ("preferences", "needs_accommodations", False),
                 ("preferences", "has_reliable_transportation", True))


def _clear_default_eligibility_answers(con: sqlite3.Connection) -> None:
    """One-off: forget yes/no answers that were only ever defaults, so they read as unanswered."""
    cleared = 0
    for user_id, raw in con.execute("SELECT id, persona FROM users").fetchall():
        try:
            persona = json.loads(raw or "{}")
        except json.JSONDecodeError:
            continue
        changed = False
        for section, field in _NEVER_USER_SET:
            block = persona.get(section)
            if isinstance(block, dict) and block.get(field) is not None:
                block[field] = None
                changed = True
        for section, field, default in _OLD_DEFAULTS:
            block = persona.get(section)
            if isinstance(block, dict) and block.get(field) is default:
                block[field] = None
                changed = True
        if changed:
            con.execute("UPDATE users SET persona=? WHERE id=?", (json.dumps(persona), user_id))
            cleared += 1
    if cleared:
        logger.info("Cleared default yes/no application answers for %d user(s)", cleared)


def update_user_persona(user_id: str, persona: dict) -> bool:
    # The job-site password never lives in the persona JSON — see set_job_password().
    persona = json.loads(json.dumps(persona))
    _strip_job_password(persona)
    try:
        con = sqlite3.connect(_DB_PATH)
        con.execute("UPDATE users SET persona=? WHERE id=?", (json.dumps(persona), user_id))
        con.commit()
        con.close()
        return True
    except Exception as exc:
        logger.error("update_user_persona failed: %s", exc)
        return False


def set_job_password(user_id: str, plaintext: str) -> None:
    """Store (encrypted) or clear ('' ) the user's job-site password."""
    con = sqlite3.connect(_DB_PATH)
    con.execute(
        "UPDATE users SET job_password_enc=? WHERE id=?",
        (crypto.encrypt(plaintext) if plaintext else None, user_id),
    )
    con.commit()
    con.close()


def get_job_password(user_id: str) -> str:
    """Decrypted job-site password, or '' if none is stored. Only for handing to the browser agent."""
    con = sqlite3.connect(_DB_PATH)
    row = con.execute("SELECT job_password_enc FROM users WHERE id=?", (user_id,)).fetchone()
    con.close()
    return crypto.decrypt(row[0]) if row and row[0] else ""


def has_job_password(user_id: str) -> bool:
    con = sqlite3.connect(_DB_PATH)
    row = con.execute("SELECT job_password_enc FROM users WHERE id=?", (user_id,)).fetchone()
    con.close()
    return bool(row and row[0])


def get_onboarding_status(user_id: str) -> bool:
    con = sqlite3.connect(_DB_PATH)
    row = con.execute("SELECT onboarding_complete FROM users WHERE id=?", (user_id,)).fetchone()
    con.close()
    return bool(row and row[0])


def set_onboarding_complete(user_id: str) -> None:
    con = sqlite3.connect(_DB_PATH)
    con.execute("UPDATE users SET onboarding_complete=1 WHERE id=?", (user_id,))
    con.commit()
    con.close()


def _log_status(con: sqlite3.Connection, user_id: str, app_id: str, status: str, source: str, at: str) -> None:
    con.execute("INSERT INTO status_history (id, user_id, application_id, status, source, changed_at) VALUES (?,?,?,?,?,?)",
                (uuid.uuid4().hex, user_id, app_id, status, source, at))


def _start_status_history(con: sqlite3.Connection) -> None:
    """Applications from before the log began get what can be rebuilt: their applied date, the status changes their
    emails made, and where they are now."""
    apps = con.execute("SELECT a.id, a.user_id, a.status, a.date_applied, a.created_at FROM applications a WHERE a.user_id "
                       "IS NOT NULL AND NOT EXISTS (SELECT 1 FROM status_history h WHERE h.application_id = a.id)").fetchall()
    for app_id, user_id, status, applied, created in apps:
        steps = [("Applied", applied, "earlier")] if applied else []
        steps += [(proposed, received, "email") for proposed, received in con.execute(
            "SELECT proposed, received_at FROM email_events WHERE application_id=? AND user_id=? AND proposed IS NOT NULL "
            "AND decision IN ('applied', 'confirmed')", (app_id, user_id))]
        steps.sort(key=lambda step: step[1])
        if not steps or steps[-1][0] != status:
            steps.append((status, steps[-1][1] if steps else created, "earlier"))
        previous = None
        for step, at, source in steps:
            if step != previous:
                _log_status(con, user_id, app_id, step, source, at)
            previous = step


def add_application(
    user_id: str,
    job: dict,
    cv_profile: dict,
    cover_letter: str,
    score_data: dict,
    tailored_cv: str = "",
    status: str = "Pending Review",
    *,
    source: str = "you",
    at: str | None = None,
) -> str | None:
    """
    Insert a new application row for a specific user.
    Returns the new id, or None when the user already has an application for this job (see same_application:
    the same posting, or the same title and employer however they're spelt); find_application_id gives its id.
    score_data: {composite_score, exposure_score, fit_score, skill_gaps, level_match}
    at: when it reached `status`, if that wasn't now (the date of the email that says so).
    """
    if status not in VALID_STATUSES:
        status = "Pending Review"
    job = {**job, "title": _tidy(job.get("title")), "company": _tidy(job.get("company"))}
    existing = same_application(user_id, job)
    if existing:
        logger.info("Tracker: user %s already has this job as %s (%s)", user_id, existing.application["id"],
                    existing.kind)
        return None

    app_id = uuid.uuid4().hex
    # Always close: a failed INSERT leaves its implicit transaction open, and an unclosed
    # connection would hold the DB write lock ("database is locked" for the next writer).
    con = sqlite3.connect(_DB_PATH)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute(
            """INSERT INTO applications
               (id, user_id, job_id, job_title, company, location, job_url,
                status, date_applied, cv_profile, cover_letter, tailored_cv,
                composite_score, exposure_score, fit_score,
                skill_gaps, level_match, created_at, ad_text)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                app_id,
                user_id,
                str(job.get("job_id", "")),
                job.get("title", ""),
                job.get("company", ""),
                job.get("location", ""),
                job.get("url", ""),
                status,
                (at or _now())[:10] if status == "Applied" else None,
                json.dumps(cv_profile),
                cover_letter,
                tailored_cv,
                score_data.get("composite_score"),
                score_data.get("exposure_score"),
                score_data.get("fit_score"),
                json.dumps(score_data.get("skill_gaps", [])),
                score_data.get("level_match", "ok"),
                _now(),
                str(job.get("description") or "").strip()[:_AD_TEXT_MAX],
            ),
        )
        _log_status(con, user_id, app_id, status, source, at or _now())
        con.commit()
        logger.info("Tracker: added application %s for user %s (%s @ %s)", app_id, user_id, job.get("title"), job.get("company"))
        return app_id
    except sqlite3.IntegrityError:
        logger.info("Tracker: duplicate skipped for user %s (%s @ %s)", user_id, job.get("title"), job.get("company"))
        return None
    except Exception as exc:
        logger.error("Tracker add_application failed: %s", exc)
        return None
    finally:
        con.close()


def get_user_application_statuses(user_id: str) -> dict[tuple[str, str], str]:
    """Returns a dict mapping (lower_company, lower_title) -> status."""
    try:
        con = sqlite3.connect(_DB_PATH)
        rows = con.execute(
            "SELECT lower(company), lower(job_title), status FROM applications WHERE user_id=?", 
            (user_id,)
        ).fetchall()
        con.close()
        return {(row[0], row[1]): row[2] for row in rows}
    except Exception as exc:
        logger.error("get_user_application_statuses failed: %s", exc)
        return {}


def list_applications(user_id: str, status: str | None = None) -> list[dict]:
    try:
        con = sqlite3.connect(_DB_PATH)
        con.row_factory = sqlite3.Row
        if status and status in VALID_STATUSES:
            rows = con.execute(
                "SELECT * FROM applications WHERE user_id=? AND status=? ORDER BY created_at DESC", (user_id, status)
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT * FROM applications WHERE user_id=? ORDER BY created_at DESC", (user_id,)
            ).fetchall()
        history: dict[str, list[dict]] = {}
        for step in con.execute("SELECT application_id, status, source, changed_at FROM status_history WHERE user_id=? "
                                "ORDER BY changed_at, rowid", (user_id,)):
            history.setdefault(step["application_id"], []).append(
                {"status": step["status"], "source": step["source"], "changed_at": step["changed_at"]})
        con.close()
        result = []
        for row in rows:
            d = dict(row)
            d["skill_gaps"] = json.loads(d.get("skill_gaps") or "[]")
            d["questions"] = json.loads(d.get("questions") or "[]")
            d["history"] = history.get(d["id"], [])
            # Don't expose full CV/cover letter in list view
            d.pop("cv_profile", None)
            d.pop("cover_letter", None)
            d.pop("ad_text", None)
            result.append(d)
        return result
    except Exception as exc:
        logger.error("Tracker list_applications failed: %s", exc)
        return []


def find_application_id(user_id: str, company: str, job_title: str, url: str = "", job_id: str = "") -> str | None:
    """Id of this user's existing application for this job, if any: the same (company, title), or otherwise one
    same_application is certain of (given the job's link and source id too, the same posting)."""
    con = sqlite3.connect(_DB_PATH)
    row = con.execute(
        "SELECT id FROM applications WHERE user_id=? AND lower(company)=lower(?) AND lower(job_title)=lower(?)",
        (user_id, company or "", job_title or ""),
    ).fetchone()
    con.close()
    if row:
        return row[0]
    match = same_application(user_id, {"company": company, "title": job_title, "url": url, "job_id": job_id})
    return match.application["id"] if match else None


def _tidy(text) -> str:
    return " ".join(str(text or "").split())


_MATCH_COLUMNS = "id, company, job_title, job_url, job_id, status, date_applied, created_at, location"
_SENT = ("Applied", "Responded", "Interview", "Offer", "Rejected")


def _match_rows(user_id: str) -> list[dict]:
    con = sqlite3.connect(_DB_PATH)
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute(f"SELECT {_MATCH_COLUMNS} FROM applications WHERE user_id=?", (user_id,))]
    con.close()
    return rows


def application_index(user_id: str, statuses: set[str] | None = None) -> same_job.ApplicationIndex:
    """The user's applications (those at `statuses`, default all) for asking whether a job is one of them."""
    rows = _match_rows(user_id)
    return same_job.ApplicationIndex([r for r in rows if statuses is None or r["status"] in statuses])


def applications_at(user_id: str, statuses: set[str]) -> list[dict]:
    """The user's applications at these statuses, with what tells one from another ({company, job_title, date_applied, …})."""
    return [r for r in _match_rows(user_id) if r["status"] in statuses]


def same_application(user_id: str, job: dict, *, certain_only: bool = True) -> same_job.Match | None:
    """The user's application for this job ({company, title, url, job_id}), if they have one (see same_job); with
    certain_only=False, also one that may be it (a similar title at the same employer)."""
    return application_index(user_id).find(job, certain_only=certain_only)


def remove_email_application(user_id: str, app_id: str, gmail_id: str) -> bool:
    """Take out an application this email added by itself. False, and nothing removed, once anything else has
    happened to it: another status, another email, documents, an ad or answers."""
    con = sqlite3.connect(_DB_PATH)
    try:
        with con:
            gone = con.execute(
                "DELETE FROM applications WHERE id=? AND user_id=? AND job_id=? AND status='Applied' "
                "AND coalesce(tailored_cv, '')='' AND coalesce(cover_letter, '')='' AND coalesce(ad_link, '')='' "
                "AND coalesce(questions, '') IN ('', '[]') AND NOT EXISTS (SELECT 1 FROM email_events e "
                "WHERE e.user_id=? AND e.application_id=applications.id AND e.gmail_id != ?)",
                (app_id, user_id, f"email:{gmail_id}", user_id, gmail_id)).rowcount == 1
            if gone:
                con.execute("DELETE FROM status_history WHERE user_id=? AND application_id=?", (user_id, app_id))
    finally:
        con.close()
    return gone


# ── Duplicate applications ────────────────────────────────────────────────────
# Applications made before Windrush compared jobs this way (or tracked from emails naming the role differently) can
# be one job twice. The user sees them grouped, picks the one to keep, and the others are merged into it.

_WHY = {"same_posting": "Same posting link", "same_title": "Same employer and job title",
        "same_role": "Same role, worded differently"}


def _ids_key(ids) -> str:
    return ",".join(sorted(ids))


def _suggested_keep(group: list[dict]) -> str:
    """The one to keep by default: sent rather than only saved, with its posting's link, then the first."""
    return min(group, key=lambda a: (a["status"] not in _SENT, not a.get("job_url"), str(a.get("created_at"))))["id"]


def duplicate_groups(user_id: str) -> list[dict]:
    """The user's applications that are certainly one job, grouped, without groups they said aren't: [{key, why,
    keep, applications}]."""
    rows = _match_rows(user_id)
    con = sqlite3.connect(_DB_PATH)
    dismissed = {r[0] for r in con.execute("SELECT ids_key FROM duplicate_dismissals WHERE user_id=?", (user_id,))}
    con.close()
    index = same_job.ApplicationIndex(rows)
    out = []
    for group in same_job.duplicate_groups(rows):
        key = _ids_key(a["id"] for a in group)
        if key in dismissed:
            continue
        ids = {a["id"] for a in group}
        kinds = {m.kind for a in group for m in index.matches(a, now=same_job._when(a))
                 if m.application["id"] in ids and m.application["id"] != a["id"]}
        why = next((_WHY[k] for k in same_job.CERTAIN if k in kinds), _WHY["same_role"])
        out.append({"key": key, "why": why, "keep": _suggested_keep(group),
                    "applications": [{k: a.get(k) for k in _MATCH_COLUMNS.split(", ")} for a in group]})
    return out


def dismiss_duplicates(user_id: str, ids: list[str]) -> None:
    """The user says these applications aren't one job: their group isn't offered again."""
    con = sqlite3.connect(_DB_PATH)
    with con:
        con.execute("INSERT OR REPLACE INTO duplicate_dismissals (user_id, ids_key, dismissed_at) VALUES (?,?,?)",
                    (user_id, _ids_key(ids), _now()))
    con.close()


# Filled on the one kept from the others when it has none: what was written, scored or linked for the job.
_MERGE_FILL = ("job_url", "location", "cover_letter", "tailored_cv", "cv_profile", "composite_score", "exposure_score",
               "fit_score", "skill_gaps", "level_match", "questions", "ad_link", "ad_checked", "fit_checked", "ad_text")
_EMPTY = (None, "", "[]", "{}")


def merge_applications(user_id: str, keep_id: str, drop_ids: list[str]) -> dict:
    """Merge `drop_ids` into `keep_id`, all the user's applications for one job (one of duplicate_groups): the kept
    one takes their status history, emails, autopilot runs, test marks and notes, and whatever it lacks of their
    documents, scores and link; its status becomes the latest step of the whole history (of the steps after
    applying, when any of them was sent); it's dated from the first application. The others are deleted.
    Raises LookupError when an id isn't the user's, ValueError when they aren't one job."""
    drops = [d for d in dict.fromkeys(drop_ids or []) if d and d != keep_id]
    if not drops:
        raise ValueError("Choose the applications to merge into this one.")
    ids = {keep_id, *drops}
    together = next((g for g in same_job.duplicate_groups(_match_rows(user_id)) if ids <= {a["id"] for a in g}), None)
    con = sqlite3.connect(_DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        marks = ",".join("?" * len(ids))
        rows = {r["id"]: dict(r) for r in con.execute(
            f"SELECT * FROM applications WHERE user_id=? AND id IN ({marks})", (user_id, *ids))}
        if len(rows) != len(ids):
            raise LookupError("No such application")
        if together is None:
            raise ValueError("Those applications aren't the same job.")
        keep = rows[keep_id]
        others = sorted((rows[d] for d in drops), key=lambda r: r["created_at"])
        updates: dict = {}
        for column in _MERGE_FILL:
            if keep.get(column) in _EMPTY:
                value = next((o[column] for o in others if o.get(column) not in _EMPTY), None)
                if value is not None:
                    updates[column] = value
        notes = [n for n in dict.fromkeys((r.get("notes") or "").strip() for r in (keep, *others)) if n]
        if len(notes) > 1 or (notes and not (keep.get("notes") or "").strip()):
            updates["notes"] = "\n\n".join(notes)
        applied = [r["date_applied"] for r in (keep, *others) if r.get("date_applied")]
        if applied:
            updates["date_applied"] = min(applied)
        with con:
            dmarks = ",".join("?" * len(drops))
            for table in ("status_history", "email_events", "autopilot_runs"):
                con.execute(f"UPDATE {table} SET application_id=? WHERE user_id=? AND application_id IN ({dmarks})",
                            (keep_id, user_id, *drops))
            for drop in drops:
                con.execute("UPDATE OR IGNORE assessment_marks SET key=? WHERE user_id=? AND key=?",
                            (f"app:{keep_id}", user_id, f"app:{drop}"))
                con.execute("DELETE FROM assessment_marks WHERE user_id=? AND key=?", (user_id, f"app:{drop}"))
                con.execute("UPDATE OR IGNORE result_notes SET application_id=? WHERE user_id=? AND application_id=?",
                            (keep_id, user_id, drop))
                con.execute("DELETE FROM result_notes WHERE user_id=? AND application_id=?", (user_id, drop))
            steps = con.execute("SELECT status, changed_at FROM status_history WHERE user_id=? AND application_id=? "
                                "ORDER BY changed_at, rowid", (user_id, keep_id)).fetchall()
            sent = [s for s in steps if s["status"] in _SENT]
            if sent or steps:
                updates["status"] = (sent or steps)[-1]["status"]
            con.execute(f"DELETE FROM applications WHERE user_id=? AND id IN ({dmarks})", (user_id, *drops))
            if updates:
                con.execute(f"UPDATE applications SET {', '.join(f'{c}=?' for c in updates)} WHERE id=? AND user_id=?",
                            (*updates.values(), keep_id, user_id))
        logger.info("Tracker: merged %d applications into %s for user %s", len(drops), keep_id, user_id)
    finally:
        con.close()
    return application_row(user_id, keep_id)


_BEFORE_APPLYING = ("Saved", "Evaluated", "Pending Review")


def update_status(app_id: str, status: str, notes: str | None = None, *, user_id: str, source: str = "you",
                  at: str | None = None) -> bool:
    """Update one of `user_id`'s applications, logging the change. False if the status is invalid or no such row
    belongs to that user (so ids from other accounts can't be modified).
    at: when it reached `status`, if that wasn't now. source "undo" takes the last change back out of the log, since
    it never really happened. The applied date is the day it was first applied: saving a note or moving back to
    Applied keeps it."""
    if status not in VALID_STATUSES:
        logger.warning("Tracker: invalid status %r", status)
        return False
    try:
        con = sqlite3.connect(_DB_PATH)
        row = con.execute("SELECT status, date_applied FROM applications WHERE id=? AND user_id=?",
                          (app_id, user_id)).fetchone()
        if not row:
            con.close()
            return False
        previous, applied = row
        updates = ["status=?"]
        params: list = [status]
        if status == "Applied" and (not applied or previous in _BEFORE_APPLYING):
            updates.append("date_applied=?")
            params.append((at or _now())[:10])  # date only
        if notes is not None:
            updates.append("notes=?")
            params.append(notes)
        params += [app_id, user_id]
        con.execute(f"UPDATE applications SET {', '.join(updates)} WHERE id=? AND user_id=?", params)
        if status != previous:
            if source == "undo":
                con.execute("DELETE FROM status_history WHERE id = (SELECT id FROM status_history WHERE application_id=? "
                            "AND user_id=? AND status=? ORDER BY changed_at DESC, rowid DESC LIMIT 1)",
                            (app_id, user_id, previous))
            else:
                _log_status(con, user_id, app_id, status, source, at or _now())
        con.commit()
        con.close()
        return True
    except Exception as exc:
        logger.error("Tracker update_status failed: %s", exc)
        return False


def latest_status_change(user_id: str, app_id: str) -> str:
    """When the application last changed status ("" when nothing is logged)."""
    con = sqlite3.connect(_DB_PATH)
    row = con.execute("SELECT max(changed_at) FROM status_history WHERE application_id=? AND user_id=?",
                      (app_id, user_id)).fetchone()
    con.close()
    return row[0] or ""


def add_past_status(user_id: str, app_id: str, status: str, at: str) -> None:
    """A step an old email shows the application took, for its history: the current status stays as it is. An email
    older than the applied date moves that date back to the day it was really applied."""
    con = sqlite3.connect(_DB_PATH)
    try:
        if not con.execute("SELECT 1 FROM status_history WHERE application_id=? AND user_id=? AND status=?",
                           (app_id, user_id, status)).fetchone():
            _log_status(con, user_id, app_id, status, "email", at)
        if status == "Applied":
            con.execute("UPDATE applications SET date_applied=? WHERE id=? AND user_id=? AND "
                        "(date_applied IS NULL OR date_applied > ?)", (at[:10], app_id, user_id, at[:10]))
        con.commit()
    finally:
        con.close()


def set_job_mark(user_id: str, job_id: str, sponsorship: str | None) -> None:
    """Record the user's call on whether a job sponsors visas (one of JOB_MARKS), or clear it (None)."""
    if sponsorship is not None and sponsorship not in JOB_MARKS:
        raise ValueError(f"sponsorship mark must be one of {JOB_MARKS} or None")
    con = sqlite3.connect(_DB_PATH)
    with con:
        if sponsorship is None:
            con.execute("DELETE FROM job_marks WHERE user_id = ? AND job_id = ?", (user_id, job_id))
        else:
            con.execute("INSERT OR REPLACE INTO job_marks (user_id, job_id, sponsorship, updated_at) "
                        "VALUES (?, ?, ?, ?)", (user_id, job_id, sponsorship, _now()))
    con.close()


def set_letter_reason(user_id: str, job_id: str, reason: str) -> str:
    """Keep why the user wants this job, or clear it (""). Returns what was kept."""
    reason = " ".join((reason or "").split())[:LETTER_REASON_CHARS]
    con = sqlite3.connect(_DB_PATH)
    with con:
        if reason:
            con.execute("INSERT OR REPLACE INTO letter_reasons (user_id, job_id, reason, updated_at) VALUES (?, ?, ?, ?)",
                        (user_id, job_id, reason, _now()))
        else:
            con.execute("DELETE FROM letter_reasons WHERE user_id = ? AND job_id = ?", (user_id, job_id))
    con.close()
    return reason


def letter_reason(user_id: str, job_id: str) -> str:
    con = sqlite3.connect(_DB_PATH)
    row = con.execute("SELECT reason FROM letter_reasons WHERE user_id = ? AND job_id = ?", (user_id, job_id)).fetchone()
    con.close()
    return row[0] if row else ""


def get_job_marks(user_id: str) -> dict[str, str]:
    """{job id: 'offered' | 'not_offered'} for the jobs the user has marked."""
    con = sqlite3.connect(_DB_PATH)
    rows = con.execute("SELECT job_id, sponsorship FROM job_marks WHERE user_id = ?", (user_id,)).fetchall()
    con.close()
    return dict(rows)


def set_application_questions(app_id: str, questions: list[dict], *, user_id: str) -> bool:
    """Record the questions the agent met on this application's form (see answers.answer_questions)."""
    con = sqlite3.connect(_DB_PATH)
    with con:
        cur = con.execute("UPDATE applications SET questions=? WHERE id=? AND user_id=?",
                          (json.dumps(questions, ensure_ascii=False), app_id, user_id))
    con.close()
    return cur.rowcount == 1


# ── The answer bank ───────────────────────────────────────────────────────────

_ANSWER_COLUMNS = "id, question, question_key, answer, kind, company, created_at, updated_at, job_id, job_title"


def answers_changed_at(user_id: str) -> str:
    """When the user last saved or changed an answer ('' if never)."""
    con = sqlite3.connect(_DB_PATH)
    row = con.execute("SELECT max(updated_at) FROM answer_bank WHERE user_id=?", (user_id,)).fetchone()
    con.close()
    return (row and row[0]) or ""


def list_answers(user_id: str) -> list[dict]:
    """The user's saved answers, most recently changed first."""
    con = sqlite3.connect(_DB_PATH)
    con.row_factory = sqlite3.Row
    rows = con.execute(f"SELECT {_ANSWER_COLUMNS} FROM answer_bank WHERE user_id=? ORDER BY updated_at DESC",
                       (user_id,)).fetchall()
    con.close()
    return [dict(r) for r in rows]


def get_answer(user_id: str, answer_id: str) -> dict | None:
    con = sqlite3.connect(_DB_PATH)
    con.row_factory = sqlite3.Row
    row = con.execute(f"SELECT {_ANSWER_COLUMNS} FROM answer_bank WHERE id=? AND user_id=?",
                      (answer_id, user_id)).fetchone()
    con.close()
    return dict(row) if row else None


def save_answer(user_id: str, question: str, question_key: str, answer: str, kind: str, company: str = "",
                job_id: str = "", job_title: str = "") -> dict:
    """Save an answer, replacing the one already saved for the same question (and employer and job, if any)."""
    if kind not in ANSWER_KINDS:
        raise ValueError(f"kind must be one of {ANSWER_KINDS}")
    now = _now()
    con = sqlite3.connect(_DB_PATH)
    with con:
        row = con.execute("SELECT id FROM answer_bank WHERE user_id=? AND question_key=? AND lower(company)=lower(?) "
                          "AND job_id=?", (user_id, question_key, company, job_id)).fetchone()
        if row:
            answer_id = row[0]
            con.execute("UPDATE answer_bank SET question=?, answer=?, kind=?, company=?, updated_at=?, job_title=? WHERE id=?",
                        (question, answer, kind, company, now, job_title, answer_id))
        else:
            answer_id = uuid.uuid4().hex
            con.execute(f"INSERT INTO answer_bank ({_ANSWER_COLUMNS}, user_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (answer_id, question, question_key, answer, kind, company, now, now, job_id, job_title, user_id))
    con.close()
    return get_answer(user_id, answer_id)


def update_answer(user_id: str, answer_id: str, answer: str) -> dict | None:
    """Change a saved answer's text; None if the user has no such answer."""
    con = sqlite3.connect(_DB_PATH)
    with con:
        cur = con.execute("UPDATE answer_bank SET answer=?, updated_at=? WHERE id=? AND user_id=?",
                          (answer, _now(), answer_id, user_id))
    con.close()
    return get_answer(user_id, answer_id) if cur.rowcount == 1 else None


def delete_answer(user_id: str, answer_id: str) -> bool:
    con = sqlite3.connect(_DB_PATH)
    with con:
        cur = con.execute("DELETE FROM answer_bank WHERE id=? AND user_id=?", (answer_id, user_id))
    con.close()
    return cur.rowcount == 1


# ── Autopilot ─────────────────────────────────────────────────────────────────

def get_autopilot_settings(user_id: str) -> dict:
    """The user's autopilot settings as saved ({} if never saved); autopilot.py fills in the defaults."""
    con = sqlite3.connect(_DB_PATH)
    row = con.execute("SELECT settings FROM autopilot_settings WHERE user_id=?", (user_id,)).fetchone()
    con.close()
    try:
        settings = json.loads(row[0]) if row else {}
    except json.JSONDecodeError:
        settings = {}
    return settings if isinstance(settings, dict) else {}


def save_autopilot_settings(user_id: str, settings: dict) -> None:
    con = sqlite3.connect(_DB_PATH)
    with con:
        con.execute("INSERT INTO autopilot_settings (user_id, settings) VALUES (?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET settings=excluded.settings", (user_id, json.dumps(settings)))
    con.close()


def mark_autopilot_run(user_id: str) -> None:
    """Record that an autopilot run started now (the scheduler spaces runs by it)."""
    con = sqlite3.connect(_DB_PATH)
    with con:
        con.execute("INSERT INTO autopilot_settings (user_id, last_run_at) VALUES (?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET last_run_at=excluded.last_run_at", (user_id, _now()))
    con.close()


def autopilot_schedules() -> list[tuple[str, dict, str | None]]:
    """(user id, saved settings, last run started at) for every user who has saved autopilot settings."""
    con = sqlite3.connect(_DB_PATH)
    rows = con.execute("SELECT user_id, settings, last_run_at FROM autopilot_settings").fetchall()
    con.close()
    out = []
    for user_id, raw, last_run_at in rows:
        try:
            settings = json.loads(raw or "{}")
        except json.JSONDecodeError:
            settings = {}
        out.append((user_id, settings if isinstance(settings, dict) else {}, last_run_at))
    return out


def _autopilot_run(row: sqlite3.Row) -> dict:
    run = dict(row)
    run["practice"] = bool(run["practice"])
    run["reasons"] = json.loads(run["reasons"] or "[]")
    run["questions"] = json.loads(run["questions"] or "[]")
    run["receipt"] = json.loads(run.get("receipt") or "[]")
    # The documents' content stays out (autopilot_documents reads it), but for what is there for the user to see: what
    # the ad requires and the profile doesn't show, and why each project is on the CV.
    try:
        docs = json.loads(run.pop("documents", None) or "{}")
        run["gaps"] = docs.get("gaps") or []
        run["project_picks"] = (docs.get("project_choice") or {}).get("picks") or []
    except (ValueError, AttributeError):
        run["gaps"], run["project_picks"] = [], []
    return run


def start_autopilot_run(user_id: str, job: dict, outcome: str = "running", *, practice: bool = False,
                        fit_score: float | None = None, reasons: list[str] = (), level_match: str = "",
                        profile_key: str = "") -> str:
    """Record that autopilot is trying (or skipped) a job. A job has one row: trying it again takes the row over, with
    the questions and documents of the last time until new ones replace them (a failure part-way used to lose them).
    A try counts in `attempts`; a skip doesn't."""
    if outcome not in AUTOPILOT_OUTCOMES:
        raise ValueError(f"outcome must be one of {AUTOPILOT_OUTCOMES}")
    run_id, now = uuid.uuid4().hex, _now()
    job_id = str(job.get("id", ""))
    con = sqlite3.connect(_DB_PATH)
    with con:
        con.execute(
            "INSERT INTO autopilot_runs (id, user_id, job_id, job_title, company, location, job_url, outcome, "
            "practice, fit_score, reasons, level_match, profile_key, attempts, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(user_id, job_id) DO UPDATE SET job_title=excluded.job_title, company=excluded.company, "
            "location=excluded.location, job_url=excluded.job_url, outcome=excluded.outcome, "
            "practice=excluded.practice, fit_score=coalesce(excluded.fit_score, fit_score), reasons=excluded.reasons, "
            "level_match=coalesce(nullif(excluded.level_match, ''), level_match), profile_key=excluded.profile_key, "
            "attempts=attempts + excluded.attempts, hold=NULL, notes=NULL, updated_at=excluded.updated_at",
            (run_id, user_id, job_id, job.get("title") or "", job.get("company") or "",
             job.get("location") or "", job.get("url") or "", outcome, int(practice), fit_score,
             json.dumps(list(reasons), ensure_ascii=False), level_match, profile_key, int(outcome == "running"),
             now, now))
        run_id = con.execute("SELECT id FROM autopilot_runs WHERE user_id=? AND job_id=?", (user_id, job_id)).fetchone()[0]
    con.close()
    return run_id


_RUN_FIELDS = {"outcome", "practice", "fit_score", "reasons", "questions", "notes", "cv_doc_id", "letter_doc_id",
               "application_id", "documents", "hold", "submit_clicked_at", "profile_key", "level_match",
               "receipt"}


def update_autopilot_run(run_id: str, *, user_id: str, **fields) -> bool:
    unknown = set(fields) - _RUN_FIELDS
    if unknown:
        raise ValueError(f"unknown autopilot run fields: {sorted(unknown)}")
    if "outcome" in fields and fields["outcome"] not in AUTOPILOT_OUTCOMES:
        raise ValueError(f"outcome must be one of {AUTOPILOT_OUTCOMES}")
    for name in ("reasons", "questions", "receipt"):
        if name in fields:
            fields[name] = json.dumps(list(fields[name]), ensure_ascii=False)
    if "documents" in fields:
        fields["documents"] = json.dumps(dict(fields["documents"]), ensure_ascii=False)
    if "practice" in fields:
        fields["practice"] = int(bool(fields["practice"]))
    fields["updated_at"] = _now()
    con = sqlite3.connect(_DB_PATH)
    with con:
        cur = con.execute(f"UPDATE autopilot_runs SET {', '.join(f'{k}=?' for k in fields)} WHERE id=? AND user_id=?",
                          [*fields.values(), run_id, user_id])
    con.close()
    return cur.rowcount == 1


def get_autopilot_run(user_id: str, run_id: str) -> dict | None:
    con = sqlite3.connect(_DB_PATH)
    con.row_factory = sqlite3.Row
    row = con.execute("SELECT * FROM autopilot_runs WHERE id=? AND user_id=?", (run_id, user_id)).fetchone()
    con.close()
    return _autopilot_run(row) if row else None


def autopilot_row(user_id: str, job_id: str) -> dict | None:
    """The user's run for a job, if autopilot has dealt with it."""
    con = sqlite3.connect(_DB_PATH)
    con.row_factory = sqlite3.Row
    row = con.execute("SELECT * FROM autopilot_runs WHERE user_id=? AND job_id=?", (user_id, str(job_id))).fetchone()
    con.close()
    return _autopilot_run(row) if row else None


def autopilot_documents(user_id: str, job_id: str) -> dict | None:
    """The CV and cover letter the last run for this job wrote: {cv, template_id, letter, research, cv_doc_id,
    letter_doc_id, practice, updated_at}, or None when it kept none."""
    con = sqlite3.connect(_DB_PATH)
    con.row_factory = sqlite3.Row
    row = con.execute("SELECT documents, cv_doc_id, letter_doc_id, practice, updated_at FROM autopilot_runs "
                      "WHERE user_id=? AND job_id=?", (user_id, str(job_id))).fetchone()
    con.close()
    try:
        docs = json.loads(row["documents"]) if row and row["documents"] else None
    except ValueError:
        docs = None
    if not isinstance(docs, dict) or not docs.get("cv") or not (docs.get("letter") or {}).get("paragraphs"):
        return None
    return {**docs, "cv_doc_id": row["cv_doc_id"] or "", "letter_doc_id": row["letter_doc_id"] or "",
            "practice": bool(row["practice"]), "updated_at": row["updated_at"]}


def list_autopilot_runs(user_id: str, limit: int = 500) -> list[dict]:
    """The user's autopilot runs, latest first."""
    con = sqlite3.connect(_DB_PATH)
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT * FROM autopilot_runs WHERE user_id=? ORDER BY updated_at DESC LIMIT ?",
                       (user_id, limit)).fetchall()
    con.close()
    return [_autopilot_run(r) for r in rows]


def autopilot_sent_since(user_id: str, since: str) -> int:
    """Applications autopilot sent (or clicked submit on) since `since`, an ISO timestamp."""
    con = sqlite3.connect(_DB_PATH)
    row = con.execute("SELECT count(*) FROM autopilot_runs WHERE user_id=? AND submit_clicked_at >= ?",
                      (user_id, since)).fetchone()
    con.close()
    return row[0]


def finish_stale_autopilot_runs() -> None:
    """Runs left 'running', 'awaiting_code' or 'your_turn' by a restart are over: nothing is working on them now, and
    a form waiting for a code or for the user closed with the browser."""
    con = sqlite3.connect(_DB_PATH)
    with con:
        # A form whose submit was clicked is 'unconfirmed' from before the click (see autopilot._apply), never this.
        con.execute("UPDATE autopilot_runs SET outcome='failed', reasons=?, updated_at=? "
                    "WHERE outcome IN ('running', 'your_turn')",
                    (json.dumps(["Windrush restarted while this was in progress."]), _now()))
        con.execute("UPDATE autopilot_runs SET outcome='needs_you', hold='code', submit_clicked_at=NULL, reasons=?, "
                    "updated_at=? "
                    "WHERE outcome='awaiting_code'",
                    (json.dumps(["Windrush restarted while the form waited for the code the job site emailed you, "
                                 "so it wasn't sent. Apply on the job's page with this run's handover pack."]), _now()))
    con.close()


# ── Gmail tracking (see gmail.py) ─────────────────────────────────────────────
# One connected Gmail account per user (its refresh token encrypted), and one row per email that was read
# as being about an application, with what it meant and what Windrush did about it.

def _gmail_tables(con: sqlite3.Connection) -> None:
    con.execute("""CREATE TABLE IF NOT EXISTS gmail_accounts (
        user_id           TEXT PRIMARY KEY,
        email             TEXT NOT NULL,
        refresh_token_enc TEXT NOT NULL,
        connected_at      TEXT NOT NULL,
        synced_until      INTEGER,
        last_sync_at      TEXT,
        problem           TEXT
    )""")
    con.execute("""CREATE TABLE IF NOT EXISTS email_events (
        id             TEXT PRIMARY KEY,
        user_id        TEXT NOT NULL,
        gmail_id       TEXT NOT NULL,
        thread_id      TEXT,
        received_at    TEXT NOT NULL,
        sender         TEXT NOT NULL,
        subject        TEXT NOT NULL,
        snippet        TEXT NOT NULL DEFAULT '',
        kind           TEXT NOT NULL,
        company        TEXT NOT NULL DEFAULT '',
        role           TEXT NOT NULL DEFAULT '',
        summary        TEXT NOT NULL DEFAULT '',
        application_id TEXT,
        proposed       TEXT,
        decision       TEXT NOT NULL,
        status_before  TEXT,
        created_at     TEXT NOT NULL,
        assessment     TEXT NOT NULL DEFAULT '',
        deadline       TEXT,
        minutes        INTEGER
    )""")
    # Added to existing databases here, since every use of these tables comes through this function
    # (alerts_until: the time up to which job alert emails have been read for jobs, see job_alerts.py)
    if "alerts_until" not in {row[1] for row in con.execute("PRAGMA table_info(gmail_accounts)")}:
        con.execute("ALTER TABLE gmail_accounts ADD COLUMN alerts_until INTEGER")
    columns = {row[1] for row in con.execute("PRAGMA table_info(email_events)")}
    for column, definition in (("assessment", "TEXT NOT NULL DEFAULT ''"), ("deadline", "TEXT"), ("minutes", "INTEGER")):
        if column not in columns:
            con.execute(f"ALTER TABLE email_events ADD COLUMN {column} {definition}")
    # What the user said about a test, by application (see assessments.py)
    con.execute("""CREATE TABLE IF NOT EXISTS assessment_marks (
        user_id   TEXT NOT NULL,
        key       TEXT NOT NULL,
        state     TEXT NOT NULL,
        marked_at TEXT NOT NULL,
        PRIMARY KEY (user_id, key)
    )""")
    # What the user said about a result they're waiting for (see results.py), and when they can apply again to an
    # employer that turned them down (see reapply.py)
    con.execute("""CREATE TABLE IF NOT EXISTS result_notes (
        user_id        TEXT NOT NULL,
        application_id TEXT NOT NULL,
        stage          TEXT NOT NULL,
        happened_on    TEXT,
        expected_on    TEXT,
        dates_at       TEXT,
        state          TEXT,
        state_at       TEXT,
        sent_at        TEXT,
        PRIMARY KEY (user_id, application_id, stage)
    )""")
    con.execute("""CREATE TABLE IF NOT EXISTS reapply_dates (
        user_id  TEXT NOT NULL,
        employer TEXT NOT NULL,
        date     TEXT NOT NULL,
        url      TEXT NOT NULL DEFAULT '',
        saved_at TEXT NOT NULL,
        PRIMARY KEY (user_id, employer)
    )""")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_email_events_msg ON email_events(user_id, gmail_id)")
    # Jobs the user says Windrush read badly, with what it read then (see add_job_report)
    con.execute("""CREATE TABLE IF NOT EXISTS job_opens (
        user_id     TEXT NOT NULL,
        job_key     TEXT NOT NULL,
        opened_at   TEXT NOT NULL,
        PRIMARY KEY (user_id, job_key)
    )""")
    con.execute("""CREATE TABLE IF NOT EXISTS career_plans (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id     TEXT NOT NULL,
        target      TEXT NOT NULL DEFAULT '',
        plan        TEXT NOT NULL,
        created_at  TEXT NOT NULL
    )""")
    con.execute("""CREATE TABLE IF NOT EXISTS career_plan_progress (
        plan_id     INTEGER NOT NULL,
        item_id     TEXT NOT NULL,
        done_at     TEXT NOT NULL,
        PRIMARY KEY (plan_id, item_id)
    )""")
    con.execute("""CREATE TABLE IF NOT EXISTS job_reports (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id      TEXT NOT NULL,
        job_key      TEXT NOT NULL DEFAULT '',
        url          TEXT NOT NULL DEFAULT '',
        title        TEXT NOT NULL DEFAULT '',
        company      TEXT NOT NULL DEFAULT '',
        level        TEXT NOT NULL DEFAULT '',
        source       TEXT NOT NULL DEFAULT '',
        text_chars   INTEGER NOT NULL DEFAULT 0,
        note         TEXT NOT NULL DEFAULT '',
        created_at   TEXT NOT NULL
    )""")


# What an email says happened. 'other' is about an application but changes nothing (we're reviewing it…).
EMAIL_KINDS = ("received", "assessment", "interview", "offer", "rejected", "other")
# applied: Windrush changed the application's status · suggested: a change that waits for the user ·
# unmatched: about an application Windrush couldn't pin down · noted: matched, nothing to change ·
# confirmed / dismissed / undone: what the user did with it.
EMAIL_DECISIONS = ("applied", "suggested", "unmatched", "noted", "confirmed", "dismissed", "undone")


def _gmail_con() -> sqlite3.Connection:
    con = sqlite3.connect(_DB_PATH)
    _gmail_tables(con)
    return con


def save_gmail_account(user_id: str, email: str, refresh_token: str) -> None:
    con = _gmail_con()
    with con:
        con.execute("INSERT INTO gmail_accounts (user_id, email, refresh_token_enc, connected_at) VALUES (?,?,?,?) "
                    "ON CONFLICT(user_id) DO UPDATE SET email=excluded.email, refresh_token_enc=excluded.refresh_token_enc, "
                    "connected_at=excluded.connected_at, problem=NULL",
                    (user_id, email, crypto.encrypt(refresh_token), _now()))
    con.close()


def get_gmail_account(user_id: str) -> dict | None:
    """{email, refresh_token, connected_at, synced_until, last_sync_at, problem}, or None if not connected."""
    con = _gmail_con()
    con.row_factory = sqlite3.Row
    row = con.execute("SELECT * FROM gmail_accounts WHERE user_id=?", (user_id,)).fetchone()
    con.close()
    if not row:
        return None
    account = dict(row)
    account["refresh_token"] = crypto.decrypt(account.pop("refresh_token_enc") or "")
    return account


def gmail_users() -> list[str]:
    con = _gmail_con()
    rows = con.execute("SELECT user_id FROM gmail_accounts WHERE problem IS NULL").fetchall()
    con.close()
    return [r[0] for r in rows]


def update_gmail_account(user_id: str, **fields) -> None:
    allowed = {"synced_until", "last_sync_at", "problem", "alerts_until"}
    if set(fields) - allowed:
        raise ValueError(f"unknown gmail account fields: {sorted(set(fields) - allowed)}")
    con = _gmail_con()
    with con:
        con.execute(f"UPDATE gmail_accounts SET {', '.join(f'{k}=?' for k in fields)} WHERE user_id=?",
                    [*fields.values(), user_id])
    con.close()


def delete_gmail_account(user_id: str) -> None:
    con = _gmail_con()
    with con:
        con.execute("DELETE FROM gmail_accounts WHERE user_id=?", (user_id,))
    con.close()


def email_seen(user_id: str, gmail_id: str) -> bool:
    con = _gmail_con()
    row = con.execute("SELECT 1 FROM email_events WHERE user_id=? AND gmail_id=?", (user_id, gmail_id)).fetchone()
    con.close()
    return row is not None


def add_email_event(user_id: str, event: dict) -> str:
    if event["kind"] not in EMAIL_KINDS + ("unrelated",):
        raise ValueError(f"kind must be one of {EMAIL_KINDS}")
    if event["decision"] not in EMAIL_DECISIONS + ("ignored",):
        raise ValueError(f"decision must be one of {EMAIL_DECISIONS}")
    event_id = uuid.uuid4().hex
    con = _gmail_con()
    with con:
        con.execute(
            "INSERT OR IGNORE INTO email_events (id, user_id, gmail_id, thread_id, received_at, sender, subject, snippet, "
            "kind, company, role, summary, application_id, proposed, decision, status_before, created_at, assessment, deadline, minutes) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (event_id, user_id, event["gmail_id"], event.get("thread_id"), event["received_at"], event["sender"][:300],
             event["subject"][:300], event.get("snippet", "")[:300], event["kind"], event.get("company", "")[:200],
             event.get("role", "")[:200], event.get("summary", "")[:300], event.get("application_id"),
             event.get("proposed"), event["decision"], event.get("status_before"), _now(),
             event.get("assessment") or "", event.get("deadline"), event.get("minutes")))
    con.close()
    return event_id


def list_email_events(user_id: str, limit: int = 200) -> list[dict]:
    """The user's email events about applications (not the ones read as unrelated), latest email first."""
    con = _gmail_con()
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT e.*, a.job_title AS app_title, a.company AS app_company, a.status AS app_status "
                       "FROM email_events e LEFT JOIN applications a ON a.id = e.application_id AND a.user_id = e.user_id "
                       "WHERE e.user_id=? AND e.decision != 'ignored' ORDER BY e.received_at DESC LIMIT ?",
                       (user_id, limit)).fetchall()
    con.close()
    return [dict(r) for r in rows]


def assessment_events(user_id: str) -> list[dict]:
    """Emails about a test and the verdicts that can end one, oldest first, with their application's details."""
    con = _gmail_con()
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT e.gmail_id, e.received_at, e.kind, e.company, e.role, e.summary, e.application_id, e.assessment, "
                       "e.deadline, e.minutes, a.company AS app_company, a.job_title AS app_title, a.status AS app_status "
                       "FROM email_events e LEFT JOIN applications a ON a.id = e.application_id AND a.user_id = e.user_id "
                       "WHERE e.user_id=? AND e.decision NOT IN ('ignored', 'dismissed', 'undone') "
                       "AND (e.kind IN ('assessment', 'rejected', 'interview', 'offer') OR e.assessment != '') "
                       "ORDER BY e.received_at", (user_id,)).fetchall()
    con.close()
    return [dict(r) for r in rows]


def add_job_report(user_id: str, job: dict, note: str) -> int:
    """Log a badly read job as Windrush read it (title, employer, level, how much ad text) with the user's note."""
    text = lambda v: str(v or "").strip()[:500]  # noqa: E731
    con = _gmail_con()
    with con:
        cur = con.execute(
            "INSERT INTO job_reports (user_id, job_key, url, title, company, level, source, text_chars, note, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (user_id, text(job.get("id") or job.get("job_id")), text(job.get("url")), text(job.get("title")),
             text(job.get("company")), text(job.get("level")), text(job.get("source")),
             len(str(job.get("description") or "").strip()), str(note or "").strip()[:1000], _now()))
    con.close()
    return cur.lastrowid


def job_reports(user_id: str) -> list[dict]:
    con = _gmail_con()
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT id, job_key, url, title, company, level, source, text_chars, note, created_at "
                       "FROM job_reports WHERE user_id=? ORDER BY id DESC", (user_id,)).fetchall()
    con.close()
    return [dict(r) for r in rows]


# ── Applications and the feed's ads (see ad_match.py) ─────────────────────────

def record_job_open(user_id: str, job_key: str) -> None:
    """The user opened this feed job's posting (its "View posting" link): the ad they most likely applied to."""
    con = _gmail_con()
    with con:
        con.execute("INSERT INTO job_opens (user_id, job_key, opened_at) VALUES (?,?,?) "
                    "ON CONFLICT(user_id, job_key) DO UPDATE SET opened_at=excluded.opened_at",
                    (user_id, str(job_key)[:200], _now()))
    con.close()


def opened_jobs(user_id: str) -> dict[str, str]:
    """{feed job id: when the user last opened its posting}."""
    con = _gmail_con()
    rows = con.execute("SELECT job_key, opened_at FROM job_opens WHERE user_id=?", (user_id,)).fetchall()
    con.close()
    return dict(rows)


def applications_to_match(limit: int = 200) -> list[dict]:
    """Applications tracked from email with no feed ad yet that matching hasn't tried."""
    con = sqlite3.connect(_DB_PATH)
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT id, user_id, job_title, company, date_applied, created_at FROM applications "
                       "WHERE job_id LIKE 'email:%' AND coalesce(ad_link, '') = '' AND ad_checked IS NULL "
                       "ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    con.close()
    return [dict(r) for r in rows]


def mark_ad_checked(app_id: str) -> None:
    con = sqlite3.connect(_DB_PATH)
    with con:
        con.execute("UPDATE applications SET ad_checked=? WHERE id=?", (_now(), app_id))
    con.close()


def application_row(user_id: str, app_id: str) -> dict | None:
    """One of the user's applications with the columns ad matching needs."""
    con = sqlite3.connect(_DB_PATH)
    con.row_factory = sqlite3.Row
    row = con.execute("SELECT id, user_id, job_id, job_title, company, location, job_url, status, date_applied, "
                      "created_at, ad_link FROM applications WHERE id=? AND user_id=?", (app_id, user_id)).fetchone()
    con.close()
    return dict(row) if row else None


_AD_TEXT_MAX = 30_000


def kept_ad(user_id: str, job: dict) -> tuple[str, str] | None:
    """(application id, the ad's text kept with it) for the user's application for this job, found by the job's own id
    or its link. None when they don't track it."""
    ids = [i for i in dict.fromkeys(str(job.get(k) or "") for k in ("job_id", "id")) if i]
    url = job.get("url") or ""
    con = sqlite3.connect(_DB_PATH)
    row = con.execute(f"SELECT id, coalesce(ad_text, '') FROM applications WHERE user_id=? AND "
                      f"(job_id IN ({','.join('?' * len(ids))}) OR (job_url=? AND job_url != '')) "
                      "ORDER BY length(coalesce(ad_text, '')) DESC LIMIT 1", (user_id, *ids, url)).fetchone()
    con.close()
    return (row[0], row[1]) if row else None


def keep_ad(app_id: str, text: str = "") -> None:
    """Record that this application's ad was looked for, and keep its text if there was any."""
    con = sqlite3.connect(_DB_PATH)
    with con:
        con.execute("UPDATE applications SET ad_read=?, ad_text=coalesce(nullif(?, ''), ad_text) WHERE id=?",
                    (_now(), text.strip()[:_AD_TEXT_MAX], app_id))
    con.close()


def saved_ads_to_read(limit: int = 3) -> list[dict]:
    """Saved jobs whose ad hasn't been looked for since they were saved, the newest first."""
    con = sqlite3.connect(_DB_PATH)
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT id, user_id, job_id, job_title, company, job_url FROM applications WHERE status='Saved' "
                       "AND ad_read IS NULL AND (coalesce(job_url, '') != '' OR coalesce(job_id, '') != '') "
                       "ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    con.close()
    return [dict(r) for r in rows]


def link_application(user_id: str, app_id: str, job: dict, how: str) -> bool:
    """Attach a feed ad to one of the user's applications (its id, link and place), so it's treated as one made
    through Windrush: the fit check runs again. A placeholder title ("Role not stated") takes the ad's."""
    con = sqlite3.connect(_DB_PATH)
    try:
        with con:
            cur = con.execute(
                "UPDATE applications SET job_id=?, job_url=?, location=CASE WHEN coalesce(location,'')='' THEN ? "
                "ELSE location END, ad_link=?, ad_checked=?, fit_checked=NULL WHERE id=? AND user_id=?",
                (str(job.get("job_id") or job.get("id") or ""), job.get("url") or "", job.get("location") or "",
                 how, _now(), app_id, user_id))
            if cur.rowcount != 1:
                return False
        try:
            with con:
                con.execute("UPDATE applications SET job_title=? WHERE id=? AND job_title=?",
                            (job.get("title") or "", app_id, "Role not stated"))
        except sqlite3.IntegrityError:
            pass    # the user already tracks that title at this company
        return True
    finally:
        con.close()


def applications_to_fit_check(limit: int = 4) -> list[dict]:
    """Applications with a feed ad whose fit check hasn't run."""
    con = sqlite3.connect(_DB_PATH)
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT id, user_id, job_id, job_title, company, job_url FROM applications "
                       "WHERE ad_link IN ('you', 'matched') AND fit_checked IS NULL ORDER BY created_at DESC LIMIT ?",
                       (limit,)).fetchall()
    con.close()
    return [dict(r) for r in rows]


def set_fit(app_id: str, fit: dict | None) -> None:
    """Store a fit check's score, level match and gaps; None records that it couldn't run (no ad text, or a failed
    call), so it isn't tried again until the ad is changed."""
    con = sqlite3.connect(_DB_PATH)
    with con:
        if fit is None:
            con.execute("UPDATE applications SET fit_checked=? WHERE id=?", (f"failed {_now()}", app_id))
        else:
            con.execute("UPDATE applications SET fit_score=?, level_match=?, skill_gaps=?, fit_checked=? WHERE id=?",
                        (fit.get("fit_score"), fit.get("level_match") or "ok", json.dumps(fit.get("skill_gaps") or []),
                         _now(), app_id))
    con.close()


def save_career_plan(user_id: str, target: str, plan: dict) -> dict:
    """Keep a newly generated plan; the newest is the user's plan (older ones stay, with their progress)."""
    con = _gmail_con()
    with con:
        cur = con.execute("INSERT INTO career_plans (user_id, target, plan, created_at) VALUES (?,?,?,?)",
                          (user_id, str(target or "")[:300], json.dumps(plan), _now()))
    con.close()
    return latest_career_plan(user_id) or {"id": cur.lastrowid}


def latest_career_plan(user_id: str) -> dict | None:
    """The user's newest plan with the ids of the items they've ticked off: {id, target, created_at, plan, done}."""
    con = _gmail_con()
    row = con.execute("SELECT id, target, plan, created_at FROM career_plans WHERE user_id=? ORDER BY id DESC LIMIT 1",
                      (user_id,)).fetchone()
    if not row:
        con.close()
        return None
    done = [r[0] for r in con.execute("SELECT item_id FROM career_plan_progress WHERE plan_id=? ORDER BY done_at",
                                      (row[0],))]
    con.close()
    return {"id": row[0], "target": row[1], "plan": json.loads(row[2]), "created_at": row[3], "done": done}


def update_career_plan(user_id: str, plan_id: int, plan: dict) -> bool:
    """Replace the content of one of the user's plans (e.g. once its events and resources are looked up)."""
    con = _gmail_con()
    with con:
        cur = con.execute("UPDATE career_plans SET plan=? WHERE id=? AND user_id=?", (json.dumps(plan), plan_id, user_id))
    con.close()
    return cur.rowcount == 1


def mark_plan_item(user_id: str, plan_id: int, item_id: str, done: bool, valid_ids: set[str] | None = None) -> bool:
    """Tick an item of the user's plan off (or back on). False if the plan isn't theirs or has no such item."""
    con = _gmail_con()
    row = con.execute("SELECT plan FROM career_plans WHERE id=? AND user_id=?", (plan_id, user_id)).fetchone()
    if not row or (valid_ids is not None and item_id not in valid_ids):
        con.close()
        return False
    with con:
        if done:
            con.execute("INSERT OR IGNORE INTO career_plan_progress (plan_id, item_id, done_at) VALUES (?,?,?)",
                        (plan_id, item_id, _now()))
        else:
            con.execute("DELETE FROM career_plan_progress WHERE plan_id=? AND item_id=?", (plan_id, item_id))
    con.close()
    return True


def career_plan(user_id: str, plan_id: int) -> dict | None:
    con = _gmail_con()
    row = con.execute("SELECT plan FROM career_plans WHERE id=? AND user_id=?", (plan_id, user_id)).fetchone()
    con.close()
    return json.loads(row[0]) if row else None


def assessment_marks(user_id: str) -> dict[str, dict]:
    con = _gmail_con()
    rows = con.execute("SELECT key, state, marked_at FROM assessment_marks WHERE user_id=?", (user_id,)).fetchall()
    con.close()
    return {key: {"state": state, "marked_at": marked_at} for key, state, marked_at in rows}


def set_assessment_mark(user_id: str, key: str, state: str | None) -> None:
    """Record that a test is done or not being taken; None takes that back."""
    con = _gmail_con()
    with con:
        if state is None:
            con.execute("DELETE FROM assessment_marks WHERE user_id=? AND key=?", (user_id, key))
        else:
            con.execute("INSERT INTO assessment_marks (user_id, key, state, marked_at) VALUES (?,?,?,?) "
                        "ON CONFLICT(user_id, key) DO UPDATE SET state=excluded.state, marked_at=excluded.marked_at",
                        (user_id, key, state, _now()))
    con.close()


def application_emails(user_id: str) -> list[dict]:
    """Emails linked to one of the user's applications, oldest first, without those they said were wrong."""
    con = _gmail_con()
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT application_id, gmail_id, received_at, sender, kind FROM email_events WHERE user_id=? AND "
                       "application_id IS NOT NULL AND kind != 'unrelated' AND decision NOT IN ('ignored', 'dismissed', 'undone') "
                       "ORDER BY received_at", (user_id,)).fetchall()
    con.close()
    return [dict(r) for r in rows]


def applications_waiting(user_id: str, statuses: set[str]) -> list[dict]:
    """The user's applications at these statuses, each with interview_at: when it last moved to Interview, if it did."""
    con = sqlite3.connect(_DB_PATH)
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT a.id, a.company, a.job_title, a.job_url, a.status, (SELECT max(h.changed_at) FROM status_history h "
                       "WHERE h.application_id = a.id AND h.user_id = a.user_id AND h.status = 'Interview') AS interview_at "
                       f"FROM applications a WHERE a.user_id=? AND a.status IN ({','.join('?' * len(statuses))})",
                       (user_id, *sorted(statuses))).fetchall()
    con.close()
    return [dict(r) for r in rows]


def result_notes(user_id: str) -> dict[tuple[str, str], dict]:
    """What the user noted about results they're waiting for, by (application id, stage)."""
    con = _gmail_con()
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT * FROM result_notes WHERE user_id=?", (user_id,)).fetchall()
    con.close()
    return {(r["application_id"], r["stage"]): dict(r) for r in rows}


def set_result_state(user_id: str, app_id: str, stage: str, state: str | None) -> None:
    """Record that a chaser was sent, isn't wanted or can wait; None takes that back."""
    now = _now()
    con = _gmail_con()
    with con:
        con.execute("INSERT INTO result_notes (user_id, application_id, stage, state, state_at, sent_at) VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT(user_id, application_id, stage) DO UPDATE SET state=excluded.state, state_at=excluded.state_at, "
                    # Taking back "sent" takes it off the record too; anything else leaves an earlier one there
                    "sent_at=CASE WHEN excluded.state='sent' THEN excluded.sent_at WHEN excluded.state IS NULL AND state='sent' "
                    "THEN NULL ELSE sent_at END",
                    (user_id, app_id, stage, state, now, now if state == "sent" else None))
    con.close()


def set_result_dates(user_id: str, app_id: str, stage: str, happened_on: str | None, expected_on: str | None) -> None:
    con = _gmail_con()
    with con:
        con.execute("INSERT INTO result_notes (user_id, application_id, stage, happened_on, expected_on, dates_at) VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT(user_id, application_id, stage) DO UPDATE SET happened_on=excluded.happened_on, "
                    "expected_on=excluded.expected_on, dates_at=excluded.dates_at",
                    (user_id, app_id, stage, happened_on, expected_on, _now()))
    con.close()


def rejections(user_id: str) -> list[dict]:
    """{company, applied, on} for each of the user's rejected applications: the days it was applied for (or added, if
    unknown) and turned down (or applied for, if unknown)."""
    con = sqlite3.connect(_DB_PATH)
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT a.company, substr(coalesce(a.date_applied, a.created_at), 1, 10) AS applied, "
                       "substr(coalesce((SELECT max(h.changed_at) FROM status_history h WHERE h.application_id = a.id "
                       "AND h.user_id = a.user_id AND h.status = 'Rejected'), a.date_applied, a.created_at), 1, 10) AS \"on\" "
                       "FROM applications a WHERE a.user_id=? AND a.status='Rejected'", (user_id,)).fetchall()
    con.close()
    return [dict(r) for r in rows]


def reapply_dates(user_id: str) -> dict[str, dict]:
    """{employer: {date, url, saved_at}} for the dates the user saved."""
    con = _gmail_con()
    rows = con.execute("SELECT employer, date, url, saved_at FROM reapply_dates WHERE user_id=?", (user_id,)).fetchall()
    con.close()
    return {employer: {"date": day, "url": url, "saved_at": at} for employer, day, url, at in rows}


def set_reapply_date(user_id: str, employer: str, day: str | None, url: str) -> None:
    con = _gmail_con()
    with con:
        if day is None:
            con.execute("DELETE FROM reapply_dates WHERE user_id=? AND employer=?", (user_id, employer))
        else:
            con.execute("INSERT INTO reapply_dates (user_id, employer, date, url, saved_at) VALUES (?,?,?,?,?) "
                        "ON CONFLICT(user_id, employer) DO UPDATE SET date=excluded.date, url=excluded.url, saved_at=excluded.saved_at",
                        (user_id, employer, day, url, _now()))
    con.close()


def get_email_event(user_id: str, event_id: str) -> dict | None:
    con = _gmail_con()
    con.row_factory = sqlite3.Row
    row = con.execute("SELECT * FROM email_events WHERE id=? AND user_id=?", (event_id, user_id)).fetchone()
    con.close()
    return dict(row) if row else None


def update_email_event(user_id: str, event_id: str, **fields) -> bool:
    allowed = {"decision", "application_id", "proposed", "status_before"}
    if set(fields) - allowed:
        raise ValueError(f"unknown email event fields: {sorted(set(fields) - allowed)}")
    con = _gmail_con()
    with con:
        cur = con.execute(f"UPDATE email_events SET {', '.join(f'{k}=?' for k in fields)} WHERE id=? AND user_id=?",
                          [*fields.values(), event_id, user_id])
    con.close()
    return cur.rowcount == 1


def get_application(user_id: str, app_id: str) -> dict | None:
    con = sqlite3.connect(_DB_PATH)
    con.row_factory = sqlite3.Row
    row = con.execute("SELECT id, job_title, company, status, date_applied, created_at FROM applications "
                      "WHERE id=? AND user_id=?", (app_id, user_id)).fetchone()
    con.close()
    return dict(row) if row else None


# ── Profile suggestions (see enrich.py) ───────────────────────────────────────
# What the user's GitHub, website or LinkedIn export say that the persona doesn't, one row per change it
# would make. fingerprint names the change (not its wording), so a dismissed one isn't offered again when
# the source is read again. data is the suggestion as enrich.py builds it.

def _suggestion_tables(con: sqlite3.Connection) -> None:
    con.execute("""CREATE TABLE IF NOT EXISTS profile_suggestions (
        id          TEXT PRIMARY KEY,
        user_id     TEXT NOT NULL,
        source      TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        data        TEXT NOT NULL,
        status      TEXT NOT NULL DEFAULT 'pending',
        created_at  TEXT NOT NULL,
        updated_at  TEXT NOT NULL
    )""")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_profile_suggestions_fp ON profile_suggestions(user_id, fingerprint)")


# pending: waiting on the user · accepted: added to the persona · dismissed: the user said no ·
# outdated: the persona already has it now (the user added it themselves, or accepted another suggestion).
SUGGESTION_STATUSES = ("pending", "accepted", "dismissed", "outdated")


def _suggestion_con() -> sqlite3.Connection:
    con = sqlite3.connect(_DB_PATH)
    _suggestion_tables(con)
    return con


def _suggestion_row(row: sqlite3.Row) -> dict:
    return {**json.loads(row["data"]), "id": row["id"], "source": row["source"], "status": row["status"],
            "created_at": row["created_at"]}


def save_suggestions(user_id: str, source: str, suggestions: list[dict]) -> int:
    """Store what a fresh read of `source` suggests: changes not seen before are added; ones still waiting
    from an earlier read that this one no longer suggests are dropped. Returns how many were added."""
    now = _now()
    fresh = {s["fingerprint"]: s for s in suggestions}
    con = _suggestion_con()
    with con:
        seen = {fp for (fp,) in con.execute("SELECT fingerprint FROM profile_suggestions WHERE user_id=?", (user_id,))}
        stale = [fp for (fp,) in con.execute(
            "SELECT fingerprint FROM profile_suggestions WHERE user_id=? AND source=? AND status='pending'",
            (user_id, source)) if fp not in fresh]
        con.executemany("DELETE FROM profile_suggestions WHERE user_id=? AND fingerprint=?",
                        [(user_id, fp) for fp in stale])
        new = [s for fp, s in fresh.items() if fp not in seen]
        con.executemany(
            "INSERT INTO profile_suggestions (id, user_id, source, fingerprint, data, status, created_at, updated_at) "
            "VALUES (?,?,?,?,?,'pending',?,?)",
            [(uuid.uuid4().hex, user_id, source, s["fingerprint"], json.dumps(s), now, now) for s in new])
    con.close()
    return len(new)


def list_suggestions(user_id: str, status: str = "pending") -> list[dict]:
    con = _suggestion_con()
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT * FROM profile_suggestions WHERE user_id=? AND status=? ORDER BY rowid",
                       (user_id, status)).fetchall()
    con.close()
    return [_suggestion_row(r) for r in rows]


def get_suggestions(user_id: str, ids: list[str]) -> list[dict]:
    if not ids:
        return []
    con = _suggestion_con()
    con.row_factory = sqlite3.Row
    rows = con.execute(f"SELECT * FROM profile_suggestions WHERE user_id=? AND id IN ({','.join('?' * len(ids))}) "
                       "ORDER BY rowid", (user_id, *ids)).fetchall()
    con.close()
    return [_suggestion_row(r) for r in rows]


def set_suggestion_status(user_id: str, ids: list[str], status: str) -> int:
    if status not in SUGGESTION_STATUSES:
        raise ValueError(f"unknown suggestion status: {status}")
    if not ids:
        return 0
    con = _suggestion_con()
    with con:
        cur = con.execute(f"UPDATE profile_suggestions SET status=?, updated_at=? "
                          f"WHERE user_id=? AND id IN ({','.join('?' * len(ids))})", (status, _now(), user_id, *ids))
    con.close()
    return cur.rowcount
