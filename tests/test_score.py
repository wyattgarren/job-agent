from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import select

import job_agent.score as score_module
from job_agent.config import Settings
from job_agent.llm.base import LLMError, LLMResponse
from job_agent.models import ATSType, FitTier, Job, JobState, ScoreDetail, StateTransition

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


class SequenceLLMClient:
    """Returns a different response on each successive complete() call --
    FakeLLMClient always returns the same one, which can't exercise the
    in-run retry (first call degenerate, second call good)."""

    def __init__(self, responses):
        self._responses = list(responses)

    def complete(self, prompt, *, system=None, response_schema=None, timeout_s=120):
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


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


def test_score_job_retries_once_on_degenerate_reason_then_succeeds(session, monkeypatch):
    job = _make_job(session)
    degenerate = _score_response(reason="test", gap_note="test")
    good = _score_response(score=80)
    monkeypatch.setattr(
        score_module, "get_llm_client", lambda settings: SequenceLLMClient([degenerate, good])
    )
    settings = Settings(score_threshold=65, stretch_threshold=40)

    result = score_module.score_job(session, settings, job, "skills: python", MASTER)

    assert result.state == JobState.SCORED
    assert result.score == 80
    assert result.degenerate_score_count == 0


def test_score_job_leaves_discovered_when_still_degenerate_after_retry(session, monkeypatch):
    job = _make_job(session)
    degenerate = _score_response(reason="test", gap_note="test")
    monkeypatch.setattr(
        score_module, "get_llm_client", lambda settings: SequenceLLMClient([degenerate, degenerate])
    )
    settings = Settings(score_threshold=65, stretch_threshold=40)

    result = score_module.score_job(session, settings, job, "skills: python", MASTER)

    assert result.state == JobState.DISCOVERED
    assert result.score is None
    assert result.degenerate_score_count == 1
    transitions = session.exec(select(score_module.StateTransition).where(
        score_module.StateTransition.job_id == job.id
    )).all()
    assert len(transitions) == 0


def test_score_job_caps_degenerate_retries_at_three_then_fails(session, monkeypatch):
    job = _make_job(session)
    settings = Settings(score_threshold=65, stretch_threshold=40)
    degenerate = _score_response(reason="test", gap_note="test")

    for _ in range(3):
        monkeypatch.setattr(
            score_module, "get_llm_client", lambda settings: SequenceLLMClient([degenerate, degenerate])
        )
        result = score_module.score_job(session, settings, job, "skills: python", MASTER)

    assert result.state == JobState.FAILED
    assert result.degenerate_score_count == 3
    transitions = session.exec(select(score_module.StateTransition).where(
        score_module.StateTransition.job_id == job.id
    )).all()
    assert len(transitions) == 1
    assert transitions[0].reason == "degenerate LLM output"


def test_score_job_empty_gap_note_is_not_mistaken_for_a_placeholder(session, monkeypatch):
    job = _make_job(session)
    good = _score_response(score=80, gap_note="")
    monkeypatch.setattr(score_module, "get_llm_client", lambda settings: SequenceLLMClient([good]))
    settings = Settings(score_threshold=65, stretch_threshold=40)

    result = score_module.score_job(session, settings, job, "skills: python", MASTER)

    assert result.state == JobState.SCORED
    assert result.score == 80


def test_score_job_placeholder_gap_note_alone_triggers_retry(session, monkeypatch):
    job = _make_job(session)
    degenerate = _score_response(reason="strong match", gap_note="test")
    good = _score_response(score=80)
    monkeypatch.setattr(
        score_module, "get_llm_client", lambda settings: SequenceLLMClient([degenerate, good])
    )
    settings = Settings(score_threshold=65, stretch_threshold=40)

    result = score_module.score_job(session, settings, job, "skills: python", MASTER)

    assert result.state == JobState.SCORED
    assert result.score == 80


# --- Jobs whose scoring call broke are retried on the next run ---------------


def _score_run(session, monkeypatch, client):
    monkeypatch.setattr(score_module, "get_llm_client", lambda settings: client)
    monkeypatch.setattr(score_module, "load_master_resume", lambda: MASTER)
    monkeypatch.setattr(score_module, "summarize_master_resume", lambda master: "skills")
    return score_module.score_pending_jobs(session, Settings(score_threshold=65))


def test_job_failed_by_a_broken_call_is_scored_on_the_next_run(session, monkeypatch):
    job = _make_job(session)
    _score_run(session, monkeypatch, FakeLLMClient(error=LLMError("boom")))
    assert job.state == JobState.FAILED

    _score_run(session, monkeypatch, FakeLLMClient(_score_response()))
    assert job.state == JobState.SCORED


NO_OUTPUT = LLMResponse(text="not json", parsed=None, raw={}, model="test", cost_info=None)


@pytest.mark.parametrize(
    ("client", "limit"),
    [(FakeLLMClient(error=LLMError("boom")), 10), (FakeLLMClient(NO_OUTPUT), 3)],
)
def test_retries_stop_at_the_limit(session, monkeypatch, client, limit):
    _make_job(session)
    for _ in range(limit):
        assert len(_score_run(session, monkeypatch, client)) == 1
    assert _score_run(session, monkeypatch, client) == []


def test_job_failed_for_another_reason_is_not_retried(session, monkeypatch):
    job = _make_job(session)
    score_module._transition(session, job, JobState.FAILED, "degenerate LLM output")
    assert _score_run(session, monkeypatch, FakeLLMClient(_score_response())) == []


@pytest.mark.parametrize(("days_ago", "retried"), [(6, True), (8, False)])
def test_only_recent_failures_are_retried(session, monkeypatch, days_ago, retried):
    job = _make_job(session)
    _score_run(session, monkeypatch, FakeLLMClient(error=LLMError("boom")))
    failure = session.exec(select(StateTransition)).one()
    failure.timestamp = datetime.now(UTC) - timedelta(days=days_ago)
    session.add(failure)
    session.commit()

    _score_run(session, monkeypatch, FakeLLMClient(_score_response()))
    assert (job.state == JobState.SCORED) is retried
