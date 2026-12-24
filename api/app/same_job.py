"""
Whether two listings, or a listing and one of the user's applications, are the same job.

A job reaches Windrush in several ways: the feed's copy from the employer's board, an aggregator's copy (Adzuna) of the
same posting, a link the user pasted, an ad they pasted, and the role named in an email. Each spells the employer and
title its own way ("Maven" / "Maven Securities", "Junior Software Engineer - up to £50,000 - ID44703"), so comparing the
exact strings let the same job be applied to twice. Here they're compared as:

- same_posting: both links (or source ids) name one posting on one job system (Greenhouse job 7918610, an Ashby
  posting id...), at an employer that isn't plainly someone else.
- same_title:   the same employer and the same title words, ignoring case, spacing and punctuation.
- same_role:    the same employer and the same role once what doesn't tell roles apart is set aside: a year, place or
  salary only one of them gives, "programme", "opportunities", the employer's own name, a one-letter typo.
  Two titles naming different years ("2026 start" / "2027 start"), places or reference codes are different jobs.
- similar:      the same employer, and one title is the other with more words ("Junior Software Developer (Java)").
  It may be the same job: the user is told, and autopilot holds it, but nothing is merged.

The first three are certain: a second application isn't made. An application last touched more than _STALE_DAYS ago
is only ever similar unless it's the same posting, since employers reopen the same role with the same title.
"""
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from urllib.parse import parse_qs, urlparse

from .company_names import normalise_company_name

CERTAIN = ("same_posting", "same_title", "same_role")
SIMILAR = "similar"
_STALE_DAYS = 183

# ── Postings ──────────────────────────────────────────────────────────────────

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
_GH_JOB = re.compile(r"/jobs/(\d{4,})(?:/|$)")
_WORKABLE_JOB = re.compile(r"/j/([0-9a-z]{6,})(?:/|$)", re.I)
_WORKDAY_REQ = re.compile(r"_([a-z]*-?\d[\w-]*)$", re.I)        # .../job/London/Graduate-Engineer_R12345
_ADZUNA_JOB = re.compile(r"/(?:details|land/ad)/(\d{5,})")
_ID_PARAMS = ("gh_jid", "ashby_jid", "lever-jid", "jobid", "job_id", "jobId", "jid", "req", "reqid", "requisitionId",
              "vacancyid", "vacancy_id", "id", "token")
_ID_PREFIX = {"gh": "greenhouse", "ashby": "ashby", "lever": "lever", "workable": "workable", "sr": "smartrecruiters"}
_LISTING_PAGE = re.compile(r"^(?:|careers?|jobs?|vacancies|opportunities|positions|openings|apply|search|results|"
                           r"job-search|opportunity-details|job-details|details|en|en-gb|en-us)$")


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower().removeprefix("www.")


def posting_key(url: str = "", job_id: str = "") -> str:
    """One key per posting, the same for every link to it: "greenhouse:7918610", "ashby:<uuid>",
    "workday:<tenant>:<req>", "link:<host>/<path>"; "" when neither says which posting it is."""
    url = (url or "").strip()
    try:
        parsed = urlparse(url)
    except ValueError:
        parsed = urlparse("")
    host = _host(url)
    path = re.sub(r"/(?:apply(?:/.*)?|application)$", "", parsed.path.rstrip("/"), flags=re.I)  # the form, same job
    query = {k.lower(): v[0] for k, v in parse_qs(parsed.query).items() if v and v[0]}
    if query.get("gh_jid", "").isdigit():                     # a careers page showing a Greenhouse job
        return f"greenhouse:{query['gh_jid']}"
    if "greenhouse.io" in host:
        m = _GH_JOB.search(path)
        if m:
            return f"greenhouse:{m.group(1)}"
        if query.get("token", "").isdigit():                  # /embed/job_app?for=<board>&token=<id>
            return f"greenhouse:{query['token']}"
    for ats, where in (("ashby", "ashbyhq.com"), ("lever", "lever.co")):
        if where in host or query.get(f"{ats}_jid") or query.get(f"{ats}-jid"):
            m = _UUID.search(path if where in host else query.get(f"{ats}_jid") or query.get(f"{ats}-jid") or "")
            if m:
                return f"{ats}:{m.group(0).lower()}"
    if "workable.com" in host:
        m = _WORKABLE_JOB.search(path)
        if m:
            return f"workable:{m.group(1).lower()}"
    if "myworkdayjobs.com" in host:
        m = _WORKDAY_REQ.search(path)
        if m:
            return f"workday:{host.split('.')[0]}:{m.group(1).lower()}"
    if "smartrecruiters.com" in host:
        last = path.rsplit("/", 1)[-1]
        if re.match(r"[0-9a-f-]{6,}", last):
            return f"smartrecruiters:{last.split('-')[0] if last[:1].isdigit() else last}".lower()
    if "adzuna." in host:
        m = _ADZUNA_JOB.search(path)
        if m:
            return f"adzuna:{m.group(1)}"
    if host and not any(ats in host for ats in ("greenhouse.io", "ashbyhq.com", "lever.co", "workable.com",
                                                 "myworkdayjobs.com", "smartrecruiters.com", "adzuna.")):
        # Any other site: its own address for one job, with the parameter that names the job if it has one.
        ids = [f"{k}={query[k.lower()]}" for k in _ID_PARAMS if query.get(k.lower())]
        last = path.rsplit("/", 1)[-1].lower()
        if ids or not _LISTING_PAGE.match(last):
            path = re.sub(r"^/[a-z]{2}-[a-z]{2}(?=/)", "", path.lower())
            return f"link:{host}{path}" + (f"?{ids[0]}" if ids else "")
    prefix, _, rest = (job_id or "").partition("-")
    if prefix in _ID_PREFIX and rest and not rest.startswith("global-"):
        return f"{_ID_PREFIX[prefix]}:{rest.lower()}"
    return ""


# ── Employers ─────────────────────────────────────────────────────────────────

_NOT_AN_EMPLOYER = re.compile(r"^(?:unknown|confidential|anonymous|undisclosed|not stated|employer not named.*)$")
# A job system's or job board's address read as the employer ("job-boards.greenhouse.io"); an employer's own
# ("amododesign.com", "Checkout.com") is their name.
_JOB_SITE = re.compile(r"(?:greenhouse|lever|ashbyhq|workable|myworkdayjobs|smartrecruiters|adzuna|indeed|linkedin|"
                       r"teamtailor|recruitee|pinpointhq|bamboohr|eightfold|oraclecloud)\.", re.I)
_NAME_TAIL = re.compile(r"\s+[-–—|:]\s+.*$|\s*\(.*$")


@lru_cache(maxsize=8192)
def employer_key(name: str) -> str:
    """The employer's name as compared: legal suffixes, and what follows " - " or "(" dropped ("Marshall Wace -
    Graduate & Associate roles" -> "marshall wace"); "" for a placeholder or a web address."""
    raw = (name or "").strip()
    if _JOB_SITE.search(raw):
        return ""
    key = normalise_company_name(_NAME_TAIL.sub("", raw) or raw)
    return "" if not key or _NOT_AN_EMPLOYER.match(key) else key


def same_employer(a: str, b: str) -> bool:
    """One employer: the same name, or one name is the start of the other ("Maven" / "Maven Securities")."""
    return same_key(employer_key(a), employer_key(b))


def same_key(ka: str, kb: str) -> bool:
    """same_employer for names already put through employer_key."""
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    short, long_ = sorted((ka.split(), kb.split()), key=len)
    return long_[:len(short)] == short and len(" ".join(short)) >= 4


def _employers_clash(a: str, b: str) -> bool:
    """Both name an employer, and not the same one."""
    return bool(employer_key(a) and employer_key(b)) and not same_employer(a, b)


# ── Titles ────────────────────────────────────────────────────────────────────

_PHRASES = [(re.compile(p, re.I), r) for p, r in (
    (r"\bmachine[\s-]+learning\b", "ml"), (r"\bartificial[\s-]+intelligence\b", "ai"),
    (r"\bfront[\s-]*end\b", "frontend"), (r"\bback[\s-]*end\b", "backend"), (r"\bfull[\s-]*stack\b", "fullstack"),
    (r"\bquantitative\b", "quant"), (r"\bgrads?\b", "graduate"), (r"\bjr\b\.?", "junior"), (r"\bsr\b\.?", "senior"),
    (r"\bdev\b", "developer"), (r"\bengineering\b", "engineer"), (r"\bdata[\s-]+science\b", "data scientist"),
    (r"\bentry[\s-]+level\b", "entrylevel"), (r"\bfull[\s-]*time\b", " "), (r"\bup\s+to\b", " "),
    (r"[£$€]\s?\d[\d,.]*\s*k?\b", " "), (r"\bunited[\s-]+kingdom\b", "uk"), (r"\bunited[\s-]+states\b", "us"),
    (r"\bnew[\s-]+york\b", "newyork"), (r"\bsan[\s-]+francisco\b", "sanfrancisco"), (r"\bhong[\s-]+kong\b", "hongkong"),
    # A page's text caught with the title ("... Posted 2 days ago"), a span of time: not a level (_LEVEL).
    (r"\bposted\b.*", " "), (r"\b\d+\+?\s*(?:years?|yrs?|months?|weeks?|days?|hours?|hrs?)\b", " "),
)]
_STOP = {"a", "an", "the", "and", "or", "of", "for", "in", "at", "to", "with", "on", "x"}
_NOISE = {"start", "starts", "starting", "intake", "opportunity", "opportunities", "role", "roles", "position",
          "positions", "vacancy", "vacancies", "programme", "program", "scheme", "permanent", "contract", "hybrid",
          "remote", "onsite", "office", "based", "new", "job", "jobs", "salary", "day", "week", "days"}
# When a job starts: two intakes of one scheme ("January 2027", "Summer 2027") are two jobs.
_WHEN = {"jan": "january", "feb": "february", "mar": "march", "apr": "april", "jun": "june", "jul": "july",
         "aug": "august", "sep": "september", "sept": "september", "oct": "october", "nov": "november",
         "dec": "december", "fall": "autumn",
         **{w: w for w in ("january", "february", "march", "april", "may", "june", "july", "august", "september",
                           "october", "november", "december", "spring", "summer", "autumn", "winter")}}
# A level within a role ("Engineer II", "Machine Learning Engineer 2", "Software Engineer (L3)"): another job.
_LEVEL = re.compile(r"(?:i{1,3}|iv|v|[1-6]|l[1-9])")
_PLACES = {"london", "leeds", "manchester", "birmingham", "bristol", "edinburgh", "glasgow", "belfast", "cardiff",
           "cambridge", "oxford", "reading", "newcastle", "sheffield", "liverpool", "nottingham", "bournemouth",
           "brighton", "southampton", "milton", "keynes", "york", "dublin", "paris", "amsterdam", "berlin", "munich",
           "zurich", "singapore", "sydney", "toronto", "chicago", "boston", "texas", "houston", "uk", "us", "usa",
           "emea", "eur", "europe", "apac", "amer", "north", "south", "east", "west", "england", "scotland",
           "wales", "ireland", "remote", "newyork", "sanfrancisco", "hongkong", "seattle", "india", "canada",
           "germany", "france", "netherlands", "poland", "spain", "japan"}


_NOT_CODES = {"3d", "5g", "4g", "s3", "b2b", "b2c", "web3", "x86", "h1b", "ec2", "l2", "l3", "i18n", "k8s"}


def _singular(word: str) -> str:
    return word[:-1] if len(word) > 4 and word.endswith("s") and not word.endswith(("ss", "us", "is")) else word


@dataclass(frozen=True)
class _Title:
    exact: str                      # the title's words, in order (same_title)
    words: frozenset                # the words that tell the role apart (same_role, similar)
    years: frozenset = field(default_factory=frozenset)
    places: frozenset = field(default_factory=frozenset)
    refs: frozenset = field(default_factory=frozenset)   # reference codes: "id44703", "r12345"
    own: frozenset = field(default_factory=frozenset)    # the employer's name words, left out of `words`
    when: frozenset = field(default_factory=frozenset)   # a start month or season
    levels: frozenset = field(default_factory=frozenset)


@lru_cache(maxsize=8192)
def title_parts(title: str, employer: str = "") -> _Title:
    lower = (title or "").lower()
    exact = " ".join(re.findall(r"[a-z0-9+#]+", lower))
    for pattern, repl in _PHRASES:
        lower = pattern.sub(f" {repl} ", lower)
    own = set(employer_key(employer).split())
    words, years, places, refs, when, levels = set(), set(), set(), set(), set(), set()
    for tok in re.findall(r"[a-z0-9][a-z0-9+#]*", lower):
        if re.fullmatch(r"(?:19|20)\d\d", tok):
            years.add(tok)
        elif _LEVEL.fullmatch(tok):
            levels.add({"i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5"}.get(tok, tok[-1]))
        elif tok in _WHEN:
            when.add(_WHEN[tok])
        elif tok.isdigit() or re.fullmatch(r"\d+k", tok):
            continue                                            # a salary, a count, part of "2026/27"
        elif re.search(r"\d", tok) and re.search(r"[a-z]", tok) and tok not in _NOT_CODES:
            refs.add(tok)
        elif tok in _PLACES:
            places.add(tok)
        elif tok not in _STOP and tok not in _NOISE and tok not in own:
            words.add(_singular(tok))
    return _Title(exact, frozenset(words), frozenset(years), frozenset(places), frozenset(refs), frozenset(own),
                  frozenset(when), frozenset(levels))


def _near(a: str, b: str) -> bool:
    """One typo apart (a letter added, dropped, changed or two swapped), for words of 6+ letters: "graudate"."""
    if a == b:
        return True
    if min(len(a), len(b)) < 6 or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        diff = [i for i in range(len(a)) if a[i] != b[i]]
        return len(diff) == 1 or (len(diff) == 2 and diff[1] == diff[0] + 1
                                  and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]])
    short, long_ = sorted((a, b), key=len)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


def _covers(words: frozenset, others: frozenset) -> bool:
    """Every word of `words` is in `others`, allowing a typo."""
    return all(w in others or any(_near(w, o) for o in others) for w in words)


def _conflict(a: frozenset, b: frozenset) -> bool:
    """Both say something (a year, a place, a code) and nothing in common."""
    return bool(a and b) and not (a & b)


_NO_ROLE = {"", "role not stated", "job posting"}    # what's stored when the role wasn't named: it says nothing


def compare_titles(a: _Title, b: _Title) -> str | None:
    """same_title, same_role, similar or None, for two titles at one employer."""
    if a.exact in _NO_ROLE or b.exact in _NO_ROLE:
        return None
    if a.exact == b.exact:
        return "same_title"
    if (_conflict(a.years, b.years) or _conflict(a.places, b.places) or _conflict(a.refs, b.refs)
            or _conflict(a.when, b.when) or a.levels != b.levels):
        return None
    aw, bw = a.words - b.own, b.words - a.own       # "Software Engineer - Amodo Design" at "Amodo"
    if not aw or not bw:
        return None
    if _covers(aw, bw) and _covers(bw, aw):
        return "same_role"
    short, long_ = sorted((aw, bw), key=len)
    if len(short) >= 2 and _covers(short, long_):
        return SIMILAR
    return None


# ── Comparing ─────────────────────────────────────────────────────────────────

def _get(item: dict, *keys: str) -> str:
    return next((str(item[k]) for k in keys if item.get(k)), "")


def _title(item: dict) -> str:
    return _get(item, "title", "job_title")


def _url(item: dict) -> str:
    return _get(item, "url", "job_url")


def _posting(item: dict) -> str:
    return posting_key(_url(item), _get(item, "ats_job_id", "job_id"))


def _one_posting(key: str, a: dict, b: dict, ta: _Title, tb: _Title) -> bool:
    """Whether two listings with this posting key in common are one job. A job system's id names one job, unless
    the employers say otherwise (a link left over from another job). An employer's own careers address can be one
    page used for several roles, so there the titles mustn't say otherwise either."""
    if _employers_clash(a.get("company", ""), b.get("company", "")):
        return False
    return not key.startswith("link:") or ta.exact in _NO_ROLE or tb.exact in _NO_ROLE or bool(compare_titles(ta, tb))


def compare(a: dict, b: dict) -> str | None:
    """How two listings or applications ({company, title or job_title, url or job_url, job_id}) are the same job:
    same_posting, same_title, same_role, similar, or None."""
    ta, tb = title_parts(_title(a), a.get("company", "")), title_parts(_title(b), b.get("company", ""))
    pa = _posting(a)
    if pa and pa == _posting(b) and _one_posting(pa, a, b, ta, tb):
        return "same_posting"
    if not same_employer(a.get("company", ""), b.get("company", "")):
        return None
    return compare_titles(ta, tb)


# ── Places ────────────────────────────────────────────────────────────────────

_PLACE_NAMES = [(re.compile(p, re.I), r) for p, r in (
    (r"\bunited[\s-]+kingdom\b|\bgreat[\s-]+britain\b|\bbritain\b|\bgb\b|\bengland\b|\bscotland\b|\bwales\b"
     r"|\bnorthern[\s-]+ireland\b", " uk "),
    (r"\bunited[\s-]+states(?:[\s-]+of[\s-]+america)?\b|\busa\b|\bamerica\b", " us "),
    (r"\bnew[\s-]+york\b", " newyork "), (r"\bsan[\s-]+francisco\b", " sanfrancisco "),
    (r"\bmilton[\s-]+keynes\b", " miltonkeynes "), (r"\bhong[\s-]+kong\b", " hongkong "),
)]
_COUNTRIES = {"uk", "us", "ireland", "canada", "germany", "france", "netherlands", "spain", "italy", "switzerland",
              "poland", "portugal", "sweden", "denmark", "norway", "finland", "belgium", "austria", "india", "japan",
              "china", "singapore", "australia", "uae", "israel", "brazil", "mexico", "emea", "europe", "apac",
              "estonia", "latvia", "lithuania", "czechia", "czech", "slovakia", "hungary", "romania", "bulgaria",
              "greece", "croatia", "serbia", "ukraine", "turkey", "luxembourg", "iceland", "cyprus", "malta", "egypt",
              "nigeria", "kenya", "ghana", "morocco", "argentina", "chile", "colombia", "peru", "korea", "taiwan",
              "hongkong", "vietnam", "thailand", "malaysia", "indonesia", "philippines", "pakistan", "zealand",
              "africa", "latam", "americas", "asia", "dubai"}
# Words in a location that say how or how sure, not where.
_NOT_PLACES = {"remote", "hybrid", "onsite", "on", "site", "office", "friendly", "travel", "required", "flexible",
               "multiple", "locations", "location", "various", "see", "listing", "unknown", "anywhere", "and", "or",
               "the", "of", "greater", "area", "city", "county", "metro", "region", "based", "in", "home", "working",
               "work", "from", "any"}


@lru_cache(maxsize=8192)
def _place_words(location: str) -> tuple[frozenset, frozenset]:
    """(towns, countries) a job's location names."""
    text = (location or "").lower()
    for pattern, repl in _PLACE_NAMES:
        text = pattern.sub(repl, text)
    words = {w for w in re.findall(r"[a-z]+", text) if w not in _NOT_PLACES and len(w) > 1}
    return frozenset(words - _COUNTRIES), frozenset(words & _COUNTRIES)


def same_place(a: str, b: str) -> bool:
    """Whether two job locations can be the same place: a town in common, or (when one names no town) a country in
    common. One that names no place ("", "See listing", "Remote") could be anywhere. "London, UK" / "London" and
    "United Kingdom" / "UK" are; "London, UK" / "Manchester, UK" and "Remote - US" / "Remote - UK" aren't."""
    (towns_a, lands_a), (towns_b, lands_b) = _place_words(a), _place_words(b)
    if towns_a and towns_b:
        return bool(towns_a & towns_b)
    if lands_a and lands_b:
        return bool(lands_a & lands_b)
    return True


def same_listing(a: dict, b: dict) -> str | None:
    """How two stored listings ({company, title, location, url, job_id}) are one job: the same posting, or the same
    title or role at one employer in the same place (one employer's "Software Engineer" in London and in New York
    are two jobs). None otherwise; a similar title isn't enough."""
    kind = compare(a, b)
    if kind == "same_posting" or (kind in ("same_title", "same_role") and same_place(_where(a), _where(b))):
        return kind
    return None


def _where(listing: dict) -> str:
    """A listing's location, or when it names no place, the places its title names ("Software Engineer, New York")."""
    location = listing.get("location") or ""
    if any(_place_words(location)):
        return location
    return " ".join(sorted(title_parts(listing.get("title") or "").places - {"remote"}))


def _stale(app: dict, now: datetime) -> bool:
    when = app.get("updated_at") or app.get("date_applied") or app.get("created_at") or ""
    try:
        seen = datetime.fromisoformat(str(when))
    except ValueError:
        return False
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=timezone.utc)
    return abs((now - seen).days) > _STALE_DAYS


def _when(app: dict) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(app.get("date_applied") or app.get("created_at") or ""))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


@dataclass
class Match:
    application: dict
    kind: str

    @property
    def certain(self) -> bool:
        return self.kind in CERTAIN

    def as_dict(self) -> dict:
        app = self.application
        return {"kind": self.kind, "certain": self.certain,
                "application": {k: app.get(k) for k in ("id", "company", "job_title", "status", "date_applied",
                                                         "created_at", "job_url", "location")}}


class ApplicationIndex:
    """The user's applications, ready to be asked "is this job one of them?" for many jobs (the feed's candidates)."""

    def __init__(self, applications: list[dict], now: datetime | None = None):
        self.now = now or datetime.now(timezone.utc)
        self.by_posting: dict[str, list[dict]] = {}
        self.by_employer: dict[str, list[tuple[dict, _Title]]] = {}
        for app in applications:
            key = _posting(app)
            if key:
                self.by_posting.setdefault(key, []).append(app)
            first = employer_key(app.get("company", "")).split()[:1]
            if first:
                self.by_employer.setdefault(first[0], []).append((app, title_parts(_title(app), app.get("company", ""))))

    def matches(self, job: dict, now: datetime | None = None) -> list[Match]:
        """Every application this job may be, best first. An application more than _STALE_DAYS from `now`
        (default: when the index was made) is only ever similar, unless it's the same posting."""
        now = now or self.now
        found: dict[str, Match] = {}
        key = _posting(job)
        mine = title_parts(_title(job), job.get("company", ""))
        for app in self.by_posting.get(key, []) if key else []:
            if _one_posting(key, job, app, mine, title_parts(_title(app), app.get("company", ""))):
                found[app["id"]] = Match(app, "same_posting")
        first = employer_key(job.get("company", "")).split()[:1]
        same_first = self.by_employer.get(first[0], []) if first else []
        if same_first:
            for app, theirs in same_first:
                if app["id"] in found or not same_employer(job.get("company", ""), app.get("company", "")):
                    continue
                kind = compare_titles(mine, theirs)
                if kind:
                    if kind != SIMILAR and _stale(app, now):
                        kind = SIMILAR
                    found[app["id"]] = Match(app, kind)
        order = {k: i for i, k in enumerate((*CERTAIN, SIMILAR))}
        return sorted(found.values(), key=lambda m: (order[m.kind], str(m.application.get("created_at") or "")))

    def find(self, job: dict, *, certain_only: bool = False) -> Match | None:
        for match in self.matches(job):
            if match.certain or not certain_only:
                return match
        return None


def duplicate_groups(applications: list[dict]) -> list[list[dict]]:
    """Applications that are certainly one job (same_posting, same_title or same_role, not stale), grouped; each
    group oldest first, groups by their newest application, newest first."""
    index = ApplicationIndex(applications)
    parent = {a["id"]: a["id"] for a in applications}

    def root(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for app in applications:
        for match in index.matches(app, now=_when(app)):
            other = match.application["id"]
            if other != app["id"] and match.certain:
                parent[root(other)] = root(app["id"])
    groups: dict[str, list[dict]] = {}
    for app in applications:
        groups.setdefault(root(app["id"]), []).append(app)
    out = [sorted(g, key=lambda a: str(a.get("created_at") or "")) for g in groups.values() if len(g) > 1]
    return sorted(out, key=lambda g: str(g[-1].get("created_at") or ""), reverse=True)
