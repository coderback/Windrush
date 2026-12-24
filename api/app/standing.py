"""
What autopilot may settle on a form without asking: the rules the user set once (RULES), and boxes that ask nothing
(catch-alls). Plain patterns, no model: a question that asks for anything more than the rule covers isn't the rule's,
and stays the user's to answer. Every rule starts unset and does nothing until the user sets it.
"""
import re

# future_contact - may the employer contact them about other jobs. ai_notes - may an AI take notes of, or transcribe,
# their interviews. heard - where to say they found a job that autopilot found for them. equality - what to do with an equality question neither their answers nor their profile answers.
RULES: dict[str, tuple[str, ...]] = {"future_contact": ("yes", "no"), "ai_notes": ("yes", "no"),
                                     "equality": ("prefer_not",), "heard": ("linkedin", "job_board", "company_site")}
_NAMES = {"future_contact": "contact about future jobs", "ai_notes": "AI notes of interviews",
          "equality": "equality questions", "heard": "how you heard of a job"}
_HEARD_AS = {"linkedin": ("LinkedIn", re.compile(r"\blinked\s*in\b(?!.{0,15}\bpage\b)", re.I)),       # not the employer's own page there
             "job_board": ("Job board", re.compile(r"\bjob\s*(?:board|site|portal)s?\b|\bonline\s+(?:job|advert)", re.I)),
             "company_site": ("Company website", re.compile(r"\b(?:company|our|corporate|careers?)\b.{0,15}\b(?:web\s*site|site|page)\b|^\W*careers?\W*$", re.I))}
# The employer's own site, named ("Palantir Website"); and a page that is somebody else's ("Company LinkedIn page").
_OWN_SITE = re.compile(r"\b(?:web\s*site|site|page|careers)\b", re.I)
_NOT_OWN_SITE = re.compile(r"\b(?:linked\s*in|facebook|instagram|twitter|x|tik\s*tok|you\s*tube|glassdoor|indeed|social|job\s*(?:board|site)s?|"
                           r"universit\w+|college|school|student|fairs?|events?)\b", re.I)


def clean(raw, strict: bool = True) -> dict[str, str]:
    """The rules in `raw` that are set, checked. An empty value clears one. strict: a bad one raises ValueError."""
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("rules must be an object")
        return {}
    out = {}
    for name, value in raw.items():
        if value in ("", None):
            continue
        if name in RULES and value in RULES[name]:
            out[name] = value
        elif strict:
            raise ValueError(f"{name}: {value!r} isn't a rule")
    return out


# ── Which questions a rule covers ─────────────────────────────────────────────────────────────

_ASKS_FOR_CONTENT = re.compile(r"^\W*(?:what|which|how|when|where|who|why|describe|list|tell)\b", re.I)
_NEGATED = re.compile(r"\b(?:not|never|opt(?:ing)?[\s-]+out|unsubscribe|stop)\b|n['’]t\b", re.I)

_CONTACT = re.compile(r"\b(?:contact(?:ed|ing)?|reach(?:ing)?\s+out|e-?mail(?:ed|ing)?|get(?:ting)?\s+in\s+touch|hear(?:ing)?)\b", re.I)
_OTHER_JOBS = re.compile(r"\b(?:future|other|new|upcoming)\b.{0,40}\b(?:jobs?|roles?|careers?|employment|opportunit\w+|"
                         r"positions?|vacanc\w+)\b|\b(?:job|career|employment)\s+opportunit\w+", re.I)
# More than being contacted about jobs: another consent bundled in, or another subject.
_MORE_THAN_CONTACT = re.compile(
    r"market|newsletter|promot|third[\s-]+part|partner|affiliat|\bshar(?:e|ed|ing)\b|\bsms\b|text\s+messag|whatsapp|"
    r"privacy|process|\bterms\b|\bstor(?:e|ed|ing)\b|\bretain|\bkeep|\bemployer\b|referenc|relocat|sponsor|background|"
    r"\bheard?\s+about\s+(?:us|this)", re.I)

_NOTES = re.compile(r"note[\s-]*tak|transcri", re.I)
_TALK = re.compile(r"\b(?:interviews?|conversations?|calls?|meetings?)\b", re.I)
# More than notes: recording them, judging them by it, training on it, passing it on.
_MORE_THAN_NOTES = re.compile(
    r"\brecord(?!s?\s+of)|\btrain|analy[sz]|evaluat|\bassess|\bscor(?:e|ing)|\bvideo|biometric|third[\s-]+part|\bshar(?:e|ed|ing)\b|"
    r"\bsell\b|\byour\s+own\b|your\s+application", re.I)

_EQUALITY = re.compile(
    r"\b(?:gender|sex|sexual\s+orientation|sexuality|transgender|trans|ethnic\w*|race|racial|hispanic|latin[oax]|disab\w+|"
    r"religio\w*|faith|age\s+(?:range|group|bracket|band)|neurodiver\w+|veteran|marital)\b", re.I)
# Social background is never settled by a rule: those answers are the user's alone, every time.
_BACKGROUND = re.compile(
    r"\b(?:parents?|guardians?|carers?|household|earners?|occupations?|schools?|schooling|(?:free\s+)?meals|socio\w*|social|"
    r"class|upbringing|first[\s-]+generation|bursary|aged?\s+(?:of\s+)?1\d|grow(?:ing)?\s+up|grew\s+up)\b", re.I)
_SUPPORT = re.compile(r"adjust|accommodat|\bsupport|\brequire|\bneed|\bassist", re.I)

_PREFER_NOT = re.compile(
    r"\b(?:prefer|rather|choose|wish|want)\s+not\b|\b(?:do\s+not|don['’]?t)\s+(?:wish|want|care)\s+to\b|\bdeclin\w+\s+to\b|"
    r"\bnot\s+to\s+(?:say|answer|disclose|state|specify)\b|\bwithhold\b", re.I)

_NO = re.compile(r"\b(?:no|not|decline|disagree|refuse|opt[\s-]*out)\b|n['’]t\b", re.I)
_YES = re.compile(r"\b(?:yes|agree|consent|accept|opt[\s-]*in|can\s+contact|happy)\b", re.I)


def _text(question: dict) -> str:
    return " ".join(f"{question.get('question') or ''} {question.get('details') or ''}".split())


def rule_for(question: dict) -> str:
    """The consent rule that covers a question whole, or ''."""
    text = _text(question)
    if not (question.get("options") or []) or _ASKS_FOR_CONTENT.match(text) or _NEGATED.search(text):
        return ""
    if _CONTACT.search(text) and _OTHER_JOBS.search(text) and not _MORE_THAN_CONTACT.search(text) and not _NOTES.search(text):
        return "future_contact"
    if _NOTES.search(text) and _TALK.search(text) and not _MORE_THAN_NOTES.search(text):
        return "ai_notes"
    return ""


def _consent(options: list[str], wanted: str) -> str | None:
    """The option that gives `wanted` ('yes' | 'no'); '' to leave a lone tick box unticked; None when it isn't plain."""
    no = [o for o in options if _NO.search(o)]
    yes = [o for o in options if o not in no and _YES.search(o)]
    if len(options) == 1 and len(yes) == 1:
        return yes[0] if wanted == "yes" else ""
    if len(options) == 2 and len(yes) == 1 and len(no) == 1:
        return (yes if wanted == "yes" else no)[0]
    return None


def settle(question: dict, rules: dict[str, str]) -> tuple[str, str] | None:
    """(the answer, why) a consent rule the user set gives, '' to leave the box unticked; None when none covers it."""
    name = rule_for(question)
    wanted = (rules or {}).get(name)
    if not wanted:
        return None
    answer = _consent(question.get("options") or [], wanted)
    if answer is None or answer == "" and question.get("required") is True:
        return None
    return answer, f"Your rule for {_NAMES[name]}"


def settle_heard(question: dict, rules: dict[str, str], named=lambda option: False) -> tuple[str, str] | None:
    """The same for "how did you hear about us?", which autopilot's own finding answers: the one option that says it.
    `named` tells whether an option names the employer."""
    wanted = (rules or {}).get("heard")
    if not wanted:
        return None
    text, pattern = _HEARD_AS[wanted]
    options = question.get("options") or []
    found = [o for o in options if pattern.search(o)]
    if wanted == "company_site":
        found = [o for o in options if (o in found or named(o) and _OWN_SITE.search(o)) and not _NOT_OWN_SITE.search(o)]
    if options and len(found) != 1:
        return None
    return (found[0] if options else text), f"Your rule for {_NAMES['heard']}"


def settle_equality(question: dict, rules: dict[str, str]) -> tuple[str, str] | None:
    """The same for an equality question with no answer: its "prefer not to say", or blank where the form has none."""
    text, options = _text(question), question.get("options") or []
    if (rules or {}).get("equality") != "prefer_not" or len(options) < 2:
        return None
    if not _EQUALITY.search(text) or _BACKGROUND.search(text) or _SUPPORT.search(text):
        return None
    found = [o for o in options if _PREFER_NOT.search(o)]
    if len(found) == 1:
        return found[0], f"Your rule for {_NAMES['equality']}"
    if not found and question.get("required") is not True:
        return "", f"Your rule for {_NAMES['equality']}: the form offers no “prefer not to say”"
    return None


# ── Boxes that ask nothing in particular ──────────────────────────────────────────────────────

_TAIL = (r"(?:\s+(?:if\s+(?:appropriate|applicable|any|relevant|needed)|on\s+(?:your\s+|this\s+)?preferences?|here|below|"
         r"(?:that\s+)?you(?:['’]?d|\s+would)?\s+(?:like|want|wish)\s+(?:us\s+)?to\s+(?:share|add|know|include|provide)|"
         r"to\s+(?:share|add)))*\W*")
_CATCH_ALL = re.compile(
    r"\W*(?:please\s+)?(?:provide\s+|share\s+|add\s+|include\s+)?(?:any\s+)?(?:additional|further|other|extra)\s+"
    r"(?:information|info|comments?|notes?|details?|context|remarks?)" + _TAIL, re.I)
_ANYTHING_ELSE = re.compile(
    r"\W*(?:is\s+there\s+)?anything\s+else\b.{0,60}|.*\bfeel\s+free\s+to\b.{0,40}\banything\s+else\b.*", re.I | re.S)


def catch_all(question: dict) -> bool:
    """A box the form doesn't require that asks nothing in particular ("Additional information")."""
    text = " ".join((question.get("question") or "").replace("*", " ").replace("✱", " ").split())
    return (question.get("required") is not True and not question.get("options")
            and bool(_CATCH_ALL.fullmatch(text) or _ANYTHING_ELSE.fullmatch(text)))


# ── Written answers that are about the candidate, not the employer ────────────────────────────

_POLITE = re.compile(r"\b(?:tell|give|show|share\s+with)\s+us\b|\blet\s+us\s+know\b|\bwe(?:['’]d|\s+would)\s+(?:love|like)\s+to\s+(?:know|hear)\b", re.I)
_ABOUT_EMPLOYER = re.compile(
    r"\b(?:us|our|ours|we|here|join(?:ing)?|compan(?:y|ies)|teams?|roles?|positions?|jobs?|opportunit\w+|appl(?:y|ying|ied)|"
    r"interest(?:s|ed|ing)?|attract\w*|motivat\w*|mission|values?|fit|salary|visa)\b", re.I)
_ANSWERS_EMPLOYER = re.compile(
    r"\b(?:your|you|you['’]re)\b|\b(?:this|the)\s+(?:role|company|team|position|opportunity|job)\b|\bjoin(?:ing)?\b", re.I)


def about_candidate(question: str) -> bool:
    """Whether a written question asks only about the candidate ("the hardest challenge you've faced"). Unsure is no."""
    return not _ABOUT_EMPLOYER.search(_POLITE.sub(" ", question or ""))


def reusable(entry: dict) -> bool:
    """Whether a written answer the user approved may go to another employer word for word."""
    return (entry.get("kind") == "written" and not entry.get("company") and about_candidate(entry.get("question") or "")
            and not _ANSWERS_EMPLOYER.search(entry.get("answer") or ""))


_NAME = re.compile(r"(?<![.!?]\s)(?<!^)\b[A-Z][A-Za-z0-9]+\b")
_COMMON = {"I", "The", "It", "This", "My", "We", "In", "AI", "UK", "CV", "London", "England", "English", "Python"}


def only_their_own_names(answer: str, theirs: str) -> bool:
    """Whether every name in an answer is one the candidate's own data has: "… building applications in Foundry" was
    written for Palantir, though nothing else in it says so."""
    known = theirs.lower()
    return all(n in _COMMON or n.lower() in known for n in _NAME.findall(answer))


_COUNT = r"one|two|three|four|five|six|[1-9]|10"
_SENTENCES = re.compile(
    rf"\b(?:(?:{_COUNT})\s*(?:-|–|—|to|or)\s*)?(a\s+single|a\s+couple(?:\s+of)?|a\s+few|{_COUNT})\s+(?:(?:short|brief|clear|full)\s+)?"
    r"sentences?\b(?!\s+or\s+more)", re.I)
_SENTENCE_COUNT = {"one": 1, "a single": 1, "two": 2, "a couple of": 2, "a couple": 2, "three": 3, "four": 4, "five": 5, "six": 6,
                   "a few": 4}
AT_LEAST = re.compile(r"\b(?:at\s+least|minimum(?:\s+of)?|min\.?|no\s+(?:less|fewer)\s+than|more\s+than|over)\s*$", re.I)


def sentence_limit(question: str) -> int | None:
    """The most sentences the question's own words allow ("in 3-4 sentences" is 4); None when they don't say."""
    if re.search(r"\b(?:a|one)\s+sentence\s+or\s+two\b", question or "", re.I):
        return 2
    for found in _SENTENCES.finditer(question or ""):
        if not AT_LEAST.search(question[:found.start()]):
            said = " ".join(found.group(1).lower().split())
            return _SENTENCE_COUNT.get(said) or int(said)
    return None


def sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+", (text or "").strip()) if s]


def fits_as_asked(question: str, answer: str) -> bool:
    """Whether a whole answer keeps to what the question says about its length in sentences, and the link it asks for."""
    allowed = sentence_limit(question)
    if allowed and len(sentences(answer)) > allowed:
        return False
    if re.search(r"\b(?:links?|urls?)\b", question, re.I) and not re.search(r"https?://|www\.|\b[\w-]+\.(?:com|org|io|dev|net|co)\b", answer):
        return False
    return True
