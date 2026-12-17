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
from job_agent.discover.icims import (
    IcimsFetcher,
    extract_job_posting,
    format_locations,
    icims_job_id,
    parse_sitemap,
    title_from_slug,
)
from job_agent.discover.liveness import check_icims_alive
from job_agent.models import ApplyMode, ATSType, Job, JobState, SourceRun, SourceRunStatus

FIXTURES = Path(__file__).parent / "fixtures"
BASE = "https://careers-piedmont.icims.com"
SITEMAP = (FIXTURES / "icims_piedmont_sitemap.xml").read_text()
IS_TECH_PAGE = (FIXTURES / "icims_piedmont_job_is_technician.html").read_text()
REMOTE_PAGE = (FIXTURES / "icims_piedmont_job_remote.html").read_text()
KEYWORDS = ["IS Technician", "help desk", "Application Analyst", "Epic Application"]
SOURCE = {"name": "Piedmont Healthcare", "ats": "icims", "board_token": BASE, "keywords": KEYWORDS}


@pytest.fixture(autouse=True)
def _no_real_pacing(monkeypatch):
    monkeypatch.setattr(icims_module.time, "sleep", lambda seconds: None)


class RecordingTransport(httpx.BaseTransport):
    def __init__(self, pages: dict[str, httpx.Response], sitemap: str = SITEMAP):
        self.pages = pages
        self.sitemap = sitemap
        self.requests: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/sitemap.xml":
            return httpx.Response(200, text=self.sitemap)
        return self.pages.get(_raw_path(request), httpx.Response(410, text="gone"))


def _raw_path(request: httpx.Request) -> str:
    # Keeps %2c as sent; url.path would decode it to ",".
    return request.url.raw_path.split(b"?")[0].decode()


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

    detail_paths = [_raw_path(r) for r in transport.requests if r.url.path != "/sitemap.xml"]
    # IS Technician, Help Desk Analyst and Epic Application Coord match; the
    # director, transporter and CT tech never get a detail call.
    assert sorted(detail_paths) == sorted(
        [
            "/jobs/31001/is-technician-i%2c-service-center/job",
            "/jobs/31002/help-desk-analyst---aiken/job",
            "/jobs/23145/epic-application-coord---cadence/job",
        ]
    )
    assert all(r.url.query == b"in_iframe=1" for r in transport.requests if r.url.path != "/sitemap.xml")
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
    assert len([r for r in transport.requests if r.url.path != "/sitemap.xml"]) == 1


# ---- liveness ----


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


_JOB_URL = f"{BASE}/jobs/31001/is-technician-i%2c-service-center/job"


def test_check_icims_alive_true_with_json_ld():
    assert check_icims_alive(_client(lambda r: httpx.Response(200, text=IS_TECH_PAGE)), _JOB_URL) is True


@pytest.mark.parametrize("status", [404, 410])
def test_check_icims_alive_false_when_gone(status):
    assert check_icims_alive(_client(lambda r: httpx.Response(status)), _JOB_URL) is False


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
