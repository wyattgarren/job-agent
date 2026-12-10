from __future__ import annotations

import json

from sqlmodel import select

import job_agent.score as score_module
from job_agent.config import Settings
from job_agent.llm.base import LLMError, LLMResponse
from job_agent.models import ATSType, FitTier, Job, JobState, ScoreDetail

MASTER = {
    "contact": {"name": "Wyatt Garren"},
    "certifications": [{"name": "CompTIA A+", "status": "earned"}],
}


def _score_response(**overrides) -> LLMResponse:
    parsed = {
        "score": 80,
        "reason": "strong match",
        "requires_clearance": False,
        "required_min_years_experience": None,
        "required_certifications": [],
        "missing_required_skills": [],
        "gap_note": "",
        "is_internship": False,
        "requires_current_enrollment": False,
    }
    parsed.update(overrides)
    return LLMResponse(text="", parsed=parsed, raw={}, model="test", cost_info=None)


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


def test_score_job_above_threshold_moves_to_scored_as_good_fit(session, monkeypatch):
    job = _make_job(session)
    monkeypatch.setattr(
        score_module, "get_llm_client", lambda settings: FakeLLMClient(_score_response(score=80))
    )
    settings = Settings(score_threshold=65, stretch_threshold=40)

    result = score_module.score_job(session, settings, job, "skills: python", MASTER)

    assert result.state == JobState.SCORED
    assert result.score == 80
    assert result.score_reason == "strong match"
    assert result.fit_tier == FitTier.GOOD_FIT
    assert result.fit_gap_note is None


def test_score_job_in_stretch_range_moves_to_scored_as_stretch(session, monkeypatch):
    job = _make_job(session)
    monkeypatch.setattr(
        score_module,
        "get_llm_client",
        lambda settings: FakeLLMClient(
            _score_response(score=50, gap_note="wants 2 yrs of IT experience, you have 0")
        ),
    )
    settings = Settings(score_threshold=65, stretch_threshold=40)

    result = score_module.score_job(session, settings, job, "skills: python", MASTER)

    assert result.state == JobState.SCORED
    assert result.fit_tier == FitTier.STRETCH
    assert result.fit_gap_note == "wants 2 yrs of IT experience, you have 0"


def test_score_job_below_stretch_threshold_moves_to_rejected(session, monkeypatch):
    job = _make_job(session)
    monkeypatch.setattr(
        score_module, "get_llm_client", lambda settings: FakeLLMClient(_score_response(score=20))
    )
    settings = Settings(score_threshold=65, stretch_threshold=40)

    result = score_module.score_job(session, settings, job, "skills: python", MASTER)

    assert result.state == JobState.REJECTED
    assert result.fit_tier is None


def test_score_job_blocked_by_clearance_rejects_regardless_of_score(session, monkeypatch):
    job = _make_job(session)
    monkeypatch.setattr(
        score_module,
        "get_llm_client",
        lambda settings: FakeLLMClient(_score_response(score=95, requires_clearance=True)),
    )
    settings = Settings(score_threshold=65, stretch_threshold=40)

    result = score_module.score_job(session, settings, job, "skills: python", MASTER)

    assert result.state == JobState.REJECTED
    assert "clearance" in result.score_reason
    assert result.fit_tier is None


def test_score_job_blocked_by_internship_enrollment_requirement(session, monkeypatch):
    job = _make_job(session)
    monkeypatch.setattr(
        score_module,
        "get_llm_client",
        lambda settings: FakeLLMClient(
            _score_response(score=90, is_internship=True, requires_current_enrollment=True)
        ),
    )
    settings = Settings(score_threshold=65, stretch_threshold=40)

    result = score_module.score_job(session, settings, job, "skills: python", MASTER)

    assert result.state == JobState.REJECTED
    assert "enrollment" in result.score_reason
    assert result.fit_tier is None


def test_score_job_llm_error_moves_to_failed(session, monkeypatch):
    job = _make_job(session)
    monkeypatch.setattr(
        score_module, "get_llm_client", lambda settings: FakeLLMClient(error=LLMError("boom"))
    )
    settings = Settings(score_threshold=65)

    result = score_module.score_job(session, settings, job, "skills: python", MASTER)

    assert result.state == JobState.FAILED


def test_score_job_missing_structured_output_moves_to_failed(session, monkeypatch):
    job = _make_job(session)
    fake_response = LLMResponse(text="not json", parsed=None, raw={}, model="test", cost_info=None)
    monkeypatch.setattr(score_module, "get_llm_client", lambda settings: FakeLLMClient(fake_response))
    settings = Settings(score_threshold=65)

    result = score_module.score_job(session, settings, job, "skills: python", MASTER)

    assert result.state == JobState.FAILED


def test_score_job_saves_full_scoring_output_for_the_gaps_report(session, monkeypatch):
    job = _make_job(session)
    monkeypatch.setattr(
        score_module,
        "get_llm_client",
        lambda settings: FakeLLMClient(
            _score_response(score=20, required_certifications=["CCNA"], missing_required_skills=["Intune"])
        ),
    )
    settings = Settings(score_threshold=65, stretch_threshold=40)

    score_module.score_job(session, settings, job, "resume", MASTER)

    detail = session.exec(select(ScoreDetail).where(ScoreDetail.job_id == job.id)).one()
    saved = json.loads(detail.details_json)
    assert saved["required_certifications"] == ["CCNA"]
    assert saved["missing_required_skills"] == ["Intune"]
    assert job.state == JobState.REJECTED


def test_rescoring_a_job_replaces_its_saved_details(session, monkeypatch):
    job = _make_job(session)
    settings = Settings(score_threshold=65, stretch_threshold=40)
    for certs in (["CCNA"], ["Security+"]):
        monkeypatch.setattr(
            score_module,
            "get_llm_client",
            lambda settings, certs=certs: FakeLLMClient(_score_response(required_certifications=certs)),
        )
        score_module.score_job(session, settings, job, "resume", MASTER)

    details = session.exec(select(ScoreDetail).where(ScoreDetail.job_id == job.id)).all()
    assert len(details) == 1
    assert json.loads(details[0].details_json)["required_certifications"] == ["Security+"]
