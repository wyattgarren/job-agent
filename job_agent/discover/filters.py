from __future__ import annotations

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


def matches_keywords(job: RawJob, keywords: list[str]) -> bool:
    if not keywords:
        return True
    haystack = f"{job.title} {job.description_raw}".lower()
    return any(kw.lower() in haystack for kw in keywords)


def matches_location(job: RawJob, location_allow: list[str]) -> bool:
    if not location_allow:
        return True
    if job.remote:
        return True
    if not job.location:
        return False
    location_lower = job.location.lower()
    return any(allowed.lower() in location_lower for allowed in location_allow)


def matches_seniority(job: RawJob) -> bool:
    title_lower = job.title.lower()
    return not any(hint in title_lower for hint in SENIORITY_EXCLUDE_HINTS)


def filter_jobs(
    jobs: list[RawJob],
    *,
    keywords: list[str],
    location_allow: list[str],
) -> list[RawJob]:
    return [
        job
        for job in jobs
        if matches_keywords(job, keywords)
        and matches_location(job, location_allow)
        and matches_seniority(job)
    ]


def dedupe_against_existing(jobs: list[RawJob], existing_urls: set[str]) -> list[RawJob]:
    return [job for job in jobs if job.url not in existing_urls]
