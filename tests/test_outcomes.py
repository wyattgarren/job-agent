from datetime import UTC, datetime, timedelta

import pytest

from job_agent.db import get_session, init_db
from job_agent.models import ApplicationEvent, ATSType, Job, JobState, JobTrack, OutcomeKind
from job_agent.outcomes import (
    application_status,
    build_funnel,
    events_by_job,
    record_event,
    undo_last_event,
)

NOW = datetime(2027, 1, 20, 12, 0, tzinfo=UTC)


def _event(kind: OutcomeKind, days_ago: float) -> ApplicationEvent:
    return ApplicationEvent(job_id=1, kind=kind, created_at=NOW - timedelta(days=days_ago))


def test_no_events_is_waiting_until_follow_up_days_pass():
    fresh = application_status([], NOW - timedelta(days=9), NOW, follow_up_days=10)
    assert fresh.outcome is None and not fresh.follow_up_due

    old = application_status([], NOW - timedelta(days=10), NOW, follow_up_days=10)
    assert old.follow_up_due


def test_any_outcome_stops_the_follow_up_badge():
    status = application_status(
        [_event(OutcomeKind.NO_RESPONSE, 1)], NOW - timedelta(days=30), NOW, follow_up_days=10
    )
    assert status.outcome == OutcomeKind.NO_RESPONSE
    assert status.outcome_label == "No response"
    assert not status.follow_up_due


def test_followed_up_restarts_the_clock_and_is_not_an_outcome():
    events = [_event(OutcomeKind.FOLLOWED_UP, 3)]
    status = application_status(events, NOW - timedelta(days=30), NOW, follow_up_days=10)
    assert status.outcome is None
    assert status.last_followed_up_at == NOW - timedelta(days=3)
    assert not status.follow_up_due

    later = application_status(events, NOW - timedelta(days=30), NOW + timedelta(days=7), 10)
    assert later.follow_up_due


def test_rejected_after_interview_still_counts_as_reached_interview():
    events = [_event(OutcomeKind.INTERVIEW, 5), _event(OutcomeKind.EMPLOYER_REJECTED, 1)]
    status = application_status(events, NOW - timedelta(days=20), NOW, follow_up_days=10)
    assert status.outcome == OutcomeKind.EMPLOYER_REJECTED
    assert status.reached_interview
    assert not status.got_offer


def test_naive_sqlite_datetimes_are_treated_as_utc():
    naive_event = ApplicationEvent(
        job_id=1, kind=OutcomeKind.FOLLOWED_UP, created_at=(NOW - timedelta(days=11)).replace(tzinfo=None)
    )
    status = application_status([naive_event], None, NOW, follow_up_days=10)
    assert status.follow_up_due


def _entry(company: str, track: JobTrack, *kinds: OutcomeKind) -> dict:
    job = Job(ats_type=ATSType.GREENHOUSE, company=company, title="Help Desk", url=f"https://x/{company}{len(kinds)}", track=track)
    events = [_event(k, 10 - i) for i, k in enumerate(kinds)]
    return {"job": job, "status": application_status(events, NOW - timedelta(days=2), NOW, 10)}


def test_funnel_counts_and_sorts_by_interviews():
    entries = [
        _entry("Acme", JobTrack.IT),
        _entry("Acme", JobTrack.IT, OutcomeKind.NO_RESPONSE),
        _entry("Acme", JobTrack.IT, OutcomeKind.EMPLOYER_REJECTED),
        _entry("Emory", JobTrack.IT, OutcomeKind.INTERVIEW, OutcomeKind.OFFER),
        _entry("Emory", JobTrack.SALES, OutcomeKind.INTERVIEW, OutcomeKind.EMPLOYER_REJECTED),
    ]
    rows = build_funnel(entries, lambda e: e["job"].company)

    assert [r.label for r in rows] == ["Emory", "Acme"]
    emory, acme = rows
    assert (emory.applied, emory.interviews, emory.offers, emory.rejected) == (2, 2, 1, 1)
    assert emory.interview_rate == 100
    assert (acme.applied, acme.interviews, acme.rejected, acme.no_response, acme.waiting) == (3, 0, 1, 1, 1)
    assert acme.interview_rate == 0


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "test.db"
    init_db(path)
    return path


def _add_job(session, state: JobState) -> Job:
    job = Job(ats_type=ATSType.GREENHOUSE, company="Acme", title="Help Desk", url=f"https://x/{state.value}", state=state)
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def test_record_and_undo_events(db_path):
    with get_session(db_path) as session:
        job = _add_job(session, JobState.APPLIED)
        record_event(session, job, OutcomeKind.INTERVIEW)
        record_event(session, job, OutcomeKind.OFFER)
        assert [e.kind for e in events_by_job(session, [job.id])[job.id]] == [
            OutcomeKind.INTERVIEW,
            OutcomeKind.OFFER,
        ]

        assert undo_last_event(session, job.id)
        assert [e.kind for e in events_by_job(session, [job.id])[job.id]] == [OutcomeKind.INTERVIEW]
        assert undo_last_event(session, job.id)
        assert not undo_last_event(session, job.id)


def test_record_event_refuses_jobs_not_applied(db_path):
    with get_session(db_path) as session:
        job = _add_job(session, JobState.APPROVED)
        with pytest.raises(ValueError):
            record_event(session, job, OutcomeKind.INTERVIEW)


def test_events_by_job_with_no_ids(db_path):
    with get_session(db_path) as session:
        assert events_by_job(session, []) == {}
