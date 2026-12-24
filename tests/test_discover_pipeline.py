from __future__ import annotations

from datetime import date, timedelta

import httpx
import pytest
from sqlmodel import select

from job_agent.config import Settings
from job_agent.discover import pipeline as pipeline_module
from job_agent.discover.base import RawJob
from job_agent.models import ApplyMode, ATSType, Job, JobState, StateTransition
from job_agent.outside import add_outside_application


class FakeFetcher:
    def __init__(self, jobs: list[RawJob]):
        self._jobs = jobs

    def fetch_jobs(self, source_cfg: dict) -> list[RawJob]:
        return self._jobs


def _raw_job(suffix: str, title: str = "IT Support Technician") -> RawJob:
    return RawJob(
        external_id=suffix,
        ats_type=ATSType.GREENHOUSE,
        company="GitLab",
        title=title,
        url=f"https://boards.greenhouse.io/gitlab/jobs/{suffix}",
        location="Remote",
        remote=True,
        description_raw="Support our internal IT systems and network.",
    )


def test_run_discovery_inserts_new_jobs_and_logs_transition(session, monkeypatch):
    pipeline_module.reset_backoff()
    jobs = [_raw_job("1"), _raw_job("2", title="Senior Support Manager")]
    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.GREENHOUSE: lambda: FakeFetcher(jobs)})
    monkeypatch.setattr(
        pipeline_module,
        "load_sources",
        lambda: {"sources": [{"ats": "greenhouse", "name": "GitLab", "keywords": ["support"]}]},
    )
    settings = Settings(rate_limit_seconds=0)

    discovered = pipeline_module.run_discovery(session, settings)

    assert len(discovered) == 1  # the senior/manager title is filtered out
    stored = session.exec(select(Job)).all()
    assert len(stored) == 1
    assert stored[0].state == JobState.DISCOVERED

    transitions = session.exec(select(StateTransition)).all()
    assert len(transitions) == 1
    assert transitions[0].to_state == JobState.DISCOVERED
    assert transitions[0].from_state is None


class FailingFetcher:
    def fetch_jobs(self, source_cfg: dict):
        raise RuntimeError("board is down")


def test_run_discovery_one_bad_source_does_not_block_others(session, monkeypatch):
    pipeline_module.reset_backoff()
    monkeypatch.setattr(
        pipeline_module,
        "FETCHERS",
        {ATSType.GREENHOUSE: lambda: FailingFetcher()},
    )
    monkeypatch.setattr(
        pipeline_module,
        "load_sources",
        lambda: {
            "sources": [
                {"ats": "greenhouse", "name": "BrokenCo", "keywords": []},
            ]
        },
    )
    settings = Settings(rate_limit_seconds=0)

    # should not raise even though the only source's fetch fails
    discovered = pipeline_module.run_discovery(session, settings)
    assert discovered == []
    assert pipeline_module._source_backoff["BrokenCo"]["failures"] == 1
    assert pipeline_module.get_failed_sources() == ["BrokenCo"]


def test_run_discovery_retries_once_on_timeout_then_succeeds(session, monkeypatch):
    pipeline_module.reset_backoff()
    monkeypatch.setattr(pipeline_module.time, "sleep", lambda _seconds: None)
    jobs = [_raw_job("1")]
    call_count = {"n": 0}

    class FlakyFetcher:
        def fetch_jobs(self, source_cfg: dict):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise httpx.ReadTimeout("timed out")
            return jobs

    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.GREENHOUSE: lambda: FlakyFetcher()})
    monkeypatch.setattr(
        pipeline_module,
        "load_sources",
        lambda: {"sources": [{"ats": "greenhouse", "name": "FlakyCo", "keywords": ["support"]}]},
    )
    settings = Settings(rate_limit_seconds=0)

    discovered = pipeline_module.run_discovery(session, settings)

    assert call_count["n"] == 2
    assert len(discovered) == 1
    assert pipeline_module.get_failed_sources() == []
    assert "FlakyCo" not in pipeline_module._source_backoff


def test_run_discovery_counts_failed_after_retry_also_fails(session, monkeypatch):
    pipeline_module.reset_backoff()
    monkeypatch.setattr(pipeline_module.time, "sleep", lambda _seconds: None)
    call_count = {"n": 0}

    class AlwaysTimesOutFetcher:
        def fetch_jobs(self, source_cfg: dict):
            call_count["n"] += 1
            raise httpx.ConnectTimeout("timed out")

    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.GREENHOUSE: lambda: AlwaysTimesOutFetcher()})
    monkeypatch.setattr(
        pipeline_module,
        "load_sources",
        lambda: {"sources": [{"ats": "greenhouse", "name": "DownCo", "keywords": []}]},
    )
    settings = Settings(rate_limit_seconds=0)

    discovered = pipeline_module.run_discovery(session, settings)

    assert call_count["n"] == 2  # exactly one retry, not more
    assert discovered == []
    assert pipeline_module.get_failed_sources() == ["DownCo"]


def test_run_discovery_non_retryable_failure_skips_retry(session, monkeypatch):
    pipeline_module.reset_backoff()
    monkeypatch.setattr(pipeline_module.time, "sleep", lambda _seconds: None)
    call_count = {"n": 0}

    class BadConfigFetcher:
        def fetch_jobs(self, source_cfg: dict):
            call_count["n"] += 1
            raise KeyError("board_token")

    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.GREENHOUSE: lambda: BadConfigFetcher()})
    monkeypatch.setattr(
        pipeline_module,
        "load_sources",
        lambda: {"sources": [{"ats": "greenhouse", "name": "MisconfiguredCo", "keywords": []}]},
    )
    settings = Settings(rate_limit_seconds=0)

    discovered = pipeline_module.run_discovery(session, settings)

    assert call_count["n"] == 1  # no retry for a non-network exception
    assert discovered == []
    assert pipeline_module.get_failed_sources() == ["MisconfiguredCo"]


def test_run_discovery_skips_source_while_backed_off(session, monkeypatch):
    pipeline_module.reset_backoff()
    call_count = {"n": 0}

    class CountingFetcher:
        def fetch_jobs(self, source_cfg: dict):
            call_count["n"] += 1
            raise RuntimeError("still down")

    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.GREENHOUSE: lambda: CountingFetcher()})
    monkeypatch.setattr(
        pipeline_module,
        "load_sources",
        lambda: {"sources": [{"ats": "greenhouse", "name": "BrokenCo", "keywords": []}]},
    )
    settings = Settings(rate_limit_seconds=0)

    pipeline_module.run_discovery(session, settings)  # 1st failure -> backoff starts
    pipeline_module.run_discovery(session, settings)  # should be skipped, still backed off

    assert call_count["n"] == 1
    pipeline_module.reset_backoff()


def test_run_discovery_stamps_apply_mode_and_reason_from_source_cfg(session, monkeypatch):
    pipeline_module.reset_backoff()
    jobs = [_raw_job("1")]
    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.WORKDAY: lambda: FakeFetcher(jobs)})
    monkeypatch.setattr(
        pipeline_module,
        "load_sources",
        lambda: {
            "sources": [
                {
                    "ats": "workday",
                    "name": "Wellstar",
                    "keywords": [],
                    "apply_mode": "manual",
                    "manual_apply_reason": "Workday requires an account",
                }
            ]
        },
    )
    settings = Settings(rate_limit_seconds=0)

    pipeline_module.run_discovery(session, settings)

    job = session.exec(select(Job)).all()[0]
    assert job.apply_mode == ApplyMode.MANUAL
    assert job.manual_apply_reason == "Workday requires an account"


def test_run_discovery_persists_location_verified_from_raw_job(session, monkeypatch):
    pipeline_module.reset_backoff()
    raw = _raw_job("1")
    raw.location_verified = False
    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.WORKDAY: lambda: FakeFetcher([raw])})
    monkeypatch.setattr(
        pipeline_module,
        "load_sources",
        lambda: {"sources": [{"ats": "workday", "name": "Wellstar", "keywords": []}]},
    )
    settings = Settings(rate_limit_seconds=0)

    pipeline_module.run_discovery(session, settings)

    job = session.exec(select(Job)).all()[0]
    assert job.location_verified is False


def test_run_discovery_defaults_apply_mode_to_automated(session, monkeypatch):
    pipeline_module.reset_backoff()
    jobs = [_raw_job("1")]
    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.GREENHOUSE: lambda: FakeFetcher(jobs)})
    monkeypatch.setattr(
        pipeline_module,
        "load_sources",
        lambda: {"sources": [{"ats": "greenhouse", "name": "GitLab", "keywords": []}]},
    )
    settings = Settings(rate_limit_seconds=0)

    pipeline_module.run_discovery(session, settings)

    job = session.exec(select(Job)).all()[0]
    assert job.apply_mode == ApplyMode.AUTOMATED
    assert job.manual_apply_reason is None


def test_run_discovery_dedupes_on_second_run(session, monkeypatch):
    pipeline_module.reset_backoff()
    jobs = [_raw_job("1")]
    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.GREENHOUSE: lambda: FakeFetcher(jobs)})
    monkeypatch.setattr(
        pipeline_module,
        "load_sources",
        lambda: {"sources": [{"ats": "greenhouse", "name": "GitLab", "keywords": []}]},
    )
    settings = Settings(rate_limit_seconds=0)

    first = pipeline_module.run_discovery(session, settings)
    second = pipeline_module.run_discovery(session, settings)

    assert len(first) == 1
    assert len(second) == 0
    assert len(session.exec(select(Job)).all()) == 1


def _seed_existing_job(
    session, url="https://boards.greenhouse.io/gitlab/jobs/1", external_id="1",
    state=JobState.PENDING_APPROVAL, company="GitLab", ats_type=ATSType.GREENHOUSE,
):
    job = Job(
        external_id=external_id, ats_type=ats_type, company=company, title="IT Support Technician",
        url=url, state=state,
    )
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def test_run_discovery_expires_job_missing_from_fetch(session, monkeypatch):
    pipeline_module.reset_backoff()
    job = _seed_existing_job(session)
    # This run's fetch no longer includes external_id "1" at all.
    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.GREENHOUSE: lambda: FakeFetcher([])})
    monkeypatch.setattr(
        pipeline_module, "load_sources",
        lambda: {"sources": [{"ats": "greenhouse", "name": "GitLab", "keywords": []}]},
    )
    settings = Settings(rate_limit_seconds=0)

    pipeline_module.run_discovery(session, settings)

    session.refresh(job)
    assert job.state == JobState.EXPIRED
    transitions = session.exec(
        select(StateTransition).where(StateTransition.job_id == job.id).order_by(StateTransition.id.desc())
    ).all()
    assert transitions[0].to_state == JobState.EXPIRED
    assert transitions[0].reason == "no longer listed on GitLab"


def test_run_discovery_expires_usajobs_job_missing_from_fetch(session, monkeypatch):
    # USAJOBS jobs carry the hiring agency as `company` (e.g. "Department of
    # Example"), not a fixed source name like every other ATS -- the
    # candidate lookup must match on ats_type alone, or this job's agency
    # name (different from the source name "USAJobs") would never match
    # and it would never expire.
    pipeline_module.reset_backoff()
    job = _seed_existing_job(
        session,
        url="https://www.usajobs.gov/job/123456",
        external_id="123456",
        company="Department of Example",
        ats_type=ATSType.USAJOBS,
    )
    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.USAJOBS: lambda: FakeFetcher([])})
    monkeypatch.setattr(
        pipeline_module, "load_sources",
        lambda: {"sources": [{"ats": "usajobs", "name": "USAJobs", "keywords": []}]},
    )
    settings = Settings(rate_limit_seconds=0)

    pipeline_module.run_discovery(session, settings)

    session.refresh(job)
    assert job.state == JobState.EXPIRED


def test_run_discovery_matches_greenhouse_on_external_id_not_url(session, monkeypatch):
    # A job's URL can change (e.g. the title-driven slug) while the
    # underlying posting is still the same, stable external_id -- must
    # not expire it.
    pipeline_module.reset_backoff()
    job = _seed_existing_job(session, url="https://boards.greenhouse.io/gitlab/jobs/old-slug-1", external_id="1")
    still_live = _raw_job("1")  # same external_id "1", different url by construction below
    still_live.url = "https://boards.greenhouse.io/gitlab/jobs/new-slug-1"
    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.GREENHOUSE: lambda: FakeFetcher([still_live])})
    monkeypatch.setattr(
        pipeline_module, "load_sources",
        lambda: {"sources": [{"ats": "greenhouse", "name": "GitLab", "keywords": ["support"]}]},
    )
    settings = Settings(rate_limit_seconds=0)

    pipeline_module.run_discovery(session, settings)

    session.refresh(job)
    assert job.state == JobState.PENDING_APPROVAL  # unchanged, not expired


@pytest.mark.parametrize(
    "state",
    [
        JobState.DISCOVERED, JobState.SCORED, JobState.TAILORED, JobState.PENDING_APPROVAL,
        JobState.APPROVED, JobState.NEEDS_HUMAN, JobState.FAILED,
    ],
)
def test_run_discovery_expires_every_eligible_state(session, monkeypatch, state):
    pipeline_module.reset_backoff()
    job = _seed_existing_job(session, state=state)
    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.GREENHOUSE: lambda: FakeFetcher([])})
    monkeypatch.setattr(
        pipeline_module, "load_sources",
        lambda: {"sources": [{"ats": "greenhouse", "name": "GitLab", "keywords": []}]},
    )
    settings = Settings(rate_limit_seconds=0)

    pipeline_module.run_discovery(session, settings)

    session.refresh(job)
    assert job.state == JobState.EXPIRED


@pytest.mark.parametrize("state", [JobState.APPLIED, JobState.REJECTED, JobState.EXPIRED])
def test_run_discovery_never_expires_applied_rejected_or_already_expired(session, monkeypatch, state):
    pipeline_module.reset_backoff()
    job = _seed_existing_job(session, state=state)
    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.GREENHOUSE: lambda: FakeFetcher([])})
    monkeypatch.setattr(
        pipeline_module, "load_sources",
        lambda: {"sources": [{"ats": "greenhouse", "name": "GitLab", "keywords": []}]},
    )
    settings = Settings(rate_limit_seconds=0)

    pipeline_module.run_discovery(session, settings)

    session.refresh(job)
    assert job.state == state


def test_run_discovery_does_not_expire_still_live_job_filtered_out_this_run(session, monkeypatch):
    # A job that's still genuinely listed by the source but no longer
    # passes this run's keyword filter must not be confused with an
    # actually-removed posting.
    pipeline_module.reset_backoff()
    job = _seed_existing_job(session)
    still_listed_but_filtered = _raw_job("1", title="Totally Unrelated Role")
    monkeypatch.setattr(
        pipeline_module, "FETCHERS", {ATSType.GREENHOUSE: lambda: FakeFetcher([still_listed_but_filtered])}
    )
    monkeypatch.setattr(
        pipeline_module, "load_sources",
        lambda: {"sources": [{"ats": "greenhouse", "name": "GitLab", "keywords": ["support"]}]},
    )
    settings = Settings(rate_limit_seconds=0)

    pipeline_module.run_discovery(session, settings)

    session.refresh(job)
    assert job.state == JobState.PENDING_APPROVAL  # unchanged, not expired


def test_run_discovery_failed_fetch_expires_nothing(session, monkeypatch):
    pipeline_module.reset_backoff()
    job = _seed_existing_job(session, company="BrokenCo")
    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.GREENHOUSE: lambda: FailingFetcher()})
    monkeypatch.setattr(
        pipeline_module, "load_sources",
        lambda: {"sources": [{"ats": "greenhouse", "name": "BrokenCo", "keywords": []}]},
    )
    settings = Settings(rate_limit_seconds=0)

    pipeline_module.run_discovery(session, settings)

    session.refresh(job)
    assert job.state == JobState.PENDING_APPROVAL
    pipeline_module.reset_backoff()


def test_run_discovery_truncated_workday_fetch_expires_nothing(session, monkeypatch):
    pipeline_module.reset_backoff()
    job = _seed_existing_job(session, company="Wellstar", ats_type=ATSType.WORKDAY,
                              url="https://wellstar.wd1.myworkdayjobs.com/wellstarcareers/job/x")

    class TruncatedFetcher:
        def __init__(self):
            self.truncated = True
            self.listed_paths = set()  # would otherwise look like "nothing listed"

        def fetch_jobs(self, source_cfg):
            return []

    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.WORKDAY: lambda: TruncatedFetcher()})
    monkeypatch.setattr(
        pipeline_module, "load_sources",
        lambda: {
            "sources": [
                {
                    "ats": "workday", "name": "Wellstar", "keywords": [],
                    "board_token": "https://wellstar.wd1.myworkdayjobs.com/wellstarcareers",
                }
            ]
        },
    )
    settings = Settings(rate_limit_seconds=0)

    pipeline_module.run_discovery(session, settings)

    session.refresh(job)
    assert job.state == JobState.PENDING_APPROVAL


_WORKDAY_BOARD_TOKEN = "https://wellstar.wd1.myworkdayjobs.com/wellstarcareers"
_WORKDAY_HOST = "wellstar.wd1.myworkdayjobs.com"


class _FakeWorkdayFetcher:
    def __init__(self, listed_paths: set[str], truncated: bool = False):
        self.listed_paths = listed_paths
        self.truncated = truncated

    def fetch_jobs(self, source_cfg):
        return []  # irrelevant for Workday's own diffing path


def test_run_discovery_expires_workday_job_whose_suffix_is_gone(session, monkeypatch):
    pipeline_module.reset_backoff()
    job = _seed_existing_job(
        session, company="Wellstar", ats_type=ATSType.WORKDAY,
        url=f"https://{_WORKDAY_HOST}/wellstarcareers/job/Marietta-GA/IT-Support-Technician_JR-1001",
        external_id="JR-1001",
    )
    monkeypatch.setattr(
        pipeline_module, "FETCHERS",
        {ATSType.WORKDAY: lambda: _FakeWorkdayFetcher(listed_paths=set())},
    )
    monkeypatch.setattr(
        pipeline_module, "load_sources",
        lambda: {"sources": [{"ats": "workday", "name": "Wellstar", "keywords": [], "board_token": _WORKDAY_BOARD_TOKEN}]},
    )
    settings = Settings(rate_limit_seconds=0)

    pipeline_module.run_discovery(session, settings)

    session.refresh(job)
    assert job.state == JobState.EXPIRED


def test_run_discovery_workday_matches_by_suffix_despite_different_slug(session, monkeypatch):
    # The real mismatch: externalUrl's path (what's stored on Job.url)
    # uses a different human-readable slug than the list endpoint's
    # externalPath, but both share the same trailing req-id suffix.
    pipeline_module.reset_backoff()
    job = _seed_existing_job(
        session, company="Wellstar", ats_type=ATSType.WORKDAY,
        url=f"https://{_WORKDAY_HOST}/wellstarcareers/job/Marietta-GA/IT-Support-Technician_JR-1001",
        external_id="JR-1001",
    )
    monkeypatch.setattr(
        pipeline_module, "FETCHERS",
        {ATSType.WORKDAY: lambda: _FakeWorkdayFetcher(listed_paths={"/job/Marietta-GA/IT-Support_JR-1001"})},
    )
    monkeypatch.setattr(
        pipeline_module, "load_sources",
        lambda: {"sources": [{"ats": "workday", "name": "Wellstar", "keywords": [], "board_token": _WORKDAY_BOARD_TOKEN}]},
    )
    settings = Settings(rate_limit_seconds=0)

    pipeline_module.run_discovery(session, settings)

    session.refresh(job)
    assert job.state == JobState.PENDING_APPROVAL  # still live, matched by suffix


def test_run_discovery_workday_job_with_no_parsable_suffix_never_expires(session, monkeypatch):
    pipeline_module.reset_backoff()
    job = _seed_existing_job(
        session, company="Wellstar", ats_type=ATSType.WORKDAY,
        url=f"https://{_WORKDAY_HOST}/wellstarcareers/job/NoUnderscoreHere",
        external_id="JR-1001",
    )
    monkeypatch.setattr(
        pipeline_module, "FETCHERS",
        {ATSType.WORKDAY: lambda: _FakeWorkdayFetcher(listed_paths=set())},
    )
    monkeypatch.setattr(
        pipeline_module, "load_sources",
        lambda: {"sources": [{"ats": "workday", "name": "Wellstar", "keywords": [], "board_token": _WORKDAY_BOARD_TOKEN}]},
    )
    settings = Settings(rate_limit_seconds=0)

    pipeline_module.run_discovery(session, settings)

    session.refresh(job)
    assert job.state == JobState.PENDING_APPROVAL  # can't tell -- never guess


def test_run_discovery_safety_brake_skips_expiring_and_logs_event(session, monkeypatch):
    pipeline_module.reset_backoff()
    jobs = [
        _seed_existing_job(session, url=f"https://boards.greenhouse.io/gitlab/jobs/{i}", external_id=str(i))
        for i in range(1, 5)
    ]
    # All 4 expirable candidates vanish from the fetch -- well above both
    # the min-count and the fraction threshold.
    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.GREENHOUSE: lambda: FakeFetcher([])})
    monkeypatch.setattr(
        pipeline_module, "load_sources",
        lambda: {"sources": [{"ats": "greenhouse", "name": "GitLab", "keywords": []}]},
    )
    settings = Settings(rate_limit_seconds=0)

    pipeline_module.run_discovery(session, settings)

    for job in jobs:
        session.refresh(job)
        assert job.state == JobState.PENDING_APPROVAL  # brake tripped, nothing expired
    events = pipeline_module.get_safety_brake_events()
    assert len(events) == 1
    assert "GitLab" in events[0]
    assert "4/4" in events[0]


def test_run_discovery_below_brake_threshold_expires_normally(session, monkeypatch):
    pipeline_module.reset_backoff()
    # 5 candidates, only 1 missing -- 20%, well under the 50% default
    # threshold, so this should expire normally despite being a small
    # absolute count below min_count... actually min_count is 3, so make
    # it large enough to be meaningfully below the fraction threshold.
    jobs = [
        _seed_existing_job(session, url=f"https://boards.greenhouse.io/gitlab/jobs/{i}", external_id=str(i))
        for i in range(1, 6)
    ]
    still_live = [_raw_job(str(i)) for i in range(2, 6)]  # "1" is missing, 2-5 still present
    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.GREENHOUSE: lambda: FakeFetcher(still_live)})
    monkeypatch.setattr(
        pipeline_module, "load_sources",
        lambda: {"sources": [{"ats": "greenhouse", "name": "GitLab", "keywords": ["support"]}]},
    )
    settings = Settings(rate_limit_seconds=0)

    pipeline_module.run_discovery(session, settings)

    session.refresh(jobs[0])
    assert jobs[0].state == JobState.EXPIRED
    for job in jobs[1:]:
        session.refresh(job)
        assert job.state == JobState.PENDING_APPROVAL
    assert pipeline_module.get_safety_brake_events() == []


@pytest.mark.parametrize(("days_ago", "found_titles"), [
    (5, ["Help Desk Technician"]),
    # Long enough ago that the same title is probably a new opening.
    (120, ["Help Desk Technician", "IT Support Technician"]),
])
def test_run_discovery_skips_jobs_already_applied_to_outside(
    session, monkeypatch, days_ago, found_titles
):
    pipeline_module.reset_backoff()
    add_outside_application(
        session, "Gitlab, Inc.", "IT  support technician", date.today() - timedelta(days=days_ago)
    )
    jobs = [_raw_job("1"), _raw_job("2", title="Help Desk Technician")]
    jobs[1].description_raw = "Answer the help desk phone."
    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.GREENHOUSE: lambda: FakeFetcher(jobs)})
    monkeypatch.setattr(
        pipeline_module,
        "load_sources",
        lambda: {"sources": [{"ats": "greenhouse", "name": "GitLab", "keywords": ["support", "help desk"]}]},
    )

    discovered = pipeline_module.run_discovery(session, Settings(rate_limit_seconds=0))

    assert sorted(j.title for j in discovered) == found_titles
    assert len(session.exec(select(Job)).all()) == 1 + len(found_titles)
