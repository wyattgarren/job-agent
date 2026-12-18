from __future__ import annotations

import job_agent.discover.pipeline as pipeline_module
from job_agent.models import ATSType, Job, JobState
from job_agent.runner.summary import build_scheduled_run_summary, build_summary, compute_counts


def _job(url: str, state: JobState) -> Job:
    return Job(
        ats_type=ATSType.GREENHOUSE,
        company="GitLab",
        title="IT Support Technician",
        url=url,
        description_raw="desc",
        state=state,
    )


def test_compute_counts_tallies_by_state(session):
    session.add(_job("u1", JobState.PENDING_APPROVAL))
    session.add(_job("u2", JobState.PENDING_APPROVAL))
    session.add(_job("u3", JobState.NEEDS_HUMAN))
    session.add(_job("u4", JobState.FAILED))
    session.add(_job("u5", JobState.APPLIED))
    session.add(_job("u6", JobState.DISCOVERED))
    session.commit()

    counts = compute_counts(session)

    assert counts["total"] == 6
    assert counts["pending_approval"] == 2
    assert counts["to_review"] == 2
    assert counts["needs_human"] == 1
    assert counts["failed"] == 1
    assert counts["applied"] == 1


def test_build_summary_matches_expected_phrasing(session):
    session.add(_job("u1", JobState.PENDING_APPROVAL))
    session.add(_job("u5", JobState.TAILORED))
    session.add(_job("u2", JobState.NEEDS_HUMAN))
    session.add(_job("u3", JobState.NEEDS_HUMAN))
    session.add(_job("u4", JobState.FAILED))
    session.commit()

    text, counts = build_summary(session)

    assert text == "2 to review, 2 need you, 1 failed, 0 expired."


def test_build_summary_zero_counts(session):
    text, counts = build_summary(session)
    assert text == "0 to review, 0 need you, 0 failed, 0 expired."


def test_compute_counts_tallies_expired(session):
    session.add(_job("u1", JobState.EXPIRED))
    session.add(_job("u2", JobState.EXPIRED))
    session.commit()

    counts = compute_counts(session)
    assert counts["expired"] == 2


def test_build_summary_includes_pending_safety_brake_events(session, monkeypatch):
    monkeypatch.setattr(
        pipeline_module, "_safety_brake_events", ["Acme: safety brake tripped -- would expire 4/5"]
    )
    text, _counts = build_summary(session)
    assert "Acme: safety brake tripped" in text


def test_compute_counts_tallies_tailored(session):
    session.add(_job("u1", JobState.TAILORED))
    session.add(_job("u2", JobState.TAILORED))
    session.add(_job("u3", JobState.SCORED))
    session.commit()

    counts = compute_counts(session)
    assert counts["tailored"] == 2


def test_build_scheduled_run_summary_matches_expected_phrasing(session):
    session.add(_job("u1", JobState.TAILORED))
    session.add(_job("u2", JobState.TAILORED))
    session.add(_job("u3", JobState.NEEDS_HUMAN))
    session.add(_job("u4", JobState.EXPIRED))
    session.commit()

    text = build_scheduled_run_summary(session)

    assert text == "2 new jobs ready, 1 need you, 1 expired, 0 sources failed."


def test_build_scheduled_run_summary_zero_counts(session):
    assert build_scheduled_run_summary(session) == "0 new jobs ready, 0 need you, 0 expired, 0 sources failed."


def test_build_scheduled_run_summary_includes_failed_sources(session, monkeypatch):
    monkeypatch.setattr(pipeline_module, "_failed_sources", ["Wellstar Health System", "Mercer University"])
    text = build_scheduled_run_summary(session)
    assert text == "0 new jobs ready, 0 need you, 0 expired, 2 sources failed."
