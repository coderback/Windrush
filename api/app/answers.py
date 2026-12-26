"""
Application questions: how Windrush answers what a job application form asks.

answer_questions() answers each question from one of these places, and says which (`source`):
  saved     - the answer bank: what the user answered or approved on an earlier form (tracker.answer_bank);
  profile   - a fact in the persona: right to work, notice period, nationality, a degree, a role's dates…;
  drafted   - a written answer (why this role, a time you…, a project) drafted for this job from the
              persona, its stories and saved written answers, and checked for claims the persona doesn't
              back. Drafts are for the user to read before anything is sent;
  needs_you - a fact that neither the bank nor the persona states. It is never guessed: the form leaves it
              blank, and once the user answers it the answer is saved for the next form.

A model reads the questions, since their wording varies endlessly, and says which known fact answers
each. Code then checks that reading before anything goes on a form: an answer must cite a fact, be one of
the form's options, keep a yes/no fact's polarity, and not carry a UK fact to another country. Contact
details, salary and equality-monitoring answers never reach the model: it sees only that the fact exists,
and the value is filled in from the persona.
"""
import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime

from . import agent, ai_rules, doc_check, standing, tracker, verify
from .models import is_present_end_date

logger = logging.getLogger("windrush.answers")

SOURCES = ("saved", "profile", "drafted", "needs_you")
UNREAD = "Windrush couldn't read this question"     # the `because` of a question the model call failed on

_MAX_QUESTIONS = 40     # one form page rarely has more; a call with more is cut, not refused
_MAX_OPTIONS = 5000     # a university list can hold thousands: Palantir's was cut at 1000, before the U's
_SHOWN_OPTIONS = 80     # more than this and the model is shown only the ones a known fact could name
_MAX_DETAILS = 800      # the start of a statement under a question says what it is about
_DRAFTS_AT_ONCE = 2         # each carries the whole profile, and the model allows only so much a minute
_DRAFT_PAUSES_S = (15, 30)  # before trying a draft again that the model turned away


# ── Questions, normalised ──────────────────────────────────────────────────────────────────────

_KEY_NOISE = re.compile(r"\((?:required|optional)\)|\*", re.I)
# A dropdown's prompt or hint, not a choice: "Select...", "Please choose", "--", "You can choose more than one".
_PLACEHOLDER = re.compile(
    r"^\W*(?:please\s+)?(?:select|choose|pick)\b|^\W*$|^\W*you\s+(?:can|may)\s+(?:select|choose|pick)\b|"
    r"^\W*(?:start typing|type to search|no options)\b", re.I)


def question_key(question: str) -> str:
    """The question as matched against saved ones: lower case, without punctuation or 'required' marks."""
    text = _KEY_NOISE.sub(" ", str(question or "").lower())
    return " ".join(re.findall(r"[a-z0-9]+", text))


def _norm(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(text or "").lower()))


def mentions(name: str, text: str) -> bool:
    """Whether `text` names `name` (a company), as whole words."""
    name = _norm(name)
    return bool(name) and re.search(rf"(?<![a-z0-9]){re.escape(name)}(?![a-z0-9])", _norm(text)) is not None


THIS_COMPANY = "this company"

# What a listing's company name ends in that people leave off: "Hiverge Ltd" is Hiverge, "Mistral AI" is Mistral.
# FormQuestions.tsx has the same two lists.
_LEGAL_ENDINGS = {"ltd", "limited", "plc", "llp", "llc", "inc", "corp", "corporation", "gmbh"}
_OTHER_ENDINGS = {"ai", "io", "group", "holdings", "technology", "technologies", "labs", "uk"}


def _company_re(company: str) -> re.Pattern | None:
    """Finds the employer's name in a text, whole or as people shorten it. A name shortened past "Ltd" can be an
    everyday word (Scale AI, Man Group), so that one only counts with its capital letter."""
    words = re.findall(r"[A-Za-z0-9]+", company or "")
    if not words:
        return None
    whole, short = [words], []
    while len(words) > 1 and words[-1].lower() in _LEGAL_ENDINGS:
        words = words[:-1]
        whole.append(words)
    while True:
        if len(words) > 1 and words[-1].lower() in _OTHER_ENDINGS:
            words = words[:-1]
        elif len(words) > 1 and words[0].lower() == "the":
            words = words[1:]
        else:
            break
        if len("".join(words)) > 2 and not words[0][0].islower():
            short.append(words)
    forms = [("(?i:%s)" if names is whole else "%s") % r"[^A-Za-z0-9]+".join(form) for names in (whole, short) for form in names]
    return re.compile(rf"(?<![A-Za-z0-9])(?:{'|'.join(forms)})(?![A-Za-z0-9])")


def names_employer(company: str, text: str) -> bool:
    """Whether `text` names the employer, in full or as people shorten its name."""
    name = _company_re(company)
    return name is not None and name.search(text or "") is not None


def without_company(question: str, company: str) -> str:
    """The question with the employer's name replaced, so an answer the user gave for every employer matches the next
    one's wording: "Do you agree to let Abound contact you?" asks what "… let Acme contact you?" does."""
    name = _company_re(company)
    return name.sub(THIS_COMPANY, question) if name else question


# What a page's own widgets leave in a label: a search box's "nothing found", and a hint run on to the question.
_WIDGET_WORDS = re.compile(r"\s*\b(?:No (?:location|results?|options?|matches) found\b.*|Loading\W*$)"
                           r"|\s*\bSVGs? (?:are )?not supported by (?:this|your) browser\.?", re.I)    # an icon's own words
_RUN_ON = re.compile(r"(?<=[a-z?:.])(?=(?:Select|Choose|Check|Tick) (?:all|one|up to)\b)")


def clean_label(text) -> str:
    text = " ".join(str(text or "").split())
    cleaned = " ".join(_RUN_ON.sub(" ", _WIDGET_WORDS.sub("", text)).split())
    return cleaned or text


def unclear(question: dict) -> bool:
    """Whether what was read off the form isn't a question at all: an option's own words ("Yes"), or nothing."""
    key = question_key(question.get("question") or "")
    return len(key) < 2 or key in {"yes", "no", "select", "other", "i agree", "agree", "true", "false"}


def _clean_questions(questions) -> list[dict]:
    out, seen = [], set()
    for raw in (questions or [])[:_MAX_QUESTIONS]:
        if isinstance(raw, str):
            raw = {"question": raw}
        if not isinstance(raw, dict):
            continue
        text = clean_label(raw.get("question"))[:500]
        key = question_key(text)
        if not key or key in seen:
            continue
        seen.add(key)
        options = [" ".join(str(o).split())[:200] for o in raw.get("options") or []
                   if not _PLACEHOLDER.search(str(o))][:_MAX_OPTIONS]
        limit = raw.get("max_length")
        question = {"question": text, "options": options,
                    "max_length": int(limit) if isinstance(limit, (int, float)) and limit > 0 else None}
        # The text the form shows with it: a bare "GDPR Statement" says what it asks only there.
        details = " ".join(str(raw.get("details") or "").split())[:_MAX_DETAILS]
        if details:
            question["details"] = details
        # A plain form field ("School") rather than a question: only the user's own answer to that very
        # field fills it, never the model.
        if raw.get("saved_only"):
            question["saved_only"] = True
        if raw.get("multi") and len(options) > 1:
            question["multi"] = True       # several of its options may be chosen
        if isinstance(raw.get("required"), bool):
            question["required"] = raw["required"]
        if raw.get("partial") or cut_short(options):
            question["partial"] = True     # its list goes on past what could be read
        out.append(question)
    return out


# ── What Windrush knows: facts from the persona and the answer bank ────────────────────────────

@dataclass(frozen=True)
class Fact:
    id: str
    label: str              # what the fact is about: "Right to work / work authorisation in the UK"
    value: str              # its answer as a form takes it: "Yes", "2 weeks", "British"
    private: bool = False   # the value never goes into a model prompt
    source: str = "profile"     # "saved" for answer-bank entries
    uk: bool = False        # only says something about the UK (right to work, sponsorship)
    yes_no: bool = False
    bank_id: str = ""
    # A line of several details (a degree with its dates and grade, every skill): an answer may take a part
    # of it, but it never goes on the form whole in place of what the question asked.
    summary: bool = False


# (section, field, label, about the UK only). Unanswered (None) ones are left out entirely, so nothing
# is ever stated that the user hasn't told us.
_YES_NO_FACTS = (
    ("core_info", "right_to_work_uk", "Right to work / work authorisation in the UK", True),
    ("core_info", "require_sponsorship", "Require visa sponsorship to work in the UK, now or in the future", True),
    ("core_info", "require_sponsorship_now", "Require visa sponsorship to work in the UK at present, today", True),
    ("core_info", "has_government_ties", "Has government ties", False),
    ("core_info", "holds_other_nationality", "Currently holds another (dual) nationality or citizenship", False),
    ("core_info", "held_other_nationality", "Previously held another nationality or citizenship", False),
    ("preferences", "relocation_willingness", "Willing to relocate", False),
    ("preferences", "can_work_in_person", "Can work in person at the employer's office, on set days each week", False),
    ("preferences", "can_start_immediately", "Can start immediately", False),
    ("preferences", "has_reliable_transportation", "Has reliable transportation", False),
    ("preferences", "needs_accommodations", "Needs adjustments or accommodations", False),
)

# (field, label, private)
_CORE_TEXT_FACTS = (
    ("first_name", "First name", False),
    ("last_name", "Last name", False),
    ("preferred_name", "Preferred name", False),
    ("email", "Email address", True),
    ("phone", "Phone number", True),
    ("address_line_1", "Street address", True),
    ("postcode", "Postcode", True),
    ("city", "Town or city where they live", False),
    ("country", "Country where they live", False),
    ("linkedin", "LinkedIn profile URL", False),
    ("github", "GitHub profile URL", False),
    ("twitter", "Twitter / X profile", False),
    ("portfolio", "Portfolio URL", False),
    ("website", "Personal website URL", False),
    ("orcid", "ORCID iD (researcher identifier)", False),
    ("visa_status", "Visa details / immigration status in full: the visa, when it ends, what it allows and any "
                    "sponsorship needed later (their own words)", False),
    ("visa_type", "Visa type (the visa's name only)", False),
    # The label's words may phrase an answer joined with the type ("Graduate visa, valid until 11/2027").
    ("visa_expiry", "Visa expiry date: when it expires, valid until (month/year)", False),
    ("nationality", "Nationality", False),
    ("security_clearance", "Security clearance held", False),
    ("dob", "Date of birth", True),
)

# An address's facts, in the order a form writes them.
_ADDRESS_PARTS = ("address_line_1", "city", "postcode", "country")

_DISABILITY = {"yes": "Yes", "no": "No", "prefer_not_to_say": "Prefer not to say"}
_DECLINE = "Prefer not to say"

# A year (19xx/20xx) in a role's end date: the role has actually ended — unless a present word is
# in it too, as when "Mid-2019-Present" splits at its first hyphen or a CV lists stints ("Nov 2012,
# Dec 2012 – Present").
_END_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_PRESENT_WORD = re.compile(r"\b(?:present|current(?:ly)?|now|ongoing|today|(?:to|till|until)\s+date)\b", re.I)

# A degree's qualification, around its subject: "BSc (Hons) Computer Science", "Bachelor of Science in Physics",
# "Economics BA", "MEng Mechanical Engineering".
_QUALIFICATION = (r"(?:[BM]\.?(?:Sc|A|Eng|Ed|Arch|Phil|Res|Math|Comp|Mus|Des)\.?|Ph\.?D\.?|D\.?Phil|LL\.?[BM]\.?|MBA|BBA|"
                  r"HN[CD]|(?:Integrated\s+)?(?:Bachelor|Master|Doctor)(?:'?s)?(?:\s+of\s+(?:Science|Arts|Engineering|"
                  r"Philosophy|Laws|Education|Music))?(?:\s+degree)?|Foundation\s+degree|Hons|Honours)")
_QUALIFICATION_AT = re.compile(rf"^\s*{_QUALIFICATION}(?![\w.])\.?\s*(?:(?:in|of)\s+)?|\s+{_QUALIFICATION}\.?\s*$", re.I)


def degree_subject(degree: str) -> str:
    """The subject a degree is in ("Computer Science" from "BSc (Hons) Computer Science"); "" when the degree
    doesn't name its qualification, so the subject can't be told from it."""
    whole = " ".join(re.sub(r"\([^)]*\)", " ", degree or "").split())
    subject = whole
    while (shorter := _QUALIFICATION_AT.sub("", subject, count=1).strip(" ,-–")) != subject:
        subject = shorter
    return subject if subject != whole else ""


def _has_ended(end_date) -> bool:
    end = str(end_date or "")
    return bool(_END_YEAR.search(end)) and not _PRESENT_WORD.search(end)


_MONTHS = {m: n for n, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                       "dec"), 1)}


def _end_month(end_date) -> tuple[int, int] | None:
    """(year, month) an end date names: "11/2025", "2025-11", "Nov 2025"; a bare year is its December. None
    without a year, or with a present word in it."""
    end = str(end_date or "")
    year = _END_YEAR.search(end)
    if not year or _PRESENT_WORD.search(end):
        return None
    numeric = re.search(r"(?<!\d)(0?[1-9]|1[0-2])\s*[/.-]\s*(?:19|20)\d{2}|(?:19|20)\d{2}\s*[/.-]\s*(0?[1-9]|1[0-2])(?!\d)",
                        end)
    named = re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b", end, re.I)
    month = int(numeric.group(1) or numeric.group(2)) if numeric else _MONTHS[named.group(1).lower()] if named else 12
    return int(year.group()), month


def _birth_date(raw: str) -> date | None:
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d %B %Y", "%d %b %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(raw.strip(), fmt).date()
        except ValueError:
            continue
    return None


def _age(born: date, today: date) -> int:
    return today.year - born.year - ((today.month, today.day) < (born.month, born.day))


def _dates(entry: dict, start: str, end: str, current: str) -> str:
    finish = "Present" if entry.get(current) else (entry.get(end) or "")
    span = " – ".join(p for p in (entry.get(start) or "", finish) if p)
    return f" ({span})" if span else ""


def profile_facts(persona: dict, today: date | None = None) -> list[Fact]:
    """Every fact the persona states that a form might ask for, as the answer a form takes."""
    core = persona.get("core_info") or {}
    prefs = persona.get("preferences") or {}
    screening = persona.get("screening") or {}
    diversity = persona.get("diversity") or {}
    sections = {"core_info": core, "preferences": prefs}
    facts: list[Fact] = []

    def add(fact_id, label, value, **kw):
        value = " ".join(str(value or "").split())
        if value:
            facts.append(Fact(fact_id, label, value, **kw))

    add("full_name", "Full name", " ".join(p for p in (core.get("first_name"), core.get("last_name")) if p))
    # Where the user's directives say they're based for applications answers a "current location" question; the
    # profile's town is then only their street address's.
    based = next(iter(verify.directed_towns(persona)), "")
    for field, label, private in _CORE_TEXT_FACTS:
        if field == "city" and based:
            label = "Town or city in their street address (for an address only)"
        add(field, label, core.get(field), private=private)
    add("based_in", "Town or city where they live and are based: their current location", based)
    for section, field, label, uk in _YES_NO_FACTS:
        value = sections[section].get(field)
        if field == "require_sponsorship_now" and core.get("require_sponsorship") is False:
            continue        # settled by never needing it
        if isinstance(value, bool):
            facts.append(Fact(field, label, "Yes" if value else "No", uk=uk, yes_no=True))
    # The details only follow a "Yes": text left over from an earlier answer says nothing.
    if core.get("holds_other_nationality") is True:
        add("other_nationalities", "Other current nationalities / citizenships", core.get("other_nationalities"))
    if core.get("held_other_nationality") is True:
        add("previous_nationalities", "Previously held nationalities / citizenships", core.get("previous_nationalities"))
    born = _birth_date(str(core.get("dob") or "")) if core.get("dob") else None
    if born:
        facts.append(Fact("over_18", "Is 18 or older", "Yes" if _age(born, today or date.today()) >= 18 else "No",
                          yes_no=True))

    if prefs.get("remote_preference"):
        add("remote_preference", "Preferred work setting (remote / hybrid / on-site)", prefs["remote_preference"])
    add("preferred_locations", "Preferred work locations",
        ", ".join(loc for loc in prefs.get("preferred_locations") or [] if loc))
    add("notice_period", "Notice period", screening.get("notice_period_canonical") or prefs.get("notice_period"))
    # Salary is the candidate's call (a figure, a range, "Negotiable"): with none in the profile it is
    # left for them rather than answered for them.
    add("salary_annual", "Salary expectations (Annual)", screening.get("salary_canonical") or prefs.get("min_salary"),
        private=True)
    add("salary_hourly", "Salary expectations (Hourly)", prefs.get("expected_hourly_rate"), private=True)

    # Declining to answer is always a true statement, so it's the fallback for equality monitoring.
    add("gender", "Gender (equality monitoring)", diversity.get("gender") or _DECLINE, private=True)
    add("ethnicity", "Ethnicity (equality monitoring)", diversity.get("ethnicity") or _DECLINE, private=True)
    add("disability", "Disability (equality monitoring)",
        _DISABILITY.get(diversity.get("disability_status") or "", _DECLINE), private=True)
    add("veteran_status", "Veteran status (equality monitoring)", diversity.get("veteran_status") or _DECLINE,
        private=True)
    add("sexual_orientation", "Sexual orientation (equality monitoring)",
        diversity.get("sexual_orientation") or _DECLINE, private=True)

    # Parsed CVs often leave is_current off and put "Present" (or nothing) in end_date, so "No" needs
    # every role to have really ended — an end date with a year in it; anything less certain is left
    # for the user (an end date we don't recognise may still mean "present").
    history = [job for job in persona.get("history") or [] if isinstance(job, dict)]
    current = [job for job in history if job.get("is_current") or is_present_end_date(job.get("end_date"))]
    if current:
        facts.append(Fact("currently_employed", "Are you currently employed", "Yes", yes_no=True))
        add("current_employer", "Current employer", current[0].get("employer"))
        add("current_title", "Current job title", current[0].get("title"))
    elif history and all(_has_ended(job.get("end_date")) for job in history):
        facts.append(Fact("currently_employed", "Are you currently employed", "No", yes_no=True))
    for i, job in enumerate(history):
        add(f"role_{i + 1}", "Work history", f"{job.get('title', '')} at {job.get('employer', '')}"
            + _dates(job, "start_date", "end_date", "is_current"), summary=True)
    # Left to the model, "already graduated" was read off a degree's end date on some runs and not on others. "Yes"
    # needs every degree to have finished: not enrolled, with an end date that has passed. "No" needs one still
    # going. Anything less certain (an end date still to come but not marked as enrolled) is left out.
    education = [e for e in persona.get("education") or [] if isinstance(e, dict)]
    ends = [_end_month(e.get("end_date")) for e in education]
    now = (today or date.today()).timetuple()[:2]
    if any(e.get("is_currently_enrolled") or is_present_end_date(e.get("end_date")) for e in education):
        facts.append(Fact("graduated", "Has already graduated (finished their studies)", "No", yes_no=True))
    elif education and all(end and end < now for end in ends):
        last = max(ends)
        facts.append(Fact("graduated", f"Has already graduated (finished their studies, last in {last[1]:02d}/{last[0]})",
                          "Yes", yes_no=True))
    for i, edu in enumerate(education):
        grade = f", {edu['grade']}" if edu.get("grade") else ""
        add(f"education_{i + 1}", "Education", f"{edu.get('degree', '')} at {edu.get('institution', '')}"
            + _dates(edu, "start_date", "end_date", "is_currently_enrolled") + grade, summary=True)
        # On its own, as a form asks for it ("Undergrad Discipline(s)", "Subject", "Major"): the education line
        # names it only inside the degree, and the model didn't always take it from there.
        add(f"education_{i + 1}_subject", f"Subject / discipline / major of their {edu.get('degree', '')} at "
            f"{edu.get('institution', '')}", degree_subject(edu.get("degree", "")))
    skills = [s for group in persona.get("skills") or [] for s in group.get("skills") or []]
    add("skills", "Skills", ", ".join(dict.fromkeys(skills)), summary=True)
    certs = [f"{c.get('name', '')} ({c.get('issuing_organization', '')})".replace(" ()", "")
             for c in persona.get("certifications") or [] if c.get("name")]
    add("certifications", "Certifications held", "; ".join(certs), summary=True)
    # How they heard about a job isn't in the persona: it's the user's to say, and the answer bank keeps it.
    return facts


def bank_facts(bank: list[dict], company: str = "") -> list[Fact]:
    """Saved fact answers this form may reuse: general ones, and those saved for this employer."""
    facts = []
    for n, entry in enumerate(e for e in bank if e.get("kind") == "fact" and _bank_applies(e, company)
                              and not ai_rules.asks_if_used(e.get("question"))):
        about = f" (for {entry['company']})" if entry.get("company") else ""
        facts.append(Fact(f"saved_{n + 1}", f"Saved answer to “{entry['question']}”{about}", entry["answer"],
                          source="saved", yes_no=_polarity(entry["answer"]) is not None
                          and len(_norm(entry["answer"]).split()) == 1, bank_id=entry["id"]))
    return facts


_HEARD = re.compile(
    r"\bhow\b.{0,25}\b(?:you|u)\b.{0,20}\b(?:hear|heard|find|found|learn(?:ed|t)?|discover(?:ed)?)\b.{0,25}\b(?:about|of|out|us|this|the|role|job)\b|"
    r"\bwhere\b.{0,15}\b(?:hear|heard)\b|\b(?:referral|application)\s+source\b", re.I)


def _bank_applies(entry: dict, company: str) -> bool:
    if entry.get("company"):
        return _norm(entry["company"]) == _norm(company)
    # Saved before these were kept per employer: which one it was about isn't known.
    return not _HEARD.search(entry.get("question") or "")


# ── Reading answers against a question ─────────────────────────────────────────────────────────

_YES = {"yes", "y", "true"}
_NO = {"no", "n", "false"}
_NONE_HELD = {"none", "none held"}


def _polarity(text: str) -> bool | None:
    """True for an answer that starts 'Yes', False for 'No', None for anything else."""
    words = _norm(text).split()
    if not words:
        return None
    return True if words[0] in _YES else False if words[0] in _NO else None


# "No" that only says what there is none of ("Visa with no work restrictions", "No restrictions") is no answer of No.
_SAYS_NO = re.compile(r"^\W*no\b\s*(?:$|[,.;:()–—-]|(?:i|we|not|never)\b)", re.I)
_AFFIRMS = {"consent", "i consent", "checked", "agree", "i agree", "agreed", "accept", "i accept", "accepted", "acknowledged",
            "i acknowledge", "confirmed", "i confirm"}


_NEGATED = re.compile(r"\b(?:not|without|never|unable|no longer|neither|nor)\b|n['’]t\b", re.I)
_DECLINE_RE = re.compile(r"prefer not|rather not|decline|don['’]?t wish|do not wish|not to (?:say|disclose|answer)", re.I)


def _in_options(answer: str, options: list[str]) -> str | None:
    """The option `answer` names, compared without case or punctuation."""
    wanted = _norm(answer)
    return next((o for o in options if _norm(o) == wanted), None) if wanted else None


def _named_options(value: str, options: list[str]) -> list[str]:
    """The options a value lists, when it lists two or more and each part is one of them word for word: "Personal
    Projects; Internship" (as Windrush saves several choices) or with commas between. [] otherwise."""
    by_norm = {_norm(o): o for o in options}
    for split in (r"[;\n]", r"[;\n]|,(?![^(]*\))"):
        parts = [_norm(p) for p in re.split(split, str(value)) if _norm(p)]
        if len(parts) >= 2 and all(p in by_norm for p in parts):
            return list(dict.fromkeys(by_norm[p] for p in parts))
    return []


def pick_answer(question: dict, value: str) -> str | None:
    """The answer `value` gives on this question's own terms: for one that takes several options, every option the
    value names, joined with "; "; otherwise the one option that states it (pick_option)."""
    options = question["options"]
    several = _named_options(value, options) if options else []
    if len(several) > 1:
        return "; ".join(several) if question.get("multi") else None
    return pick_option(value, options)


def pick_option(value: str, options: list[str]) -> str | None:
    """The one option that states `value`, or None when no option or more than one does."""
    if not options:
        return value
    v = _norm(value)
    if not v:
        return None
    # Greenhouse's city search can list one place twice, word for word: that's one option, not two to choose between.
    options = list(dict.fromkeys(options))
    normed = [(_norm(o), o) for o in options]
    exact = [o for n, o in normed if n == v]
    if exact:
        return exact[0]
    if len(_named_options(value, options)) > 1:
        return None     # it names several: taking the first would drop the rest without a word
    yes_or_no = all(_polarity(n) is not None for n, _ in normed)
    if yes_or_no and v in _NONE_HELD:
        v = "no"        # "Do you hold any clearance?" saved as "None", asked again as a yes or no
    if yes_or_no and v in _AFFIRMS:
        v = "yes"       # a box ticked on one form is a Yes on the next
    pol = _polarity(v)
    if pol is not None and len(v.split()) == 1:
        same = [o for n, o in normed if _polarity(n) is pol]
        return same[0] if len(same) == 1 else None
    if _DECLINE_RE.search(value):
        declines = [o for n, o in normed if _DECLINE_RE.search(o)]
        return declines[0] if len(declines) == 1 else None
    words = _option_words(value)
    most = max((len(_option_words(o) & words) for o in options), default=0)

    def says(n: str, o: str) -> bool:
        """Whether an option found inside the value may stand for it: a bare yes or no only when the value opens with
        it, and any other only when no option shares more of the value's words. A place of study only when it covers
        most of the name: "University of the West" isn't "University of the West of England"."""
        if n in _YES:
            return v.startswith(n + " ")
        if n in _NO:
            return bool(_SAYS_NO.match(value))
        shared = len(_option_words(o) & words)
        if shared < most:
            return False
        return not (_INSTITUTION.search(o) and shared / max(1, len(words)) < 0.75)

    for match in (lambda n, o: n.startswith(v + " ") or v.startswith(n + " ") and says(n, o),
                  lambda n, o: f" {v} " in f" {n} " or f" {n} " in f" {v} " and says(n, o)):
        found = [o for n, o in normed if n and match(n, o)]
        if len(found) == 1:
            return found[0]
        if found:
            break
    return _covering_option(value, options)


_INSTITUTION = re.compile(r"\b(?:universit\w+|college|school|institut\w+|academy|polytechnic)\b", re.I)


_OPTION_STOP = {"the", "of", "and", "a", "an", "in", "at", "for", "to", "or", "on"}


def _option_words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", str(text or "").lower())) - _OPTION_STOP


def _initials(value: str) -> dict[str, set[str]]:
    """{initials: the words they stand for} for each comma-separated part of `value` of two or more words:
    'University of the West of England' → {'uwe': {'university', 'west', 'england'}}."""
    out = {}
    for part in str(value).split(","):
        words = [w for w in re.findall(r"[a-z0-9]+", part.lower()) if w not in _OPTION_STOP]
        if len(words) >= 2:
            out["".join(w[0] for w in words)] = set(words)
    return out


def _covering_option(value: str, options: list[str]) -> str | None:
    """
    When no option states `value` outright: the one option holding every word of it, with the fewest other
    words ('Black African' → 'Black (including African American, African, …)'; 'Bristol, United Kingdom' →
    'Bristol, England, United Kingdom', not 'Little Bristol, England, …'), or the one option inside the value
    that covers most of it. "University of Bristol" sits word for word in "The University of the West of
    England, Bristol" and is a different university, so it doesn't count; initials stand for their words, so
    "Bristol, UWE" does. None when that isn't one option.
    """
    v = _option_words(value)
    if not v:
        return None
    holding = sorted((len(_option_words(o) - v), o) for o in options if v <= _option_words(o))
    if holding:
        return holding[0][1] if len(holding) == 1 or holding[0][0] < holding[1][0] else None
    initials = _initials(value)
    scored = []
    for o in options:
        words = _option_words(o)
        if len(words) < 2 or not words <= v | set(initials):
            continue
        covered = set().union(*(initials.get(w, {w}) for w in words)) & v
        if len(covered) / len(v) >= 0.75:
            scored.append((len(covered) / len(v), o))
    scored.sort()
    return scored[-1][1] if scored and (len(scored) == 1 or scored[-1][0] > scored[-2][0]) else None


_AMOUNT = re.compile(r"(\d+(?:,\d{3})*(?:\.\d+)?)\s*(k\b|thousand\b)?", re.I)
_OPEN_TOP = re.compile(r"\+|\b(?:above|over|more than|or more|plus|at least|minimum)\b", re.I)
_OPEN_BOTTOM = re.compile(r"\b(?:up to|under|below|less than|or less|max(?:imum)?)\b", re.I)


def _money_range(text: str) -> tuple[float, float] | None:
    """The amounts a salary answer or band states, as (low, high): "£30k-£35k", "£35,000+", "Up to £25,000"."""
    amounts = [float(n.replace(",", "")) * (1000 if unit else 1) for n, unit in _AMOUNT.findall(text)]
    if not amounts:
        return None
    if len(amounts) >= 2:
        return min(amounts[:2]), max(amounts[:2])
    if _OPEN_TOP.search(text):
        return amounts[0], float("inf")
    if _OPEN_BOTTOM.search(text):
        return 0.0, amounts[0]
    return amounts[0], amounts[0]


def pick_band(value: str, options: list[str]) -> str | None:
    """The one salary band that holds the whole of `value` ("£31,500" is in "£30,000-£35,000"); None when no
    band or more than one does (31,500 on a band boundary, a range that straddles two, "Negotiable")."""
    wanted = _money_range(value)
    if not wanted:
        return None
    holding = [o for o in options if (band := _money_range(o)) and band[0] <= wanted[0] and wanted[1] <= band[1]]
    return holding[0] if len(holding) == 1 else None


_UK_RE = re.compile(r"\b(?:uk|u\.k\.|united kingdom|great britain|britain|british|england|english|scotland|"
                    r"scottish|wales|welsh|northern ireland|gb)\b", re.I)
# Bare "us" counts only in capitals ("the US"): "tell us", "join us".
_US_RE = re.compile(r"\bUS\b")
_ELSEWHERE_RE = re.compile(
    r"\b(?:u\.s\.a?\.?|usa|united states|america|american|canada|canadian|ireland|irish|republic of ireland|"
    r"eu|e\.u\.|european union|eea|europe|european|schengen|australia|australian|new zealand|india|indian|"
    r"germany|german|france|french|netherlands|dutch|spain|spanish|italy|italian|switzerland|swiss|singapore|"
    r"hong kong|japan|china|uae|united arab emirates|dubai|israel|poland|sweden|denmark|norway|finland|belgium|"
    r"austria|portugal|brazil|mexico|south africa|nigeria|kenya|h-?1b|green card)\b", re.I)


# A country named only as an example ("… visa status (e.g., H-1B, etc.)") isn't the country asked about.
_EXAMPLES = re.compile(r"\((?:e\.?\s?g\b|i\.?\s?e\b|such as|for example|like)[^)]*\)", re.I)


# Job locations outside the UK that name no country: big tech cities, and US "City, ST" addresses.
_ELSEWHERE_PLACE_RE = re.compile(
    r"(?i:\b(?:new york|nyc|san francisco|bay area|seattle|boston|austin|chicago|los angeles|denver|toronto|"
    r"vancouver|montreal|berlin|munich|paris|amsterdam|dublin|madrid|barcelona|lisbon|stockholm|copenhagen|"
    r"zurich|warsaw|sydney|melbourne|bangalore|bengaluru|tokyo|tel aviv)\b)|,\s*[A-Z]{2}\b(?!\s*\w)")


def about_uk(question: str, job_location: str = "") -> bool:
    """Whether a UK fact can answer this question: it names the UK, or names no country and the job isn't
    elsewhere. A job with no location, or a remote one, is taken to be in the UK, where Windrush searches."""
    def elsewhere(text):
        return bool(_ELSEWHERE_RE.search(text) or _US_RE.search(text))
    question = _EXAMPLES.sub(" ", question)
    if _UK_RE.search(question):
        return True
    if elsewhere(question):
        return False
    location = job_location or ""
    if _UK_RE.search(location):
        return True
    return not (elsewhere(location) or _ELSEWHERE_PLACE_RE.search(location))


_STOP = {"a", "an", "the", "of", "in", "at", "and", "or", "to", "for", "with", "on", "i", "am", "have", "has",
         "my", "is", "be", "s", "it", "as"}


def _supported(answer: str, facts: list[Fact]) -> bool:
    """A free-text answer the model wrote from shown facts may only use their words, and a yes or no."""
    source = set(re.findall(r"[a-z0-9]+", " ".join(f"{f.label} {f.value}" for f in facts).lower()))
    return set(re.findall(r"[a-z0-9]+", answer.lower())) - _STOP - _YES - _NO <= source


# A question that asks for something other than a yes or no: "What year did you graduate?", "Please provide
# your ideal start date", "If yes, please give your visa type".
_ASKS_FOR_CONTENT = re.compile(
    r"^(?:if\b[^,?]*,\s*)?(?:please\s+)?(?:what|when|which|where|who|whose|why|how|provide|give|list|describe|"
    r"enter|specify|explain|tell|name|add)\b|^(?:if\b[^,?]*,\s*)?(?:please\s+)?state\b(?!\s+whether)", re.I)
# An option that says no option fits: no fact ever states one.
_NONE_FITS = re.compile(r"^\W*(?:other\b|none of the above|not listed|n/?a\W*$)", re.I)


def _parts(value: str) -> list[str]:
    """The things a summary fact names: each skill, a role's title and employer, a degree and its university."""
    return [p for p in re.split(r"[,;]|\sat\s", re.sub(r"\([^)]*\)", " ", value)) if _norm(p)]


def _runs(parts: list[str]) -> list[str]:
    """Neighbouring parts together: the institution is "The University of the West of England, Bristol". Each run
    holds a part of two words or more, so "Bristol" alone never picks an option."""
    return [", ".join(parts[i:j]) for i in range(len(parts)) for j in range(i + 1, len(parts) + 1)
            if any(len(_norm(p).split()) >= 2 for p in parts[i:j])]


# A degree's level, as a form's options name it ("Bachelor's Degree") and as a degree line does ("BSc (Hons)").
_LEVELS = (
    (re.compile(r"\bbachelor", re.I), re.compile(r"\b(?:B\.?(?:Sc|A|Eng|Ed|Arch|Mus|Des)\.?|Bachelor)\b", re.I)),
    (re.compile(r"\bmaster", re.I), re.compile(r"\b(?:M\.?(?:Sc|A|Eng|Res|Phil|Math|Comp)\.?|MBA|Master)\b", re.I)),
    (re.compile(r"\b(?:doctor|ph\.?d)", re.I), re.compile(r"\b(?:Ph\.?D|D\.?Phil|Doctor)\b", re.I)),
)


def _names_option(option: str, cited: list[Fact], options: list[str]) -> bool:
    """
    Whether the cited facts name this option. A summary fact (a degree, a role, the skills) only does when the option
    is in it word for word ("Computer Science", "2025"), one of its parts picks it from the form's options ("The
    University of the West of England" is "Bristol, UWE"), or it's the degree's level. On DV Trading the model chose
    "University of Bristol" for a degree at the University of the West of England, Bristol: every word of it is in
    the education line.
    """
    wanted = f" {_norm(option)} "
    for fact in cited:
        if not fact.summary:
            return True
        if wanted.strip() and wanted in f" {_norm(fact.value)} ":
            return True
        if any(pick_option(run, options) == option for run in _runs(_parts(fact.value))):
            return True
        if any(level.search(option) and degree.search(fact.value) for level, degree in _LEVELS):
            return True
    return False


# "… Please select 'Other (School Not Listed)' if your school is not listed."
_IF_NOT_LISTED = re.compile(r"\b(?:select|choose|pick)\b.{0,40}?\bother\b.{0,80}?\bif\b.{0,60}?\bnot\s+(?:be\s+)?listed", re.I)
_UNIVERSITY_WORDS = {"university", "college", "school", "institute", "london", "uk", "united", "kingdom"}


def _listed_university(text: str, cited: list[Fact], options: list[str]) -> str | None:
    """
    For a question that says to choose "Other" when the university isn't listed, answered by one degree: the option
    for that degree's university, else the form's own "Other (not listed)". None when that isn't clear: something on
    the list shares two of the university's telling words, or goes by its initials, without being picked by it, so
    nothing near a match is ever called unlisted.
    """
    if len(cited) != 1 or not re.fullmatch(r"education_\d+", cited[0].id) or not _IF_NOT_LISTED.search(text):
        return None
    others = [o for o in options if re.match(r"\W*other\b", o, re.I)]
    parts = _parts(cited[0].value)[1:]      # the degree itself, then the university, its town and the grade
    if len(others) != 1 or not parts:
        return None
    listed = [o for o in options if o != others[0]]
    for run in _runs(parts):
        picked = pick_option(run, listed) if listed else None
        if picked:
            return picked
    words = _option_words(" ".join(parts)) - _UNIVERSITY_WORDS
    short = {i for run in _runs(parts) for i in _initials(run)}
    for option in listed:
        mine = _option_words(option)
        if len(mine & words) >= min(2, len(words)) or mine & short:
            return None
    return others[0]


def _says_yes_or_no(answer: str, cited: list[Fact], question: str) -> bool:
    """
    Whether the cited facts can give this answer's yes or no. A yes/no fact or a saved answer can. A list of
    skills, roles or degrees says yes only to a thing it names that the question names too ("experience in
    Python?" from skills that list Python), and leaving something off a CV never says no.
    """
    polarity = _polarity(answer)
    if polarity is None:
        return True
    if any(f.yes_no or f.source == "saved" or _polarity(f.value) is polarity for f in cited):
        return True
    return polarity and any(mentions(part, question) for f in cited if f.summary for part in _parts(f.value))


def sponsorship_theirs(question: dict, facts: dict[str, Fact], cited: list[Fact] = (), job_location: str = "") -> str:
    """
    Why a yes or no about visas is the user's to give, or ''. Someone who needs no sponsorship now but will later has two
    true answers: a question that gives no time, or an answer that rests on the other time's, isn't for Windrush to settle.
    A right to work that ends isn't a yes to a lasting one either.
    """
    if not about_uk(question["question"], job_location):
        return ""
    text = f"{question['question']} {question.get('details') or ''}"
    # Small print that only offers it ("we are able to sponsor") doesn't make the question about needing it.
    asked = verify.sponsorship_when(question["question"]) or verify.asks_if_needed(text)
    when, ever, today = asked and verify.sponsorship_when(text), facts.get("require_sponsorship"), facts.get("require_sponsorship_now")
    if when and ever and ever.value == "Yes" and not (today and today.value == "Yes"):
        rests = {{"require_sponsorship": "later", "require_sponsorship_now": "now"}.get(f.id)
                 or (verify.sponsorship_when(f.label) if f.source == "saved" else "") for f in cited} - {""}
        if when == "unsaid" and "unsaid" not in rests:
            return ("It asks about sponsorship without saying when: you'll need it later, but maybe not now. Answer it once "
                    "and Windrush uses that wherever it's asked this way")
        if when != "unsaid" and (rests and when not in rests or when == "now" and not cited and today is None):
            return ("It asks whether you need sponsorship now, and your profile only says you will at some point"
                    if when == "now" else "It asks about sponsorship later as well as now")
    if facts.get("visa_expiry") and verify.asks_lasting_right(text) and not any(f.source == "saved" for f in cited):
        return "It asks for a right to work that lasts, and your visa has an end date"
    return ""


_SPOKEN = re.compile(r"\b(?:primary|first|native|main)\s+(?:spoken\s+)?language\b|\bmother\s+tongue\b|\bnative\b.{0,20}\bspeaker\b", re.I)


def resolve_fact(question: dict, reading: dict, facts: dict[str, Fact], job_location: str = "") -> tuple[str, list[Fact]] | None:
    """
    The answer to a fact question that a model's `reading` ({fact_ids, answer}) supports, with the facts
    it rests on — or None when it can't be trusted, which leaves the question for the user.
    """
    cited = [facts[i] for i in reading.get("fact_ids") or [] if isinstance(i, str) and i in facts]
    if not cited:
        return None
    text, options = question["question"], question["options"]
    if any(f.uk for f in cited) and not about_uk(text, job_location):
        return None
    if _SPOKEN.search(text) and any(f.id == "skills" for f in cited) and all(f.source != "saved" for f in cited):
        return None     # a skills list that names English doesn't say it's their first language
    said = str(reading.get("answer") or "").strip()
    first = cited[0]

    if not options and len(cited) > 1 and {f.id for f in cited} <= set(_ADDRESS_PARTS) and \
            any(f.private for f in cited):
        # "Address" read as the street, town and postcode together: put together here, as the model never saw them.
        by_id = {f.id: f.value for f in cited}
        return ", ".join(by_id[part] for part in _ADDRESS_PARTS if part in by_id), cited

    if len(cited) == 1 and first.private:
        # The model never saw the value, so it can only have said which fact applies. A salary goes in the band
        # that holds it.
        if first.id.startswith("salary_") and any(_money_range(o) for o in options):
            answer = pick_band(first.value, options)
        else:
            answer = pick_option(first.value, options)
        return (answer, cited) if answer else None

    if options and question.get("multi") and len(several := _named_options(said, options)) > 1:
        # Several choices: each must stand on the facts by itself.
        if not all(_polarity(o) is None and not _NONE_FITS.search(o) and _names_option(o, cited, options)
                   for o in several):
            return None
        return "; ".join(several), cited

    if options:
        university = _listed_university(text, cited, options)
        if university:
            return university, cited
        answer = _in_options(said, options)
        if answer is None and said and _polarity(said) is None and _supported(said, cited):
            # What the facts say, in other words than the form's: "The University of the West of England" is
            # "Bristol, UWE".
            answer = pick_option(said, options)
        if answer is None and len(cited) == 1:
            answer = pick_option(first.value, options)
        # "Other" says no option states the fact; a saved answer may still have chosen it.
        if answer is None or (_NONE_FITS.search(answer) and not any(f.source == "saved" for f in cited)):
            return None
        if _polarity(answer) is None and not _names_option(answer, cited, options):
            return None
    elif said:
        answer = said
        if not _supported(said, cited):
            # Only the yes or no is backed, or else the fact's own value, when that is the whole answer.
            if _polarity(said) is not None:
                answer = "Yes" if _polarity(said) else "No"
            elif len(cited) == 1 and not first.summary:
                answer = first.value
            else:
                return None
    else:
        if len(cited) != 1 or first.summary:
            return None
        answer = first.value

    # A yes or no doesn't answer "Please provide your ideal start date".
    if not options and _polarity(answer) is not None and _ASKS_FOR_CONTENT.search(text):
        return None
    if not _says_yes_or_no(answer, cited, text):
        return None

    # A yes/no fact keeps its polarity unless the question turns it round ("…without sponsorship?").
    if len(cited) == 1 and first.yes_no and not _NEGATED.search(text):
        if _polarity(answer) is not None and _polarity(answer) != _polarity(first.value):
            return None
    says = _polarity(answer)
    if says is not None and sponsorship_theirs(question, facts, cited, job_location) and not (says is False and verify.asks_lasting_right(text)):
        return None
    return answer, cited


# ── The model's reading of the questions ───────────────────────────────────────────────────────

_READ_SYSTEM = (
    "You read the questions on a job application form for one candidate and match each to the facts Windrush "
    "holds about them. You never answer from general knowledge, from what is typical, or by guessing; only by "
    "a plain reading of the facts.\n"
    "For each question decide its kind:\n"
    "- \"written\": it asks the candidate to write in their own words: why they want the role or to join the "
    "company, their interest, experience, skills or achievements, a time they did something, a project, "
    "strengths, goals, or anything else they'd like to add.\n"
    "- \"fact\": anything else: eligibility, right to work, visas, status, availability, notice, salary, "
    "preferences, contact details, education, work history, how they heard about the job (and its details), a "
    "number, a choice between options about them, equality monitoring, consent or a declaration.\n"
    "For a \"fact\" give fact_ids, the ids of the facts that state the answer, and answer, the answer they give "
    "in the form's terms: when options are listed, exactly one option copied word for word. If no fact states "
    "it, fact_ids is [] and answer is \"\". A question may come with what the form says with it (a statement or "
    "a hint): read the question as that text explains it. Rules:\n"
    "- A fact about one country never answers a question about another. The job's location is given for "
    "questions about 'this country' or 'the country where this role is based'.\n"
    "- A fact marked (private) has its value hidden: cite its id when it is the fact asked for, and leave "
    "answer \"\"; Windrush fills in the value.\n"
    "- Don't compute or estimate: years of experience, counts, grades or dates are answered only by a fact "
    "that states them. The one exception: a salary question whose options are bands or ranges is answered by "
    "the salary expectations fact; cite it and Windrush picks the band that holds the figure.\n"
    "- Read the question's direction: 'Will you require sponsorship?' and 'Can you work without "
    "sponsorship?' take opposite answers from the same fact.\n"
    "- Needing sponsorship now and needing it now or in the future are two facts: cite the one whose time the question "
    "asks about ('currently' is now; 'will you' and 'in the future' are the other).\n"
    "- Answer just what is asked, taken from the fact: the year from a degree's dates, not the whole degree "
    "line; 'Immediately' for a start date when the candidate can start immediately, never 'Yes'.\n"
    "- When the question asks for more than the facts state (a visa's type and its expiry date, when only the "
    "type is known), or only applies in a case the facts don't show ('If you hold a US visa…'), "
    "fact_ids is [].\n"
    "- Never choose 'Other' or 'None of the above': no fact states one. When a question about their university says to "
    "choose Other if it isn't listed, cite the education fact, with the university's name as the answer: Windrush "
    "checks the list.\n"
    "- A wider fact answers a narrower question inside it: someone who holds no security clearance holds no active "
    "UK clearance; someone who can work in person at the employer's office can come in on the days an office-days "
    "question names. Never the other way round: a fact about one case says nothing about every case.\n"
    "- A question marked (choose all that apply) takes every option the facts state: give them joined with '; '.\n"
    "- A long list of options may be cut to those a fact could name; answer with the fact's own words when none of "
    "those shown fits.\n"
    "- A declaration or consent (a privacy notice, that the information is accurate, background or reference "
    "checks, criminal convictions, conflicts of interest) is answered only by a saved answer to it, or to the "
    "same consent in other words: a saved consent to their personal data being processed for recruitment "
    "answers a privacy or GDPR statement about processing their application data for recruitment. A saved "
    "acknowledgement of one named document (a company's disclosure or policy) answers only that document.\n"
    'Return ONLY JSON: {"answers": [{"n": int, "kind": "fact" | "written", "fact_ids": [str], "answer": str}]} '
    "with one entry per question."
)


def _fact_lines(facts: list[Fact]) -> str:
    return "\n".join(f"- {f.id}: {f.label} (private)" if f.private else f"- {f.id}: {f.label}: {f.value}"
                     for f in facts)


def _shown_options(options: list[str], facts: list[Fact]) -> list[str]:
    """A long list's options the model needs to see: those sharing a word, a number or initials with a fact it can
    see, and the yes / no / other / decline ones. The answer is still checked against the whole list."""
    if len(options) <= _SHOWN_OPTIONS:
        return options
    known: set[str] = set()
    for fact in facts:
        if not fact.private:
            known |= _option_words(fact.value) | set(_initials(fact.value))
    known -= _UNIVERSITY_WORDS - {"united", "kingdom", "uk"}
    scored = []
    for i, option in enumerate(options):
        words = _option_words(option)
        overlap = len(words & known) / len(words) if words else 0
        if _polarity(option) is not None or _NONE_FITS.search(option) or _DECLINE_RE.search(option):
            overlap = 2
        if overlap:
            scored.append((-overlap, i, option))
    keep = {i for _, i, _ in sorted(scored)[:_SHOWN_OPTIONS]}
    return [o for i, o in enumerate(options) if i in keep] or options[:20]


def _question_lines(questions: list[dict], facts: list[Fact] = ()) -> str:
    lines = []
    for n, q in enumerate(questions, 1):
        line = f"{n}. {q['question']}"
        if q.get("details"):
            line += "\n   the form says with it: " + q["details"]
        if q["options"]:
            shown = _shown_options(q["options"], list(facts))
            more = len(q["options"]) - len(shown)
            line += ("\n   options" + (" (choose all that apply)" if q.get("multi") else "") + ": " + " | ".join(shown)
                     + (f" (and {more} more, not shown)" if more else ""))
        lines.append(line)
    return "\n".join(lines)


async def _read(questions: list[dict], facts: list[Fact], job: dict) -> dict[int, dict]:
    """The model's reading of each question, by its 1-based position; {} if the call failed."""
    data = await agent._llm_json(
        system=_READ_SYSTEM,
        user=(f"JOB: {job.get('title', '')} at {job.get('company', '')}, located in: "
              f"{job.get('location') or 'not stated'}\n\nFACTS:\n{_fact_lines(facts)}\n\n"
              f"QUESTIONS:\n{_question_lines(questions, facts)}"),
        max_tokens=4000, label="read_questions")
    readings = {}
    for item in (data or {}).get("answers") or []:
        if isinstance(item, dict) and isinstance(item.get("n"), int) and item.get("kind") in ("fact", "written"):
            ids = item.get("fact_ids")
            readings[item["n"]] = {"kind": item["kind"], "fact_ids": ids if isinstance(ids, list) else [],
                                   "answer": str(item.get("answer") or "")}
    return readings


# ── Written answers ────────────────────────────────────────────────────────────────────────────

_SAME_START = 60        # characters of a question that have to agree for one read longer to be the same question

_WORD_LIMIT = re.compile(r"(\d{2,4})\s*(?:-\s*\d{2,4}\s*)?words?\b", re.I)
_CHAR_LIMIT = re.compile(r"(\d{2,5})\s*(?:characters|chars)\b", re.I)


def in_full(question: dict) -> str:
    """Everything the form says about a question: "Tell us about yourself" may ask why you want the job beside it."""
    details = (question.get("details") or "").strip()
    return question["question"] if _label_alone(question) else f"{question['question']} {details}".strip()


def _label_alone(question: dict) -> str:
    """The question alone, as a key, when the form ran the text beside it on to it ("Tell us about yourself Tell us why
    you want to join"); else ""."""
    key, beside = question_key(question["question"]), question_key(question.get("details") or "")
    return key.removesuffix(beside).strip() if beside and key.endswith(f" {beside}") else ""


_BRIEF = re.compile(r"\b(?:brief(?:ly)?|in\s+short|short\s+(?:answer|summary|description))\b", re.I)


def _limits(question: dict) -> tuple[int | None, int | None]:
    """(max words, max characters) the question or its text box sets. A box limit equal to the question's word
    limit is that word limit read as characters (the fill agent did so in a live run), so it's ignored."""
    asked = in_full(question)
    words, chars = (next((m for m in limit.finditer(asked) if not standing.AT_LEAST.search(asked[:m.start()])), None)
                    for limit in (_WORD_LIMIT, _CHAR_LIMIT))
    max_words = int(words.group(1)) if words else None
    box = question.get("max_length")
    if box is not None and box == max_words:
        box = None
    max_chars = min(filter(None, [int(chars.group(1)) if chars else None, box]), default=None)
    return max_words, max_chars


def _length_rule(max_words: int | None, max_chars: int | None, max_sentences: int | None = None, brief: bool = False) -> str:
    if max_sentences:
        limit = f", and {max_words} words" if max_words else f", and {max_chars} characters" if max_chars else ""
        return f"at most {max_sentences} sentence{'s' if max_sentences > 1 else ''}, each under 30 words{limit}"
    if max_chars:
        return f"at most {max_chars} characters including spaces (aim for about {int(max_chars * 0.85)})"
    if max_words:
        return f"at most {max_words} words (aim for about {max(20, int(max_words * 0.85))})"
    return "50-90 words" if brief else "80-150 words"


def _fit(text: str, max_words: int | None, max_chars: int | None, max_sentences: int | None = None) -> str:
    """Cut an answer that runs over its limit at the last whole sentence that fits."""
    if max_sentences:
        text = " ".join(standing.sentences(text)[:max_sentences])
    def fits(t):
        return (not max_chars or len(t) <= max_chars) and (not max_words or len(t.split()) <= max_words)
    if fits(text):
        return text
    sentences = re.split(r"(?<=[.!?])\s+", text)
    while len(sentences) > 1 and not fits(" ".join(sentences)):
        sentences.pop()
    kept = " ".join(sentences)
    if not fits(kept):
        kept = kept[:max_chars] if max_chars else " ".join(kept.split()[:max_words])
    return kept.strip()


def _similar(question: str, entries: list[dict], limit: int = 3) -> list[dict]:
    want = set(question_key(question).split()) - _STOP
    scored = []
    for e in entries:
        have = set(question_key(e["question"]).split()) - _STOP
        overlap = len(want & have) / max(1, len(want | have))
        if overlap >= 0.2:
            scored.append((overlap, e))
    return [e for _, e in sorted(scored, key=lambda s: -s[0])[:limit]]


_PLAN_SYSTEM = (
    "You plan one candidate's written answers to one job application form before anyone writes them. The same reader sees "
    "every answer on the form, and the cover letter. For each question to write, give:\n"
    "- asks: each thing the question, and the text the form shows with it, asks for, as short phrases in the form's order.\n"
    "- evidence: the ONE project, job or story in the candidate data that answers this question best, by its name there, "
    "or \"\" when the question needs none.\n"
    "- angle: in a few words, the part of that evidence this answer tells.\n"
    "- ask_candidate: true only when the question asks for something about the person that only they know and neither the "
    "candidate data nor a saved answer says: an interest or knowledge outside their work, a personal taste or opinion, what "
    "they value in life, which tools they use themselves and how they go about their day. A work project is no answer to a "
    "question about something outside work or unrelated to technology, and a product they built is no answer to which tools "
    "they work with. How they use AI or other tools to write software, or in their day, is asked of them too unless the data "
    "says which tools they work with: a project about AI models isn't that. What changed in their life or work that has them "
    "looking for a job now is theirs to say too, unless the data states it: what they've built is no reason for looking. "
    "('Why us, and why now?' is about the employer and the job, so it's written.) False for questions about their work, skills, experience, strengths or goals, their view on a technical "
    "subject, or why they want this job or employer: those are written from the data and the advert.\n"
    "- missing: when ask_candidate is true, one short sentence to the candidate saying what to tell to answer the question as "
    "it is put, starting 'Say', and naming none of their projects; otherwise \"\".\n"
    "SPREAD: give each question a different piece of evidence. Settle the question that fewest things fit first. Use a piece "
    "twice only when nothing else in the data honestly fits, and then tell a different part of it. Two exceptions. A question "
    "that follows on from the one before ('How did you know it worked?') stays with the same evidence and the same part of it, "
    "so choose for the first a part that answers both. A question about why they want this job gets the evidence closest to "
    "the job's main work, even when another answer or the cover letter tells it: name it there in a sentence, not as a story. Don't choose what an answer already on the form tells. Of two "
    "that fit alike, take the one the cover letter doesn't tell. A well-fitting piece used twice beats one that doesn't "
    "answer the question.\n"
    'Return ONLY JSON: {"plan": [{"n": int, "asks": [str], "evidence": str, "angle": str, "ask_candidate": bool, '
    '"missing": str}]} with one entry per question to write.'
)


def _known_evidence(name, known: str) -> str:
    """A plan's evidence, if the candidate's data names it: the plan doesn't get to bring in anything new."""
    name = " ".join(str(name or "").split())[:160]
    for part in (name, re.split(r"[:(·–—]", name)[0]):
        if len(_norm(part)) > 2 and _norm(part) in known:
            return name
    return ""


async def plan_answers(questions: list[dict], persona: dict, job: dict, cover_letter: str = "",
                       settled: list[dict] = (), saved: list[dict] = ()) -> dict[int, dict]:
    """What each written question asks for and which piece of the candidate's work answers it, by position: {asks, evidence,
    angle, missing}, planned together so that a form's answers don't all tell one story. `missing` is what only the
    candidate can say. {} when it couldn't be planned: each is then written on its own, as before."""
    user = (f"JOB: {job.get('title', '')} at {job.get('company', '')}\nADVERT: {agent._ad_text(job)}\n\n"
            + ("ALREADY ON THIS FORM:\n" + "\n".join(f"- {r['question'][:200]}: {r['answer'][:600]}" for r in settled) + "\n\n"
               if settled else "")
            + ("SAVED ANSWERS TO SIMILAR QUESTIONS:\n" + "\n".join(f"- {e['question'][:200]}: {e['answer'][:400]}" for e in saved)
               + "\n\n" if saved else "")
            + (f"COVER LETTER:\n{cover_letter[:3000]}\n\n" if cover_letter.strip() else "")
            + "QUESTIONS TO WRITE:\n" + "\n".join(
                f"{n}. {q['question']}" + (f"\n   the form says with it: {q['details']}" if q.get("details") else "")
                for n, q in enumerate(questions, 1))
            + f"\n\nCANDIDATE DATA (JSON): {json.dumps(agent._llm_persona(persona), ensure_ascii=False)}")
    try:
        data = await agent._llm_json(system=_PLAN_SYSTEM, user=user, max_tokens=3000, label="plan_answers")
    except Exception as exc:
        logger.warning("planning a form's answers failed: %s", exc)
        return {}
    items = data.get("plan") if isinstance(data, dict) else None
    known, plan = _norm(doc_check.persona_text(persona)), {}
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("n"), int) or not 1 <= item["n"] <= len(questions):
            continue
        asks = item.get("asks")
        plan[item["n"] - 1] = {
            "asks": [" ".join(str(a).split())[:200] for a in asks if str(a).strip()][:8] if isinstance(asks, list) else [],
            "evidence": _known_evidence(item.get("evidence"), known),
            "angle": " ".join(str(item.get("angle") or "").split())[:200],
            "missing": (" ".join(str(item.get("missing") or "").split())[:240] or "Say this in your own words")
            if item.get("ask_candidate") is True else "",
        }
    return plan


_WRITE_SYSTEM = (
    "You write one candidate's answer to one question on a job application form, as the candidate would write it. Use ONLY "
    "facts in the candidate data, their saved answers and their cover letter: never invent a number, technology, employer, "
    "project, result or experience, and never claim more than the data says.\n"
    "WHAT TO SAY: answer the question in the first sentence, then every other part that the question, and the text the form "
    "shows with it, asks for. Leave out a part the data can't answer. Tell one story properly rather than listing several: "
    "the one THE PLAN names, when there is a plan. For a behavioural question ('a time when…') that is what was going on, "
    "what they did and what came of it. For why this role or company, say which part of this team's work they'd like to "
    "do and what they've done that is like it, so that no other company's name could replace this one. Don't retell what is "
    "ELSEWHERE ON THIS FORM or what the cover letter tells: the same reader has both. A saved answer to the same question "
    "keeps its substance, adapted to this job. Say only what is asked: never raise visas, sponsorship, pay, notice, start "
    "dates or what the candidate hasn't done unless it asks.\n"
    "{voice}In a form answer, 'I'd like to' is right for what they want when the question asks for it.\n"
    "NUMBERS: at most two figures, only those a reader outside the project would understand, unless the question asks for "
    "results or scale.\n"
    "LENGTH: {length}. No greeting, sign-off, headings or bullet points. Don't use these words: {banned}. "
    'Return ONLY JSON: {{"answer": str}}'
)


async def _write(question: dict, persona: dict, job: dict, cover_letter: str, saved: list[dict],
                 fix: str = "", draft: str = "", plan: dict | None = None, elsewhere: list[str] = ()) -> str:
    max_words, max_chars = _limits(question)
    asked = in_full(question)
    planned = ""
    if plan:
        planned = "THE PLAN:\n" + ("- cover: " + "; ".join(plan["asks"]) + "\n" if plan["asks"] else "") + (
            f"- tell: {plan['evidence']}" + (f" ({plan['angle']})" if plan["angle"] else "") + "\n" if plan["evidence"] else "")
    user = (f"QUESTION: {question['question']}\n"
            + (f"THE FORM SAYS WITH IT: {question['details']}\n" if question.get("details") else "") + "\n"
            + (planned + "\n" if planned else "")
            + ("ELSEWHERE ON THIS FORM:\n" + "\n".join(f"- {e}" for e in elsewhere) + "\n\n" if elsewhere else "")
            + f"JOB: {job.get('title', '')} at {job.get('company', '')}\n"
            f"ADVERT: {agent._ad_text(job)}\n\n"
            + ("SAVED ANSWERS TO SIMILAR QUESTIONS:\n"
               + "\n".join(f"- {e['question']}: {e['answer']}" for e in saved) + "\n\n" if saved else "")
            + (f"COVER LETTER FOR THIS JOB:\n{cover_letter[:3000]}\n\n" if cover_letter.strip() else "")
            + f"CANDIDATE DATA (JSON): {json.dumps(agent._llm_persona(persona), ensure_ascii=False)}")
    if fix:
        user = f"YOUR DRAFT:\n{draft}\n\nFIX ONLY THESE ISSUES, keeping everything else:\n{fix}\n\n" + user
    data = await agent._llm_json(
        system=_WRITE_SYSTEM.format(
            length=_length_rule(max_words, max_chars, standing.sentence_limit(asked), bool(_BRIEF.search(asked))),
            voice=agent.VOICE, banned=", ".join(doc_check.BANNED_WORDS)),
        user=user, max_tokens=2000, label="revise_answer" if fix else "write_answer")
    answer = (data or {}).get("answer")
    return " ".join(answer.split()) if isinstance(answer, str) else ""


# "The hardest part" is the answer to a form that asks for it, "I haven't" to one that asks whether they have, and
# figures to one that asks for results.
_ASKS_HARD = re.compile(r"\b(?:hard|tough|trick|difficult|challeng|complex)\w*", re.I)
_ASKS_WHETHER = re.compile(r"\b(?:have|are) you\b|\bdo you (?:have|know|use)\b|\b(?:experience|knowledge|familiar\w*|comfort\w*|weakness\w*)\b", re.I)
_ASKS_FIGURES = re.compile(r"\b(?:numbers?|figures?|metrics?|scale|results?|measur\w*|quantif\w*|how (?:many|much|big)|"
                           r"success\w*|it worked|impact\w*)\b", re.I)
_MOST_FIGURES = 4           # two, or two before-and-afters


def _findings(answer: str, persona: dict, job: dict, extra_source: str, question: dict) -> list[dict]:
    doc = {"paragraphs": [answer]}
    asked = in_full(question)
    found = [] if standing.fits_as_asked(asked, answer) else [
        {"kind": "as_asked", "field": "answer", "label": "As asked", "value": "length",
         "message": "it isn't the length the question asks for, or leaves out the link it asks for"}]
    figures = {value for _, value in doc_check.numbers_in(answer)}
    if len(figures) > _MOST_FIGURES and not _ASKS_FIGURES.search(asked):
        found.append({"kind": "figures", "field": "answer", "label": "Numbers", "value": "figures",
                      "message": f"{len(figures)} figures is a lot for one answer"})
    if not _ASKS_WHETHER.search(asked):
        found += doc_check.check_gap_talk(doc)
    found += [f for f in doc_check.check_stock(doc) if not (_ASKS_HARD.search(asked) and _ASKS_HARD.search(f["value"]))]
    return (doc_check.check_facts("cover_letter", doc, persona, job, extra_source)
            + doc_check.check_style("cover_letter", doc) + verify.unasked(asked, answer) + found)


async def draft_answer(question: dict, persona: dict, job: dict, cover_letter: str = "",
                       saved: list[dict] | None = None, plan: dict | None = None,
                       elsewhere: list[str] = ()) -> tuple[str, list[str]]:
    """A written answer for this job, and what the document check still flags in it. One revision runs
    when the check flags something, and is kept only if it clears findings without adding any."""
    saved = saved or []
    extra = "\n".join([cover_letter] + [e["answer"] for e in saved])
    answer = await _write(question, persona, job, cover_letter, saved, plan=plan, elsewhere=elsewhere)
    if not answer:
        return "", []
    found = _findings(answer, persona, job, extra, question)
    if found:
        revised = await _write(question, persona, job, cover_letter, saved, fix=agent._issue_lines(found), draft=answer,
                               plan=plan, elsewhere=elsewhere)
        if revised:
            after = _findings(revised, persona, job, extra, question)
            if agent._better(found, after):
                answer, found = revised, after
    asked = in_full(question)
    answer = _fit(answer, *_limits(question), standing.sentence_limit(asked))
    found = _findings(answer, persona, job, extra, question)
    claims = await verify.unbacked_claims(asked, answer, persona, job, cover_letter)
    return answer, [f"{f['label']}: {f['message']}" for f in found] + claims


# ── Answering a form's questions ───────────────────────────────────────────────────────────────

def _result(question: dict, kind: str, source: str, answer: str = "", because: str = "",
            bank_id: str = "", flags: list[str] | None = None) -> dict:
    result = {"question": question["question"], "options": question["options"], "kind": kind, "source": source,
              "answer": answer if source != "needs_you" else "", "because": because, "bank_id": bank_id,
              "flags": flags or []}
    return {**result, **{k: question[k] for k in ("multi", "required", "details", "partial") if question.get(k) is not None}}


# A written answer about the job itself ("this role", "the position") says nothing of another job at the same employer.
_ABOUT_THE_JOB = re.compile(r"\b(?:this|the)\s+(?:[\w-]+\s+){0,3}(?:role|job|position|vacancy|internship)\b", re.I)


def _of_another_job(entry: dict, job_id: str) -> bool:
    """Whether a saved answer was approved for another job, and is about that job."""
    return bool(entry.get("job_id") and entry["job_id"] != job_id and entry.get("kind") == "written"
                and _ABOUT_THE_JOB.search(f"{entry.get('question')}\n{entry.get('answer')}"))


def _saved_match(question: dict, bank: list[dict], company: str, job_id: str = "") -> dict | None:
    """The saved answer to this very question: the one approved for this job, else for this employer, else any."""
    worded = [question, {**question, **{k: without_company(question.get(k) or "", company) for k in ("question", "details")}}]
    asked = {question_key(q["question"]) for q in worded}
    # The same form can be read with the text beside a question run on to it one time and not the next.
    keys = asked | {_label_alone(q) or question_key(in_full(q)) for q in worded}

    def same(entry: dict) -> bool:
        key = entry.get("question_key") or ""
        return key in keys or bool(job_id and entry.get("job_id") == job_id and len(key) >= _SAME_START
                                   and any(k.startswith(key) or key.startswith(k) for k in keys if len(k) >= _SAME_START))
    matches = [e for e in bank if _bank_applies(e, company) and not _of_another_job(e, job_id) and same(e)]
    return max(matches, key=lambda e: (bool(job_id) and e.get("job_id") == job_id, bool(e.get("company")),
                                       e.get("question_key") in asked), default=None)


def _because(facts: list[Fact]) -> str:
    def one(f):
        if f.source == "saved":
            return f.label
        return f"Your profile: {f.label}" + ("" if f.private else f" = {f.value}")
    return "; ".join(one(f) for f in facts)


def history_facts(user_id: str, company: str) -> list[Fact]:
    """What the application tracker shows about this employer: that they've applied, or interviewed, there before. Only
    ever a yes: an application made outside Windrush isn't in the tracker, so nothing there never says no."""
    wanted = _norm(company)
    before = [a for a in tracker.list_applications(user_id)
              if wanted and _norm(a.get("company")) == wanted and a.get("status") not in tracker._BEFORE_APPLYING
              and a.get("status") != "Discarded"]
    facts = []
    if before:
        last = max(str(a.get("date_applied") or a.get("created_at") or "") for a in before)[:7]
        when = f", last in {last[5:]}/{last[:4]}" if re.fullmatch(r"\d{4}-\d{2}", last) else ""
        facts.append(Fact("applied_before", f"Has applied to {company} before{when}", "Yes", yes_no=True))
    if any(a.get("status") in ("Interview", "Offer") for a in before):
        facts.append(Fact("interviewed_before", f"Has interviewed with {company} before", "Yes", yes_no=True))
    return facts


def cut_short(options: list[str]) -> bool:
    """Whether a list reads as the first page of a longer one: alphabetical, a round number of them, and stopping well
    before Z ("Aalborg University" … "Atlanta College of Arts")."""
    real = [o for o in options if not re.match(r"\W*(?:other|not listed|none|n/?a|did not|click here|select)\b", o, re.I)]
    if len(real) < 25 or not (len(options) % 50 == 0 or len(real) % 50 == 0):
        return False
    firsts = [o[:1].lower() for o in real]
    in_order = sum(a <= b for a, b in zip(firsts, firsts[1:])) / (len(firsts) - 1)
    return in_order > 0.95 and firsts[-1].isalpha() and firsts[-1] < "s"


def _left_blank(question: dict, kind: str, because: str) -> dict:
    """A question that needs no answer: not filled in, and not waiting for the user."""
    return {**_result(question, kind, "needs_you", because=because), "leave_blank": True}


# A follow-up a form shows whatever was answered just before it: "If yes, ..." after a No, "If other, ..." when Other
# wasn't chosen, "If applicable, ...". Left blank, it isn't something the user still has to answer; a form that
# requires it anyway lists it among the required fields still empty, which holds the form on its own.
_YOU_SAID = r"you(?:\s+have|['’]ve)?\s+(?:selected|chose|chosen|answered|ticked|said)\s+['\"“‘]?"
_AFTER_IF_YES = re.compile(rf"^\W*if\s+(?:so|(?:{_YOU_SAID})?yes)\b", re.I)
_AFTER_IF_OTHER = re.compile(rf"^\W*if\s+(?:{_YOU_SAID})?other\b", re.I)
_AFTER_IF_APPLICABLE = re.compile(r"^\W*if\s+applicable\b", re.I)
_AFTER_IF_NOT_LISTED = re.compile(r"^\W*if\b[^,?.]{0,80}\b(?:not|isn['’]?t)\s+listed\b", re.I)
_IF_DIFFERENT = re.compile(r"^\W*if\s+different\b|\(\s*if\s+(?:it\s+is\s+|it['’]s\s+)?different\b[^)]*\)\W*$", re.I)
_CHOSE_OTHER = re.compile(r"^\W*(?:other\b|.{0,40}\bnot\s+listed\b|none\s+of\b)", re.I)


def follow_up_applies(questions: list[dict], i: int) -> bool:
    """Whether question i, left blank, still needs the user: False for a follow-up whose condition the question
    asked just before it rules out. Unsure counts as applying."""
    text = questions[i].get("question") or ""
    if _AFTER_IF_APPLICABLE.match(text):
        return False
    before = (questions[i - 1].get("answer") or "").strip() if i > 0 else None
    if _AFTER_IF_YES.match(text):
        return before is None or _polarity(before) is not False
    if _AFTER_IF_OTHER.match(text) or _AFTER_IF_NOT_LISTED.match(text):
        return before is None or bool(_CHOSE_OTHER.match(before))
    return True


def ruled_out(questions: list[dict], i: int) -> bool:
    """Whether question i is a follow-up the form doesn't require and the answer before it rules out: there is nothing
    to say, and what's drafted or saved for it mustn't go out."""
    return questions[i].get("required") is not True and not follow_up_applies(questions, i)


def spare(questions: list[dict], i: int) -> bool:
    """Whether question i is one the form doesn't require, asked only in a case nothing says is theirs, with nothing to
    put in it: "Legal Name (if different than above)", or "If you selected Other" after a plain field, which isn't
    among the questions. One with an answer, or an answer that wasn't trusted, isn't."""
    q = questions[i]
    if q.get("required") is not False or q.get("answer") or q.get("suggestion"):
        return False
    text = q.get("question") or ""
    return bool(_IF_DIFFERENT.search(text) or i == 0 and (_AFTER_IF_OTHER.match(text) or _AFTER_IF_NOT_LISTED.match(text)))


def left_out(question: dict, before: dict | None = None) -> dict:
    said = f"you answered “{before['answer'][:60]}” to “{before['question'][:80]}”" if before and before.get("answer") else ""
    return _left_blank(question, question.get("kind") or "fact", f"Doesn't apply: {said}" if said else "A follow-up that doesn't apply")


def passed_over(questions: list[dict], i: int) -> dict:
    """The result for question i, which is ruled_out or spare: left blank, and why."""
    if ruled_out(questions, i):
        return left_out(questions[i], questions[i - 1] if i else None)
    return _left_blank(questions[i], questions[i].get("kind") or "fact",
                       "Optional, and only for a case that nothing you've saved says is yours: left blank")


# Wording that leans on the question before it: "If so, …", "from the cities above", "your answer to the above question".
_LEANS = re.compile(r"^\W*(?:if\b|and\b|or\b)|\b(?:above|previous|preceding)\b|\bthese\b", re.I)


def add_context(results: list[dict]) -> list[dict]:
    """Each result, with the question before it and its answer (`after`) where its wording needs them to make sense."""
    for before, result in zip(results, results[1:]):
        if _LEANS.search(result["question"]):
            result["after"] = {"question": before["question"], "answer": before.get("answer") or ""}
    return results


def presentable(questions: list[dict]) -> list[dict]:
    """A form's stored questions as the user should see them: labels without a widget's words, follow-ups that don't
    apply marked so, and the context the others need. For forms read before these were kept."""
    out = []
    for q in questions:
        q = {**q, "question": clean_label(q["question"])}
        if unclear(q):
            q["unclear"] = True
        if cut_short(q.get("options") or []):
            q["partial"] = True
        out.append(q)
    for i, q in enumerate(out):
        if q.get("source") == "needs_you" and not q.get("leave_blank") and (ruled_out(out, i) or spare(out, i)):
            out[i] = {**q, **passed_over(out, i)}
    return add_context(out)


async def _read_again(questions: list[dict], blanks: list[int], facts: list[Fact], by_id: dict[str, Fact],
                      job: dict) -> dict[int, tuple[str, list[Fact]]]:
    """Second thoughts on facts the first reading found nothing for: one missed reading would hold a form. An answer
    stands only when two more readings give the same one."""
    found: dict[int, tuple[str, list[Fact]]] = {}
    for attempt in range(2):
        asked = blanks if attempt == 0 else list(found)
        if not asked:
            break
        readings = await _read([questions[i] for i in asked], facts, job)
        for n, i in enumerate(asked, 1):
            reading = readings.get(n)
            got = resolve_fact(questions[i], reading, by_id, job.get("location", "")) \
                if reading and reading["kind"] == "fact" else None
            if attempt == 0:
                if got:
                    found[i] = got
            elif not got or got[0] != found[i][0]:
                del found[i]
    return found


_SAME_SYSTEM = (
    "A candidate has approved answers to some application-form questions. Decide whether one of them can be sent, word "
    "for word and unchanged, as the answer to another form's question. Only when the two questions ask for the same "
    "thing, so that the approved answer is a complete and direct answer to the new one as it is worded: the same kind "
    "of story or fact, the same scope (a project is not a job; a technical challenge is not a conflict), and everything "
    "the new question asks for. A question with a part the answer doesn't cover is not the same. If you are unsure, it "
    "is not the same.\n"
    'Return ONLY JSON: {"matches": [{"n": int, "id": str}]} with one entry per question, id "" when none fits.'
)


async def _same_written(questions: list[dict], bank: list[dict], company: str) -> dict[int, dict]:
    """For written questions about the candidate, the approved answer to send as it stands, by position: one that asks
    the same thing in other words. Never one about an employer, cut to a limit, or that two readings disagree on."""
    entries = [e for e in bank if standing.reusable(e)]
    asked = [i for i, q in enumerate(questions)
             if standing.about_candidate(q["question"]) and not names_employer(company, q["question"])]
    if not entries or not asked:
        return {}
    ids = {f"w{n}": e for n, e in enumerate(entries, 1)}
    user = ("APPROVED:\n" + "\n".join(f"{k}: QUESTION: {e['question']}\n    ANSWER: {e['answer'][:1500]}" for k, e in ids.items())
            + "\n\nNEW QUESTIONS:\n" + "\n".join(
                f"{n}. {questions[i]['question']}" + (f" ({questions[i]['details']})" if questions[i].get("details") else "")
                for n, i in enumerate(asked, 1)))

    async def once() -> dict[int, str]:
        data = await agent._llm_json(system=_SAME_SYSTEM, user=user, max_tokens=1000, label="match_written")
        return {m["n"]: str(m.get("id") or "") for m in (data or {}).get("matches") or []
                if isinstance(m, dict) and isinstance(m.get("n"), int)}

    first = await once()
    if not any(first.values()):
        return {}
    second = await once()
    out = {}
    for n, i in enumerate(asked, 1):
        entry = ids.get(first.get(n, "")) if first.get(n) == second.get(n) else None
        if not entry:
            continue
        max_words, max_chars = _limits(questions[i])
        whole = not (max_words and len(entry["answer"].split()) > max_words or max_chars and len(entry["answer"]) > max_chars)
        if whole and standing.fits_as_asked(in_full(questions[i]), entry["answer"]):
            out[i] = entry
    return out


def _approved(question: dict, entry: dict) -> dict:
    return _result(question, "written", "saved", entry["answer"],
                   f"Your approved answer to “{entry['question']}”, word for word", entry["id"])


async def approved_answers(questions: list[dict], bank: list[dict], company: str) -> dict[str, dict]:
    """By question key, the results for written questions an approved answer to the same question in other words
    settles (_same_written)."""
    cleaned = _clean_questions(questions)
    return {question_key(cleaned[i]["question"]): _approved(cleaned[i], e)
            for i, e in (await _same_written(cleaned, bank, company)).items()}


def _stated(question: dict, persona: dict, job: dict) -> dict | None:
    """The answer to a question that asks just what the profile states outright (verify.plain_answer), without the model:
    a yes or no on the form's own options, or on a question that takes one."""
    options, text = question["options"], f"{question['question']} {question.get('details') or ''}"
    facts = {f.id: f for f in profile_facts(persona)}
    plain = verify.plain_answer(text, persona, about_uk(question["question"], job.get("location", "")))
    # Finished studying says no to still doing so. Still at it doesn't say how ("full-time"): that's read as usual.
    if not plain and "graduated" in facts and facts["graduated"].value == "Yes" and verify.asks_if_studying(text):
        plain = "graduated", False
    if not plain or (not options and _ASKS_FOR_CONTENT.search(question["question"])):
        return None
    said = "Yes" if plain[1] else "No"
    answer = pick_option(said, options)
    fact = facts.get(plain[0])
    if not answer or not fact or _polarity(answer) is not plain[1]:
        return None
    return {**_result(question, "fact", "profile", answer, _because([fact])), "checked": True}


async def answer_questions(questions, persona: dict, bank: list[dict], job: dict, cover_letter: str = "",
                           extra_facts: list[Fact] = (), unattended: dict[str, str] | None = None) -> list[dict]:
    """
    With `unattended` (autopilot; the user's standing rules), what needs nobody is settled too: consents their rules
    cover, optional catch-all boxes (leave_blank), and a written question they've approved an answer to in other words.

    Answers for a form's questions, in order: each {question, options, kind ('fact' | 'written'), source (one
    of SOURCES), answer ('' when needs_you), because (what it rests on), bank_id, flags (what the document
    check still flags in a draft)}. `questions` are {question, options?, max_length?} or plain strings.
    """
    questions = _clean_questions(questions)
    company, job_id = job.get("company", ""), str(job.get("job_id") or "")
    results: list[dict | None] = [None] * len(questions)

    # An employer that wants the candidate's own writing gets no drafts, nor an answer approved for somebody else.
    rule = await ai_rules.rule_for(job, questions)
    theirs_to_write = rule is not None and rule.strict

    # The very question answered before: reused as saved, when it fits the form's options.
    for i, q in enumerate(questions):
        if unclear(q):
            results[i] = {**_result(q, "fact", "needs_you", because="What the form asks here couldn't be read: see it on the form"),
                          "unclear": True}
            continue
        entry = _saved_match(q, bank, company, job_id)
        for_this = entry and job_id and entry.get("job_id") == job_id
        if ai_rules.asks_if_used(in_full(q)) and not for_this:
            results[i] = _result(q, "fact", "needs_you", because="Only you can say how AI was used in this application")
            continue
        if entry and theirs_to_write and entry["kind"] == "written" and not (for_this or entry.get("company")):
            entry = None
        if entry:
            answer = pick_answer(q, entry["answer"]) if entry["kind"] == "fact" else entry["answer"]
            if not answer and (q.get("saved_only") or q.get("partial")):
                # A searchable list shows only its first results (DV Trading's School: 100 of thousands, "Other"
                # among them only once typed): the field's own search finds the saved answer, so it goes as saved.
                answer = entry["answer"]
            if answer:
                results[i] = _result(q, entry["kind"], "saved", answer, f"Saved answer to “{entry['question']}”",
                                     entry["id"])
    for i, q in enumerate(questions):
        if results[i] is None and q.get("saved_only"):
            results[i] = _result(q, "fact", "needs_you", "", "No saved answer to this field")
        elif results[i] is None and unattended is not None:
            ruled = standing.settle(q, unattended)
            if not ruled and _HEARD.search(q["question"]):
                ruled = standing.settle_heard(q, unattended, lambda option: names_employer(company, option))
            if ruled:
                results[i] = _result(q, "fact", "saved", *ruled) if ruled[0] else _left_blank(q, "fact", ruled[1])
            elif standing.catch_all(q):
                results[i] = _left_blank(q, "written", "Optional, and it asks nothing in particular: left blank")
            else:
                results[i] = _stated(q, persona, job)

    pending = [i for i, r in enumerate(results) if r is None]
    if not pending:
        return await _checked(questions, results, {}, persona, job) if unattended is not None else add_context(results)
    inferred: dict[int, list[Fact]] = {}
    facts = profile_facts(persona) + list(extra_facts) + bank_facts(bank, company)
    by_id = {f.id: f for f in facts}
    readings = await _read([questions[i] for i in pending], facts, job)

    written = []
    for n, i in enumerate(pending, 1):
        q, reading = questions[i], readings.get(n)
        if reading is None:
            # Unread (the model call failed): nothing is stated for it.
            results[i] = _result(q, "fact", "needs_you", because=UNREAD)
        elif reading["kind"] == "written":
            written.append(i)
        else:
            resolved = resolve_fact(q, reading, by_id, job.get("location", ""))
            if resolved:
                answer, rests_on = resolved
                inferred[i] = rests_on
                saved = next((f for f in rests_on if f.source == "saved"), None)
                results[i] = _result(q, "fact", "saved" if saved else "profile", answer, _because(rests_on),
                                     saved.bank_id if saved else "")
            else:
                results[i] = _result(q, "fact", "needs_you",
                                     because=sponsorship_theirs(q, by_id, (), job.get("location", "")) or "Nothing you've saved says this")

    if unattended is not None:
        blanks = [i for i in pending if i not in written and results[i]["source"] == "needs_you"]
        for i, (answer, rests_on) in (await _read_again(questions, blanks, facts, by_id, job)).items():
            saved = next((f for f in rests_on if f.source == "saved"), None)
            results[i] = _result(questions[i], "fact", "saved" if saved else "profile", answer, _because(rests_on),
                                 saved.bank_id if saved else "")
            inferred[i] = rests_on
        for i in blanks:
            ruled = standing.settle_equality(questions[i], unattended) if results[i]["source"] == "needs_you" \
                and results[i]["because"] != UNREAD else None
            if ruled:
                results[i] = _result(questions[i], "fact", "saved", *ruled) if ruled[0] \
                    else _left_blank(questions[i], "fact", ruled[1])
        so_far = [{**q, "answer": (r or {}).get("answer", "")} for q, r in zip(questions, results)]
        for i in written:
            if ruled_out(so_far, i):
                results[i] = left_out({**questions[i], "kind": "written"}, so_far[i - 1] if i else None)
        written = [i for i in written if results[i] is None]
        theirs = doc_check.persona_text(persona)
        own = [] if theirs_to_write else [e for e in bank if standing.only_their_own_names(e.get("answer") or "", theirs)]
        for n, entry in (await _same_written([questions[i] for i in written], own, company)).items():
            results[written[n]] = _approved(questions[written[n]], entry)
        written = [i for i in written if results[i] is None]

    if theirs_to_write:
        for i in written:
            results[i] = _result(questions[i], "written", "needs_you", because=rule.for_answer())
        written = []

    saved_written = [e for e in bank if e.get("kind") == "written" and _bank_applies(e, company) and not _of_another_job(e, job_id)]
    likes = {i: _similar(questions[i]["question"], saved_written) for i in written}
    settled = [r for r in results if r and r["kind"] == "written" and r["answer"]]
    plan = {}
    if written:
        near = list({e["id"]: e for i in written for e in likes[i]}.values())
        planned = await plan_answers([questions[i] for i in written], persona, job, cover_letter, settled, near)
        plan = {written[n]: p for n, p in planned.items()}
    for i in written:
        if plan.get(i, {}).get("missing"):
            results[i] = _result(questions[i], "written", "needs_you", because=plan[i]["missing"])
    written = [i for i in written if results[i] is None]
    gate = asyncio.Semaphore(_DRAFTS_AT_ONCE)

    def elsewhere(i):
        """What the form's other written answers tell, for this one not to."""
        return [f"{r['question'][:120]}: {r['answer'][:300]}" for r in settled] + [
            f"{questions[j]['question'][:120]}: tells {plan[j]['evidence']}" + (f" ({plan[j]['angle']})" if plan[j]["angle"] else "")
            for j in written if j != i and plan.get(j, {}).get("evidence")]

    async def draft(i):
        async with gate:
            q, similar = questions[i], likes[i]
            answer, flags = "", []
            for pause in (*_DRAFT_PAUSES_S, None):
                try:
                    answer, flags = await draft_answer(q, persona, job, cover_letter, similar, plan.get(i), elsewhere(i))
                    break
                except Exception as exc:
                    logger.warning("drafting an answer failed: %s", exc)
                    if pause is not None:
                        await asyncio.sleep(pause)
            if not answer:
                return _result(q, "written", "needs_you", because="Windrush couldn't draft this one")
            basis = (f"Drafted for this job from your persona and saved answers to “{similar[0]['question']}”"
                     if similar else "Drafted for this job from your persona")
            return _result(q, "written", "drafted", answer, basis, similar[0]["id"] if similar else "", flags)

    for i, result in zip(written, await asyncio.gather(*(draft(i) for i in written))):
        results[i] = result
    return await _checked(questions, results, inferred, persona, job) if unattended is not None else add_context(results)


async def _checked(questions: list[dict], results: list[dict], inferred: dict[int, list[Fact]], persona: dict,
                   job: dict) -> list[dict]:
    """The results with nobody watching, after every check on them (verify). What fails goes to the user, with what
    would have been said as a suggestion and why it wasn't trusted."""
    def doubt(i: int, why: str) -> None:
        said = results[i]["answer"]
        results[i] = {**_result(questions[i], "fact", "needs_you", because=f"Not trusted: {why}"), "suggestion": said}

    for i, (q, r) in enumerate(zip(questions, results)):
        if r["kind"] != "fact" or not r["answer"]:
            continue
        text = f"{q['question']} {q.get('details') or ''}"
        if not q["options"]:
            answer, why = verify.in_format(text, r["answer"])
            if why:
                doubt(i, why)
                continue
            r["answer"] = answer
        why = verify.contradiction(q["question"], r["answer"], _polarity(r["answer"]), persona,
                                   about_uk(q["question"], job.get("location", "")))
        if why:
            doubt(i, why)
    for i, r in enumerate(results):
        if r["kind"] == "fact" and not r.get("leave_blank") and (ruled_out(results, i) or spare(results, i)):
            results[i] = passed_over(results, i)

    for i in inferred:
        if (verify.stated(questions[i]["question"], _polarity(results[i]["answer"]), persona,
                          about_uk(questions[i]["question"], job.get("location", "")))
                or verify.never_worked_there(f"{questions[i]['question']} {questions[i].get('details') or ''}",
                                             results[i]["answer"], persona, job.get("company", ""))):
            results[i]["checked"] = True        # the profile's own answer to just this
    asked = [i for i in inferred if results[i]["answer"] and not results[i].get("checked")]
    items = [{**questions[i], "answer": "(private)" if any(f.private for f in inferred[i]) else results[i]["answer"],
              "evidence": [f"{f.label} = {'(private)' if f.private else f.value}" for f in inferred[i]]} for i in asked]
    private = {i for i in inferred if any(f.private for f in inferred[i])}
    others = [f"{r['question'][:120]}: {r['answer'][:120]}" for i, r in enumerate(results)
              if r["answer"] and r["kind"] == "fact" and i not in asked and i not in private and not _PERSONAL.search(r["question"])]
    verdicts = await verify.second_opinions(items, job, others)
    for n, i in enumerate(asked):
        verdict, why = verdicts[n] if verdicts is not None else ("unsupported", "the second check couldn't be made")
        if verdict != "ok":
            doubt(i, why or "a second check didn't agree")
        else:
            results[i]["checked"] = True
    return add_context(results)


# Answers that never go to the model, even as context.
_PERSONAL = re.compile(r"salar|pay\b|compensation|bonus|gender|\bsex|ethnic|\brace\b|racial|disab|religio|faith|veteran|\bage\b|orientation|"
                       r"trans|neurodiv|household|occupation|pronoun|address|postcode|phone|e-?mail|birth|\bname\b|nationalit|citizen", re.I)


# ── The answer bank ────────────────────────────────────────────────────────────────────────────

def save(user_id: str, question: str, answer: str, kind: str = "fact", company: str = "",
         every_employer: bool = False, job_id: str = "", job_title: str = "") -> dict:
    """Save (or replace) the user's answer to a question. It is kept for one employer only when the question
    or the answer names that employer ("Why do you want to join Acme?"), so other forms never reuse it — unless the
    user says the answer goes for every employer (a fact whose answer doesn't name this one): then the question is
    kept without the name. A written answer keeps the job it was approved for: that job gets it first, and another job
    at the employer asking the same question can have its own."""
    question = " ".join(str(question or "").split())
    answer = str(answer or "").strip()
    if every_employer:
        if kind != "fact" or names_employer(company, answer):
            raise ValueError("a written answer, or one that names the employer, can't go for every employer")
        question, company = without_company(question, company), ""
    if not question_key(question) or not answer:
        raise ValueError("a question and an answer are both needed")
    if kind not in tracker.ANSWER_KINDS:
        raise ValueError(f"kind must be one of {tracker.ANSWER_KINDS}")
    # Where they heard of a job is about that job, whatever the question's words.
    keep = company and (names_employer(company, f"{question}\n{answer}") or _HEARD.search(question))
    company = company.strip() if keep else ""
    if kind != "written" and not ai_rules.asks_if_used(question):
        job_id = job_title = ""
    return tracker.save_answer(user_id, question, question_key(question), answer, kind, company,
                               str(job_id or ""), " ".join(str(job_title or "").split())[:200] if job_id else "")
