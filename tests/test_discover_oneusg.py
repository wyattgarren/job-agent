from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
import yaml
from sqlmodel import select

import job_agent.discover.oneusg as oneusg_module
from job_agent.config import Settings, load_settings
from job_agent.discover import pipeline as pipeline_module
from job_agent.discover.base import RawJob
from job_agent.discover.filters import matches_keywords, matches_location, matches_title_exclude
from job_agent.discover.liveness import check_job_alive
from job_agent.discover.oneusg import (
    MORE_ACTION,
    VIEW_ALL_ACTION,
    OneUsgFetcher,
    extract_description,
    jobs_found,
    parse_form_state,
    parse_posted_date,
    parse_results,
    posting_url,
    search_url,
)
from job_agent.models import ApplyMode, ATSType, Job, JobState, SourceRun, SourceRunStatus

FIXTURES = Path(__file__).parent / "fixtures"
SEARCH = (FIXTURES / "oneusg_search.html").read_text()
PAGE1 = (FIXTURES / "oneusg_results_page1.html").read_text()
PAGE2 = (FIXTURES / "oneusg_results_page2.html").read_text()
DETAIL = (FIXTURES / "oneusg_job.html").read_text()
KEYWORDS = ["Systems Support Specialist", "IT Support", "help desk"]
SOURCE = {
    "name": "Middle Georgia State University",
    "ats": "oneusg",
    "board_token": "83000",
    "keywords": KEYWORDS,
    "location_aliases": {"Middle GA State University": "Macon, GA"},
}


@pytest.fixture(autouse=True)
def _no_real_pacing(monkeypatch):
    monkeypatch.setattr(oneusg_module.time, "sleep", lambda seconds: None)


class PeopleSoft(httpx.BaseTransport):
    """Plays the site's flow: GET search -> POST View All -> POST more."""

    def __init__(self, page1=PAGE1, page2=PAGE2, detail_status=200):
        self.page1 = page1
        self.page2 = page2
        self.detail_status = detail_status
        self.requests: list[httpx.Request] = []
        self.posts: list[dict] = []

    def handle_request(self, request):
        self.requests.append(request)
        if request.method == "POST":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.posts.append(form)
            if form.get("ICAction") == VIEW_ALL_ACTION:
                return httpx.Response(200, text=self.page1)
            if form.get("ICAction") == MORE_ACTION:
                return httpx.Response(200, text=self.page2)
            return httpx.Response(500)
        if "JobOpeningId" in request.url.query.decode():
            return httpx.Response(self.detail_status, text=DETAIL)
        return httpx.Response(200, text=SEARCH)


def _fetcher(transport) -> OneUsgFetcher:
    return OneUsgFetcher(client=httpx.Client(transport=transport))


# ---- parsing ----


def test_parse_form_state_reads_hidden_fields():
    state = parse_form_state(SEARCH)
    assert state["ICSID"] == "PAGQCbXkpAGGMb/IWtkz3YWFxCU7hC"
    assert state["ICStateNum"] == "5"
    assert state["ICAction"] == "None"


def test_parse_form_state_rejects_pages_without_form():
    with pytest.raises(ValueError):
        parse_form_state("<html><body>Error</body></html>")


def test_parse_results_rows():
    assert jobs_found(PAGE1) == 4
    rows = parse_results(PAGE1)
    assert [r["id"] for r in rows] == ["306992", "306950"]
    assert rows[0]["title"] == "Part Time Instructor - Mathematics & Statistics"
    assert rows[1] == {
        "id": "306950",
        "title": "Systems Support Specialist I",
        "location": "MGA - Macon",
        "department": "Information Technology",
        "posted": "12/18/2026",
    }
    assert len(parse_results(PAGE2)) == 4


def test_urls_and_dates():
    assert search_url("83000").endswith("HRS_CG_SEARCH_FL.GBL?FOCUS=Applicant&SiteId=83000")
    url = posting_url("83000", "306950")
    assert "Page=HRS_APP_JBPST_FL" in url and "SiteId=83000" in url and "JobOpeningId=306950" in url
    assert parse_posted_date("12/18/2026") == datetime(2026, 12, 18, tzinfo=UTC)
    assert parse_posted_date("") is None
    assert parse_posted_date("2026-12-18") is None


def test_extract_description_drops_scripts():
    text = extract_description(DETAIL)
    assert "help desk support for faculty, staff & students" in text
    assert "getElementById" not in text


# ---- fetch_jobs ----


def test_fetch_jobs_walks_view_all_and_more_then_filters():
    transport = PeopleSoft()
    fetcher = _fetcher(transport)
    jobs = fetcher.fetch_jobs(SOURCE)

    assert [p["ICAction"] for p in transport.posts] == [VIEW_ALL_ACTION, MORE_ACTION]
    # Each POST echoes the state of the page it came from.
    assert transport.posts[0]["ICStateNum"] == "5"
    assert transport.posts[1]["ICStateNum"] == "13"
    assert all(p["ICSID"] == "PAGQCbXkpAGGMb/IWtkz3YWFxCU7hC" for p in transport.posts)
    assert fetcher.listed_ids == {"306992", "306950", "306951", "306001"}

    by_id = {j.external_id: j for j in jobs}
    assert set(by_id) == {"306950", "306951", "306001"}  # the instructor role doesn't match
    macon = by_id["306950"]
    assert macon.ats_type == ATSType.ONEUSG
    assert macon.company == "Middle Georgia State University"
    assert macon.location == "MGA - Macon"
    assert macon.posted_at == datetime(2026, 12, 18, tzinfo=UTC)
    assert macon.url == posting_url("83000", "306950")
    assert "Active Directory" in macon.description_raw
    assert by_id["306001"].location == "Macon, GA"  # aliased
    assert by_id["306951"].location == "MGA Cochran"  # passed through


def test_location_filter_keeps_macon_drops_cochran():
    jobs = {j.external_id: j for j in _fetcher(PeopleSoft()).fetch_jobs(SOURCE)}
    location = load_settings().filters.location
    assert matches_location(jobs["306950"], location)
    assert matches_location(jobs["306001"], location)
    assert not matches_location(jobs["306951"], location)


def test_fixed_location_overrides_row_location():
    jobs = _fetcher(PeopleSoft()).fetch_jobs(dict(SOURCE, location="Milledgeville, GA"))
    assert {j.location for j in jobs} == {"Milledgeville, GA"}


def test_single_page_needs_no_more_post():
    transport = PeopleSoft(page1=PAGE2)
    _fetcher(transport).fetch_jobs(SOURCE)
    assert [p["ICAction"] for p in transport.posts] == [VIEW_ALL_ACTION]


def test_more_that_adds_nothing_stops_and_marks_truncated():
    transport = PeopleSoft(page2=PAGE1)
    fetcher = _fetcher(transport)
    fetcher.fetch_jobs(SOURCE)
    assert [p["ICAction"] for p in transport.posts] == [VIEW_ALL_ACTION, MORE_ACTION]
    assert fetcher.listed_ids == {"306992", "306950"}
    assert fetcher.truncated is True


def test_full_listing_is_not_truncated():
    fetcher = _fetcher(PeopleSoft())
    fetcher.fetch_jobs(SOURCE)
    assert fetcher.truncated is False


def test_max_pages_marks_truncated(monkeypatch):
    monkeypatch.setattr(oneusg_module, "MAX_PAGES", 1)
    fetcher = _fetcher(PeopleSoft())
    fetcher.fetch_jobs(SOURCE)
    assert fetcher.listed_ids == {"306992", "306950"}
    assert fetcher.truncated is True


def test_detail_failure_keeps_row_with_fallback_description():
    jobs = _fetcher(PeopleSoft(detail_status=500)).fetch_jobs(SOURCE)
    job = next(j for j in jobs if j.external_id == "306950")
    assert job.description_raw == "Systems Support Specialist I. Department: Information Technology."


def test_results_page_without_count_raises():
    page = PAGE1.replace("<b>4</b> jobs found.", "")
    with pytest.raises(ValueError):
        _fetcher(PeopleSoft(page1=page)).fetch_jobs(SOURCE)


def test_empty_listing_raises_so_nothing_expires():
    empty = PAGE2.split("<ul class='ps_grid-body'")[0].replace("<b>4</b>", "<b>0</b>") + "</form></body></html>"
    with pytest.raises(ValueError):
        _fetcher(PeopleSoft(page1=empty)).fetch_jobs(SOURCE)


def test_oneusg_liveness_is_unknown(monkeypatch):
    job = Job(
        external_id="306950", ats_type=ATSType.ONEUSG, company="Middle Georgia State University",
        title="Systems Support Specialist I", url=posting_url("83000", "306950"),
    )

    def handler(request):
        raise AssertionError("no request expected")

    assert check_job_alive(job, httpx.Client(transport=httpx.MockTransport(handler))) is None


# ---- pipeline ----


class _FakeFetcher:
    def __init__(self, listed_ids: set[str]):
        self.listed_ids = listed_ids

    def fetch_jobs(self, source_cfg):
        return []


def _seed(session) -> Job:
    job = Job(
        external_id="306950", ats_type=ATSType.ONEUSG, company="Middle Georgia State University",
        title="Systems Support Specialist I", url=posting_url("83000", "306950"),
        state=JobState.PENDING_APPROVAL,
    )
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def _run(session, monkeypatch, fetcher):
    pipeline_module.reset_backoff()
    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.ONEUSG: lambda: fetcher})
    monkeypatch.setattr(pipeline_module, "load_sources", lambda: {"sources": [dict(SOURCE, keywords=[])]})
    pipeline_module.run_discovery(session, Settings(rate_limit_seconds=0))


def test_pipeline_keeps_listed_job_and_counts_full_listing(session, monkeypatch):
    job = _seed(session)
    _run(session, monkeypatch, _FakeFetcher({"306950", "306992", "1"}))
    session.refresh(job)
    assert job.state == JobState.PENDING_APPROVAL
    run = session.exec(select(SourceRun)).one()
    assert run.status == SourceRunStatus.OK
    assert run.fetched == 3


def test_pipeline_short_listing_expires_nothing(session, monkeypatch):
    # Real fetcher, "more" stops early: 306001 never loads but is still live.
    stored = Job(
        external_id="306001", ats_type=ATSType.ONEUSG, company="Middle Georgia State University",
        title="IT Support Specialist", url=posting_url("83000", "306001"), state=JobState.PENDING_APPROVAL,
    )
    session.add(stored)
    session.commit()
    _run(session, monkeypatch, _fetcher(PeopleSoft(page2=PAGE1)))
    session.refresh(stored)
    assert stored.state == JobState.PENDING_APPROVAL


def test_pipeline_expires_delisted_job(session, monkeypatch):
    job = _seed(session)
    _run(session, monkeypatch, _FakeFetcher({"306992"}))
    session.refresh(job)
    assert job.state == JobState.EXPIRED


# ---- config ----


def _sources() -> dict[str, dict]:
    sources = yaml.safe_load((Path(__file__).parent.parent / "config" / "sources.yaml").read_text())["sources"]
    return {s["name"]: s for s in sources}


@pytest.mark.parametrize(
    "name, site_id",
    [
        ("Georgia College & State University", "36000"),
        ("Middle Georgia State University", "83000"),
        ("Georgia Institute of Technology", "3000"),
        ("Kennesaw State University", "43000"),
        ("University of North Georgia", "53000"),
        ("Georgia Gwinnett College", "40000"),
        ("Atlanta Metropolitan State College", "61000"),
        ("University System of Georgia", "98000"),
    ],
)
def test_oneusg_source_config(name, site_id):
    source = _sources()[name]
    assert source["ats"] == "oneusg"
    assert str(source["board_token"]) == site_id
    assert ApplyMode(source["apply_mode"]) == ApplyMode.MANUAL
    assert "Systems Support Specialist" in source["keywords"]
    assert "sales_keywords" not in source


def test_gcsu_moved_from_rss_to_oneusg():
    gcsu = _sources()["Georgia College & State University"]
    assert gcsu["ats"] == "oneusg"
    assert gcsu["location"] == "Milledgeville, GA"


@pytest.mark.parametrize(
    "title",
    [
        "Systems Support Specialist I",
        "Systems Support Specialist II (Cochran Campus)",
        "Systems Support Analyst I",
        "IT Systems Support Associate",
        "School Technology Specialist",
    ],
)
def test_usg_and_fulton_titles_pass_real_filters(title):
    keywords = _sources()["Kennesaw State University"]["keywords"]
    filters = load_settings().filters
    job = RawJob(
        external_id="1", ats_type=ATSType.ONEUSG, company="Kennesaw State University", title=title,
        url="https://example.test/1", location="Kennesaw, Georgia", remote=False, description_raw="",
    )
    assert matches_keywords(job, keywords, filters.ambiguous_titles)
    assert matches_title_exclude(job, filters.title_exclude, filters.title_exclude_override)
