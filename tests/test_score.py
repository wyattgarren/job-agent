from __future__ import annotations

import job_agent.score as score_module
from job_agent.config import Settings
from job_agent.llm.base import LLMError, LLMResponse
from job_agent.models import ATSType, Job, JobState


class FakeLLMClient:
    def __init__(self, response=None, error=None):
        self._response = response
        self._error = error

    def complete(self, prompt, *, system=None, response_schema=None, timeout_s=120):
        if self._error:
            raise self._error
        return self._response


def _make_job(session) -> Job:
    job = Job(
        ats_type=ATSType.GREENHOUSE,
        company="GitLab",
        title="IT Support Technician",
        url="https://boards.greenhouse.io/gitlab/jobs/1",
        description_raw="Help desk and networking support.",
    )
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def test_score_job_above_threshold_moves_to_scored(session, monkeypatch):
    job = _make_job(session)
    fake_response = LLMResponse(
        text='{"score": 80, "reason": "strong match"}',
        parsed={"score": 80, "reason": "strong match"},
        raw={},
        model="test",
        cost_info=None,
    )
    monkeypatch.setattr(score_module, "get_llm_client", lambda settings: FakeLLMClient(fake_response))
    settings = Settings(score_threshold=65)

    result = score_module.score_job(session, settings, job, resume_summary="skills: python")

    assert result.state == JobState.SCORED
    assert result.score == 80
    assert result.score_reason == "strong match"


def test_score_job_below_threshold_moves_to_rejected(session, monkeypatch):
    job = _make_job(session)
    fake_response = LLMResponse(
        text='{"score": 20, "reason": "weak match"}',
        parsed={"score": 20, "reason": "weak match"},
        raw={},
        model="test",
        cost_info=None,
    )
    monkeypatch.setattr(score_module, "get_llm_client", lambda settings: FakeLLMClient(fake_response))
    settings = Settings(score_threshold=65)

    result = score_module.score_job(session, settings, job, resume_summary="skills: python")

    assert result.state == JobState.REJECTED


def test_score_job_llm_error_moves_to_failed(session, monkeypatch):
    job = _make_job(session)
    monkeypatch.setattr(
        score_module, "get_llm_client", lambda settings: FakeLLMClient(error=LLMError("boom"))
    )
    settings = Settings(score_threshold=65)

    result = score_module.score_job(session, settings, job, resume_summary="skills: python")

    assert result.state == JobState.FAILED


def test_score_job_missing_structured_output_moves_to_failed(session, monkeypatch):
    job = _make_job(session)
    fake_response = LLMResponse(text="not json", parsed=None, raw={}, model="test", cost_info=None)
    monkeypatch.setattr(score_module, "get_llm_client", lambda settings: FakeLLMClient(fake_response))
    settings = Settings(score_threshold=65)

    result = score_module.score_job(session, settings, job, resume_summary="skills: python")

    assert result.state == JobState.FAILED
