from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from job_agent.config import DEFAULT_AMBIGUOUS_TITLES, DEFAULT_TITLE_EXCLUDE, LocationFilterSettings
from job_agent.discover.filters import filter_jobs
from job_agent.discover.greenhouse import GreenhouseFetcher, strip_html
from job_agent.models import ATSType

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "greenhouse_gitlab_jobs.json"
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
def fixture_payload() -> dict:
    return json.loads(FIXTURE_PATH.read_text())


def _mock_client(payload: dict) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "job-agent" in request.headers["User-Agent"]
        return httpx.Response(200, json=payload)

    return httpx.Client(
        transport=httpx.MockTransport(handler),
        headers={"User-Agent": "job-agent/0.1 (test)"},
    )


def test_fetch_jobs_maps_fields(fixture_payload):
    client = _mock_client(fixture_payload)
    fetcher = GreenhouseFetcher(client=client)

    raw_jobs = fetcher.fetch_jobs({"board_token": "gitlab", "name": "GitLab"})

    assert len(raw_jobs) == len(fixture_payload["jobs"])
    first = raw_jobs[0]
    assert first.ats_type == ATSType.GREENHOUSE
    assert first.company == "GitLab"
    assert first.url.startswith("https://")
    assert "<" not in first.description_raw


def test_strip_html_removes_tags_and_entities():
    assert strip_html("<p>Hello &amp; welcome</p>") == "Hello & welcome"


def test_fetch_and_filter_by_keyword(fixture_payload):
    client = _mock_client(fixture_payload)
    fetcher = GreenhouseFetcher(client=client)
    raw_jobs = fetcher.fetch_jobs({"board_token": "gitlab", "name": "GitLab"})

    # the fixture's only "support" titles are senior/manager-level, so they're
    # excluded by the title-exclude filter -- use a keyword that also has a
    # non-senior match to prove keyword filtering itself works.
    filtered = _filter(raw_jobs, keywords=["backend engineer"])

    assert len(filtered) > 0
    assert all("backend engineer" in job.title.lower() for job in filtered)


def test_filter_excludes_senior_titles(fixture_payload):
    client = _mock_client(fixture_payload)
    fetcher = GreenhouseFetcher(client=client)
    raw_jobs = fetcher.fetch_jobs({"board_token": "gitlab", "name": "GitLab"})

    filtered = _filter(raw_jobs, keywords=["support"])

    assert all("senior" not in job.title.lower() for job in filtered)
    assert all("manager" not in job.title.lower() for job in filtered)


def test_user_agent_has_no_contact_details():
    from job_agent.discover.greenhouse import USER_AGENT

    assert "@" not in USER_AGENT
