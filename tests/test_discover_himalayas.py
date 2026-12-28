from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlmodel import select

from job_agent.config import Settings, load_sources
from job_agent.discover import himalayas as himalayas_module
from job_agent.discover import pipeline as pipeline_module
from job_agent.discover.himalayas import HimalayasFetcher, excludes_georgia, himalayas_job_id
from job_agent.discover.liveness import check_himalayas_alive
from job_agent.models import ATSType, Job, JobState, JobTrack, NearMiss

SOURCE = {
    "name": "Himalayas",
    "ats": "himalayas",
    "search_queries": ["help desk"],
    "keywords": ["help desk"],
    "sales_keywords": ["Sales Development"],
}


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(himalayas_module.time, "sleep", lambda seconds: None)


def _posting(slug: str, title: str = "Help Desk Technician", company: str = "Acme IT", days_old: int = 1, **extra):
    """Same shape as a live search result (checked 2026-12-25)."""
    posted = datetime.now(UTC) - timedelta(days=days_old)
    company_slug = company.lower().replace(" ", "-")
    link = f"https://himalayas.app/companies/{company_slug}/jobs/{slug}"
    return {
        "guid": link,
        "applicationLink": f"{link}?utm_source=api",
        "title": title,
        "companyName": company,
        "locationRestrictions": ["United States"],
        "description": "<p>Answer tickets.</p>",
        "pubDate": int(posted.timestamp()),
        **extra,
    }


def _fetcher(*pages, requests=None):
    """Serves `pages` in order (a list of postings or a status code), then
    empty pages."""
    remaining = list(pages)

    def handler(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            requests.append(request)
        page = remaining.pop(0) if remaining else []
        if isinstance(page, int):
            return httpx.Response(page)
        return httpx.Response(200, json={"jobs": page})

    return HimalayasFetcher(client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_maps_fields_and_keeps_the_application_link_unchanged():
    [job] = _fetcher([_posting("help-1")]).fetch_jobs(SOURCE)
    assert job.ats_type == ATSType.HIMALAYAS
    assert job.company == "Acme IT"
    assert job.external_id == "acme-it/help-1"
    assert job.url == "https://himalayas.app/companies/acme-it/jobs/help-1?utm_source=api"
    assert job.location == "Remote, United States" and job.remote
    assert job.description_raw == "Answer tickets."
    assert (datetime.now(UTC) - job.posted_at).days == 1


def test_asks_for_us_jobs_at_each_level():
    requests = []
    _fetcher(requests=requests).fetch_jobs({**SOURCE, "seniority": ["Entry-level", "Mid-level"]})
    assert [r.url.params["seniority"] for r in requests] == ["Entry-level", "Mid-level"]
    assert all(r.url.params["country"] == "US" for r in requests)


def test_drops_the_country_georgia_and_keeps_worldwide_jobs():
    jobs = _fetcher(
        [
            _posting("tbilisi", locationRestrictions=["Georgia", "Poland"]),
            _posting("anywhere", locationRestrictions=[]),
        ]
    ).fetch_jobs(SOURCE)
    assert [(j.external_id, j.location) for j in jobs] == [("acme-it/anywhere", "Remote")]


def test_matches_titles_only_and_skips_excluded_companies():
    page = [
        _posting("rep", title="Customer Service Representative", description="Help desk calls."),
        _posting("spam", company="Spam Co"),
        _posting("good"),
    ]
    fetcher = _fetcher(page)
    jobs = fetcher.fetch_jobs({**SOURCE, "exclude_companies": ["spam co"]})
    assert [j.external_id for j in jobs] == ["acme-it/good"]
    # All three still count as fetched, so the source shows as alive.
    assert len(fetcher.listed_ids) == 3


def test_stops_paging_at_old_postings():
    requests = []
    _fetcher([_posting("old", days_old=90)], requests=requests).fetch_jobs({**SOURCE, "max_pages": 5})
    assert len(requests) == 1


def test_rate_limit_keeps_what_was_already_read():
    source = {**SOURCE, "search_queries": ["help desk", "IT support"], "max_pages": 1}
    assert len(_fetcher([_posting("a")], 429).fetch_jobs(source)) == 1


def test_rate_limit_on_the_first_request_is_an_error():
    with pytest.raises(httpx.HTTPStatusError):
        _fetcher(429).fetch_jobs(SOURCE)


def test_job_id_from_guid():
    assert himalayas_job_id("https://himalayas.app/companies/acme/jobs/tech") == "acme/tech"
    assert himalayas_job_id("https://himalayas.app/jobs/tech") is None
    assert himalayas_job_id("") is None


@pytest.mark.parametrize(
    ("text", "excluded"),
    [
        ("You must live in one of these states: Arizona, California, Florida, Georgia, Idaho.", False),
        ("You must live in one of these states: Arizona, California, Florida, Idaho.", True),
        ("We are currently hiring for this position in the following states: DC, FL, GA, IL, LA", False),
        ("We are currently hiring for this position in the following states: DC, FL, IL, LA", True),
        ("You must live in one of these states: ARIZONA, CALIFORNIA, FLORIDA, GEORGIA, IDAHO.", False),
        ("Must be located in the United States. Offices: Austin, Texas and Denver, Colorado.", False),
        ("Help Desk Technician for a team in Ohio.", False),
    ],
)
def test_excludes_georgia(text, excluded):
    assert excludes_georgia(text) is excluded


@pytest.mark.parametrize(("status", "alive"), [(200, True), (404, False), (410, False), (500, None)])
def test_liveness(status, alive):
    urls = []

    def handler(request):
        urls.append(str(request.url))
        return httpx.Response(status, json={})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert check_himalayas_alive(client, "acme/tech") is alive
    assert urls == ["https://himalayas.app/jobs/api/companies/acme/jobs/tech"]


# --- In the pipeline ---------------------------------------------------------


def _discover(session, monkeypatch, postings, **source):
    pipeline_module.reset_backoff()
    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.HIMALAYAS: lambda: _fetcher(postings)})
    monkeypatch.setattr(pipeline_module, "load_sources", lambda: {"sources": [{**SOURCE, **source}]})
    return pipeline_module.run_discovery(session, Settings(rate_limit_seconds=0))


def _stored(session, **fields) -> Job:
    job = Job(
        **{
            "ats_type": ATSType.HIMALAYAS, "company": "Acme IT", "title": "Help Desk Technician",
            "url": "https://example.com/1", "external_id": "acme-it/stored", **fields,
        }
    )
    session.add(job)
    session.commit()
    return job


def test_job_already_known_from_another_board_is_skipped(session, monkeypatch):
    _stored(session, ats_type=ATSType.GREENHOUSE, company="Acme IT, Inc.")
    postings = [_posting("same"), _posting("new", company="Other Co"), _posting("copy", company="Other Co")]
    found = _discover(session, monkeypatch, postings)
    assert [j.external_id for j in found] == ["other-co/new"]


def test_new_jobs_are_capped_by_track_newest_first(session, monkeypatch):
    postings = [_posting(f"it-{n}", company=f"IT {n}", days_old=n) for n in (3, 1, 2)]
    postings += [_posting("s", title="Sales Development Representative", company="Sales Co", days_old=9)]
    limits = {"max_new_per_run": {"IT": 2}}

    found = _discover(session, monkeypatch, postings, **limits)
    assert [j.external_id for j in found] == ["it-1/it-1", "it-2/it-2", "sales-co/s"]
    assert found[-1].track == JobTrack.SALES

    # The one left over arrives on the next run.
    assert [j.external_id for j in _discover(session, monkeypatch, postings, **limits)] == ["it-3/it-3"]


def test_closed_jobs_are_expired_and_listed_or_applied_ones_left_alone(session, monkeypatch):
    closed = _stored(session, state=JobState.TAILORED)
    applied = _stored(session, url="https://example.com/2", external_id="a/2", state=JobState.APPLIED)
    listed = _stored(session, url="https://example.com/3", external_id="acme-it/listed", state=JobState.TAILORED)
    checked = []
    monkeypatch.setattr(pipeline_module, "check_job_alive", lambda job, client: checked.append(job.external_id) or False)

    _discover(session, monkeypatch, [_posting("listed")])

    assert checked == ["acme-it/stored"]
    states = {j.external_id: j.state for j in session.exec(select(Job)).all()}
    assert states[closed.external_id] == JobState.EXPIRED
    assert states[applied.external_id] == JobState.APPLIED
    assert states[listed.external_id] == JobState.TAILORED


def test_closed_job_checks_are_capped_and_start_with_the_longest_unchecked(session, monkeypatch):
    monkeypatch.setattr(pipeline_module, "_MAX_LIVENESS_CHECKS", 2)
    now = datetime.now(UTC)
    for n, days_ago in enumerate([1, 4, 2, 3]):
        _stored(session, url=f"https://example.com/{n}", external_id=f"a/{days_ago}", title=f"Tech {n}",
                discovered_at=now - timedelta(days=days_ago))
    checked, clients = [], set()

    def fake_check(job, client):
        checked.append(job.external_id)
        clients.add(id(client))
        return None  # an unclear answer still counts as a check

    monkeypatch.setattr(pipeline_module, "check_job_alive", fake_check)

    _discover(session, monkeypatch, [_posting("new")])
    assert checked == ["a/4", "a/3"]
    assert len(clients) == 1

    # The next run moves on to the ones it hasn't asked about yet.
    _discover(session, monkeypatch, [_posting("new")])
    assert checked == ["a/4", "a/3", "a/2", "a/1"]


def test_near_misses_are_not_kept(session, monkeypatch):
    postings = [_posting("dev", title="Help Desk Developer")]
    assert _discover(session, monkeypatch, postings) == []
    assert session.exec(select(NearMiss)).all() == []


def test_sources_yaml_entry_is_last_and_capped():
    source = load_sources()["sources"][-1]
    assert source["ats"] == "himalayas"
    assert set(source["max_new_per_run"]) == {track.value for track in JobTrack} - {"OT"}
    # The controls and networks trial doesn't search it: those jobs are on site.
    assert not source.get("ot_keywords")
