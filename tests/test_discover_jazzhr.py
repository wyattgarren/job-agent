"""JazzHR career pages (McKenney's). Fixtures are trimmed from the live
pages read 2026-12-27; no network calls."""
from __future__ import annotations

from pathlib import Path

import httpx
import pytest

import job_agent.discover.icims as icims_module
import job_agent.discover.jazzhr as jazzhr_module
from job_agent.config import load_settings, load_sources
from job_agent.discover.jazzhr import JazzHrFetcher, job_description, parse_job_list
from job_agent.discover.liveness import check_jazzhr_alive
from job_agent.discover.pipeline import FETCHERS, _missing_from_fetch
from job_agent.models import ATSType, Job, JobState

FIXTURES = Path(__file__).parent / "fixtures"
LIST_PAGE = (FIXTURES / "jazzhr_list.html").read_text()
JOB_PAGE = (FIXTURES / "jazzhr_job.html").read_text()
BASE = "https://mckenneys.applytojob.com"
JOB_URL = f"{BASE}/apply/qYa9ahaO28/Controls-Configuration-Technician-II"
# The site's real robots.txt rules on 2026-12-27.
ROBOTS = "User-agent: SemrushBot\nUser-agent: dotbot\nDisallow: /\n\nUser-agent: *\nDisallow: /cb\n"
SOURCE = {
    "name": "McKenney's", "ats": "jazzhr", "board_token": BASE,
    "ot_keywords": ["Controls Configuration Technician"],
}


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    icims_module.reset_robots_cache()
    monkeypatch.setattr(jazzhr_module.time, "sleep", lambda seconds: None)
    yield
    icims_module.reset_robots_cache()


def _client(list_page=LIST_PAGE, job=None, robots=ROBOTS, seen=None) -> httpx.Client:
    def handler(request):
        path = request.url.path
        if seen is not None:
            seen.append(path)
        if path == "/robots.txt":
            return httpx.Response(200, text=robots)
        if path == "/apply":
            return httpx.Response(200, text=list_page)
        return job or httpx.Response(200, text=JOB_PAGE)

    return httpx.Client(transport=httpx.MockTransport(handler))


def _fetcher(**kwargs) -> JazzHrFetcher:
    return JazzHrFetcher(client=_client(**kwargs), location_filter=load_settings().filters.location)


def test_parse_job_list():
    postings = parse_job_list(LIST_PAGE, BASE)
    assert [(p["id"], p["title"], p["location"]) for p in postings] == [
        ("heefekfPzG", "Estimator - Piping & Plumbing", "Atlanta, GA"),
        # Not "Office", the department heading above it.
        ("Bu0s9f5WQg", "Automation Specialist II", "Atlanta, GA"),
        ("WW0gcCCLO0", "Controls Configuration Technician I", "Charlotte, NC"),
        ("qYa9ahaO28", "Controls Configuration Technician II", "Atlanta, GA"),
    ]
    assert postings[-1]["url"] == JOB_URL


def test_job_description_stops_before_the_application_form():
    text = job_description(JOB_PAGE)
    assert text.startswith("BASIC QUALIFICATIONS · 1-4 years of experience")
    assert text.endswith("High School diploma")
    assert job_description("<html></html>") == ""


def test_fetch_jobs_reads_only_matching_georgia_postings():
    seen = []
    fetcher = _fetcher(seen=seen)
    [job] = fetcher.fetch_jobs(SOURCE)

    # The Charlotte posting matches by title but is never opened.
    assert [p for p in seen if p.startswith("/apply/")] == [httpx.URL(JOB_URL).path]
    assert fetcher.listed_ids == {"heefekfPzG", "Bu0s9f5WQg", "WW0gcCCLO0", "qYa9ahaO28"}
    assert len(fetcher.listing) == 4
    assert (job.external_id, job.ats_type, job.company) == ("qYa9ahaO28", ATSType.JAZZHR, "McKenney's")
    assert (job.title, job.location, job.url) == ("Controls Configuration Technician II", "Atlanta, GA", JOB_URL)
    assert "1-4 years" in job.description_raw
    assert job.remote is False
    assert job.posted_at is None


def test_wanted_posting_is_fetched_whatever_its_title():
    jobs = _fetcher().fetch_jobs(dict(SOURCE, wanted_keys=["heefekfPzG"]))
    assert {j.external_id for j in jobs} == {"heefekfPzG", "qYa9ahaO28"}


@pytest.mark.parametrize(
    "response", [httpx.Response(410), httpx.Response(503), httpx.Response(200, text="<html></html>")]
)
def test_unreadable_posting_is_skipped(response):
    assert _fetcher(job=response).fetch_jobs(SOURCE) == []


def test_page_without_jobs_raises():
    with pytest.raises(ValueError):
        _fetcher(list_page="<html><body>Maintenance</body></html>").fetch_jobs(SOURCE)


def test_robots_rules_are_obeyed():
    seen = []
    with pytest.raises(icims_module.RobotsDisallowedError):
        _fetcher(robots="User-agent: *\nDisallow: /apply\n", seen=seen).fetch_jobs(SOURCE)
    assert seen == ["/robots.txt"]

    icims_module.reset_robots_cache()
    seen.clear()
    assert _fetcher(robots="User-agent: *\nDisallow: /apply/\n", seen=seen).fetch_jobs(SOURCE) == []
    assert seen == ["/robots.txt", "/apply"]


def test_check_jazzhr_alive():
    assert check_jazzhr_alive(_client(), JOB_URL) is True
    assert check_jazzhr_alive(_client(job=httpx.Response(410)), JOB_URL) is False
    assert check_jazzhr_alive(_client(job=httpx.Response(503)), JOB_URL) is None
    assert check_jazzhr_alive(_client(job=httpx.Response(200, text="<html></html>")), JOB_URL) is None


def test_only_delisted_jobs_count_as_missing():
    fetcher = _fetcher()
    raw_jobs = fetcher.fetch_jobs(SOURCE)
    stored = [
        Job(external_id=i, ats_type=ATSType.JAZZHR, company="McKenney's", title="t", url=i, state=JobState.SCORED)
        for i in ("heefekfPzG", "gone123456")
    ]
    missing = _missing_from_fetch(stored, ATSType.JAZZHR, SOURCE, fetcher, raw_jobs)
    assert [j.external_id for j in missing] == ["gone123456"]


def test_mckenneys_source_config():
    [source] = [s for s in load_sources()["sources"] if s["name"] == "McKenney's"]
    assert source["ats"] == "jazzhr"
    assert ATSType.JAZZHR in FETCHERS
    fetcher = _fetcher()
    assert [j.external_id for j in fetcher.fetch_jobs(source)] == ["qYa9ahaO28"]
