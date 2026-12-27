from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest

import job_agent.discover.icims as icims_module
import job_agent.discover.paylocity as paylocity_module
from job_agent.config import LocationFilterSettings, Settings, load_sources
from job_agent.discover import pipeline as pipeline_module
from job_agent.discover.icims import RobotsDisallowedError
from job_agent.discover.liveness import check_paylocity_alive
from job_agent.discover.paylocity import PaylocityFetcher, format_location, job_url, parse_board
from job_agent.models import ATSType, Job, JobState

LOCATION = LocationFilterSettings(accept_remote_us=False, georgia_cities={"metro": ["Atlanta", "Duluth"]})
SOURCE = {"name": "Acme IT", "ats": "paylocity", "board_token": "abc-123", "keywords": ["help desk", "desktop support"]}
CLOSED_PAGE = "<p>We're sorry, that job does not exist or is not currently active.</p>"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(paylocity_module.time, "sleep", lambda seconds: None)
    icims_module.reset_robots_cache()
    yield
    icims_module.reset_robots_cache()


def _posting(job_id, title, city="Atlanta", state="GA", name="HQ", **extra) -> dict:
    # Field names and shapes as seen live 2026-12-27.
    return {
        "JobId": job_id, "JobTitle": title, "LocationName": name, "IsInternal": False, "IsRemote": False,
        "PublishedDate": "2026-12-20T15:54:19-05:00",
        "JobLocation": {"City": city, "State": state, "Zip": "30339", "Country": "USA"}, **extra,
    }


def _board(*jobs) -> str:
    data = json.dumps({"Departments": ["All"], "Jobs": list(jobs), "ModuleTitle": "Acme"})
    return f"<script>\r\n    window.pageData = {data};\r\n  </script><script>var x = {{}};</script>"


def _detail(text="Answer tickets &amp; fix laptops") -> str:
    data = {"@type": "JobPosting", "title": "x", "description": f"<p>{text}</p>"}
    return f'<script type="application/ld+json">\r\n {json.dumps(data)}</script>'


class Site:
    """The board page plus posting pages by id; anything else is a 404."""

    def __init__(self, board: str, details: dict | None = None, robots: httpx.Response | None = None):
        self.board, self.details = board, details or {}
        self.robots = robots or httpx.Response(404)
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/robots.txt":
            return self.robots
        self.paths.append(path)
        if path == "/Recruiting/Jobs/All/abc-123":
            return httpx.Response(200, text=self.board)
        page = self.details.get(path.rsplit("/", 1)[-1])
        return httpx.Response(200, text=page) if page else httpx.Response(404)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


def _fetcher(site: Site) -> PaylocityFetcher:
    return PaylocityFetcher(site.client(), LOCATION)


def test_only_matching_georgia_postings_are_opened():
    site = Site(
        _board(
            _posting(1, "Help Desk Technician I"),
            _posting(2, "Desktop Support Technician", "Irvine", "CA"),
            _posting(3, "Recruiter"),
            _posting(4, "Help Desk Lead", IsInternal=True),
        ),
        {"1": _detail()},
    )
    fetcher = _fetcher(site)
    [job] = fetcher.fetch_jobs(SOURCE)

    assert site.paths == ["/Recruiting/Jobs/All/abc-123", "/Recruiting/Jobs/Details/1"]
    assert (job.external_id, job.company, job.location) == ("1", "Acme IT", "Atlanta, GA")
    assert job.url == job_url("1")
    assert job.description_raw == "Answer tickets & fix laptops"
    assert job.posted_at == datetime(2026, 12, 20, 20, 54, 19, tzinfo=UTC)
    assert fetcher.listed_ids == {"1", "2", "3"}
    assert len(fetcher.listing) == 3


def test_brought_back_posting_skips_the_title_and_location_rules():
    site = Site(_board(_posting(2, "Field Engineer", "Rome", "GA")), {"2": _detail()})
    assert [j.external_id for j in _fetcher(site).fetch_jobs({**SOURCE, "wanted_keys": ["2"]})] == ["2"]


def test_posting_without_a_description_waits_for_the_next_run():
    site = Site(_board(_posting(1, "Help Desk Technician"), _posting(2, "Help Desk Analyst")), {"2": CLOSED_PAGE})
    fetcher = _fetcher(site)
    assert fetcher.fetch_jobs(SOURCE) == []
    assert fetcher.listed_ids == {"1", "2"}


def test_remote_posting_is_dropped():
    site = Site(_board(_posting(1, "Help Desk Technician", IsRemote=True)), {"1": _detail()})
    assert _fetcher(site).fetch_jobs(SOURCE) == []


def test_empty_board_is_fine_but_a_page_without_a_list_raises():
    assert _fetcher(Site(_board())).fetch_jobs(SOURCE) == []
    for page in ("<html>Down for maintenance</html>", "window.pageData = {};"):
        with pytest.raises(ValueError):
            parse_board(page)


def test_robots_rule_added_later_is_obeyed():
    site = Site(_board(), robots=httpx.Response(200, text="User-agent: *\nDisallow: /Recruiting/"))
    with pytest.raises(RobotsDisallowedError):
        _fetcher(site).fetch_jobs(SOURCE)
    assert site.paths == []


def test_location_prefers_the_address_over_the_employers_label():
    assert format_location(_posting(1, "x", "Duluth", "GA", "B - Duluth")) == "Duluth, GA"
    assert format_location(_posting(1, "x", "Philadelphia", None)) == "Philadelphia"
    assert format_location(_posting(1, "x", None, None, "Atlanta, GA")) == "Atlanta, GA"
    assert format_location({"JobLocation": None, "LocationName": None}) is None


def test_liveness():
    site = Site("", {"1": _detail(), "2": CLOSED_PAGE, "3": "<html>new layout</html>"})
    alive = [check_paylocity_alive(site.client(), job_url(i)) for i in ("1", "2", "3", "4")]
    assert alive == [True, False, None, False]


def test_discovery_stores_new_jobs_and_expires_delisted_ones(session, monkeypatch):
    old = Job(
        external_id="9", ats_type=ATSType.PAYLOCITY, company="Acme IT", title="Help Desk Technician",
        url=job_url("9"), location="Atlanta, GA", state=JobState.SCORED,
    )
    session.add(old)
    session.commit()
    today = datetime.now(UTC).isoformat()
    site = Site(_board(_posting(1, "Help Desk Technician I", PublishedDate=today)), {"1": _detail()})
    monkeypatch.setattr(pipeline_module, "load_sources", lambda: {"sources": [SOURCE]})
    monkeypatch.setitem(pipeline_module.FETCHERS, ATSType.PAYLOCITY, lambda: _fetcher(site))
    settings = Settings(rate_limit_seconds=0)
    settings.filters.location = LOCATION

    [new] = pipeline_module.run_discovery(session, settings)
    assert (new.external_id, new.location) == ("1", "Atlanta, GA")
    session.refresh(old)
    assert old.state == JobState.EXPIRED


def test_configured_boards():
    names = {s["name"] for s in load_sources()["sources"] if s["ats"] == "paylocity"}
    assert names == {"Henssler Financial", "Xtreme Solutions", "GDR Group"}
