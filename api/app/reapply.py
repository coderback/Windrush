"""When the user can apply again to an employer that turned them down.

Some employers turn away an application that comes too soon, and at least one counts it as another rejection. The date is
the user's own when they've saved one, or else worked out from what the employer's official page says. Only official
pages: what forums say about other employers conflicts.
"""
from calendar import monthrange
from datetime import date
from urllib.parse import urlparse

from . import same_job, tracker

CHECKED = "2026-12-25"      # when the pages below were last read

# Employer → (months to wait after a rejection, or None for the September after applying; what the page says; the page)
_RULES: dict[str, tuple[int | None, str, str]] = {
    "Optiver": (8, "Optiver asks for 8 months between applications for similar roles. Applying sooner counts as a new "
                   "unsuccessful application.",
                "https://optiver.com/working-at-optiver/career-hub/optiver-eu-campus-recruiting-qa/"),
    "Jane Street": (12, "Jane Street usually recommends that students wait at least a year. It calls this a guideline, and "
                        "asks experienced people to wait until their circumstances have changed.",
                    "https://www.janestreet.com/join-jane-street/interviewing/"),
    "Arcadis": (6, "Arcadis UK turns down early careers applications made within 6 months of the last one.",
                "https://careers.arcadis.com/locations/uk/early-careers/faqs/"),
    "Capgemini": (None, "Capgemini UK takes one graduate application a season. The next season usually opens in September.",
                  "https://www.capgemini.com/gb-en/careers/career-paths/graduates-and-apprenticeships/graduates/graduates-faqs/"),
    "Deloitte": (None, "Deloitte UK takes one early careers application each academic year, September to August.",
                 "https://www.deloitte.com/uk/en/careers/early-careers/early-careers-assessment.html"),
}


def _months_after(day: date, months: int) -> date:
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    return date(year, month + 1, min(day.day, monthrange(year, month + 1)[1]))


def _rule(company: str, rejected: date, applied: date) -> dict | None:
    for name, (months, says, url) in _RULES.items():
        if same_job.same_employer(name, company):
            day = _months_after(rejected, months) if months else date(applied.year + (applied.month >= 9), 9, 1)
            return {"date": day.isoformat(), "says": says, "url": url, "checked": CHECKED}
    return None


def lookup(user_id: str, today: date | None = None):
    """A function giving when they can apply again to a company: {company, rejected_on, date, from ('you', 'employer' or
    None), url, rule, early}, or None where they haven't been turned down. For many companies, one read of the database."""
    today = today or date.today()
    rejections = tracker.rejections(user_id)
    saved = tracker.reapply_dates(user_id)

    def find(company: str) -> dict | None:
        key = same_job.employer_key(company)
        there = [r for r in rejections if same_job.same_key(key, same_job.employer_key(r["company"]))]
        if not there:
            return None
        rejected = max(r["on"] for r in there)
        rule = _rule(company, date.fromisoformat(rejected), date.fromisoformat(max(r["applied"] for r in there)))
        # A date saved before the latest rejection was about the one before it
        own = next((s for k, s in saved.items() if same_job.same_key(key, k) and s["saved_at"][:10] >= rejected), None)
        day = own["date"] if own else (rule or {}).get("date")
        return {"company": company, "rejected_on": rejected, "date": day, "from": "you" if own else "employer" if rule else None,
                "url": own["url"] if own else (rule or {}).get("url") or "", "rule": rule,
                "early": bool(day and day > today.isoformat())}
    return find


def at(user_id: str, company: str, today: date | None = None) -> dict | None:
    return lookup(user_id, today)(company)


def save(user_id: str, company: str, day: str | None, url: str = "") -> dict | None:
    """Keep the user's own date for an employer; None goes back to the employer's published rule, if it has one."""
    if not at(user_id, company):
        raise LookupError(company)
    url = (url or "").strip()
    if day:
        try:
            day = date.fromisoformat(day).isoformat()
        except (TypeError, ValueError):
            raise ValueError("The date must look like 2027-01-31")
        if url and (urlparse(url).scheme not in ("http", "https") or not urlparse(url).netloc or len(url) > 500):
            raise ValueError("The link must be a web address starting with https://")
    tracker.set_reapply_date(user_id, same_job.employer_key(company), day or None, url)
    return at(user_id, company)


def warning(found: dict) -> str:
    """Why autopilot holds a job at this employer."""
    day = date.fromisoformat(found["date"])
    when = f"{day.day} {day:%B %Y}"
    why = found["rule"]["says"] if found["from"] == "employer" else "That's the date you saved."
    return f"{found['company']} turned you down before, and it's too soon to apply again until {when}. {why}"
