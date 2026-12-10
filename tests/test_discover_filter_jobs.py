from __future__ import annotations

from job_agent.config import LocationFilterSettings
from job_agent.discover.base import RawJob
from job_agent.discover.filters import filter_jobs
from job_agent.models import ATSType

GEORGIA_CITIES = {"metro_atlanta": ["Atlanta", "Marietta"]}


def _job(location: str, location_prefiltered: bool = False, location_verified: bool = True) -> RawJob:
    return RawJob(
        external_id="1",
        ats_type=ATSType.WORKDAY,
        company="Acme",
        title="IT Support Technician",
        url="https://example.com/jobs/1",
        location=location,
        remote=False,
        description_raw="",
        location_verified=location_verified,
        location_prefiltered=location_prefiltered,
    )


def _filter_one(job: RawJob) -> list[RawJob]:
    return filter_jobs(
        [job],
        keywords=["IT Support"],
        location_filter=LocationFilterSettings(georgia_cities=GEORGIA_CITIES),
        ambiguous_titles=[],
        title_exclude=[],
    )


def test_prefiltered_job_survives_unmatched_raw_location():
    # A Workday job whose raw facility name ("Kennestone Hospital") doesn't
    # itself match a configured city -- the fetcher already resolved this
    # via location_aliases and decided to keep it, so filter_jobs must not
    # re-reject it based on the raw text.
    job = _job("Kennestone Hospital", location_prefiltered=True, location_verified=True)
    assert _filter_one(job) == [job]


def test_prefiltered_unverified_job_also_survives():
    # The fetcher-stage "keep anyway, unverified" case (genuinely
    # unresolvable facility name) must also survive -- it's still
    # location_prefiltered=True regardless of location_verified.
    job = _job("Some Unknown Clinic", location_prefiltered=True, location_verified=False)
    assert _filter_one(job) == [job]


def test_non_prefiltered_job_with_unmatched_location_is_dropped():
    # The default (greenhouse/lever) path: no fetcher-side location
    # resolution happened, so the generic matches_location check is the
    # only filter and must still apply normally.
    job = _job("Kennestone Hospital", location_prefiltered=False)
    assert _filter_one(job) == []


def test_non_prefiltered_job_with_matched_location_passes():
    job = _job("Atlanta, GA", location_prefiltered=False)
    assert _filter_one(job) == [job]
