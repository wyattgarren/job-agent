from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import yaml
from sqlmodel import select

from job_agent.config import load_settings, load_sources
from job_agent.discover import pipeline as pipeline_module
from job_agent.discover.liveness import check_job_alive
from job_agent.discover.rss import (
    RssFetcher,
    item_external_id,
    job_title_from_item,
    parse_feed,
    parse_rss_date,
)
from job_agent.models import ApplyMode, ATSType, Job, JobState, SourceRun, SourceRunStatus

FIXTURES = Path(__file__).parent / "fixtures"
# Trimmed from the live GCSU IT feed on 2026-12-21: three position
# postings and one news item. Staff names are replaced with "staff".
FEED = (FIXTURES / "rss_gcsu_it_feed.xml").read_text()
FEED_URL = "https://frontpage.gcsu.edu/taxonomy/term/383/feed"
COMPANY = "Georgia College & State University"
SOURCE = {
    "name": COMPANY,
    "ats": "rss",
    "board_token": FEED_URL,
    "title_prefix": "Position posting:",
    "location": "Milledgeville, GA",
    "apply_mode": "manual",
    "keywords": ["Technology Support", "systems administrator"],
}


def _fetcher(text: str = FEED, status: int = 200) -> tuple[RssFetcher, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, text=text)

    return RssFetcher(client=httpx.Client(transport=httpx.MockTransport(handler))), requests


# ---- parsing ----


def test_parse_feed_reads_every_item():
    items = parse_feed(FEED)
    assert [i["title"] for i in items] == [
        "IT Service Desk Holiday Hours - Dec. 2026-Jan.2027",
        "Position posting: Director of Data Services",
        "Position posting: Technology Support Specialist II",
        "Position posting: Systems Administrator - Advanced",
    ]
    assert items[2]["link"] == "https://frontpage.gcsu.edu/node/25513"


def test_job_title_from_item_strips_prefix_and_skips_news():
    assert job_title_from_item("Position posting: Technology Support Specialist II", "Position posting:") == (
        "Technology Support Specialist II"
    )
    # Trailing space in the live feed ("Operations Manager "), any case.
    assert job_title_from_item("position POSTING: Operations Manager ", "Position posting:") == "Operations Manager"
    assert job_title_from_item("IT Service Desk holiday hours", "Position posting:") is None
    assert job_title_from_item("Position posting:", "Position posting:") is None


def test_item_external_id_prefers_node_number():
    assert item_external_id({"link": "https://frontpage.gcsu.edu/node/25513", "guid": "25513 at x"}) == "25513"
    assert item_external_id({"link": "https://example.edu/jobs/abc", "guid": "abc-1"}) == "abc-1"
    assert item_external_id({"link": "https://example.edu/jobs/abc", "guid": ""}) == "https://example.edu/jobs/abc"


def test_parse_rss_date():
    assert parse_rss_date("Mon, 12 Oct 2026 14:07:38 +0000") == datetime(2026, 10, 12, 14, 7, 38, tzinfo=UTC)
    assert parse_rss_date("Mon, 12 Oct 2026 10:07:38 -0400") == datetime(2026, 10, 12, 14, 7, 38, tzinfo=UTC)
    assert parse_rss_date(None) is None
    assert parse_rss_date("not a date") is None


# ---- fetcher ----


def test_fetch_jobs_returns_only_position_postings():
    fetcher, requests = _fetcher()
    jobs = fetcher.fetch_jobs(SOURCE)
    assert len(requests) == 1  # the whole feed in one request
    assert [j.title for j in jobs] == [
        "Director of Data Services",
        "Technology Support Specialist II",
        "Systems Administrator - Advanced",
    ]


def test_fetch_jobs_builds_raw_job():
    fetcher, _ = _fetcher()
    job = next(j for j in fetcher.fetch_jobs(SOURCE) if j.title == "Technology Support Specialist II")
    assert job.external_id == "25513"
    assert job.ats_type == ATSType.RSS
    assert job.company == COMPANY
    assert job.url == "https://frontpage.gcsu.edu/node/25513"
    assert job.location == "Milledgeville, GA"
    assert job.remote is False
    assert job.posted_at == datetime(2026, 10, 12, 14, 7, 38, tzinfo=UTC)
    assert "Information Technology is hiring for the position of Technology Support Specialist II" in (
        job.description_raw
    )
    assert "<" not in job.description_raw


def test_fetch_is_always_truncated_so_nothing_expires_on_absence():
    fetcher, _ = _fetcher()
    fetcher.fetch_jobs(SOURCE)
    assert fetcher.truncated is True


def test_fetch_lists_every_item_including_news():
    fetcher, _ = _fetcher()
    fetcher.fetch_jobs(SOURCE)
    assert len(fetcher.listed_ids) == 4
    assert "25900" in fetcher.listed_ids  # the holiday-hours news post


def test_fetch_jobs_empty_feed_raises():
    empty = '<?xml version="1.0"?><rss version="2.0"><channel><title>IT</title></channel></rss>'
    fetcher, _ = _fetcher(empty)
    with pytest.raises(ValueError, match="no items"):
        fetcher.fetch_jobs(SOURCE)


def test_fetch_jobs_http_error_raises():
    fetcher, _ = _fetcher(status=503)
    with pytest.raises(httpx.HTTPStatusError):
        fetcher.fetch_jobs(SOURCE)


# ---- pipeline ----


def _run(session, monkeypatch, fetcher, age_limit: bool = True):
    pipeline_module.reset_backoff()
    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.RSS: lambda: fetcher})
    monkeypatch.setattr(pipeline_module, "load_sources", lambda: {"sources": [SOURCE]})
    # The real settings.yaml, so its location and title filters are the
    # ones that decide what a Milledgeville posting looks like.
    settings = load_settings()
    settings.rate_limit_seconds = 0
    if not age_limit:
        # The fixture's postings are from Sept-Oct 2026, older than the
        # 60-day age limit; lift it so the other filters are tested.
        settings.filters.ghost.max_posting_age_days = 100_000
    pipeline_module.run_discovery(session, settings)


def test_pipeline_keeps_it_titles_and_drops_director(session, monkeypatch):
    fetcher, _ = _fetcher()
    _run(session, monkeypatch, fetcher, age_limit=False)
    jobs = session.exec(select(Job)).all()
    assert sorted(j.title for j in jobs) == ["Systems Administrator - Advanced", "Technology Support Specialist II"]
    tss = next(j for j in jobs if j.title == "Technology Support Specialist II")
    assert tss.apply_mode == ApplyMode.MANUAL
    assert tss.location == "Milledgeville, GA"
    run = session.exec(select(SourceRun)).one()
    assert run.status == SourceRunStatus.OK
    assert run.fetched == 4  # every feed item, so a quiet month isn't a "dead" board


def test_pipeline_drops_postings_past_the_age_limit(session, monkeypatch):
    # settings.yaml: 60 days. Every fixture posting is older than that
    # by 2026-12-21, so none are added (and the board isn't called stale).
    fetcher, _ = _fetcher()
    _run(session, monkeypatch, fetcher)
    assert session.exec(select(Job)).all() == []
    run = session.exec(select(SourceRun)).one()
    assert run.status == SourceRunStatus.OK


def test_pipeline_never_expires_a_job_that_left_the_feed(session, monkeypatch):
    job = Job(
        external_id="24000", ats_type=ATSType.RSS, company=COMPANY,
        title="Technology Support Specialist I", url="https://frontpage.gcsu.edu/node/24000",
        state=JobState.PENDING_APPROVAL,
    )
    session.add(job)
    session.commit()
    fetcher, _ = _fetcher()
    _run(session, monkeypatch, fetcher, age_limit=False)
    session.refresh(job)
    assert job.state == JobState.PENDING_APPROVAL


# ---- liveness ----


def test_rss_job_has_no_liveness_check(monkeypatch):
    monkeypatch.setattr("job_agent.discover.liveness.load_sources", lambda: {"sources": [SOURCE]})

    def handler(request):  # pragma: no cover -- must never be called
        raise AssertionError("no request expected")

    job = Job(
        external_id="25513", ats_type=ATSType.RSS, company=COMPANY,
        title="Technology Support Specialist II", url="https://frontpage.gcsu.edu/node/25513",
    )
    assert check_job_alive(job, httpx.Client(transport=httpx.MockTransport(handler))) is None


# ---- config ----


def test_gcsu_source_config():
    sources = yaml.safe_load((Path(__file__).parent.parent / "config" / "sources.yaml").read_text())["sources"]
    gcsu = next(s for s in sources if s["name"] == COMPANY)
    assert gcsu["ats"] == "rss"
    assert gcsu["board_token"] == FEED_URL
    assert gcsu["title_prefix"] == "Position posting:"
    assert gcsu["location"] == "Milledgeville, GA"
    assert ApplyMode(gcsu["apply_mode"]) == ApplyMode.MANUAL
    assert "Technology Support" in gcsu["keywords"]
    assert any(s["name"] == COMPANY for s in load_sources()["sources"])
