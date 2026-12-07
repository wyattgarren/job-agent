from __future__ import annotations

from sqlmodel import select

from job_agent.config import Settings
from job_agent.discover import pipeline as pipeline_module
from job_agent.discover.base import RawJob
from job_agent.models import ATSType, Job, JobState, StateTransition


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


def test_run_discovery_dedupes_on_second_run(session, monkeypatch):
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
