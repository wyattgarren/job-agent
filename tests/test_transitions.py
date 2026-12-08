from __future__ import annotations

import json

from sqlmodel import select

import job_agent.transitions as transitions_module
from job_agent.config import Settings
from job_agent.db import get_session, init_db
from job_agent.models import Application, ATSType, Job, JobState, StateTransition
from job_agent.transitions import transition


def _seed_job(db_path, state=JobState.TAILORED, screening_answers_json=None):
    with get_session(db_path) as session:
        job = Job(ats_type=ATSType.GREENHOUSE, company="Acme", title="IT Support", url="https://x/1", state=state)
        session.add(job)
        session.commit()
        session.refresh(job)
        if screening_answers_json is not None:
            app = Application(job_id=job.id, screening_answers_json=json.dumps(screening_answers_json))
            session.add(app)
            session.commit()
        return job.id


def test_transition_sends_notification_exactly_once_on_needs_human(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    init_db(db_path)
    job_id = _seed_job(
        db_path,
        screening_answers_json=[
            {"field_id": "a", "question_text": "Q1", "answer": None, "requires_human": True},
            {"field_id": "b", "question_text": "Q2", "answer": "yes", "requires_human": False},
            {"field_id": "c", "question_text": "Q3", "answer": None, "requires_human": True},
        ],
    )

    calls = []
    monkeypatch.setattr(
        transitions_module, "send_notification", lambda settings, message: calls.append(message)
    )

    with get_session(db_path) as session:
        job = session.get(Job, job_id)
        transition(session, job, JobState.NEEDS_HUMAN, "blocked by captcha", Settings())

    assert len(calls) == 1
    assert "Acme" in calls[0]
    assert "IT Support" in calls[0]
    assert "2 questions left" in calls[0]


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
        transition(session, job, JobState.PENDING_APPROVAL, "prefilled", Settings())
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
