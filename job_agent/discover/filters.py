from __future__ import annotations

import re

from job_agent.config import LocationFilterSettings
from job_agent.discover.base import REMOTE, RawJob
from job_agent.models import ATSType, Job, JobTrack

# Word-boundary so "Gary, IN" or "Georgian cuisine" never match.
_GA_STATE_RE = re.compile(r"\bga\.?\b|\bgeorgia\b")
_GENERIC_LOCATION_WORDS = {"remote", "virtual", "hybrid", "onsite", "on-site", "office", "us", "usa", "united states"}

_US_STATE_ABBREVIATIONS = {
    "al", "ak", "az", "ar", "ca", "co", "ct", "de", "fl", "ga", "hi", "id", "il", "in", "ia",
    "ks", "ky", "la", "me", "md", "ma", "mi", "mn", "ms", "mo", "mt", "ne", "nv", "nh", "nj",
    "nm", "ny", "nc", "nd", "oh", "ok", "or", "pa", "ri", "sc", "sd", "tn", "tx", "ut", "vt",
    "va", "wa", "wv", "wi", "wy",
}
_OTHER_STATE_RE = re.compile(r",\s*([a-z]{2})\b")


def names_georgia(location_lower: str) -> bool:
    return bool(_GA_STATE_RE.search(location_lower))


def _mentions_other_state(location_lower: str) -> bool:
    """True if a non-Georgia US state abbreviation appears in the
    common "City, ST" comma format -- e.g. "Gainesville, FL" or
    "Smyrna, TN" -- used to stop a configured city name from matching
    when a different state is explicitly named, even though the city
    name itself is shared with a real Georgia city."""
    return any(
        m.group(1) in _US_STATE_ABBREVIATIONS and m.group(1) != "ga"
        for m in _OTHER_STATE_RE.finditer(location_lower)
    )


def matches_keywords(job: RawJob, keywords: list[str], ambiguous_titles: list[str]) -> bool:
    """Match against the TITLE first -- this avoids an LLM scoring call on
    jobs that only incidentally mention a keyword somewhere in a large JD
    body (e.g. a Drupal Developer posting that happens to say "technical
    support" once). Only fall back to the description when the title
    itself doesn't rule the role in or out (e.g. "Systems Analyst" could
    be anything)."""
    if not keywords:
        return True
    title_lower = job.title.lower()
    if any(keyword_in_text(kw, title_lower) for kw in keywords):
        return True
    if any(amb.lower() in title_lower for amb in ambiguous_titles):
        description_lower = job.description_raw.lower()
        return any(keyword_in_text(kw, description_lower) for kw in keywords)
    return False


def keyword_in_text(keyword: str, text_lower: str) -> bool:
    """Keyword must start at a word start: short keywords like "IT
    Analyst" or "IS Technician" would otherwise match inside "Credit
    Analyst" or "Analysis Technician". Only the start is anchored, so
    plurals ("IT Technicians") still match."""
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(keyword.lower())}", text_lower))


def matches_series_or_it_keywords(job: RawJob, it_keywords: list[str]) -> bool:
    """USAJOBS-only gate, used INSTEAD OF matches_keywords -- that
    function's ambiguous-title/description fallback is exactly what let
    non-IT postings like "Contract Specialist" (an ambiguous title) reach
    scoring on incidental boilerplate mentions. Here a posting passes if
    its series is 2210 (IT Management) regardless of title wording (so a
    real 2210 posting titled e.g. "Cybersecurity Specialist" with no
    listed keyword still gets through), OR its title itself names an IT
    keyword (covering a 2210-adjacent posting whose series code wasn't
    captured by the API response)."""
    if "2210" in job.job_series:
        return True
    title_lower = job.title.lower()
    return any(keyword_in_text(kw, title_lower) for kw in it_keywords)


def matches_sales_title(job: RawJob, sales_keywords: list[str]) -> bool:
    """Sales track gate: TITLE ONLY, whole words. No description fallback
    -- almost every job description mentions "sales" or "customers"
    somewhere, and each match costs an LLM scoring call. Whole words so
    a short keyword like "SDR" or "AE" never matches inside another word."""
    return has_whole_word(job.title, sales_keywords)


def has_whole_word(title: str, terms: list[str]) -> bool:
    title_lower = title.lower()
    return any(
        re.search(rf"(?<![a-z0-9]){re.escape(term.lower())}(?![a-z0-9])", title_lower)
        for term in terms
    )


# A bare number in ot_title_exclude is a job level only right after the job's
# own name or a level word: "Technician 3", not "Shift 3" or "3 openings".
_LEVEL_BEFORE = (
    r"(?:technicians?|techs?|specialists?|spec|engineers?|analysts?|splicers?|installers?|apprentices?"
    r"|administrators?|level|lvl|tier|grade)"
)


def is_excluded_ot_title(title: str, terms: list[str]) -> bool:
    if has_whole_word(title, [t for t in terms if not t.isdigit()]):
        return True
    return any(
        re.search(
            rf"\b{_LEVEL_BEFORE}[\s,(-]*{term}(?![a-z0-9/]|\s*(?:x|days?|nights?|shifts?|openings?|positions?)\b)",
            title.lower(),
        )
        for term in terms
        if term.isdigit()
    )


# A title with one word from each list is an entry-level AI job, e.g.
# "Full-Time AI Native Analyst" or "Associate AI Engineer". "AI Engineer"
# or "AI Consultant" alone is not enough: those are mostly mid-level (one
# Accenture search listed about 130 AI titles, and 1 was entry-level), and each
# match costs an LLM scoring call. "Automation" alone isn't an AI word:
# "Automation Engineer I" is usually a factory controls job, so office
# automation titles are spelled out in ai_keywords instead.
_AI_TOPIC_TERMS = [
    "AI", "GenAI", "Artificial Intelligence", "Machine Learning", "LLM", "Agentic",
    "Forward Deployed",
]
_AI_ENTRY_TERMS = [
    "Entry Level", "Entry-Level", "Early Career", "Early Talent", "New Grad", "New Graduate",
    "Graduate", "Campus", "Junior", "Jr", "Associate", "Analyst", "Apprentice", "Trainee",
    "Engineer I", "Engineer 1",
]


def title_phrases(source_cfg: dict) -> list[str]:
    """The plain title phrases a source looks for, for fetchers that
    pre-filter by title. AI titles have their own rule (matches_ai_title)."""
    lists = ("keywords", "sales_keywords", "ot_keywords")
    return [phrase for name in lists for phrase in source_cfg.get(name) or []]


def matches_ai_title(title: str, ai_keywords: list[str]) -> bool:
    """AI track gate: TITLE ONLY, whole words. Passes on one of the
    source's ai_keywords phrases, or on an AI word plus an entry-level
    word. A source with no ai_keywords never matches. Fetchers that
    pre-filter by title call this too, so both steps agree."""
    if not ai_keywords:
        return False
    return has_whole_word(title, ai_keywords) or (
        has_whole_word(title, _AI_TOPIC_TERMS) and has_whole_word(title, _AI_ENTRY_TERMS)
    )


def classify_track(
    job: RawJob,
    keywords: list[str],
    ambiguous_titles: list[str],
    sales_keywords: list[str] = (),
    ai_keywords: list[str] = (),
    ot_keywords: list[str] = (),
) -> JobTrack | None:
    """Which track a posting belongs to, or None to drop it.

    The IT gate runs before sales and AI. A title that names a sales
    keyword is sales before the IT description fallback gets a say --
    otherwise "Sales Representative" (an ambiguous "Representative"
    title) would count as IT just because the description says
    "technical support" once. A source with no sales_keywords never
    yields a sales job, so IT-only boards behave exactly as before. The
    AI title gate comes after both, and also before the IT fallback. The
    controls and networks trial goes first of all, on the few boards that list it:
    its phrases are narrower, and "Controls Systems Technician" contains
    the IT phrase "Systems Technician"."""
    if job.ats_type == ATSType.USAJOBS:
        return JobTrack.IT if matches_series_or_it_keywords(job, keywords) else None
    if has_whole_word(job.title, list(ot_keywords)):
        return JobTrack.OT
    title_lower = job.title.lower()
    if keywords and any(keyword_in_text(kw, title_lower) for kw in keywords):
        return JobTrack.IT
    if sales_keywords and matches_sales_title(job, list(sales_keywords)):
        return JobTrack.SALES
    if matches_ai_title(job.title, list(ai_keywords)):
        return JobTrack.AI
    # A board with only sales, AI or OT keywords must not fall through to
    # matches_keywords, which treats an empty keyword list as "keep all".
    if (keywords or not (sales_keywords or ai_keywords or ot_keywords)) and matches_keywords(job, keywords, ambiguous_titles):
        return JobTrack.IT
    return None


_OTHER_STATE_NAMES = [
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut",
    "delaware", "florida", "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas",
    "kentucky", "louisiana", "maine", "maryland", "massachusetts", "michigan", "minnesota",
    "mississippi", "missouri", "montana", "nebraska", "nevada", "new hampshire", "new jersey",
    "new mexico", "new york", "north carolina", "north dakota", "ohio", "oklahoma", "oregon",
    "pennsylvania", "rhode island", "south carolina", "south dakota", "tennessee", "texas",
    "utah", "vermont", "virginia", "washington", "west virginia", "wisconsin", "wyoming",
]
_OTHER_STATE_NAME_RE = re.compile(
    r"(?<![a-z])(" + "|".join(re.escape(n) for n in _OTHER_STATE_NAMES) + r")(?![a-z])"
)


# Countries (and Workday's three-letter codes for them) that show up on
# global boards. The country Georgia is left out on purpose, and "mexico"
# must not match "New Mexico".
_FOREIGN_COUNTRY_RE = re.compile(
    r"(?<![a-z])(?:argentina|australia|austria|belgium|brazil|bulgaria|canada|chile|china|"
    r"colombia|costa rica|croatia|czechia|czech republic|denmark|egypt|finland|france|germany|"
    r"greece|hong kong|hungary|india|indonesia|ireland|israel|italy|japan|kenya|malaysia|malta|"
    r"(?<!new )mexico|netherlands|new zealand|nigeria|norway|pakistan|philippines|poland|"
    r"portugal|romania|saudi arabia|serbia|singapore|slovakia|south africa|south korea|spain|"
    r"sweden|switzerland|taiwan|thailand|turkey|ukraine|united arab emirates|united kingdom|"
    r"uruguay|vietnam)(?![a-z])"
)
_COUNTRY_CODES = (
    "arg|aus|bra|can|che|chl|chn|col|cri|cze|deu|esp|fra|gbr|hkg|hun|ind|irl|isr|ita|jpn|mex|"
    "mys|nld|nzl|phl|pol|prt|rou|sgp|swe|tur|twn|ukr|zaf"
)
# Only as the first or last part of the text ("IND-Pune-...", "MEXICO
# CITY, MEX"): in the middle, "Can" or "Col" could be anything.
_COUNTRY_CODE_RE = re.compile(rf"^(?:{_COUNTRY_CODES})\s*-|,\s*(?:{_COUNTRY_CODES})$")
# A state written as a state: "Dallas, Texas", "OHIO VIRTUAL, USA" or
# "USA-KY-Louisville". A state name anywhere else is left alone, since
# Georgia has places like Washington County and Virginia Avenue.
_STATE_NAMES = "|".join(re.escape(n) for n in _OTHER_STATE_NAMES)
_WRITTEN_OUT_STATE_RE = re.compile(rf",\s*(?:{_STATE_NAMES})(?:,\s*(?:usa?|united states))?\s*(?:[-(].*)?$|^(?:{_STATE_NAMES}) virtual\b")
# "US TX Irving 1 DC1", how QTS and Convergint write their sites.
_US_SPACE_STATE_RE = re.compile(r"^us ([a-z]{2}) ")
_USA_DASH_STATE_RE = re.compile(rf"^usa?\s*-\s*(?:([a-z]{{2}})|(?:{_STATE_NAMES}))\s*(?:-|$)")


def names_place_outside_georgia(location: str) -> bool:
    """True if the text clearly names another country or US state. Used on
    boards that list facility names, where text we can't place is kept as
    "unverified": Manila or Dallas isn't unknown, it's somewhere else."""
    text = location.lower().strip()
    if _GA_STATE_RE.search(text):
        return False
    if _FOREIGN_COUNTRY_RE.search(text) or _COUNTRY_CODE_RE.search(text):
        return True
    if _mentions_other_state(text) or _WRITTEN_OUT_STATE_RE.search(text):
        return True
    spaced = _US_SPACE_STATE_RE.search(text)
    if spaced and spaced.group(1) in _US_STATE_ABBREVIATIONS:
        return True
    dash = _USA_DASH_STATE_RE.search(text)
    return bool(dash) and (dash.group(1) is None or dash.group(1) in _US_STATE_ABBREVIATIONS)


def is_other_state_territory(job: RawJob, location_filter: LocationFilterSettings) -> bool:
    """Sales track only. Sales roles are usually tied to a territory, and
    big boards post "Remote - Ohio, USA" or "Account Executive - Florida"
    that only hire people living there. The IT location check calls those
    remote-US, so a sales posting that names another state (in its title
    or location) and no Georgia place is dropped here."""
    text = f"{job.title} | {job.location or ''}".lower()
    other = bool(_OTHER_STATE_NAME_RE.search(text)) or _mentions_other_state(text)
    if not other:
        return False
    names_georgia = bool(_GA_STATE_RE.search(text)) or _mentions_city(
        text, _flatten_cities(location_filter.georgia_cities)
    )
    return not names_georgia


def _flatten_cities(georgia_cities: dict[str, list[str]]) -> list[str]:
    return [city for cities in georgia_cities.values() for city in cities]


def _mentions_city(location_lower: str, cities: list[str]) -> bool:
    return any(
        re.search(rf"\b{re.escape(city.lower())}\b", location_lower) for city in cities
    )


def _is_remote_us(location_lower: str) -> bool:
    # "virtual" is treated the same as "remote" -- Workday's own
    # remoteType facet uses "Virtual" as its fully-remote label.
    if not location_lower:
        return True
    if location_lower.strip() in {"remote", "virtual"}:
        return True
    if ("remote" in location_lower or "virtual" in location_lower) and (
        "united states" in location_lower
        or re.search(r"\busa?\b", location_lower)
    ):
        return True
    return False


_REMOTE_WORD_RE = re.compile(r"(?<![a-z])(?:remote|virtual|work from home)(?![a-z])")
# Wording that says there is also an office: "Hybrid/Remote", "Atlanta, GA
# or Remote", "Remote Eligible". ", OR" is Oregon ("Remote, OR"), so "or"
# doesn't count after a comma.
_OFFICE_TOO_RE = re.compile(
    r"\bhybrid\b|\bon-?\s?site\b|\bin[- ](?:office|person)\b|\b(?:eligible|optional|option|flexible|friendly)\b"
    r"|(?<!,)\sor\s|/"
)
# "(Remote)", "(100% Remote, US)", "... - Remote" or "Remote - ...". Not
# "Remote Support Technician" or "Remote Desktop", which are the work itself.
_REMOTE_TITLE_RE = re.compile(
    r"\((?:fully |100% )?remote(?:\W+(?:usa?|united states|ga|georgia))?\)"
    r"|[-\u2013\u2014|,:]\s*(?:fully |100% )?remote(?:\W+(?:usa?|united states))?\s*$"
    r"|^(?:fully |100% )?remote\s*[-\u2013\u2014|:]"
)


def mentions_remote(text: str) -> bool:
    return bool(_REMOTE_WORD_RE.search(text.lower()))


def _is_remote_place(place_lower: str) -> bool:
    return mentions_remote(place_lower) and not _OFFICE_TOO_RE.search(place_lower)


def is_fully_remote(job: RawJob) -> bool:
    """True for a job with no office to go to. The source's own workplace
    field decides when there is one; otherwise the title and location
    wording does. Hybrid is never remote, and neither is a job that also
    lists an office ("Atlanta, GA; Remote")."""
    if job.workplace:
        return job.workplace == REMOTE
    return reads_as_remote(job.title, job.location)


def reads_as_remote(title: str, location: str | None) -> bool:
    """is_fully_remote by wording alone, for rows with no workplace field."""
    if _REMOTE_TITLE_RE.search(title.lower()):
        return True
    places = [p for p in (location or "").lower().split(";") if p.strip()]
    return bool(places) and all(_is_remote_place(p) for p in places)


def is_stored_job_remote(job: Job) -> bool:
    """is_fully_remote for a job already in the database. Jobs stored before
    Dec 2026 have no workplace label, only the remote flag: if the location doesn't mention remote, the flag came
    from the source's own workplace field."""
    if job.workplace:
        return job.workplace == REMOTE
    if job.remote and not mentions_remote(job.location or ""):
        return True
    return reads_as_remote(job.title, job.location)


def _is_bare_georgia(location_lower: str, has_ga: bool) -> bool:
    """True when the location names Georgia/GA but no specific city at all
    (e.g. just "Georgia", or "Remote, GA") -- distinct from naming some
    other, unlisted Georgia city like "Savannah, GA"."""
    if not has_ga:
        return False
    remainder = _GA_STATE_RE.sub(" ", location_lower)
    tokens = re.split(r"[,\-;/()]", remainder)
    meaningful = [t.strip() for t in tokens if t.strip() and t.strip() not in _GENERIC_LOCATION_WORDS]
    return len(meaningful) == 0


def matches_location(job: RawJob, location_filter: LocationFilterSettings) -> bool:
    location_lower = (job.location or "").lower()

    if not location_filter.accept_remote_us:
        if is_fully_remote(job):
            return False
        if not job.workplace:
            # "Austin, TX; Remote, GA" has an office, but not in Georgia.
            location_lower = ";".join(p for p in location_lower.split(";") if not _is_remote_place(p))

    if location_filter.accept_remote_us and job.remote and _is_remote_us(location_lower):
        return True

    # Check for a known city name first, independent of whether "GA"/
    # "Georgia" also literally appears -- real postings often name a
    # configured city without repeating the state (e.g. "Main Grady
    # Campus (Downtown Atlanta)", "East Atlanta"), and requiring both
    # wrongly rejected those. Only the bare-Georgia-with-no-city
    # acceptance path below still needs the explicit state marker, since
    # there's no city there to anchor on.
    # A posting open in several places ("Atlanta, GA; Denver, CO") is
    # checked one place at a time, so Denver doesn't rule out Atlanta.
    # Dallas, Gainesville and Athens are Georgia cities too, so "Dallas,
    # Texas" and "Athens, Greece" have to be ruled out by name.
    cities = _flatten_cities(location_filter.georgia_cities)
    if any(
        _mentions_city(place, cities) and not names_place_outside_georgia(place)
        for place in location_lower.split(";")
    ):
        return True

    # Also one place at a time: NinjaOne lists the states a remote job is
    # open in ("Florida, USA; Georgia, USA; Maine, USA").
    return location_filter.accept_bare_georgia and any(
        _is_bare_georgia(place, bool(_GA_STATE_RE.search(place)))
        for place in location_lower.split(";")
    )


# Seniority/level terms must always apply, even when a
# title_exclude_override phrase matches -- only the non-seniority
# (clinical/domain) exclude terms are skippable. Hardcoded rather than
# config-driven: it's a property of *which existing terms mean "level",
# not "wrong role"*, not something that varies per deployment.
_SENIORITY_EXCLUDE_TERMS = {
    "senior", "sr.", "sr", "staff", "lead", "manager", "director", "vp", "head of",
    "principal", "chief", "supervisor",
}

# Terms needing \b-safe matching -- plain substring would false-positive
# mid-word (e.g. "sr" inside "disruption"). Other short terms (VP, SME)
# stay on substring matching deliberately: VP already relies on matching
# inside "AVP", and converting the whole list would silently change that.
_WORD_BOUNDARY_EXCLUDE_TERMS = {"sr"}


def _letter_boundary_match(term: str, title_lower: str) -> bool:
    # Lookaround on *letters* specifically, not \b -- \b doesn't fire
    # between two non-word chars (e.g. the period in "Sr."), so a plain
    # \b-wrapped pattern would wrongly stop matching other terms that end
    # in punctuation. This only cares whether the char adjacent to the
    # term is a letter, which handles "Sr " / "Sr," / "Sr-" etc.
    pattern = rf"(?<![a-z]){re.escape(term)}(?![a-z])"
    return bool(re.search(pattern, title_lower))


def title_exclude_hit(
    job: RawJob, title_exclude: list[str], title_exclude_override: list[str] = ()
) -> str | None:
    """The first exclude term that rules this title out, or None."""
    title_lower = job.title.lower()
    override_hit = any(ov.lower() in title_lower for ov in title_exclude_override)
    for term in title_exclude:
        term_lower = term.lower()
        is_seniority = term_lower in _SENIORITY_EXCLUDE_TERMS
        if override_hit and not is_seniority:
            continue
        if term_lower in _WORD_BOUNDARY_EXCLUDE_TERMS:
            if _letter_boundary_match(term_lower, title_lower):
                return term
        elif term_lower in title_lower:
            return term
    return None


def matches_title_exclude(
    job: RawJob, title_exclude: list[str], title_exclude_override: list[str] = ()
) -> bool:
    """True when no exclude term rules the title out."""
    return title_exclude_hit(job, title_exclude, title_exclude_override) is None


def filter_jobs(
    jobs: list[RawJob],
    *,
    keywords: list[str],
    location_filter: LocationFilterSettings,
    ambiguous_titles: list[str],
    title_exclude: list[str],
    title_exclude_override: list[str] = (),
    sales_keywords: list[str] = (),
    sales_title_exclude: list[str] = (),
    ai_keywords: list[str] = (),
    ai_title_exclude: list[str] = (),
    ot_keywords: list[str] = (),
    ot_title_exclude: list[str] = (),
) -> list[RawJob]:
    """Keep the postings that pass the keyword, location and title-exclude
    checks, and tag each with its track. Sales postings also have to pass
    sales_title_exclude (retail floor and other non-career sales jobs),
    AI postings ai_title_exclude, and controls/networks postings ot_title_exclude."""
    kept = []
    for job in jobs:
        track = classify_track(job, keywords, ambiguous_titles, sales_keywords, ai_keywords, ot_keywords)
        if track is None:
            continue
        if not location_filter.accept_remote_us and is_fully_remote(job):
            continue  # also for prefiltered jobs: the fetcher may only know the city
        if not (job.location_prefiltered or matches_location(job, location_filter)):
            continue
        excludes = title_exclude
        if track == JobTrack.AI and has_whole_word(job.title, _AI_ENTRY_TERMS):
            # "Developer" is excluded because it's rarely entry-level IT,
            # but "Junior AI Developer" says that it is.
            excludes = [term for term in title_exclude if term.lower() != "developer"]
        if not matches_title_exclude(job, excludes, title_exclude_override):
            continue
        if track == JobTrack.AI and has_whole_word(job.title, ai_title_exclude):
            continue
        if track == JobTrack.OT and is_excluded_ot_title(job.title, ot_title_exclude):
            continue
        if track == JobTrack.SALES and (
            not matches_title_exclude(job, sales_title_exclude)
            or is_other_state_territory(job, location_filter)
        ):
            continue
        job.track = track
        kept.append(job)
    return kept


def dedupe_against_existing(jobs: list[RawJob], existing_urls: set[str]) -> list[RawJob]:
    return [job for job in jobs if job.url not in existing_urls]
