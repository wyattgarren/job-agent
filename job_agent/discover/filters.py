from __future__ import annotations

import re

from job_agent.config import LocationFilterSettings
from job_agent.discover.base import RawJob

SENIORITY_EXCLUDE_HINTS = [
    "senior",
    "staff",
    "principal",
    "lead",
    "director",
    "manager",
    "vp",
    "head of",
]

# Word-boundary so "Gary, IN" or "Georgian cuisine" never match.
_GA_STATE_RE = re.compile(r"\bga\.?\b|\bgeorgia\b")
_GENERIC_LOCATION_WORDS = {"remote", "hybrid", "onsite", "on-site", "office", "us"}


def matches_keywords(job: RawJob, keywords: list[str]) -> bool:
    if not keywords:
        return True
    haystack = f"{job.title} {job.description_raw}".lower()
    return any(kw.lower() in haystack for kw in keywords)


def _flatten_cities(georgia_cities: dict[str, list[str]]) -> list[str]:
    return [city for cities in georgia_cities.values() for city in cities]


def _mentions_city(location_lower: str, cities: list[str]) -> bool:
    return any(
        re.search(rf"\b{re.escape(city.lower())}\b", location_lower) for city in cities
    )


def _is_remote_us(location_lower: str) -> bool:
    if not location_lower:
        return True
    if location_lower.strip() == "remote":
        return True
    if "remote" in location_lower and (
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

    has_ga = bool(_GA_STATE_RE.search(location_lower))
    if not has_ga:
        return False

    cities = _flatten_cities(location_filter.georgia_cities)
    if _mentions_city(location_lower, cities):
        return True

    return location_filter.accept_bare_georgia and _is_bare_georgia(location_lower, has_ga)


def matches_seniority(job: RawJob) -> bool:
    title_lower = job.title.lower()
    return not any(hint in title_lower for hint in SENIORITY_EXCLUDE_HINTS)


def filter_jobs(
    jobs: list[RawJob],
    *,
    keywords: list[str],
    location_filter: LocationFilterSettings,
) -> list[RawJob]:
    return [
        job
        for job in jobs
        if matches_keywords(job, keywords)
        and matches_location(job, location_filter)
        and matches_seniority(job)
    ]


def dedupe_against_existing(jobs: list[RawJob], existing_urls: set[str]) -> list[RawJob]:
    return [job for job in jobs if job.url not in existing_urls]
