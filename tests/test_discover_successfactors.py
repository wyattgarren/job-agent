from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import yaml
from sqlmodel import select

import job_agent.discover.icims as icims_module
import job_agent.discover.successfactors as sf_module
from job_agent.config import LocationFilterSettings, Settings, load_settings
from job_agent.discover import pipeline as pipeline_module
from job_agent.discover.filters import matches_location
from job_agent.discover.liveness import check_successfactors_alive
from job_agent.discover.successfactors import (
    SuccessFactorsFetcher,
    csb_job_id,
    extract_posting,
    format_location,
    parse_csb_date,
    parse_sitemap,
    title_from_slug,
)
from job_agent.models import ApplyMode, ATSType, Job, JobState, SourceRun, SourceRunStatus

FIXTURES = Path(__file__).parent / "fixtures"
BASE = "https://jobs.fultonschools.org"
SITEMAP = (FIXTURES / "csb_fulton_sitemap.xml").read_text()
FULTON_JOB = (FIXTURES / "csb_fulton_job.html").read_text()
AFLAC_JOB = (FIXTURES / "csb_aflac_job.html").read_text()
FILLED_JOB = (FIXTURES / "csb_filled_job.html").read_text()
# Live robots.txt rules from both sites (identical, 2026-12-21).
ROBOTS = (
    "User-agent: *\nDisallow: /applybutton/\nDisallow: /talentcommunity/\nDisallow: /services/\n"
    "Disallow: /preapply/\nDisallow: /error\n"
)
KEYWORDS = ["Technical Support", "School Technology Specialist", "help desk"]
SOURCE = {"name": "Fulton County Schools", "ats": "successfactors", "board_token": BASE, "keywords": KEYWORDS}
AV_URL = f"{BASE}/job/Atlanta-Technical-Support-Specialist-II%2C-AV-Specialist-GA-30339/1459492800/"
STS_URL = f"{BASE}/job/Atlanta-School-Technology-Specialist-GA-30339/1344054900/"


@pytest.fixture(autouse=True)
def _no_real_pacing(monkeypatch):
    monkeypatch.setattr(sf_module.time, "sleep", lambda seconds: None)


@pytest.fixture(autouse=True)
def _fresh_robots_cache():
    icims_module.reset_robots_cache()
    yield
    icims_module.reset_robots_cache()


class Transport(httpx.BaseTransport):
    def __init__(self, pages: dict[str, httpx.Response], sitemap: str = SITEMAP, robots: str = ROBOTS):
        self.pages = pages
        self.sitemap = sitemap
        self.robots = robots
        self.requests: list[httpx.Request] = []

    def handle_request(self, request):
        self.requests.append(request)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text=self.robots)
        if request.url.path == "/sitemap.xml":
            return httpx.Response(200, text=self.sitemap)
        return self.pages.get(str(request.url), httpx.Response(404))

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]


def _fetcher(transport) -> SuccessFactorsFetcher:
    return SuccessFactorsFetcher(client=httpx.Client(transport=transport))


# ---- parsing ----


def test_parse_sitemap_google_namespace_job_urls_only_and_dedupes():
    postings = parse_sitemap(SITEMAP)
    assert [p["id"] for p in postings] == ["1356116600", "1459492800", "1344054900", "1381792300"]
    assert postings[1]["url"] == AV_URL
    assert postings[1]["lastmod"] == "2026-12-19"


def test_title_from_slug_and_job_id():
    assert title_from_slug("Atlanta-Technical-Support-Specialist-II%2C-AV-Specialist-GA-30339") == (
        "atlanta technical support specialist ii, av specialist ga 30339"
    )
    assert csb_job_id(AV_URL) == "1459492800"
    assert csb_job_id(f"{BASE}/go/Teach/8863000/") is None


def test_extract_posting_with_city():
    data = extract_posting(FULTON_JOB)
    assert data["title"] == "Technical Support Specialist II, AV Specialist"
    assert format_location(data) == "Atlanta, GA"
    assert parse_csb_date(data["date_posted"]) == datetime(2026, 12, 17, tzinfo=UTC)
    assert data["description"].startswith("Summary The Technical Support Specialist II")
    assert "classroom & conference" in data["description"]


def test_extract_posting_street_address_only():
    data = extract_posting(AFLAC_JOB)
    assert data["title"] == "IT Support Analyst"
    assert format_location(data) == "GA, US, 31999"
    assert data["description"] == "Support Aflac employees with hardware and software."


def test_extract_posting_none_for_filled_page():
    assert extract_posting(FILLED_JOB) is None


def test_description_survives_nested_markup():
    page = (
        '<div itemtype="http://schema.org/JobPosting"><span itemprop="description"><span class="jobdescription">'
        "<div><div><span>First</span></div></div><p>Second<br>line</p></span></span></div>"
        "<div>Footer must not leak</div>"
    )
    assert extract_posting(page)["description"] == "First Second line"


def test_parse_csb_date_bad_values():
    assert parse_csb_date(None) is None
    assert parse_csb_date("2026-12-17") is None


# ---- fetch_jobs ----


def test_fetch_jobs_only_fetches_keyword_matches():
    transport = Transport({AV_URL: httpx.Response(200, text=FULTON_JOB)})
    fetcher = _fetcher(transport)
    jobs = fetcher.fetch_jobs(SOURCE)

    detail_paths = [p for p in transport.paths() if p.startswith("/job/")]
    # Plumber and CS Teacher don't match; the duplicate sitemap row is read once.
    assert [p.rstrip("/").rsplit("/", 1)[-1] for p in detail_paths] == ["1459492800", "1344054900"]
    assert fetcher.listed_ids == {"1356116600", "1459492800", "1344054900", "1381792300"}
    assert len(jobs) == 1  # the second detail page 404s
    job = jobs[0]
    assert job.ats_type == ATSType.SUCCESSFACTORS
    assert job.external_id == "1459492800"
    assert job.company == "Fulton County Schools"
    assert job.url == AV_URL
    assert job.location == "Atlanta, GA"
    assert job.remote is False
    assert job.posted_at == datetime(2026, 12, 17, tzinfo=UTC)


def test_fetch_jobs_applies_location_aliases():
    transport = Transport({AV_URL: httpx.Response(200, text=AFLAC_JOB)})
    source = dict(SOURCE, name="Aflac", location_aliases={"GA, US, 31999": "Columbus, GA"})
    [job] = _fetcher(transport).fetch_jobs(source)
    assert job.location == "Columbus, GA"


def test_fetch_jobs_remote_location():
    page = AFLAC_JOB.replace('content="GA, US, 31999"', 'content="Remote, US, 31999"')
    [job] = _fetcher(Transport({AV_URL: httpx.Response(200, text=page)})).fetch_jobs(SOURCE)
    assert job.remote is True
    assert matches_location(job, LocationFilterSettings())
    assert not matches_location(job, load_settings().filters.location)


def test_aflac_columbus_is_outside_configured_areas():
    [job] = _fetcher(Transport({AV_URL: httpx.Response(200, text=AFLAC_JOB)})).fetch_jobs(
        dict(SOURCE, location_aliases={"GA, US, 31999": "Columbus, GA"})
    )
    assert not matches_location(job, load_settings().filters.location)


def test_fetch_jobs_skips_filled_page_and_errors():
    transport = Transport({AV_URL: httpx.Response(200, text=FILLED_JOB), STS_URL: httpx.Response(503)})
    assert _fetcher(transport).fetch_jobs(SOURCE) == []


def test_fetch_jobs_empty_sitemap_raises():
    transport = Transport({}, sitemap='<urlset xmlns="http://www.google.com/schemas/sitemap/0.9"></urlset>')
    with pytest.raises(ValueError):
        _fetcher(transport).fetch_jobs(SOURCE)


def test_fetch_jobs_respects_robots_for_sitemap():
    transport = Transport({}, robots="User-agent: *\nDisallow: /sitemap.xml\n")
    with pytest.raises(icims_module.RobotsDisallowedError):
        _fetcher(transport).fetch_jobs(SOURCE)
    assert "/sitemap.xml" not in transport.paths()


def test_fetch_jobs_respects_robots_for_job_pages():
    transport = Transport({AV_URL: httpx.Response(200, text=FULTON_JOB)}, robots="User-agent: *\nDisallow: /job/\n")
    assert _fetcher(transport).fetch_jobs(SOURCE) == []
    assert not [p for p in transport.paths() if p.startswith("/job/")]


# ---- liveness ----


def _client(handler) -> httpx.Client:
    def wrapped(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text=ROBOTS)
        return handler(request)

    return httpx.Client(transport=httpx.MockTransport(wrapped))


def test_check_successfactors_alive():
    assert check_successfactors_alive(_client(lambda r: httpx.Response(200, text=FULTON_JOB)), AV_URL) is True
    assert check_successfactors_alive(_client(lambda r: httpx.Response(200, text=FILLED_JOB)), AV_URL) is False
    assert check_successfactors_alive(_client(lambda r: httpx.Response(410)), AV_URL) is False
    assert check_successfactors_alive(_client(lambda r: httpx.Response(200, text="<html></html>")), AV_URL) is None
    assert check_successfactors_alive(_client(lambda r: httpx.Response(503)), AV_URL) is None


# ---- pipeline ----


class _FakeFetcher:
    def __init__(self, listed_ids: set[str]):
        self.listed_ids = listed_ids

    def fetch_jobs(self, source_cfg):
        return []


def _seed(session, external_id: str) -> Job:
    job = Job(
        external_id=external_id, ats_type=ATSType.SUCCESSFACTORS, company="Fulton County Schools",
        title="Technical Support Specialist II", url=AV_URL, state=JobState.PENDING_APPROVAL,
    )
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def _run(session, monkeypatch, fetcher):
    pipeline_module.reset_backoff()
    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.SUCCESSFACTORS: lambda: fetcher})
    monkeypatch.setattr(pipeline_module, "load_sources", lambda: {"sources": [dict(SOURCE, keywords=[])]})
    pipeline_module.run_discovery(session, Settings(rate_limit_seconds=0))


def test_pipeline_keeps_job_still_in_sitemap(session, monkeypatch):
    job = _seed(session, "1459492800")
    _run(session, monkeypatch, _FakeFetcher({"1459492800", "1"}))
    session.refresh(job)
    assert job.state == JobState.PENDING_APPROVAL
    run = session.exec(select(SourceRun)).one()
    assert run.status == SourceRunStatus.OK
    assert run.fetched == 2


def test_pipeline_expires_job_gone_from_sitemap(session, monkeypatch):
    job = _seed(session, "1459492800")
    _run(session, monkeypatch, _FakeFetcher({"1"}))
    session.refresh(job)
    assert job.state == JobState.EXPIRED


# ---- config ----


def _sources() -> dict[str, dict]:
    sources = yaml.safe_load((Path(__file__).parent.parent / "config" / "sources.yaml").read_text())["sources"]
    return {s["name"]: s for s in sources}


@pytest.mark.parametrize(
    "name, board", [("Fulton County Schools", BASE), ("Aflac", "https://careers.aflac.com")]
)
def test_successfactors_source_config(name, board):
    source = _sources()[name]
    assert source["ats"] == "successfactors"
    assert source["board_token"] == board
    assert ApplyMode(source["apply_mode"]) == ApplyMode.MANUAL
    assert "School Technology Specialist" in source["keywords"]
    assert "sales_keywords" not in source


def test_aflac_remote_or_label_counts_as_remote_us():
    # Aflac posts US-wide remote jobs as "Remote, OR" (live 2026-12-24).
    page = AFLAC_JOB.replace('content="GA, US, 31999"', 'content="Remote, OR"')
    transport = Transport({AV_URL: httpx.Response(200, text=page)})
    aliases = _sources()["Aflac"]["location_aliases"]
    [job] = _fetcher(transport).fetch_jobs(dict(SOURCE, name="Aflac", location_aliases=aliases))
    assert job.location == "Remote"
    assert job.remote is True
    assert matches_location(job, LocationFilterSettings())
    assert not matches_location(job, load_settings().filters.location)
