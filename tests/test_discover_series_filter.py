from __future__ import annotations

from job_agent.config import DEFAULT_AMBIGUOUS_TITLES, LocationFilterSettings
from job_agent.discover.base import RawJob
from job_agent.discover.filters import filter_jobs, matches_series_or_it_keywords
from job_agent.models import ATSType

IT_KEYWORDS = ["IT Specialist", "Information Technology", "IT Cybersecurity", "Help Desk", "Service Desk"]
GEORGIA_CITIES = {"metro_atlanta": ["Atlanta"]}


def _job(title: str, ats_type: ATSType = ATSType.USAJOBS, job_series: list[str] = (), description: str = "") -> RawJob:
    return RawJob(
        external_id="1",
        ats_type=ats_type,
        company="Some Agency",
        title=title,
        url="https://www.usajobs.gov/job/1",
        location="Atlanta, Georgia",
        remote=False,
        description_raw=description,
        job_series=list(job_series),
    )


def _filter_one(job: RawJob) -> list[RawJob]:
    return filter_jobs(
        [job],
        keywords=IT_KEYWORDS,
        location_filter=LocationFilterSettings(georgia_cities=GEORGIA_CITIES),
        ambiguous_titles=DEFAULT_AMBIGUOUS_TITLES,
        title_exclude=[],
    )


def test_series_2210_passes_regardless_of_title():
    job = _job("Cybersecurity Specialist", job_series=["2210"])
    assert matches_series_or_it_keywords(job, IT_KEYWORDS) is True
    assert _filter_one(job) == [job]


def test_it_keyword_in_title_passes_without_2210_series():
    job = _job("Help Desk Support", job_series=["0301"])
    assert matches_series_or_it_keywords(job, IT_KEYWORDS) is True
    assert _filter_one(job) == [job]


def test_non_2210_non_it_title_rejected_even_with_boilerplate_keyword_in_description():
    # The description/boilerplate mention must not rescue it -- this is the
    # exact loophole (ambiguous-title -> description fallback) that let
    # "Contract Specialist" reach scoring before this gate existed.
    job = _job(
        "Contract Specialist",
        job_series=["1102"],
        description="Contact the IT help desk for technical difficulties during the application process.",
    )
    assert matches_series_or_it_keywords(job, IT_KEYWORDS) is False
    assert _filter_one(job) == []


def test_police_officer_and_health_technician_rejected():
    for title in ("Police Officer", "Health Technician"):
        job = _job(title, job_series=["0083"])
        assert _filter_one(job) == []


def test_other_ats_types_unaffected_by_series_gate():
    # Non-USAJOBS sources have no concept of series -- filter_jobs must
    # keep using the normal title/ambiguous-title/description matching for
    # them, never the series-or-keyword gate.
    job = _job("Systems Analyst", ats_type=ATSType.GREENHOUSE, description="Provides IT Specialist support.")
    assert _filter_one(job) == [job]


def test_series_2210_with_unresolved_multiple_locations_text_is_rejected():
    # Passing the series gate isn't enough on its own -- the location
    # check still applies. "Multiple Locations" display text with
    # location_prefiltered=False (the fetcher found no Georgia site and no
    # telework eligibility) falls through to the generic text check, which
    # has nothing Georgia/remote to match.
    job = RawJob(
        external_id="1", ats_type=ATSType.USAJOBS, company="Some Agency", title="IT Specialist",
        url="https://www.usajobs.gov/job/1", location="Multiple Locations", remote=False,
        description_raw="", job_series=["2210"], location_prefiltered=False,
    )
    assert _filter_one(job) == []


def test_series_2210_with_resolved_location_bypasses_the_unhelpful_display_text():
    # Mirrors a real telework-eligible/Georgia-site USAJOBS posting the
    # fetcher already resolved as location-eligible from the full
    # PositionLocation breakdown -- "Multiple Locations" text alone would
    # otherwise fail the generic check.
    job = RawJob(
        external_id="1", ats_type=ATSType.USAJOBS, company="Some Agency", title="IT Specialist",
        url="https://www.usajobs.gov/job/1", location="Multiple Locations", remote=False,
        description_raw="", job_series=["2210"], location_prefiltered=True,
    )
    assert _filter_one(job) == [job]
