"""accept_remote_us: false keeps hybrid and in-person jobs only."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlmodel import select

import job_agent.discover.pipeline as pipeline_module
from job_agent.config import LocationFilterSettings, Settings, load_settings, load_sources
from job_agent.db import get_engine, get_session, init_db
from job_agent.discover.ashby import AshbyFetcher
from job_agent.discover.base import HYBRID, ONSITE, REMOTE, RawJob, parse_workplace
from job_agent.discover.filters import filter_jobs, is_fully_remote, matches_location
from job_agent.discover.lever import LeverFetcher
from job_agent.discover.smartrecruiters import SmartRecruitersFetcher
from job_agent.discover.source_health import configured_sources
from job_agent.discover.usajobs import UsaJobsFetcher
from job_agent.discover.workday import _resolve_location
from job_agent.models import ATSType, Job, JobState, StateTransition
from job_agent.transitions import brought_back_reason

LOCATION = LocationFilterSettings(accept_remote_us=False, georgia_cities={"metro": ["Atlanta"]})


def _raw(location=None, title="Help Desk Technician", **extra) -> RawJob:
    return RawJob(
        external_id="1", ats_type=ATSType.GREENHOUSE, company="Acme", title=title, url="https://x/1",
        location=location, remote="remote" in (location or "").lower(), description_raw="", **extra,
    )


@pytest.mark.parametrize(
    "location",
    [
        "Atlanta, GA", "Hybrid - Atlanta, GA", "Atlanta, GA (Hybrid/Remote)", "Atlanta, GA or Remote",
        "Atlanta, GA (Remote Eligible)", "Atlanta, GA; Remote, US", "Remote; Atlanta, GA", "Georgia",
    ],
)
def test_hybrid_and_office_jobs_stay(location):
    assert matches_location(_raw(location), LOCATION)


@pytest.mark.parametrize(
    "location",
    [
        "Remote", "Remote, United States", "Remote - Atlanta, GA", "Atlanta, GA (Remote)", "Remote, GA",
        "VIRTUAL-GA", "Virtual, USA", "Remote, OR", "Austin, TX; Remote, GA",
    ],
)
def test_remote_jobs_are_dropped(location):
    assert not matches_location(_raw(location), LOCATION)


@pytest.mark.parametrize(
    "title, remote",
    [
        ("Help Desk Technician (Remote)", True),
        ("Help Desk Technician - Remote", True),
        ("Remote - Help Desk Technician", True),
        ("Help Desk Technician (100% Remote, US)", True),
        ("Remote Support Technician", False),
        ("IT Technician (Remote Support)", False),
        ("Help Desk Technician (Hybrid/Remote)", False),
    ],
)
def test_remote_in_the_title(title, remote):
    assert is_fully_remote(_raw("Atlanta, GA", title)) is remote


def test_the_sources_own_field_beats_the_wording():
    assert is_fully_remote(_raw("Atlanta, GA", workplace=REMOTE))
    assert not is_fully_remote(_raw("Remote - Atlanta, GA", workplace=HYBRID))
    assert matches_location(_raw("Remote - Atlanta, GA", workplace=HYBRID), LOCATION)
    assert parse_workplace("Remote") == REMOTE
    assert parse_workplace("on-site") == ONSITE
    assert parse_workplace("Remote Eligible") is None
    assert parse_workplace(None) is None


def test_prefiltered_remote_job_is_dropped_too():
    jobs = [_raw("Atlanta, GA", location_prefiltered=True, workplace=w) for w in (REMOTE, HYBRID)]
    kept = filter_jobs(
        jobs, keywords=["help desk"], location_filter=LOCATION, ambiguous_titles=[], title_exclude=[]
    )
    assert [j.workplace for j in kept] == [HYBRID]


def test_fetchers_read_the_workplace_field():
    lever = {"id": "1", "text": "Help Desk", "hostedUrl": "https://x/1", "categories": {"location": "Atlanta"}}
    assert LeverFetcher._to_raw_job({**lever, "workplaceType": "remote"}, "A").workplace == REMOTE
    assert LeverFetcher._to_raw_job({**lever, "workplaceType": "unspecified"}, "A").workplace is None
    ashby = {
        "id": "1", "title": "Help Desk", "jobUrl": "https://jobs.ashbyhq.com/a/1",
        "location": "Atlanta", "isRemote": True,
    }
    assert AshbyFetcher._to_raw_job({**ashby, "workplaceType": "Hybrid"}, "A").workplace == HYBRID
    posting = {"id": "1", "name": "Help Desk", "location": {"city": "Atlanta", "remote": True, "hybrid": True}}
    assert SmartRecruitersFetcher._to_raw_job(posting, "A", "a", "").workplace == HYBRID


def test_workday_remote_place_is_not_kept_as_unverified():
    for place in ("Remote - USA", "Remote/Nationwide", "Virtual"):
        assert _resolve_location(place, LOCATION, {}, []) == (False, False), place
    assert _resolve_location("Building 7", LOCATION, {}, []) == (True, False)


def test_usajobs_telework_only_counts_near_home():
    away = {"PositionLocation": [{"CityName": "Fort Meade", "CountrySubDivisionCode": "Maryland"}]}
    home = {"PositionLocation": [{"CityName": "Atlanta", "CountrySubDivisionCode": "Georgia"}]}
    telework = {"TeleworkEligible": True}
    assert UsaJobsFetcher._resolve_location(False, away, telework, LOCATION) == (False, True)
    assert UsaJobsFetcher._resolve_location(False, home, telework, LOCATION) == (True, True)


def _run(session, monkeypatch, sources=()):
    settings = Settings(rate_limit_seconds=0)
    settings.filters.location = LOCATION
    monkeypatch.setattr(pipeline_module, "load_sources", lambda: {"sources": list(sources)})
    return pipeline_module.run_discovery(session, settings)


def test_stored_remote_jobs_are_rejected_on_the_next_run(session, monkeypatch):
    def add(name, state=JobState.PENDING_APPROVAL, location="Remote, United States", remote=True):
        job = Job(
            ats_type=ATSType.GREENHOUSE, company=name, title="Help Desk Technician",
            url=f"https://x/{name}", location=location, remote=remote, state=state,
        )
        session.add(job)
        session.commit()
        return job

    queued = add("queued")
    flagged = add("flagged", location="Atlanta, GA")  # only the source's own field said remote
    kept = [
        add("hybrid", location="Atlanta, GA (Hybrid/Remote)"),
        add("office", location="Atlanta, GA", remote=False),
        add("approved", JobState.APPROVED),
        add("applied", JobState.APPLIED),
        add("wanted"),
    ]
    session.add(
        StateTransition(job_id=kept[-1].id, to_state=JobState.SCORED, reason=brought_back_reason("low score"))
    )
    session.commit()
    before = [j.state for j in kept]

    _run(session, monkeypatch)
    assert {queued.state, flagged.state} == {JobState.REJECTED}
    assert [j.state for j in kept] == before
    reasons = session.exec(select(StateTransition.reason).where(StateTransition.job_id == queued.id)).all()
    assert reasons == ["fully remote (looking for hybrid or in-person)"]


def test_job_labeled_hybrid_by_its_board_survives_the_next_run(session, monkeypatch):
    class Board:
        def fetch_jobs(self, source_cfg):
            return [
                _raw("Remote - Atlanta, GA", workplace=HYBRID, posted_at=datetime.now(UTC)),
            ]

    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.GREENHOUSE: Board})
    source = {"name": "Acme", "ats": "greenhouse", "board_token": "acme", "keywords": ["help desk"]}
    [job] = _run(session, monkeypatch, [source])
    assert job.workplace == HYBRID
    _run(session, monkeypatch, [source])
    session.refresh(job)
    assert job.state == JobState.DISCOVERED


def test_workplace_column_is_added_to_an_older_database(tmp_path):
    path = tmp_path / "old.db"
    init_db(path)
    engine = get_engine(path)
    with engine.connect() as conn:
        conn.exec_driver_sql("ALTER TABLE job DROP COLUMN workplace")
        conn.commit()
    init_db(path)
    with get_session(path) as session:
        assert session.exec(select(Job)).all() == []


def test_remote_only_source_is_not_fetched(session, monkeypatch):
    def fail():
        raise AssertionError("fetched a remote-only source")

    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.HIMALAYAS: fail})
    source = {"name": "Himalayas", "ats": "himalayas", "remote_only": True}
    assert _run(session, monkeypatch, [source]) == []
    assert configured_sources({"sources": [source]}, accept_remote=False) == []
    assert configured_sources({"sources": [source]}) == [("Himalayas", "himalayas")]


def test_configured_for_hybrid_and_in_person_only():
    assert load_settings().filters.location.accept_remote_us is False
    assert [s["name"] for s in load_sources()["sources"] if s.get("remote_only")] == ["Himalayas"]
