from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from job_agent.config import DEFAULT_AMBIGUOUS_TITLES, DEFAULT_TITLE_EXCLUDE, LocationFilterSettings
from job_agent.discover.filters import filter_jobs
from job_agent.discover.smartrecruiters import SmartRecruitersFetcher, smartrecruiters_location
from job_agent.models import ATSType

FIXTURES = Path(__file__).parent / "fixtures"
LIST_PAYLOAD = json.loads((FIXTURES / "smartrecruiters_postings.json").read_text())
DETAIL_PAYLOAD = json.loads((FIXTURES / "smartrecruiters_posting_detail.json").read_text())
SOURCE = {
    "board_token": "ExampleStaffing",
    "name": "Example Staffing",
    "keywords": ["help desk", "desktop support"],
}


def _fetcher(list_pages=None, detail_status=200, seen=None) -> SmartRecruitersFetcher:
    pages = list_pages or [LIST_PAYLOAD]

    def handler(request: httpx.Request) -> httpx.Response:
        assert "job-agent" in request.headers["User-Agent"]
        if seen is not None:
            seen.append(request)
        if request.url.path.endswith("/postings"):
            offset = int(request.url.params["offset"])
            index = min(offset // 100, len(pages) - 1)
            return httpx.Response(200, json=pages[index])
        if detail_status != 200:
            return httpx.Response(detail_status)
        posting_id = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, json={**DETAIL_PAYLOAD, "id": posting_id})

    client = httpx.Client(
        transport=httpx.MockTransport(handler), headers={"User-Agent": "job-agent/0.1 (test)"}
    )
    return SmartRecruitersFetcher(client=client, detail_delay=0)


def test_fetch_maps_fields_and_uses_detail():
    raw_jobs = _fetcher().fetch_jobs(SOURCE)
    first = raw_jobs[0]
    assert first.ats_type == ATSType.SMARTRECRUITERS
    assert first.company == "Example Staffing"
    assert first.external_id == "744000012345678"
    assert first.url == "https://jobs.smartrecruiters.com/ExampleStaffing/744000012345678"
    assert first.location == "Atlanta, GA"
    assert first.remote is False
    assert "Active Directory" in first.description_raw
    assert "CompTIA A+" in first.description_raw
    assert "<" not in first.description_raw


def test_only_title_matches_get_a_detail_call():
    seen: list[httpx.Request] = []
    raw_jobs = _fetcher(seen=seen).fetch_jobs(SOURCE)
    detail_paths = [r.url.path for r in seen if not r.url.path.endswith("/postings")]
    assert len(detail_paths) == 2  # help desk + desktop support, not forklift
    assert not any(p.endswith("744000011112222") for p in detail_paths)
    # The forklift posting is still returned so expiry sees the full listing.
    forklift = next(j for j in raw_jobs if j.title == "Forklift Operator")
    assert forklift.description_raw == ""
    assert forklift.url == "https://jobs.smartrecruiters.com/ExampleStaffing/744000011112222"


def test_failed_detail_call_fails_the_whole_source():
    # A title match without a description must never be returned: it
    # would be scored on its title alone and never refilled.
    with pytest.raises(httpx.HTTPStatusError):
        _fetcher(detail_status=500).fetch_jobs(SOURCE)


def test_url_is_stable_whether_or_not_detail_was_fetched():
    # URL is the dedupe key: the same posting must get the same URL from
    # a run that fetched its detail and one that didn't.
    with_detail = _fetcher().fetch_jobs(SOURCE)
    without_detail = _fetcher().fetch_jobs({**SOURCE, "keywords": ["no such title"]})
    urls_with = {j.external_id: j.url for j in with_detail}
    urls_without = {j.external_id: j.url for j in without_detail}
    assert urls_with == urls_without


def test_remote_location():
    raw_jobs = _fetcher().fetch_jobs(SOURCE)
    remote = next(j for j in raw_jobs if j.title == "Desktop Support Analyst")
    assert remote.remote is True
    assert remote.location == "Remote, US (Boise, ID)"


def test_smartrecruiters_location_variants():
    assert smartrecruiters_location({"city": "Macon", "region": "GA"}) == "Macon, GA"
    assert smartrecruiters_location({"remote": True, "country": "us"}) == "Remote, US"
    assert smartrecruiters_location({"fullLocation": "Atlanta, GA, United States"}) == "Atlanta, GA, United States"
    assert smartrecruiters_location({}) is None


def test_pages_through_listing():
    page1 = {"totalFound": 150, "content": [{"id": str(i), "name": "Cashier"} for i in range(100)]}
    page2 = {"totalFound": 150, "content": [{"id": str(i), "name": "Cashier"} for i in range(100, 150)]}
    fetcher = _fetcher(list_pages=[page1, page2])
    raw_jobs = fetcher.fetch_jobs(SOURCE)
    assert len(raw_jobs) == 150
    assert fetcher.truncated is False


def test_max_postings_marks_truncated():
    page = {"totalFound": 5000, "content": [{"id": str(i), "name": "Cashier"} for i in range(100)]}
    fetcher = _fetcher(list_pages=[page])
    raw_jobs = fetcher.fetch_jobs({**SOURCE, "max_postings": 200})
    assert len(raw_jobs) == 200
    assert fetcher.truncated is True


def test_search_params_are_passed_through():
    seen: list[httpx.Request] = []
    _fetcher(seen=seen).fetch_jobs({**SOURCE, "search_params": {"country": "us"}})
    list_request = next(r for r in seen if r.url.path.endswith("/postings"))
    assert list_request.url.params["country"] == "us"
    assert list_request.url.params["limit"] == "100"


def test_fetch_then_filter():
    filtered = filter_jobs(
        _fetcher().fetch_jobs(SOURCE),
        keywords=SOURCE["keywords"],
        location_filter=LocationFilterSettings(georgia_cities={"metro_atlanta": ["Atlanta"]}),
        ambiguous_titles=DEFAULT_AMBIGUOUS_TITLES,
        title_exclude=DEFAULT_TITLE_EXCLUDE,
    )
    titles = {j.title for j in filtered}
    assert "IT Help Desk Technician" in titles
    assert "Desktop Support Analyst" in titles  # remote US
    assert "Forklift Operator" not in titles


def test_list_http_error_is_raised_for_pipeline_retry():
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    with pytest.raises(httpx.HTTPStatusError):
        SmartRecruitersFetcher(client=client, detail_delay=0).fetch_jobs(SOURCE)
