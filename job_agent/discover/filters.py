from __future__ import annotations

import re

from job_agent.config import LocationFilterSettings
from job_agent.discover.base import RawJob
from job_agent.models import ATSType

# Word-boundary so "Gary, IN" or "Georgian cuisine" never match.
_GA_STATE_RE = re.compile(r"\bga\.?\b|\bgeorgia\b")
_GENERIC_LOCATION_WORDS = {"remote", "virtual", "hybrid", "onsite", "on-site", "office", "us"}

_US_STATE_ABBREVIATIONS = {
    "al", "ak", "az", "ar", "ca", "co", "ct", "de", "fl", "ga", "hi", "id", "il", "in", "ia",
    "ks", "ky", "la", "me", "md", "ma", "mi", "mn", "ms", "mo", "mt", "ne", "nv", "nh", "nj",
    "nm", "ny", "nc", "nd", "oh", "ok", "or", "pa", "ri", "sc", "sd", "tn", "tx", "ut", "vt",
    "va", "wa", "wv", "wi", "wy",
}
_OTHER_STATE_RE = re.compile(r",\s*([a-z]{2})\b")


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
    if any(kw.lower() in title_lower for kw in keywords):
        return True
    if any(amb.lower() in title_lower for amb in ambiguous_titles):
        return any(kw.lower() in job.description_raw.lower() for kw in keywords)
    return False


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
    return any(kw.lower() in title_lower for kw in it_keywords)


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

    if location_filter.accept_remote_us and job.remote and _is_remote_us(location_lower):
        return True

    # Check for a known city name first, independent of whether "GA"/
    # "Georgia" also literally appears -- real postings often name a
    # configured city without repeating the state (e.g. "Main Grady
    # Campus (Downtown Atlanta)", "East Atlanta"), and requiring both
    # wrongly rejected those. Only the bare-Georgia-with-no-city
    # acceptance path below still needs the explicit state marker, since
    # there's no city there to anchor on.
    cities = _flatten_cities(location_filter.georgia_cities)
    if _mentions_city(location_lower, cities) and not _mentions_other_state(location_lower):
        return True

    has_ga = bool(_GA_STATE_RE.search(location_lower))
    if not has_ga:
        return False

    return location_filter.accept_bare_georgia and _is_bare_georgia(location_lower, has_ga)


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


def matches_title_exclude(
    job: RawJob, title_exclude: list[str], title_exclude_override: list[str] = ()
) -> bool:
    title_lower = job.title.lower()
    override_hit = any(ov.lower() in title_lower for ov in title_exclude_override)
    for term in title_exclude:
        term_lower = term.lower()
        is_seniority = term_lower in _SENIORITY_EXCLUDE_TERMS
        if override_hit and not is_seniority:
            continue
        if term_lower in _WORD_BOUNDARY_EXCLUDE_TERMS:
            if _letter_boundary_match(term_lower, title_lower):
                return False
        elif term_lower in title_lower:
            return False
    return True


def filter_jobs(
    jobs: list[RawJob],
    *,
    keywords: list[str],
    location_filter: LocationFilterSettings,
    ambiguous_titles: list[str],
    title_exclude: list[str],
    title_exclude_override: list[str] = (),
) -> list[RawJob]:
    return [
        job
        for job in jobs
        if (
            matches_series_or_it_keywords(job, keywords)
            if job.ats_type == ATSType.USAJOBS
            else matches_keywords(job, keywords, ambiguous_titles)
        )
        and (job.location_prefiltered or matches_location(job, location_filter))
        and matches_title_exclude(job, title_exclude, title_exclude_override)
    ]


def dedupe_against_existing(jobs: list[RawJob], existing_urls: set[str]) -> list[RawJob]:
    return [job for job in jobs if job.url not in existing_urls]
