from __future__ import annotations

import json
import logging
from pathlib import Path

import httpx
import pytest

import job_agent.discover.workday as workday_module
from job_agent.config import LocationFilterSettings
from job_agent.discover.workday import DEFAULT_MAX_POSTINGS, WorkdayFetcher
from job_agent.models import ATSType


@pytest.fixture(autouse=True)
def _no_real_pacing(monkeypatch):
    # These tests exercise pagination/detail-fetch loops with up to 500
    # iterations -- the real inter-request pacing (0.3s) would make the
    # suite take minutes. Rate limiting itself is exercised live, not
    # worth re-verifying per unit test.
    monkeypatch.setattr(workday_module.time, "sleep", lambda seconds: None)

FIXTURES = Path(__file__).parent / "fixtures"
BASE_URL = "https://wellstar.wd1.myworkdayjobs.com/wellstarcareers"
CXS_BASE = "https://wellstar.wd1.myworkdayjobs.com/wday/cxs/wellstar/wellstarcareers"
DEFAULT_LOCATION_FILTER = LocationFilterSettings(
    georgia_cities={"metro_atlanta": ["Atlanta", "Marietta"]}
)
KEYWORDS = ["IT support", "help desk", "helpdesk", "desktop support", "it technician"]


def _listing(title: str, external_path: str, locations_text: str) -> dict:
    return {
        "title": title,
        "externalPath": external_path,
        "locationsText": locations_text,
        "postedOn": "Posted Today",
        "bulletFields": [],
    }


def _detail_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


class RecordingTransport(httpx.BaseTransport):
    """Routes POST .../jobs to a page sequence, GET .../job/<path> to a
    detail fixture keyed by path, and records every request so tests can
    assert exactly how many detail calls happened."""

    def __init__(self, list_pages: list[dict], detail_by_path: dict[str, dict]):
        self.list_pages = list_pages
        self.detail_by_path = detail_by_path
        self.list_calls: list[httpx.Request] = []
        self.detail_calls: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/jobs"):
            offset = json.loads(request.content)["offset"]
            page_index = offset // 20
            payload = self.list_pages[page_index] if page_index < len(self.list_pages) else {
                "total": 0,
                "jobPostings": [],
            }
            self.list_calls.append(request)
            return httpx.Response(200, json=payload)

        self.detail_calls.append(request)
        for path, detail in self.detail_by_path.items():
            if request.url.path.endswith(path):
                return httpx.Response(200, json=detail)
        return httpx.Response(404, json={"errorCode": "HTTP_404"})


def _client(transport: RecordingTransport) -> httpx.Client:
    return httpx.Client(transport=transport, headers={"User-Agent": "job-agent/0.1 (test)"})


def test_fetch_jobs_maps_fields():
    page = {
        "total": 1,
        "jobPostings": [_listing("IT Support Technician", "/job/Marietta-GA/IT-Support_JR-1001", "Marietta, GA")],
    }
    transport = RecordingTransport(
        [page], {"/job/Marietta-GA/IT-Support_JR-1001": _detail_fixture("workday_detail_it_support.json")}
    )
    fetcher = WorkdayFetcher(client=_client(transport), location_filter=DEFAULT_LOCATION_FILTER)

    raw_jobs = fetcher.fetch_jobs({"board_token": BASE_URL, "name": "Wellstar", "keywords": KEYWORDS})

    assert len(raw_jobs) == 1
    job = raw_jobs[0]
    assert job.ats_type == ATSType.WORKDAY
    assert job.title == "IT Support Technician"
    assert job.company == "Wellstar"
    assert job.url == (
        "https://wellstar.wd1.myworkdayjobs.com/wellstarcareers/job/Marietta-GA/IT-Support-Technician_JR-1001"
    )
    assert job.location == "Marietta, GA"
    assert "<" not in job.description_raw
    assert "help desk" in job.description_raw.lower()
    # The fixture detail has no startDate, so the list's "Posted Today"
    # is the posted date.
    assert job.posted_at is not None


def test_fetch_jobs_prefers_detail_start_date_for_posted_at():
    from datetime import UTC, datetime

    page = {
        "total": 1,
        "jobPostings": [_listing("IT Support Technician", "/job/Marietta-GA/IT-Support_JR-1001", "Marietta, GA")],
    }
    detail = _detail_fixture("workday_detail_it_support.json")
    detail["jobPostingInfo"]["startDate"] = "2025-06-02"
    transport = RecordingTransport([page], {"/job/Marietta-GA/IT-Support_JR-1001": detail})
    fetcher = WorkdayFetcher(client=_client(transport), location_filter=DEFAULT_LOCATION_FILTER)

    raw_jobs = fetcher.fetch_jobs({"board_token": BASE_URL, "name": "Wellstar", "keywords": KEYWORDS})

    assert raw_jobs[0].posted_at == datetime(2025, 6, 2, tzinfo=UTC)


def test_title_prefilter_whole_word_skips_unit_and_security_without_detail_call():
    page = {
        "total": 3,
        "jobPostings": [
            _listing("Unit Secretary", "/job/x/Unit-Secretary_JR-2", "Marietta, GA"),
            _listing("Security Officer", "/job/x/Security-Officer_JR-3", "Marietta, GA"),
            _listing("IT Support Technician", "/job/Marietta-GA/IT-Support_JR-1001", "Marietta, GA"),
        ],
    }
    transport = RecordingTransport(
        [page], {"/job/Marietta-GA/IT-Support_JR-1001": _detail_fixture("workday_detail_it_support.json")}
    )
    fetcher = WorkdayFetcher(client=_client(transport), location_filter=DEFAULT_LOCATION_FILTER)

    raw_jobs = fetcher.fetch_jobs({"board_token": BASE_URL, "name": "Wellstar", "keywords": KEYWORDS})

    assert len(raw_jobs) == 1
    assert raw_jobs[0].title == "IT Support Technician"
    assert len(transport.detail_calls) == 1


def test_location_prefilter_skips_out_of_area_without_detail_call():
    page = {
        "total": 1,
        "jobPostings": [_listing("IT Support Specialist", "/job/Seattle-WA/IT-Support_JR-99", "Seattle, WA")],
    }
    transport = RecordingTransport([page], {})
    fetcher = WorkdayFetcher(client=_client(transport), location_filter=DEFAULT_LOCATION_FILTER)

    raw_jobs = fetcher.fetch_jobs({"board_token": BASE_URL, "name": "Wellstar", "keywords": KEYWORDS})

    assert raw_jobs == []
    assert len(transport.detail_calls) == 0


def test_location_placeholder_gets_detail_call_and_is_kept_when_detail_location_matches():
    page = {
        "total": 1,
        "jobPostings": [_listing("Help Desk Technician", "/job/Multiple-Locations/Help-Desk_JR-1002", "2 Locations")],
    }
    transport = RecordingTransport(
        [page], {"/job/Multiple-Locations/Help-Desk_JR-1002": _detail_fixture("workday_detail_multi_location.json")}
    )
    fetcher = WorkdayFetcher(client=_client(transport), location_filter=DEFAULT_LOCATION_FILTER)

    raw_jobs = fetcher.fetch_jobs({"board_token": BASE_URL, "name": "Wellstar", "keywords": KEYWORDS})

    assert len(transport.detail_calls) == 1
    assert len(raw_jobs) == 1
    assert raw_jobs[0].location == "Atlanta, GA"


def test_location_placeholder_dropped_when_detail_location_out_of_area():
    page = {
        "total": 1,
        "jobPostings": [_listing("Help Desk Technician", "/job/Multiple-Locations/Help-Desk_JR-1002", "2 Locations")],
    }
    out_of_area_detail = {
        "jobPostingInfo": {
            "title": "Help Desk Technician",
            "jobDescription": "<p>Help desk support.</p>",
            "location": "Seattle, WA",
            "jobReqId": "JR-1002",
            "externalUrl": "https://wellstar.wd1.myworkdayjobs.com/wellstarcareers/job/x/y_JR-1002",
        }
    }
    transport = RecordingTransport([page], {"/job/Multiple-Locations/Help-Desk_JR-1002": out_of_area_detail})
    fetcher = WorkdayFetcher(client=_client(transport), location_filter=DEFAULT_LOCATION_FILTER)

    raw_jobs = fetcher.fetch_jobs({"board_token": BASE_URL, "name": "Wellstar", "keywords": KEYWORDS})

    assert len(transport.detail_calls) == 1
    assert raw_jobs == []


def test_location_alias_resolves_facility_name_to_verified_city():
    page = {
        "total": 1,
        "jobPostings": [
            _listing("IT Support Technician", "/job/x/IT-Support_JR-1", "Kennestone Hospital")
        ],
    }
    detail = _detail_fixture("workday_detail_it_support.json")
    transport = RecordingTransport([page], {"/job/x/IT-Support_JR-1": detail})
    fetcher = WorkdayFetcher(client=_client(transport), location_filter=DEFAULT_LOCATION_FILTER)

    raw_jobs = fetcher.fetch_jobs(
        {
            "board_token": BASE_URL,
            "name": "Wellstar",
            "keywords": KEYWORDS,
            "location_aliases": {"kennestone": "Marietta, GA"},
        }
    )

    assert len(raw_jobs) == 1
    assert raw_jobs[0].location_verified is True


def test_location_rejects_drops_posting_outright_not_unverified():
    page = {
        "total": 1,
        "jobPostings": [
            _listing("IT Support Technician", "/job/x/IT-Support_JR-1", "AU Medical Center, Inc.")
        ],
    }
    transport = RecordingTransport([page], {})
    fetcher = WorkdayFetcher(client=_client(transport), location_filter=DEFAULT_LOCATION_FILTER)

    raw_jobs = fetcher.fetch_jobs(
        {
            "board_token": BASE_URL,
            "name": "Wellstar",
            "keywords": KEYWORDS,
            "location_rejects": ["AU Medical"],
        }
    )

    assert raw_jobs == []
    assert len(transport.detail_calls) == 0  # rejected before ever needing a detail call


def test_unresolvable_facility_name_kept_as_unverified():
    page = {
        "total": 1,
        "jobPostings": [
            _listing(
                "IT Support Technician",
                "/job/x/IT-Support_JR-1",
                "WAB - Wellstar Administrative Building",
            )
        ],
    }
    detail = _detail_fixture("workday_detail_it_support.json")
    transport = RecordingTransport([page], {"/job/x/IT-Support_JR-1": detail})
    fetcher = WorkdayFetcher(client=_client(transport), location_filter=DEFAULT_LOCATION_FILTER)

    raw_jobs = fetcher.fetch_jobs({"board_token": BASE_URL, "name": "Wellstar", "keywords": KEYWORDS})

    assert len(raw_jobs) == 1
    assert raw_jobs[0].location_verified is False


def test_other_state_location_dropped_not_unverified():
    page = {
        "total": 1,
        "jobPostings": [
            _listing("IT Support Technician", "/job/x/IT-Support_JR-1", "Smyrna, TN")
        ],
    }
    transport = RecordingTransport([page], {})
    fetcher = WorkdayFetcher(client=_client(transport), location_filter=DEFAULT_LOCATION_FILTER)

    raw_jobs = fetcher.fetch_jobs({"board_token": BASE_URL, "name": "Wellstar", "keywords": KEYWORDS})

    assert raw_jobs == []
    assert len(transport.detail_calls) == 0


def test_list_candidates_never_makes_a_detail_call():
    page = {
        "total": 2,
        "jobPostings": [
            _listing("IT Support Technician", "/job/Marietta-GA/IT-Support_JR-1001", "Marietta, GA"),
            _listing("Help Desk Technician", "/job/Multiple-Locations/Help-Desk_JR-1002", "2 Locations"),
        ],
    }
    transport = RecordingTransport([page], {})
    fetcher = WorkdayFetcher(client=_client(transport), location_filter=DEFAULT_LOCATION_FILTER)

    candidates = fetcher.list_candidates({"board_token": BASE_URL, "name": "Wellstar", "keywords": KEYWORDS})

    assert len(transport.detail_calls) == 0
    assert len(candidates) == 2
    by_title = {c["title"]: c for c in candidates}
    assert by_title["IT Support Technician"]["location"] == "Marietta, GA"
    assert by_title["IT Support Technician"]["company"] == "Wellstar"
    assert by_title["Help Desk Technician"]["location"] == "multi-location"


def test_list_candidates_skips_out_of_area_titles_without_detail_call():
    page = {
        "total": 1,
        "jobPostings": [_listing("IT Support Specialist", "/job/Seattle-WA/IT-Support_JR-99", "Seattle, WA")],
    }
    transport = RecordingTransport([page], {})
    fetcher = WorkdayFetcher(client=_client(transport), location_filter=DEFAULT_LOCATION_FILTER)

    candidates = fetcher.list_candidates({"board_token": BASE_URL, "name": "Wellstar", "keywords": KEYWORDS})

    assert candidates == []
    assert len(transport.detail_calls) == 0


def test_pagination_across_multiple_pages():
    # LIST_PAGE_SIZE is 20 (Workday's real max page size -- verified
    # live, limit=50 returns a 400). 30 total postings means 2 pages.
    page1 = {
        "total": 30,
        "jobPostings": [
            _listing(f"IT Support Technician {i}", f"/job/x/IT-Support-{i}_JR-{i}", "Marietta, GA")
            for i in range(20)
        ],
    }
    page2 = {
        "total": 30,
        "jobPostings": [
            _listing(f"IT Support Technician {i}", f"/job/x/IT-Support-{i}_JR-{i}", "Marietta, GA")
            for i in range(20, 30)
        ],
    }
    detail = _detail_fixture("workday_detail_it_support.json")
    detail_by_path = {f"/job/x/IT-Support-{i}_JR-{i}": detail for i in range(30)}
    transport = RecordingTransport([page1, page2], detail_by_path)
    fetcher = WorkdayFetcher(client=_client(transport), location_filter=DEFAULT_LOCATION_FILTER)

    raw_jobs = fetcher.fetch_jobs({"board_token": BASE_URL, "name": "Wellstar", "keywords": KEYWORDS})

    assert len(transport.list_calls) == 2
    assert len(raw_jobs) == 30


def test_pagination_continues_past_page_two_despite_total_reset_to_zero():
    # Regression: verified live against a real board (Wellstar) that
    # Workday's CXS API only populates "total" on the FIRST page --
    # every later page returns total=0 even though real, distinct
    # postings keep coming back. Re-reading "total" from every page
    # (the original bug) made offset(20) >= total(0) true immediately
    # after page 2, silently capping every Workday source at ~40
    # postings regardless of the real total. This fixture reproduces
    # that exact live response shape: real total only on page 1.
    pages = []
    for page_num in range(3):
        pages.append(
            {
                "total": 60 if page_num == 0 else 0,
                "jobPostings": [
                    _listing(
                        f"IT Support Technician {page_num}-{i}",
                        f"/job/x/IT-{page_num}-{i}_JR-{page_num}-{i}",
                        "Marietta, GA",
                    )
                    for i in range(20)
                ],
            }
        )
    detail = _detail_fixture("workday_detail_it_support.json")
    detail_by_path = {
        f"/job/x/IT-{p}-{i}_JR-{p}-{i}": detail for p in range(3) for i in range(20)
    }
    transport = RecordingTransport(pages, detail_by_path)
    fetcher = WorkdayFetcher(client=_client(transport), location_filter=DEFAULT_LOCATION_FILTER)

    raw_jobs = fetcher.fetch_jobs({"board_token": BASE_URL, "name": "Wellstar", "keywords": KEYWORDS})

    assert len(transport.list_calls) == 3  # all 3 pages fetched, not just 2
    assert len(raw_jobs) == 60


def test_pagination_stops_cleanly_when_a_page_returns_zero_postings_early():
    # Even with a large captured total, an empty page (e.g. the board
    # genuinely ran out of postings) must still stop pagination cleanly
    # rather than looping or erroring.
    page1 = {
        "total": 1106,
        "jobPostings": [
            _listing(f"IT Support Technician {i}", f"/job/x/IT-{i}_JR-{i}", "Marietta, GA")
            for i in range(20)
        ],
    }
    empty_page = {"total": 0, "jobPostings": []}
    detail = _detail_fixture("workday_detail_it_support.json")
    detail_by_path = {f"/job/x/IT-{i}_JR-{i}": detail for i in range(20)}
    transport = RecordingTransport([page1, empty_page], detail_by_path)
    fetcher = WorkdayFetcher(client=_client(transport), location_filter=DEFAULT_LOCATION_FILTER)

    raw_jobs = fetcher.fetch_jobs({"board_token": BASE_URL, "name": "Wellstar", "keywords": KEYWORDS})

    assert len(transport.list_calls) == 2
    assert len(raw_jobs) == 20


def _full_pages(n_pages: int, total: int) -> tuple[list[dict], dict]:
    pages = [
        {
            "total": total,
            "jobPostings": [
                _listing(f"IT Support Technician {i}", f"/job/x/IT-{page}-{i}_JR-{i}", "Marietta, GA")
                for i in range(20)
            ],
        }
        for page in range(n_pages)
    ]
    detail = _detail_fixture("workday_detail_it_support.json")
    detail_by_path = {f"/job/x/IT-{page}-{i}_JR-{i}": detail for page in range(n_pages) for i in range(20)}
    return pages, detail_by_path


def test_safety_cap_hit_logs_warning_and_stops_paging(caplog):
    # total is far beyond the source's max_postings -- the fetcher must
    # stop paging at the cap (100 / LIST_PAGE_SIZE=20 -> 5 pages) rather
    # than fetching forever, and log a warning.
    pages, detail_by_path = _full_pages(5, total=100000)
    transport = RecordingTransport(pages, detail_by_path)
    fetcher = WorkdayFetcher(client=_client(transport), location_filter=DEFAULT_LOCATION_FILTER)

    with caplog.at_level(logging.WARNING):
        raw_jobs = fetcher.fetch_jobs(
            {"board_token": BASE_URL, "name": "Wellstar", "keywords": KEYWORDS, "max_postings": 100}
        )

    assert len(transport.list_calls) == 5
    assert len(raw_jobs) == 100
    assert any("max_postings" in r.message for r in caplog.records)
    assert fetcher.truncated is True


def test_default_cap_reads_a_board_past_the_old_1500_limit():
    # Team Georgia Careers had ~1,670 postings in Dec 2026. The old
    # 1500 cap cut off its oldest ones; the default must now read a
    # board that size in full and not mark it truncated.
    assert DEFAULT_MAX_POSTINGS >= 2000
    pages, detail_by_path = _full_pages(84, total=1680)  # 84 * 20 = 1680
    transport = RecordingTransport(pages, detail_by_path)
    fetcher = WorkdayFetcher(client=_client(transport), location_filter=DEFAULT_LOCATION_FILTER)

    postings = fetcher._list_postings("https://wellstar.wd1.myworkdayjobs.com/wday/cxs/wellstar/wellstarcareers")

    assert len(postings) == 1680
    assert len(transport.list_calls) == 84
    assert fetcher.truncated is False


def test_truncated_is_false_on_a_normal_fetch():
    page = {
        "total": 1,
        "jobPostings": [_listing("IT Support Technician", "/job/Marietta-GA/IT-Support_JR-1001", "Marietta, GA")],
    }
    transport = RecordingTransport(
        [page], {"/job/Marietta-GA/IT-Support_JR-1001": _detail_fixture("workday_detail_it_support.json")}
    )
    fetcher = WorkdayFetcher(client=_client(transport), location_filter=DEFAULT_LOCATION_FILTER)

    fetcher.fetch_jobs({"board_token": BASE_URL, "name": "Wellstar", "keywords": KEYWORDS})

    assert fetcher.truncated is False


def test_listed_paths_includes_postings_filtered_out_by_title_or_location():
    # listed_paths is recorded in _list_postings, before fetch_jobs()'s
    # own title/location pre-filtering -- it must include a posting that
    # never even got a detail call.
    page = {
        "total": 2,
        "jobPostings": [
            _listing("IT Support Technician", "/job/x/IT-Support_JR-1001", "Marietta, GA"),
            _listing("Security Guard", "/job/x/Security-Guard_JR-2002", "Marietta, GA"),  # filtered by title
        ],
    }
    transport = RecordingTransport(
        [page], {"/job/x/IT-Support_JR-1001": _detail_fixture("workday_detail_it_support.json")}
    )
    fetcher = WorkdayFetcher(client=_client(transport), location_filter=DEFAULT_LOCATION_FILTER)

    raw_jobs = fetcher.fetch_jobs({"board_token": BASE_URL, "name": "Wellstar", "keywords": KEYWORDS})

    assert len(raw_jobs) == 1  # only the IT role passed the title filter
    assert fetcher.listed_paths == {"/job/x/IT-Support_JR-1001", "/job/x/Security-Guard_JR-2002"}


class TestWorkdayPathSuffix:
    def test_extracts_trailing_underscore_suffix_lowercased(self):
        from job_agent.discover.workday import workday_path_suffix

        assert workday_path_suffix("/job/Marietta-GA/IT-Support_JR-1001") == "jr-1001"

    def test_externalpath_and_externalurl_share_the_same_suffix_despite_different_slug(self):
        # The exact real-world mismatch this function exists to bridge --
        # verified in tests/fixtures/workday_detail_it_support.json.
        from job_agent.discover.workday import workday_path_suffix

        external_path = "/job/Marietta-GA/IT-Support_JR-1001"
        external_url_path = "/job/Marietta-GA/IT-Support-Technician_JR-1001"
        assert workday_path_suffix(external_path) == workday_path_suffix(external_url_path)

    def test_case_insensitive(self):
        from job_agent.discover.workday import workday_path_suffix

        assert workday_path_suffix("/job/x/IT-Support_JR-1001") == workday_path_suffix("/job/x/IT-Support_jr-1001")

    def test_non_jr_id_formats_still_work_since_nothing_is_hardcoded(self):
        from job_agent.discover.workday import workday_path_suffix

        assert workday_path_suffix("/job/x/Role-Name_R-99887766") == "r-99887766"
        assert workday_path_suffix("/job/x/Role-Name_REQ12345") == "req12345"

    def test_returns_none_when_last_segment_has_no_underscore(self):
        from job_agent.discover.workday import workday_path_suffix

        assert workday_path_suffix("/job/x/NoUnderscoreHere") is None
        assert workday_path_suffix("/job/x/") is None


def _postings_missing_fields() -> list[dict]:
    # Shapes a malformed Workday list entry can take: no "title" key
    # (what failed the State of Georgia board on 2026-12-17 with
    # KeyError 'title'), a null title, and no externalPath.
    return [
        {"externalPath": "/job/Atlanta-GA/No-Title_JR-2001", "locationsText": "Atlanta, GA", "bulletFields": []},
        {"title": None, "externalPath": "/job/Atlanta-GA/Null-Title_JR-2002", "locationsText": "Atlanta, GA"},
        {"title": "Help Desk Technician", "locationsText": "Atlanta, GA"},
    ]


def test_fetch_jobs_skips_postings_missing_title_and_keeps_the_rest(caplog):
    page = {
        "total": 4,
        "jobPostings": _postings_missing_fields()
        + [_listing("IT Support Technician", "/job/Marietta-GA/IT-Support_JR-1001", "Marietta, GA")],
    }
    transport = RecordingTransport(
        [page], {"/job/Marietta-GA/IT-Support_JR-1001": _detail_fixture("workday_detail_it_support.json")}
    )
    fetcher = WorkdayFetcher(client=_client(transport), location_filter=DEFAULT_LOCATION_FILTER)

    with caplog.at_level(logging.WARNING, logger="job_agent.discover.workday"):
        raw_jobs = fetcher.fetch_jobs({"board_token": BASE_URL, "name": "Wellstar", "keywords": KEYWORDS})

    assert [job.title for job in raw_jobs] == ["IT Support Technician"]
    assert len(transport.detail_calls) == 1
    assert "skipped 3 posting(s) missing a title or externalPath" in caplog.text
    # Entries with a path still count as listed, so expiration-diffing
    # doesn't treat them as gone.
    assert "/job/Atlanta-GA/No-Title_JR-2001" in fetcher.listed_paths


def test_list_candidates_skips_postings_missing_title():
    page = {
        "total": 4,
        "jobPostings": _postings_missing_fields()
        + [_listing("IT Support Technician", "/job/Marietta-GA/IT-Support_JR-1001", "Marietta, GA")],
    }
    transport = RecordingTransport([page], {})
    fetcher = WorkdayFetcher(client=_client(transport), location_filter=DEFAULT_LOCATION_FILTER)

    candidates = fetcher.list_candidates({"board_token": BASE_URL, "name": "Wellstar", "keywords": KEYWORDS})

    assert [c["title"] for c in candidates] == ["IT Support Technician"]


# --- A failed list page is retried, not fatal --------------------------------


class FlakyTransport(RecordingTransport):
    """Answers the list calls with `failures` first (a status code, a
    (status, headers) pair or an exception), then normally."""

    def __init__(self, list_pages, failures):
        super().__init__(list_pages, {})
        self.failures = list(failures)

    def handle_request(self, request):
        if self.failures:
            failure = self.failures.pop(0)
            if isinstance(failure, Exception):
                raise failure
            status, headers = failure if isinstance(failure, tuple) else (failure, {})
            return httpx.Response(status, headers=headers)
        return super().handle_request(request)


ONE_PAGE = {"total": 1, "jobPostings": [_listing("Cook", "/job/a_JR-1", "Atlanta, GA")]}


def _flaky_fetcher(failures):
    client = _client(FlakyTransport([ONE_PAGE], failures))
    return WorkdayFetcher(client=client, location_filter=DEFAULT_LOCATION_FILTER)


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("slow"), httpx.ReadError("reset"), 429, 503])
def test_failed_list_page_is_retried(failure):
    assert len(_flaky_fetcher([failure, failure])._list_postings(CXS_BASE)) == 1


def test_list_page_still_raises_after_two_retries():
    with pytest.raises(httpx.HTTPStatusError):
        _flaky_fetcher([429, 429, 429])._list_postings(CXS_BASE)


def test_permanent_error_is_not_retried():
    fetcher = _flaky_fetcher([404])
    with pytest.raises(httpx.HTTPStatusError):
        fetcher._list_postings(CXS_BASE)


def test_retry_waits_as_long_as_the_site_asks(monkeypatch):
    waits = []
    monkeypatch.setattr(workday_module.time, "sleep", waits.append)
    _flaky_fetcher([(429, {"Retry-After": "45"})])._list_postings(CXS_BASE)
    assert waits == [45.0]


def test_retry_gives_up_when_the_site_asks_for_a_long_wait():
    with pytest.raises(httpx.HTTPStatusError):
        _flaky_fetcher([(429, {"Retry-After": "3600"})])._list_postings(CXS_BASE)


# --- Places that are clearly somewhere else ----------------------------------


@pytest.mark.parametrize(
    "location",
    [
        "QUEZON CITY, , PHILIPPINES", "REMOTE , , UNITED KINGDOM", "TORONTO, ONTARIO, CANADA",
        "IND-Pune-Equifax Analytics-PEC", "ARG - Buenos Aires - Alem", "MEXICO CITY, MEX",
        "DALLAS, TEXAS", "CINCINNATI, OHIO", "OHIO VIRTUAL, USA", "USA-KY-Louisville",
        "NEW MEXICO VIRTUAL, USA",
    ],
)
def test_other_countries_and_states_are_dropped(location):
    keep, _ = workday_module._resolve_location(location, DEFAULT_LOCATION_FILTER, {}, [])
    assert not keep


@pytest.mark.parametrize(
    "location",
    [
        "ATLANTA, GEORGIA", "ATLANTA, GA, USA", "GEORGIA VIRTUAL, USA", "US Anywhere",
        "VIRTUAL, USA", "405 Lowndes County Health Department", "Washington County Campus",
        "Virginia Avenue Clinic", "82200-PO_000004-822 S Walton County Campus",
    ],
)
def test_georgia_and_unplaceable_locations_are_kept(location):
    keep, _ = workday_module._resolve_location(location, DEFAULT_LOCATION_FILTER, {}, [])
    assert keep
