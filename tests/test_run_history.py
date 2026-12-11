from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

from job_agent.config import Settings
from job_agent.models import ScheduledRun, ScheduledRunStatus
from job_agent.runner.run_history import (
    build_run_status,
    last_expected_slot,
    status_from_stage_results,
)

# Fixed "Mac local time" so the tests don't depend on the machine's TZ.
EASTERN = timezone(timedelta(hours=-5))


def _settings() -> Settings:
    settings = Settings()
    settings.schedule.morning_time = "07:30"
    settings.schedule.evening_time = "18:00"
    settings.schedule.internet_wait_minutes = 10
    return settings


def _add_run(session, started_local: datetime, **fields) -> ScheduledRun:
    run = ScheduledRun(started_at=started_local.astimezone(UTC), **fields)
    session.add(run)
    session.commit()
    return run


def test_last_expected_slot_picks_most_recent_time_today_or_yesterday():
    settings = _settings()
    assert last_expected_slot(datetime(2026, 12, 10, 9, 0, tzinfo=EASTERN), settings) == datetime(
        2026, 12, 10, 7, 30, tzinfo=EASTERN
    )
    assert last_expected_slot(datetime(2026, 12, 10, 19, 0, tzinfo=EASTERN), settings) == datetime(
        2026, 12, 10, 18, 0, tzinfo=EASTERN
    )
    # Before the morning run: yesterday evening's slot.
    assert last_expected_slot(datetime(2026, 12, 10, 6, 0, tzinfo=EASTERN), settings) == datetime(
        2026, 12, 9, 18, 0, tzinfo=EASTERN
    )


def test_status_from_stage_results():
    assert status_from_stage_results({"discover": 3, "score": 2, "tailor": 1}) == (
        ScheduledRunStatus.SUCCESS, ""
    )
    assert status_from_stage_results({"discover": 3, "score": "boom", "tailor": 1}) == (
        ScheduledRunStatus.PARTIAL, "score failed: boom"
    )
    status, _ = status_from_stage_results({"discover": "x", "score": "y", "tailor": "z"})
    assert status == ScheduledRunStatus.FAILED


def test_no_runs_yet(session):
    card = build_run_status(session, _settings(), now=datetime(2026, 12, 10, 9, tzinfo=EASTERN))
    assert card.level == "none"


def test_success_card_shows_counts(session):
    _add_run(
        session, datetime(2026, 12, 10, 7, 30, tzinfo=EASTERN),
        status=ScheduledRunStatus.SUCCESS, discovered=12, scored=8, tailored=3,
    )
    card = build_run_status(session, _settings(), now=datetime(2026, 12, 10, 9, tzinfo=EASTERN))
    assert card.level == "ok"
    assert card.headline == "Scheduled run succeeded"
    assert "12 discovered, 8 scored, 3 tailored" in card.detail


def test_partial_skipped_failed_levels(session):
    now = datetime(2026, 12, 10, 9, tzinfo=EASTERN)
    run = _add_run(
        session, datetime(2026, 12, 10, 7, 30, tzinfo=EASTERN),
        status=ScheduledRunStatus.PARTIAL, detail="score failed: boom",
    )
    card = build_run_status(session, _settings(), now=now)
    assert card.level == "warn" and "score failed: boom" in card.detail

    run.status = ScheduledRunStatus.SKIPPED
    run.detail = "no internet"
    session.add(run)
    session.commit()
    card = build_run_status(session, _settings(), now=now)
    assert card.level == "warn" and card.headline == "Scheduled run skipped"

    run.status = ScheduledRunStatus.FAILED
    session.add(run)
    session.commit()
    assert build_run_status(session, _settings(), now=now).level == "bad"


def test_missed_slot_after_grace_period(session):
    _add_run(
        session, datetime(2026, 12, 10, 7, 30, tzinfo=EASTERN), status=ScheduledRunStatus.SUCCESS
    )
    settings = _settings()
    # 18:00 slot, still inside the grace window (10 min internet wait + 60 min).
    card = build_run_status(session, settings, now=datetime(2026, 12, 10, 18, 45, tzinfo=EASTERN))
    assert card.level == "ok"
    # Past the grace window with nothing new: missed.
    card = build_run_status(session, settings, now=datetime(2026, 12, 10, 19, 30, tzinfo=EASTERN))
    assert card.level == "bad"
    assert card.headline == "Scheduled run missed at 6:00 PM"
    assert card.key.startswith("missed:")


def test_running_then_stuck(session):
    _add_run(session, datetime(2026, 12, 10, 7, 30, tzinfo=EASTERN))  # still RUNNING
    settings = _settings()
    assert build_run_status(
        session, settings, now=datetime(2026, 12, 10, 8, tzinfo=EASTERN)
    ).level == "running"
    card = build_run_status(session, settings, now=datetime(2026, 12, 10, 11, tzinfo=EASTERN))
    assert card.level == "bad"
    assert card.headline == "Scheduled run didn't finish"


def test_key_changes_with_each_new_run(session):
    now = datetime(2026, 12, 10, 19, tzinfo=EASTERN)
    _add_run(session, datetime(2026, 12, 10, 7, 30, tzinfo=EASTERN), status=ScheduledRunStatus.SUCCESS)
    _add_run(session, datetime(2026, 12, 9, 18, 0, tzinfo=EASTERN), status=ScheduledRunStatus.SUCCESS)
    first = build_run_status(session, _settings(), now=datetime(2026, 12, 10, 9, tzinfo=EASTERN)).key
    _add_run(session, datetime(2026, 12, 10, 18, 0, tzinfo=EASTERN), status=ScheduledRunStatus.SUCCESS)
    assert build_run_status(session, _settings(), now=now).key != first
