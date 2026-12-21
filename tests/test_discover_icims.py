from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import yaml
from sqlmodel import select

import job_agent.discover.icims as icims_module
from job_agent.config import Settings
from job_agent.discover import pipeline as pipeline_module
from job_agent.config import load_settings
from job_agent.discover.base import RawJob
from job_agent.discover.filters import matches_keywords, matches_title_exclude
from job_agent.discover.icims import (
    IcimsFetcher,
    RobotsDisallowedError,
    extract_job_posting,
    format_locations,
    icims_job_id,
    parse_sitemap,
    robots_allows,
    title_from_slug,
)
from job_agent.discover.liveness import check_icims_alive
from job_agent.models import ApplyMode, ATSType, Job, JobState, SourceRun, SourceRunStatus

FIXTURES = Path(__file__).parent / "fixtures"
BASE = "https://careers-piedmont.icims.com"
SITEMAP = (FIXTURES / "icims_piedmont_sitemap.xml").read_text()
IS_TECH_PAGE = (FIXTURES / "icims_piedmont_job_is_technician.html").read_text()
REMOTE_PAGE = (FIXTURES / "icims_piedmont_job_remote.html").read_text()
ROBOTS = (FIXTURES / "icims_robots.txt").read_text()
KEYWORDS = ["IS Technician", "help desk", "Application Analyst", "Epic Application"]
SOURCE = {"name": "Piedmont Healthcare", "ats": "icims", "board_token": BASE, "keywords": KEYWORDS}


@pytest.fixture(autouse=True)
def _no_real_pacing(monkeypatch):
    monkeypatch.setattr(icims_module.time, "sleep", lambda seconds: None)


@pytest.fixture(autouse=True)
def _fresh_robots_cache():
    # The parsed robots.txt is cached per portal at module level.
    icims_module.reset_robots_cache()
    yield
    icims_module.reset_robots_cache()


class RecordingTransport(httpx.BaseTransport):
    def __init__(
        self, pages: dict[str, httpx.Response], sitemap: str = SITEMAP, robots: httpx.Response | None = None
    ):
        self.pages = pages
        self.sitemap = sitemap
        self.robots = robots or httpx.Response(200, text=ROBOTS)
        self.requests: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/robots.txt":
            return self.robots
        if request.url.path == "/sitemap.xml":
            return httpx.Response(200, text=self.sitemap)
        return self.pages.get(_raw_path(request), httpx.Response(410, text="gone"))


def _raw_path(request: httpx.Request) -> str:
    # Keeps %2c as sent; url.path would decode it to ",".
    return request.url.raw_path.split(b"?")[0].decode()


def _detail_paths(transport: RecordingTransport) -> list[str]:
    return [_raw_path(r) for r in transport.requests if r.url.path.startswith("/jobs/")]


def _fetcher(pages: dict[str, httpx.Response], **kwargs) -> tuple[IcimsFetcher, RecordingTransport]:
    transport = RecordingTransport(pages, **kwargs)
    return IcimsFetcher(client=httpx.Client(transport=transport)), transport


# ---- parsing helpers ----


def test_parse_sitemap_lists_only_job_urls():
    postings = parse_sitemap(SITEMAP)
    assert [p["id"] for p in postings] == ["27742", "23145", "31001", "31002", "20551", "12408"]
    assert postings[0]["lastmod"] == "2026-12-16T20:22:57-05:00"


def test_title_from_slug_decodes_commas_and_dashes():
    assert title_from_slug("is-technician-i%2c-service-center") == "is technician i, service center"
    assert title_from_slug("epic-application-coord---cadence") == "epic application coord cadence"


def test_icims_job_id():
    assert icims_job_id(f"{BASE}/jobs/31001/is-technician-i%2c-service-center/job") == "31001"
    assert icims_job_id(f"{BASE}/jobs/search") is None


def test_extract_job_posting_and_locations():
    data = extract_job_posting(IS_TECH_PAGE)
    assert data["title"] == "IS Technician I, Service Center"
    assert format_locations(data) == "Macon, GA"
    assert extract_job_posting("<html><body>no data</body></html>") is None


def test_extract_job_posting_skips_non_job_ld_json():
    page = (
        '<script type="application/ld+json">{"@context":"https://schema.org","@graph":[{"@type":"WebPage"}]}</script>'
        + IS_TECH_PAGE
    )
    assert extract_job_posting(page)["@type"] == "JobPosting"


# ---- fetcher ----


def test_fetch_jobs_only_fetches_keyword_matches():
    fetcher, transport = _fetcher(
        {
            "/jobs/31001/is-technician-i%2c-service-center/job": httpx.Response(200, text=IS_TECH_PAGE),
            "/jobs/23145/epic-application-coord---cadence/job": httpx.Response(200, text=REMOTE_PAGE),
        }
    )

    jobs = fetcher.fetch_jobs(SOURCE)

    detail_paths = _detail_paths(transport)
    # IS Technician, Help Desk Analyst and Epic Application Coord match; the
    # director, transporter and CT tech never get a detail call.
    assert sorted(detail_paths) == sorted(
        [
            "/jobs/31001/is-technician-i%2c-service-center/job",
            "/jobs/31002/help-desk-analyst---aiken/job",
            "/jobs/23145/epic-application-coord---cadence/job",
        ]
    )
    assert all(r.url.query == b"in_iframe=1" for r in transport.requests if r.url.path.startswith("/jobs/"))
    # The help desk posting returned 410 (closed since the sitemap was built).
    assert {j.external_id for j in jobs} == {"31001", "23145"}
    assert fetcher.listed_ids == {"27742", "23145", "31001", "31002", "20551", "12408"}


def test_fetch_jobs_builds_raw_job_from_json_ld():
    fetcher, _ = _fetcher(
        {
            "/jobs/31001/is-technician-i%2c-service-center/job": httpx.Response(200, text=IS_TECH_PAGE),
            "/jobs/23145/epic-application-coord---cadence/job": httpx.Response(200, text=REMOTE_PAGE),
        }
    )
    jobs = {j.external_id: j for j in fetcher.fetch_jobs(SOURCE)}

    tech = jobs["31001"]
    assert tech.ats_type == ATSType.ICIMS
    assert tech.company == "Piedmont Healthcare"
    assert tech.title == "IS Technician I, Service Center"
    assert tech.url == f"{BASE}/jobs/31001/is-technician-i%2c-service-center/job"
    assert tech.location == "Macon, GA"
    assert tech.remote is False
    assert "CompTIA A+" in tech.description_raw
    assert "<li>" not in tech.description_raw
    assert tech.posted_at == datetime(2026, 12, 15, 5, 0, tzinfo=UTC)

    remote = jobs["23145"]
    assert remote.remote is True  # jobLocationType TELECOMMUTE
    assert remote.location == "Atlanta, GA"


def test_fetch_jobs_skips_page_without_json_ld():
    fetcher, _ = _fetcher(
        {"/jobs/31001/is-technician-i%2c-service-center/job": httpx.Response(200, text="<html></html>")}
    )
    assert fetcher.fetch_jobs(SOURCE) == []


def test_fetch_jobs_detail_error_does_not_block_others():
    fetcher, _ = _fetcher(
        {
            "/jobs/31001/is-technician-i%2c-service-center/job": httpx.Response(500),
            "/jobs/23145/epic-application-coord---cadence/job": httpx.Response(200, text=REMOTE_PAGE),
        }
    )
    assert [j.external_id for j in fetcher.fetch_jobs(SOURCE)] == ["23145"]


def test_fetch_jobs_uses_sitemap_url_even_when_json_ld_url_differs():
    page = IS_TECH_PAGE.replace(
        "/jobs/31001/is-technician-i%2c-service-center/job", "/jobs/31001/is-technician-i-service-center/job?mode=job"
    )
    fetcher, _ = _fetcher({"/jobs/31001/is-technician-i%2c-service-center/job": httpx.Response(200, text=page)})
    job = next(j for j in fetcher.fetch_jobs(SOURCE) if j.external_id == "31001")
    assert job.url == f"{BASE}/jobs/31001/is-technician-i%2c-service-center/job"


def test_fetch_jobs_empty_sitemap_raises_so_nothing_expires():
    empty = '<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"></urlset>'
    fetcher, _ = _fetcher({}, sitemap=empty)
    with pytest.raises(ValueError, match="listed no jobs"):
        fetcher.fetch_jobs(SOURCE)


class _EmptySitemapFetcher(IcimsFetcher):
    def __init__(self):
        transport = RecordingTransport({}, sitemap='<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"/>')
        super().__init__(client=httpx.Client(transport=transport))


def test_pipeline_empty_sitemap_records_error_and_expires_nothing(session, monkeypatch):
    job = _seed(session, "31001")
    _run(session, monkeypatch, _EmptySitemapFetcher())
    session.refresh(job)
    assert job.state == JobState.PENDING_APPROVAL
    run = session.exec(select(SourceRun)).one()
    assert run.status == SourceRunStatus.ERROR
    assert "listed no jobs" in run.error


def test_fetch_jobs_sitemap_failure_raises():
    def handler(request):
        return httpx.Response(503)

    fetcher = IcimsFetcher(client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(httpx.HTTPStatusError):
        fetcher.fetch_jobs(SOURCE)


def test_fetch_jobs_caps_detail_calls(monkeypatch):
    monkeypatch.setattr(icims_module, "MAX_DETAIL_FETCHES", 1)
    fetcher, transport = _fetcher({})
    fetcher.fetch_jobs(SOURCE)
    assert len(_detail_paths(transport)) == 1


# ---- robots.txt ----


def test_robots_txt_read_once_per_portal_and_cached():
    fetcher, transport = _fetcher({})
    fetcher.fetch_jobs(SOURCE)
    fetcher.fetch_jobs(SOURCE)
    robots_requests = [r for r in transport.requests if r.url.path == "/robots.txt"]
    assert len(robots_requests) == 1
    assert transport.requests[0].url.path == "/robots.txt"  # checked before anything else


def test_robots_cache_expires(monkeypatch):
    fetcher, transport = _fetcher({})
    clock = [1000.0]
    monkeypatch.setattr(icims_module.time, "monotonic", lambda: clock[0])
    fetcher.fetch_jobs(SOURCE)
    clock[0] += icims_module.ROBOTS_CACHE_SECONDS + 1
    fetcher.fetch_jobs(SOURCE)
    assert len([r for r in transport.requests if r.url.path == "/robots.txt"]) == 2


def test_robots_disallowing_sitemap_raises_and_never_requests_it():
    robots = httpx.Response(200, text="User-agent: *\nDisallow: /sitemap.xml\n")
    fetcher, transport = _fetcher({}, robots=robots)
    with pytest.raises(RobotsDisallowedError, match="robots.txt disallows"):
        fetcher.fetch_jobs(SOURCE)
    assert [r.url.path for r in transport.requests] == ["/robots.txt"]


def test_robots_disallowing_job_pages_skips_detail_calls():
    robots = httpx.Response(200, text="User-agent: *\nDisallow: /jobs/\n")
    fetcher, transport = _fetcher(
        {"/jobs/31001/is-technician-i%2c-service-center/job": httpx.Response(200, text=IS_TECH_PAGE)}, robots=robots
    )
    assert fetcher.fetch_jobs(SOURCE) == []
    assert _detail_paths(transport) == []
    # Still listed, so nothing gets expired just because we skipped it.
    assert "31001" in fetcher.listed_ids


def test_robots_rule_for_our_user_agent_applies():
    robots = httpx.Response(200, text="User-agent: job-agent\nDisallow: /\n\nUser-agent: *\nDisallow:\n")
    fetcher, transport = _fetcher({}, robots=robots)
    with pytest.raises(RobotsDisallowedError):
        fetcher.fetch_jobs(SOURCE)


def test_missing_robots_txt_allows_everything():
    fetcher, transport = _fetcher(
        {"/jobs/31001/is-technician-i%2c-service-center/job": httpx.Response(200, text=IS_TECH_PAGE)},
        robots=httpx.Response(404),
    )
    assert "31001" in {j.external_id for j in fetcher.fetch_jobs(SOURCE)}


@pytest.mark.parametrize("status", [401, 403])
def test_forbidden_robots_txt_disallows_everything(status):
    fetcher, transport = _fetcher({}, robots=httpx.Response(status))
    with pytest.raises(RobotsDisallowedError):
        fetcher.fetch_jobs(SOURCE)
    assert [r.url.path for r in transport.requests] == ["/robots.txt"]


def test_robots_txt_server_error_raises():
    fetcher, transport = _fetcher({}, robots=httpx.Response(503))
    with pytest.raises(httpx.HTTPStatusError):
        fetcher.fetch_jobs(SOURCE)
    assert [r.url.path for r in transport.requests] == ["/robots.txt"]


def test_robots_allows_with_fixture_rules():
    client = httpx.Client(transport=RecordingTransport({}))
    assert robots_allows(client, f"{BASE}/sitemap.xml")
    assert robots_allows(client, f"{BASE}/jobs/31001/is-technician-i/job?in_iframe=1")
    assert not robots_allows(client, f"{BASE}/jobs/login?redirect=x")
    assert not robots_allows(client, f"{BASE}/connect")


# ---- liveness ----


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


_JOB_URL = f"{BASE}/jobs/31001/is-technician-i%2c-service-center/job"


def test_check_icims_alive_true_with_json_ld():
    assert check_icims_alive(_client(lambda r: httpx.Response(200, text=IS_TECH_PAGE)), _JOB_URL) is True


@pytest.mark.parametrize("status", [404, 410])
def test_check_icims_alive_false_when_gone(status):
    assert check_icims_alive(_client(lambda r: httpx.Response(status)), _JOB_URL) is False


def test_check_icims_alive_none_when_robots_disallows():
    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /jobs/\n")
        return httpx.Response(410)

    assert check_icims_alive(_client(handler), _JOB_URL) is None


def test_check_icims_alive_none_without_json_ld_or_on_error():
    assert check_icims_alive(_client(lambda r: httpx.Response(200, text="<html></html>")), _JOB_URL) is None
    assert check_icims_alive(_client(lambda r: httpx.Response(503)), _JOB_URL) is None

    def boom(request):
        raise httpx.ConnectTimeout("boom")

    assert check_icims_alive(_client(boom), _JOB_URL) is None


# ---- pipeline: expiry and source health ----


class _FakeIcimsFetcher:
    def __init__(self, listed_ids: set[str], jobs=None):
        self.listed_ids = listed_ids
        self._jobs = jobs or []

    def fetch_jobs(self, source_cfg):
        return list(self._jobs)


def _seed(session, external_id: str) -> Job:
    job = Job(
        external_id=external_id, ats_type=ATSType.ICIMS, company="Piedmont Healthcare",
        title="IS Technician I", url=f"{BASE}/jobs/{external_id}/is-technician-i/job",
        state=JobState.PENDING_APPROVAL,
    )
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def _run(session, monkeypatch, fetcher):
    pipeline_module.reset_backoff()
    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.ICIMS: lambda: fetcher})
    monkeypatch.setattr(pipeline_module, "load_sources", lambda: {"sources": [dict(SOURCE, keywords=[])]})
    pipeline_module.run_discovery(session, Settings(rate_limit_seconds=0))


def test_pipeline_keeps_icims_job_still_in_sitemap_even_if_not_matched(session, monkeypatch):
    job = _seed(session, "31001")
    _run(session, monkeypatch, _FakeIcimsFetcher(listed_ids={"31001", "27742"}))
    session.refresh(job)
    assert job.state == JobState.PENDING_APPROVAL


def test_pipeline_expires_icims_job_gone_from_sitemap(session, monkeypatch):
    job = _seed(session, "31001")
    _run(session, monkeypatch, _FakeIcimsFetcher(listed_ids={"27742"}))
    session.refresh(job)
    assert job.state == JobState.EXPIRED


def test_pipeline_source_run_counts_full_sitemap(session, monkeypatch):
    _run(session, monkeypatch, _FakeIcimsFetcher(listed_ids={"1", "2", "3"}))
    run = session.exec(select(SourceRun)).one()
    assert run.source == "Piedmont Healthcare"
    assert run.status == SourceRunStatus.OK
    assert run.fetched == 3


# ---- config ----


def test_piedmont_source_config():
    sources = yaml.safe_load((Path(__file__).parent.parent / "config" / "sources.yaml").read_text())["sources"]
    piedmont = next(s for s in sources if s["name"] == "Piedmont Healthcare")
    assert piedmont["ats"] == "icims"
    assert piedmont["board_token"] == BASE
    assert ApplyMode(piedmont["apply_mode"]) == ApplyMode.MANUAL
    assert "IS Technician" in piedmont["keywords"]


def _sources() -> dict[str, dict]:
    sources = yaml.safe_load((Path(__file__).parent.parent / "config" / "sources.yaml").read_text())["sources"]
    return {s["name"]: s for s in sources}


@pytest.mark.parametrize(
    "name, board",
    [
        ("Emory Healthcare", "https://non-clinical-emory.icims.com"),
        ("Emory University", "https://staff-emory.icims.com"),
        ("Northside Hospital", "https://careers-northside.icims.com"),
    ],
)
def test_emory_and_northside_source_config(name, board):
    source = _sources()[name]
    assert source["ats"] == "icims"
    assert source["board_token"] == board
    assert ApplyMode(source["apply_mode"]) == ApplyMode.MANUAL
    assert source["keywords"] == _sources()["Piedmont Healthcare"]["keywords"]


# ---- Northside / Emory titles against the real keywords and filters ----

NORTHSIDE = "https://careers-northside.icims.com"
NORTHSIDE_SITEMAP = (FIXTURES / "icims_northside_sitemap.xml").read_text()


def _title_passes(title: str) -> bool:
    """The same two title checks the pipeline runs, with the real config."""
    keywords = _sources()["Northside Hospital"]["keywords"]
    filters = load_settings().filters
    job = RawJob(
        external_id="1", ats_type=ATSType.ICIMS, company="Northside Hospital", title=title,
        url=f"{NORTHSIDE}/jobs/1/x/job", location="Atlanta, GA", remote=False, description_raw="",
    )
    return matches_keywords(job, keywords, filters.ambiguous_titles) and matches_title_exclude(
        job, filters.title_exclude, filters.title_exclude_override
    )


@pytest.mark.parametrize(
    "title",
    [
        "Help Desk Analyst",
        "Microsystems Analyst",
        "Associate Server Engineer",
        "IT Field Services Technician I",
        "Service Desk Analyst II",
    ],
)
def test_northside_and_emory_it_titles_pass(title):
    assert _title_passes(title)


@pytest.mark.parametrize(
    "title", ["Support Tech, PACU", "Patient Support Technician - ED", "Registered Nurse - ICU", "Sr. Microsystems Analyst"]
)
def test_northside_clinical_and_senior_titles_drop(title):
    assert not _title_passes(title)


def test_northside_fetch_skips_non_it_postings():
    source = _sources()["Northside Hospital"]
    fetcher, transport = _fetcher({}, sitemap=NORTHSIDE_SITEMAP)
    fetcher.fetch_jobs(source)
    # The fetcher's slug check is keywords only, so "Patient Support
    # Technician" still gets one detail call (it matches "Support
    # Technician") and drops later at title_exclude. "Support Tech, PACU"
    # and the nurse posting never get a call.
    assert sorted(_detail_paths(transport)) == sorted(
        [
            "/jobs/94240/help-desk-analyst/job",
            "/jobs/116672/associate-server-engineer/job",
            "/jobs/117001/microsystems-analyst/job",
            "/jobs/117103/patient-support-technician---ed/job",
        ]
    )
