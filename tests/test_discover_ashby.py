from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from job_agent.config import DEFAULT_AMBIGUOUS_TITLES, DEFAULT_TITLE_EXCLUDE, LocationFilterSettings
from job_agent.discover.ashby import AshbyFetcher, ashby_job_id, ashby_location
from job_agent.discover.filters import filter_jobs
from job_agent.models import ATSType

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "ashby_job_board.json"


@pytest.fixture
def fixture_payload() -> dict:
    return json.loads(FIXTURE_PATH.read_text())


def _fetch(payload: dict, seen: list | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        assert "job-agent" in request.headers["User-Agent"]
        if seen is not None:
            seen.append(request)
        return httpx.Response(200, json=payload)

    client = httpx.Client(
        transport=httpx.MockTransport(handler), headers={"User-Agent": "job-agent/0.1 (test)"}
    )
    return AshbyFetcher(client=client).fetch_jobs({"board_token": "examplecorp", "name": "ExampleCorp"})


def test_fetch_jobs_hits_public_board_endpoint(fixture_payload):
    seen: list[httpx.Request] = []
    _fetch(fixture_payload, seen)
    assert len(seen) == 1
    assert seen[0].url.host == "api.ashbyhq.com"
    assert seen[0].url.path == "/posting-api/job-board/examplecorp"


def test_fetch_jobs_maps_fields(fixture_payload):
    raw_jobs = _fetch(fixture_payload)
    first = raw_jobs[0]
    assert first.ats_type == ATSType.ASHBY
    assert first.company == "ExampleCorp"
    assert first.external_id == "4b1c6d2e-0a9f-4c55-9a1e-2f3b4c5d6e7f"
    assert first.url.startswith("https://jobs.ashbyhq.com/examplecorp/")
    assert first.location == "Atlanta, GA"
    assert first.remote is False
    assert "help desk" in first.description_raw


def test_fetch_jobs_skips_unlisted_postings(fixture_payload):
    titles = [j.title for j in _fetch(fixture_payload)]
    assert "IT Support Specialist (Internal Referral Only)" not in titles
    assert len(titles) == 4


def test_missing_id_falls_back_to_job_url_uuid(fixture_payload):
    remote_job = next(j for j in _fetch(fixture_payload) if j.title.startswith("Help Desk"))
    assert remote_job.external_id == "9e8d7c6b-5a4f-4e3d-8c2b-1a0f9e8d7c6b"


def test_ashby_job_id_strips_query_string():
    job = {"jobUrl": "https://jobs.ashbyhq.com/acme/abc-123?utm_source=x"}
    assert ashby_job_id(job) == "abc-123"


def test_remote_and_hybrid(fixture_payload):
    by_title = {j.title: j for j in _fetch(fixture_payload)}
    assert by_title["Help Desk Technician (Remote, US)"].remote is True
    # Ashby sets isRemote=true for Hybrid; a hybrid office job isn't remote.
    assert by_title["IT Support Associate (Hybrid)"].remote is False


def test_secondary_locations_are_included(fixture_payload):
    remote_job = next(j for j in _fetch(fixture_payload) if j.title.startswith("Help Desk"))
    assert remote_job.location == "Remote - US; Atlanta, GA"


def test_html_description_used_when_plain_is_empty(fixture_payload):
    remote_job = next(j for j in _fetch(fixture_payload) if j.title.startswith("Help Desk"))
    assert remote_job.description_raw == "Tier 1 support over Zendesk and Slack."


def test_ashby_location_dedupes():
    job = {"location": "Atlanta, GA", "secondaryLocations": [{"location": "Atlanta, GA"}]}
    assert ashby_location(job) == "Atlanta, GA"


def test_fetch_then_filter_keeps_georgia_and_remote_it_jobs(fixture_payload):
    filtered = filter_jobs(
        _fetch(fixture_payload),
        keywords=["IT support", "help desk"],
        location_filter=LocationFilterSettings(georgia_cities={"metro_atlanta": ["Atlanta"]}),
        ambiguous_titles=DEFAULT_AMBIGUOUS_TITLES,
        title_exclude=DEFAULT_TITLE_EXCLUDE,
    )
    titles = {j.title for j in filtered}
    assert "IT Support Specialist" in titles
    assert "Help Desk Technician (Remote, US)" in titles
    assert "Senior Platform Engineer" not in titles


def test_http_error_is_raised_for_pipeline_retry():
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    with pytest.raises(httpx.HTTPStatusError):
        AshbyFetcher(client=client).fetch_jobs({"board_token": "examplecorp"})
