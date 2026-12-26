from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlmodel import select

from job_agent.config import Settings, load_settings
from job_agent.discover import pipeline as pipeline_module
from job_agent.discover.base import RawJob
from job_agent.discover.near_miss import RULE_KEYWORDS, RULE_LOCATION, RULE_TITLE_WORD, find_miss
from job_agent.discover.workday import WorkdayFetcher
from job_agent.models import ATSType, Job, JobState, JobTrack, NearMiss, StateTransition

SOURCE = {
    "ats": "icims", "name": "Acme", "keywords": ["IT support", "Systems Analyst"],
    "sales_keywords": ["Sales Development"], "ai_keywords": ["AI Operations"],
}


def _raw(title: str, location: str | None = "Atlanta, GA", key: str = "1", **extra) -> RawJob:
    return RawJob(
        external_id=key, ats_type=ATSType.ICIMS, company="Acme", title=title,
        url=f"https://example.com/{key}", location=location, remote="remote" in (location or "").lower(),
        description_raw="Fix computers.", **extra,
    )


def _settings() -> Settings:
    settings = load_settings()
    settings.rate_limit_seconds = 0
    return settings


@pytest.mark.parametrize(
    "title, location, rule, track",
    [
        ("Software Asset Administrator", "Gainesville, GA", RULE_KEYWORDS, JobTrack.IT),
        ("AI Trainer", "Atlanta, GA", RULE_KEYWORDS, JobTrack.AI),
        ("Market Development Representative", "Atlanta, GA", RULE_KEYWORDS, JobTrack.SALES),
        ("Systems Engineer I", None, RULE_KEYWORDS, JobTrack.IT),  # listing gives no location
        ("IT Support Technician", "Savannah, GA", RULE_LOCATION, JobTrack.IT),
        ("IT Support Technician", "Remote, OR", RULE_LOCATION, JobTrack.IT),
        ("IT Support Technician", "United States", RULE_LOCATION, JobTrack.IT),
        ("IT Support Developer", "Atlanta, GA", RULE_TITLE_WORD, JobTrack.IT),
        ("Sales Development, Lead Generation", "Atlanta, GA", RULE_TITLE_WORD, JobTrack.SALES),
    ],
)
def test_one_rule_away_is_a_near_miss(title, location, rule, track):
    settings = _settings()
    settings.filters.location.accept_remote_us = True
    miss = find_miss(_raw(title, location), SOURCE, settings)
    assert miss is not None
    assert (miss.rule, miss.track) == (rule, track)


@pytest.mark.parametrize(
    "title, location",
    [
        ("IT Support Technician", "Atlanta, GA"),  # passes everything
        ("Senior IT Support Technician", "Atlanta, GA"),  # seniority is never a near miss
        ("IT Support Technician", "Austin, TX"),  # an office in another state
        ("Software Asset Administrator", "Austin, TX"),  # two rules away
        ("Lecturer, Information Systems", "Milledgeville, GA"),
        ("Registered Nurse", "Atlanta, GA"),
        ("Budget Analyst", "Atlanta, GA"),
        ("Network Engineer III", "Atlanta, GA"),
        ("IT Support Technician", "Remote, OR"),  # remote jobs aren't wanted
        ("Software Asset Administrator", "Remote, GA"),
    ],
)
def test_matches_and_far_misses_are_not_listed(title, location):
    assert find_miss(_raw(title, location), SOURCE, _settings()) is None


class ListingFetcher:
    """Like the iCIMS fetcher: lists everything, returns only matches."""

    listing: list[RawJob] = []
    wanted_seen: list[str] = []

    def fetch_jobs(self, source_cfg):
        wanted = source_cfg.get("wanted_keys", [])
        ListingFetcher.wanted_seen = list(wanted)
        self.listed_ids = {j.key for j in self.listing}
        return [j for j in self.listing if j.key in wanted]


def _run(session, monkeypatch, listing: list[RawJob]):
    pipeline_module.reset_backoff()
    ListingFetcher.listing = listing
    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.ICIMS: ListingFetcher})
    monkeypatch.setattr(pipeline_module, "load_sources", lambda: {"sources": [SOURCE]})
    return pipeline_module.run_discovery(session, _settings())


def _request(session) -> NearMiss:
    row = session.exec(select(NearMiss)).one()
    row.requested_at = datetime.now(UTC)
    session.add(row)
    session.commit()
    return row


def test_run_stores_near_misses_and_forgets_closed_ones(session, monkeypatch):
    assert _run(session, monkeypatch, [_raw("Software Asset Administrator"), _raw("Nurse", key="2")]) == []
    [row] = session.exec(select(NearMiss)).all()
    assert (row.source, row.key, row.rule) == ("Acme", "1", RULE_KEYWORDS)
    first_seen = row.first_seen

    _run(session, monkeypatch, [_raw("Software Asset Administrator")])
    assert session.exec(select(NearMiss)).one().first_seen == first_seen

    _run(session, monkeypatch, [_raw("Nurse", key="2")])
    assert session.exec(select(NearMiss)).all() == []


def test_brought_back_near_miss_becomes_a_job_once(session, monkeypatch):
    # Old and off-keyword: both would normally drop it.
    old = datetime.now(UTC) - timedelta(days=90)
    listing = [_raw("Software Asset Administrator", posted_at=None)]
    _run(session, monkeypatch, listing)
    _request(session)
    listing[0].posted_at = old

    [job] = _run(session, monkeypatch, listing)
    assert ListingFetcher.wanted_seen == ["1"]
    assert (job.title, job.state) == ("Software Asset Administrator", JobState.DISCOVERED)
    [step] = session.exec(select(StateTransition)).all()
    assert step.reason == "brought back: title keywords"

    # Next run: not fetched again, not listed as a near miss.
    assert _run(session, monkeypatch, listing) == []
    assert ListingFetcher.wanted_seen == []
    assert session.exec(select(NearMiss)).one().job_id == job.id
    assert session.exec(select(Job)).one().state == JobState.DISCOVERED


def test_age_limit_leaves_a_brought_back_job_alone(session):
    jobs = [_raw(f"Job {n}", key=str(n), posted_at=datetime.now(UTC) - timedelta(days=90)) for n in (1, 2)]
    pipeline_module._upsert_job(session, jobs[0], "brought back: title keywords")
    pipeline_module._upsert_job(session, jobs[1])
    session.commit()
    pipeline_module._expire_aged_out_jobs(session, _settings(), jobs, datetime.now(UTC))
    states = {j.title: j.state for j in session.exec(select(Job)).all()}
    assert states == {"Job 1": JobState.DISCOVERED, "Job 2": JobState.EXPIRED}


def test_brought_back_posting_still_gets_the_scam_check(session, monkeypatch):
    listing = [_raw("Software Asset Administrator")]
    _run(session, monkeypatch, listing)
    _request(session)
    scam_phrase = _settings().filters.ghost.scam_phrases[0]
    listing[0].description_raw = f"Great job. {scam_phrase}."
    assert _run(session, monkeypatch, listing) == []
    row = session.exec(select(NearMiss)).one()
    assert row.requested_at is None
    assert session.exec(select(Job)).all() == []


def test_failed_near_miss_sync_never_stops_discovery(session, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("bad rule")

    monkeypatch.setattr("job_agent.discover.near_miss.find_miss", boom)
    assert _run(session, monkeypatch, [_raw("Software Asset Administrator")]) == []


def test_workday_lists_non_matches_and_fetches_wanted_ones():
    path = "/job/Atlanta/Asset-Administrator_JR-7"
    postings = [
        {"title": "Asset Administrator", "externalPath": path, "locationsText": "Atlanta, GA"},
        {"title": "Asset Clerk", "externalPath": "/job/Reno/Asset-Clerk_JR-8", "locationsText": "Reno, NV"},
    ]
    detail = {"jobPostingInfo": {"jobReqId": "JR-7", "location": "Atlanta, GA", "jobDescription": "Track laptops."}}

    def handler(request):
        if request.url.path.endswith("/jobs"):
            return httpx.Response(200, json={"total": 2, "jobPostings": postings})
        return httpx.Response(200, json=detail)

    fetcher = WorkdayFetcher(client=httpx.Client(transport=httpx.MockTransport(handler)))
    cfg = {"name": "W", "board_token": "https://w.wd1.myworkdayjobs.com/careers", "keywords": ["IT support"]}
    assert fetcher.fetch_jobs(cfg) == []
    [listed] = fetcher.listing  # Reno is out of area
    assert listed.key == path
    assert listed.url == f"https://w.wd1.myworkdayjobs.com/careers{path}"

    [job] = fetcher.fetch_jobs({**cfg, "wanted_keys": [path]})
    assert (job.external_id, job.key, job.description_raw) == ("JR-7", path, "Track laptops.")


def test_bring_back_reopens_an_expired_copy_of_the_posting(session, monkeypatch):
    listing = [_raw("Software Asset Administrator")]
    _run(session, monkeypatch, listing)
    _request(session)
    session.add(
        Job(ats_type=ATSType.ICIMS, company="Acme", title="Old copy", url=listing[0].url, state=JobState.EXPIRED)
    )
    session.commit()
    [job] = _run(session, monkeypatch, listing)
    assert (job.title, job.state) == ("Old copy", JobState.DISCOVERED)


def test_workday_near_misses_skip_places_abroad_and_survive_a_page_retry(monkeypatch):
    monkeypatch.setattr("job_agent.discover.workday.time.sleep", lambda seconds: None)
    places = ["IND-Pune-Office", "Austin, Texas", "Main Campus", "Atlanta, GA"]
    postings = [
        {"title": f"Systems Clerk {n}", "externalPath": f"/job/x/Clerk_JR-{n}", "locationsText": place}
        for n, place in enumerate(places)
    ]
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"total": 4, "jobPostings": postings})

    fetcher = WorkdayFetcher(client=httpx.Client(transport=httpx.MockTransport(handler)))
    cfg = {"name": "W", "board_token": "https://w.wd1.myworkdayjobs.com/careers", "keywords": ["IT support"]}
    assert fetcher.fetch_jobs(cfg) == []
    # Outside Georgia is dropped; a facility name nobody can place is kept.
    assert [j.location for j in fetcher.listing] == ["Main Campus", "Atlanta, GA"]
