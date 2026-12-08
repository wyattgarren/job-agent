from __future__ import annotations

from sqlmodel import select

from job_agent.config import Settings
from job_agent.discover import pipeline as pipeline_module
from job_agent.discover.base import RawJob
from job_agent.models import ApplyMode, ATSType, Job, JobState, StateTransition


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
