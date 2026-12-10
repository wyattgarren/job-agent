from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from job_agent.config import LocationFilterSettings, Settings
from job_agent.discover import usajobs as usajobs_module
from job_agent.discover.usajobs import UsaJobsFetcher
from job_agent.models import ATSType

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "usajobs_search_response.json"
LOCATION_FILTER = LocationFilterSettings(georgia_cities={"metro_atlanta": ["Atlanta"]})

MINIMAL_CFG = {"job_category_codes": ["2210"], "search_keywords": []}

REAL_SETTINGS = Settings(usajobs_api_key="test-key", usajobs_email="tester@example.com")
NO_CREDS_SETTINGS = Settings(usajobs_api_key=None, usajobs_email=None)


@pytest.fixture(autouse=True)
def _no_real_pacing(monkeypatch):
    monkeypatch.setattr(usajobs_module.time, "sleep", lambda seconds: None)


@pytest.fixture
def fixture_payload() -> dict:
    return json.loads(FIXTURE_PATH.read_text())


def _settings_patch(monkeypatch, settings: Settings) -> None:
    monkeypatch.setattr(usajobs_module, "get_settings", lambda: settings)


def _mock_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_fetch_jobs_maps_fields_and_dedupes_across_passes(monkeypatch, fixture_payload):
    _settings_patch(monkeypatch, REAL_SETTINGS)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json=fixture_payload)

    fetcher = UsaJobsFetcher(client=_mock_client(handler), location_filter=LOCATION_FILTER)
    raw_jobs = fetcher.fetch_jobs(MINIMAL_CFG)

    # 1 term x 2 location modes (hiring paths are combined into one
    # HiringPath=PUBLIC;GRADUATES query, confirmed live that HiringPath IS
    # readable back from the response) = 2 queries, both returning the
    # same 2 items -- must dedupe down to 2 unique jobs, not 4.
    assert calls["n"] == 2
    assert len(raw_jobs) == 2
    assert {j.external_id for j in raw_jobs} == {"784512300", "784512399"}

    job = next(j for j in raw_jobs if j.external_id == "784512300")
    assert job.ats_type == ATSType.USAJOBS
    assert job.company == "Department of Example Agency"
    assert job.title == "IT Specialist (INFOSEC)"
    assert job.url == "https://www.usajobs.gov/job/784512300"
    assert job.location == "Atlanta, Georgia"
    assert "network infrastructure" in job.description_raw
    assert "help desk escalations" in job.description_raw  # MajorDuties as a list, joined
    assert "<" not in job.description_raw
    assert job.is_pathways is False  # HiringPath ["fed-competitive", "public"]
    assert job.job_series == ["2210"]
    assert job.grade_low == "09"
    assert job.grade_high == "09"
    assert job.pay_plan == "GS"

    graduate_job = next(j for j in raw_jobs if j.external_id == "784512399")
    assert graduate_job.is_pathways is True  # HiringPath ["graduates"]
    assert graduate_job.job_series == ["2210"]
    assert graduate_job.grade_low == "05"
    assert graduate_job.grade_high == "07"
    assert graduate_job.pay_plan == "GS"


def test_non_gs_pay_plan_is_read_from_job_grade_not_hardcoded(monkeypatch):
    # Confirmed live: a U.S. Courts 2210 posting reports JobGrade "CL"
    # (Court Personnel System) with LowGrade/HighGrade "25" -- a grade
    # that doesn't exist on the General Schedule at all, so the pay plan
    # must come from the posting, never be assumed to be "GS".
    _settings_patch(monkeypatch, REAL_SETTINGS)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "SearchResult": {
                    "SearchResultItems": [
                        {
                            "MatchedObjectId": "1",
                            "MatchedObjectDescriptor": {
                                "PositionTitle": "Information Technology Technician II",
                                "PositionURI": "https://www.usajobs.gov/job/1",
                                "OrganizationName": "U.S. Courts",
                                "JobGrade": [{"Code": "CL"}],
                                "UserArea": {"Details": {"LowGrade": "25", "HighGrade": "25"}},
                            },
                        }
                    ],
                    "UserArea": {"NumberOfPages": "1"},
                }
            },
        )

    fetcher = UsaJobsFetcher(client=_mock_client(handler), location_filter=LOCATION_FILTER)
    raw_jobs = fetcher.fetch_jobs(MINIMAL_CFG)

    assert raw_jobs[0].pay_plan == "CL"
    assert raw_jobs[0].grade_low == "25"


def test_header_construction_from_settings(monkeypatch, fixture_payload):
    _settings_patch(monkeypatch, REAL_SETTINGS)
    seen_headers = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers)
        return httpx.Response(200, json=fixture_payload)

    fetcher = UsaJobsFetcher(client=_mock_client(handler), location_filter=LOCATION_FILTER)
    fetcher.fetch_jobs(MINIMAL_CFG)

    assert seen_headers
    for headers in seen_headers:
        assert headers["Authorization-Key"] == "test-key"
        assert headers["User-Agent"] == "tester@example.com"
        assert headers["Host"] == "data.usajobs.gov"


def test_missing_credentials_returns_empty_without_calling_api(monkeypatch):
    _settings_patch(monkeypatch, NO_CREDS_SETTINGS)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json={})

    fetcher = UsaJobsFetcher(client=_mock_client(handler), location_filter=LOCATION_FILTER)
    raw_jobs = fetcher.fetch_jobs(MINIMAL_CFG)

    assert raw_jobs == []
    assert calls["n"] == 0
    assert fetcher.truncated is True  # must not be treated as "nothing currently open"


def test_retries_once_on_timeout_then_succeeds(monkeypatch, fixture_payload):
    _settings_patch(monkeypatch, REAL_SETTINGS)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ReadTimeout("timed out")
        return httpx.Response(200, json=fixture_payload)

    fetcher = UsaJobsFetcher(client=_mock_client(handler), location_filter=LOCATION_FILTER)
    raw_jobs = fetcher.fetch_jobs(MINIMAL_CFG)

    assert calls["n"] == 3  # 2 queries + 1 retry for the one that failed first
    assert len(raw_jobs) == 2


def test_raises_and_returns_nothing_partial_when_a_query_fails_twice(monkeypatch, fixture_payload):
    _settings_patch(monkeypatch, REAL_SETTINGS)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ReadTimeout("timed out")

    fetcher = UsaJobsFetcher(client=_mock_client(handler), location_filter=LOCATION_FILTER)

    with pytest.raises(httpx.ReadTimeout):
        fetcher.fetch_jobs(MINIMAL_CFG)

    # Aborted after exactly one retry of the first query -- never fell
    # through to the remaining 3 queries and returned a partial result.
    assert calls["n"] == 2


def test_dedup_ors_pathways_remote_and_location_prefiltered_flags(monkeypatch):
    _settings_patch(monkeypatch, REAL_SETTINGS)

    def _single_item_payload() -> dict:
        return {
            "SearchResult": {
                "SearchResultItems": [
                    {
                        "MatchedObjectId": "999",
                        "MatchedObjectDescriptor": {
                            "PositionTitle": "IT Specialist",
                            "PositionURI": "https://www.usajobs.gov/job/999",
                            "OrganizationName": "Department of Example",
                            "PositionLocationDisplay": "Atlanta, Georgia",
                            "UserArea": {"Details": {"HiringPath": ["fed-competitive", "graduates"]}},
                        },
                    }
                ],
                "UserArea": {"NumberOfPages": "1"},
            }
        }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_single_item_payload())

    fetcher = UsaJobsFetcher(client=_mock_client(handler), location_filter=LOCATION_FILTER)
    raw_jobs = fetcher.fetch_jobs(MINIMAL_CFG)

    # The same id "999" comes back from both location-mode passes (area
    # and remote) -- after OR-merging, it must carry every flag that was
    # True in ANY of the passes it appeared in. is_pathways is read from
    # the response's HiringPath list (confirmed live it includes
    # "graduates" alongside other paths, not just one value).
    assert len(raw_jobs) == 1
    job = raw_jobs[0]
    assert job.is_pathways is True
    assert job.remote is True
    assert job.location_prefiltered is True


def test_is_pathways_false_when_hiring_path_lacks_graduates(monkeypatch):
    _settings_patch(monkeypatch, REAL_SETTINGS)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "SearchResult": {
                    "SearchResultItems": [
                        {
                            "MatchedObjectId": "1",
                            "MatchedObjectDescriptor": {
                                "PositionTitle": "IT Specialist",
                                "PositionURI": "https://www.usajobs.gov/job/1",
                                "OrganizationName": "Department of Example",
                                "UserArea": {
                                    "Details": {"HiringPath": ["fed-competitive", "public"]}
                                },
                            },
                        }
                    ],
                    "UserArea": {"NumberOfPages": "1"},
                }
            },
        )

    fetcher = UsaJobsFetcher(client=_mock_client(handler), location_filter=LOCATION_FILTER)
    raw_jobs = fetcher.fetch_jobs(MINIMAL_CFG)

    assert raw_jobs[0].is_pathways is False


def test_coerce_text_handles_list_string_and_missing_values():
    assert usajobs_module._coerce_text(["a", "b"]) == "a b"
    assert usajobs_module._coerce_text("plain string") == "plain string"
    assert usajobs_module._coerce_text(None) == ""
    assert usajobs_module._coerce_text("") == ""


def test_truncated_when_a_querys_page_cap_is_hit(monkeypatch):
    _settings_patch(monkeypatch, REAL_SETTINGS)
    monkeypatch.setattr(usajobs_module, "_MAX_PAGES", 1)

    def handler(request: httpx.Request) -> httpx.Response:
        # Always one item, always claims there are more pages than the
        # (monkeypatched) cap allows.
        return httpx.Response(
            200,
            json={
                "SearchResult": {
                    "SearchResultItems": [
                        {
                            "MatchedObjectId": "1",
                            "MatchedObjectDescriptor": {
                                "PositionTitle": "IT Specialist",
                                "PositionURI": "https://www.usajobs.gov/job/1",
                                "OrganizationName": "Department of Example",
                            },
                        }
                    ],
                    "UserArea": {"NumberOfPages": "5"},
                }
            },
        )

    fetcher = UsaJobsFetcher(client=_mock_client(handler), location_filter=LOCATION_FILTER)
    fetcher.fetch_jobs(MINIMAL_CFG)

    assert fetcher.truncated is True


# _resolve_location -- PositionLocationDisplay is often a useless summary
# ("Multiple Locations", "Location Negotiable After Selection") even for a
# posting that's genuinely open in Georgia or telework-eligible; these
# tests exercise the real per-site PositionLocation breakdown directly,
# confirmed live against the real USAJOBS API.


def test_resolve_location_multiple_locations_passes_when_georgia_is_among_them():
    descriptor = {
        "PositionLocation": [
            {"CityName": "Seattle, Washington", "CountrySubDivisionCode": "Washington"},
            {"CityName": "Atlanta, Georgia", "CountrySubDivisionCode": "Georgia"},
        ]
    }
    prefiltered, verified = UsaJobsFetcher._resolve_location(False, descriptor, {}, LOCATION_FILTER)
    assert (prefiltered, verified) == (True, True)


def test_resolve_location_multiple_locations_rejected_when_no_georgia():
    descriptor = {
        "PositionLocation": [
            {"CityName": "Seattle, Washington", "CountrySubDivisionCode": "Washington"},
            {"CityName": "Phoenix, Arizona", "CountrySubDivisionCode": "Arizona"},
        ]
    }
    prefiltered, verified = UsaJobsFetcher._resolve_location(False, descriptor, {}, LOCATION_FILTER)
    # Not prefiltered -- falls through to the generic PositionLocationDisplay
    # text check in filter_jobs, which also has nothing Georgia/remote to
    # match on, so the net effect is still a reject.
    assert prefiltered is False


def test_resolve_location_telework_eligible_passes_even_without_georgia():
    # The real-world case this exists for: DISA and NOAA 2210 postings with
    # no Georgia site in PositionLocation at all, but TeleworkEligible=True.
    descriptor = {"PositionLocation": [{"CityName": "Seattle, Washington", "CountrySubDivisionCode": "Washington"}]}
    details = {"TeleworkEligible": True}
    prefiltered, verified = UsaJobsFetcher._resolve_location(False, descriptor, details, LOCATION_FILTER)
    assert (prefiltered, verified) == (True, True)


def test_resolve_location_remote_indicator_also_passes_without_georgia():
    descriptor = {"PositionLocation": [{"CityName": "Seattle, Washington", "CountrySubDivisionCode": "Washington"}]}
    details = {"RemoteIndicator": True}
    prefiltered, verified = UsaJobsFetcher._resolve_location(False, descriptor, details, LOCATION_FILTER)
    assert (prefiltered, verified) == (True, True)


def test_resolve_location_no_usable_locations_passes_unverified():
    # "Location Negotiable After Selection" with no parsable breakdown at
    # all -- can't confirm OR rule it out, so pass it through flagged
    # rather than silently drop a posting we simply can't evaluate.
    descriptor = {"PositionLocation": []}
    prefiltered, verified = UsaJobsFetcher._resolve_location(False, descriptor, {}, LOCATION_FILTER)
    assert (prefiltered, verified) == (True, False)


def test_resolve_location_remote_pass_is_always_verified():
    prefiltered, verified = UsaJobsFetcher._resolve_location(True, {}, {}, LOCATION_FILTER)
    assert (prefiltered, verified) == (True, True)


def test_to_raw_job_wires_negotiable_location_through_to_unverified():
    item = {
        "MatchedObjectId": "1",
        "MatchedObjectDescriptor": {
            "PositionTitle": "IT Specialist",
            "PositionURI": "https://www.usajobs.gov/job/1",
            "OrganizationName": "Some Agency",
            "PositionLocationDisplay": "Location Negotiable After Selection",
        },
    }
    raw = UsaJobsFetcher._to_raw_job(item, remote=False, location_filter=LOCATION_FILTER)
    assert raw.location_prefiltered is True
    assert raw.location_verified is False
