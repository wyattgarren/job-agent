from __future__ import annotations

from sqlmodel import select

import job_agent.transitions as transitions_module
from job_agent.config import Settings
from job_agent.db import get_session, init_db
from job_agent.models import ATSType, Job, JobState, StateTransition
from job_agent.transitions import transition


def _seed_job(db_path, state=JobState.TAILORED):
    with get_session(db_path) as session:
        job = Job(ats_type=ATSType.GREENHOUSE, company="Acme", title="IT Support", url="https://x/1", state=state)
        session.add(job)
        session.commit()
        session.refresh(job)
        return job.id


def test_transition_sends_notification_exactly_once_on_needs_human(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    init_db(db_path)
    job_id = _seed_job(db_path)

    calls = []
    monkeypatch.setattr(
        transitions_module, "send_notification", lambda settings, message: calls.append(message)
    )

    with get_session(db_path) as session:
        job = session.get(Job, job_id)
        transition(session, job, JobState.NEEDS_HUMAN, "tailoring produced no usable output", Settings())

    assert len(calls) == 1
    assert "Acme" in calls[0]
    assert "IT Support" in calls[0]
    assert "tailoring produced no usable output" in calls[0]


def test_transition_does_not_notify_for_other_states(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    init_db(db_path)
    job_id = _seed_job(db_path)

    calls = []
    monkeypatch.setattr(
        transitions_module, "send_notification", lambda settings, message: calls.append(message)
    )

    with get_session(db_path) as session:
        job = session.get(Job, job_id)
        transition(session, job, JobState.TAILORED, "tailored", Settings())
        transition(session, job, JobState.APPROVED, "approved", Settings())

    assert calls == []


def test_transition_without_settings_does_not_notify_or_crash(tmp_path):
    db_path = tmp_path / "test.db"
    init_db(db_path)
    job_id = _seed_job(db_path)

    with get_session(db_path) as session:
        job = session.get(Job, job_id)
        transition(session, job, JobState.NEEDS_HUMAN, "no settings passed")

    with get_session(db_path) as session:
        job = session.get(Job, job_id)
        assert job.state == JobState.NEEDS_HUMAN
        transitions = session.exec(select(StateTransition).where(StateTransition.job_id == job_id)).all()
        assert len(transitions) == 1
