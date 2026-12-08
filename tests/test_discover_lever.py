from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from job_agent.config import DEFAULT_AMBIGUOUS_TITLES, DEFAULT_TITLE_EXCLUDE, LocationFilterSettings
from job_agent.discover.filters import filter_jobs
from job_agent.discover.lever import LeverFetcher
from job_agent.models import ATSType

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "lever_ans_postings.json"
DEFAULT_LOCATION_FILTER = LocationFilterSettings()


def _filter(raw_jobs, keywords):
    return filter_jobs(
        raw_jobs,
        keywords=keywords,
        location_filter=DEFAULT_LOCATION_FILTER,
        ambiguous_titles=DEFAULT_AMBIGUOUS_TITLES,
        title_exclude=DEFAULT_TITLE_EXCLUDE,
    )


@pytest.fixture
def fixture_payload() -> list[dict]:
    return json.loads(FIXTURE_PATH.read_text())


def _mock_client(payload: list[dict]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "job-agent" in request.headers["User-Agent"]
        return httpx.Response(200, json=payload)

    return httpx.Client(
        transport=httpx.MockTransport(handler),
        headers={"User-Agent": "job-agent/0.1 (test)"},
    )


def test_fetch_jobs_maps_fields(fixture_payload):
    client = _mock_client(fixture_payload)
    fetcher = LeverFetcher(client=client)

    raw_jobs = fetcher.fetch_jobs({"board_token": "ans", "name": "ANS"})

    assert len(raw_jobs) == len(fixture_payload)
    first = raw_jobs[0]
    assert first.ats_type == ATSType.LEVER
    assert first.company == "ANS"
    assert first.url.startswith("https://jobs.lever.co/")
    assert first.location == "Raleigh, NC"
    assert first.remote is False
    assert "<" not in first.description_raw


def test_fetch_jobs_marks_remote_from_workplace_type(fixture_payload):
    client = _mock_client(fixture_payload)
    fetcher = LeverFetcher(client=client)

    raw_jobs = fetcher.fetch_jobs({"board_token": "ans", "name": "ANS"})

    remote_job = next(j for j in raw_jobs if j.title == "IT Support Technician")
    assert remote_job.remote is True


def test_fetch_and_filter_by_keyword(fixture_payload):
    client = _mock_client(fixture_payload)
    fetcher = LeverFetcher(client=client)
    raw_jobs = fetcher.fetch_jobs({"board_token": "ans", "name": "ANS"})

    filtered = _filter(raw_jobs, keywords=["IT support", "help desk"])

    assert len(filtered) == 1
    assert filtered[0].title == "IT Support Technician"


def test_filter_excludes_senior_titles(fixture_payload):
    client = _mock_client(fixture_payload)
    fetcher = LeverFetcher(client=client)
    raw_jobs = fetcher.fetch_jobs({"board_token": "ans", "name": "ANS"})

    # "engineering" matches "Senior Director, Engineering" by title
    # directly, but the title-exclude list must still rule it out.
    filtered = _filter(raw_jobs, keywords=["engineering"])

    assert not any(j.title == "Senior Director, Engineering" for j in filtered)
    assert all("senior" not in job.title.lower() for job in filtered)
    assert all("director" not in job.title.lower() for job in filtered)
