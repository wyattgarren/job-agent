"""Records each launchd `scheduled-run` in the ScheduledRun table and
works out what the dashboard's run-status card should say about it.

Recording is best-effort on purpose: a broken history write must never
stop the actual discover -> score -> tailor run, so every write here logs
and swallows its own errors.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlmodel import Session, select

from job_agent.config import Settings
from job_agent.db import get_session
from job_agent.models import ScheduledRun, ScheduledRunStatus

logger = logging.getLogger(__name__)

# A run still marked "running" after this long almost certainly died
# (killed, crashed, or the Mac shut down mid-run) without finishing.
STUCK_AFTER = timedelta(hours=3)
# How far before a scheduled slot a run may start and still count for it
# (launchd fires on the minute; this just absorbs clock jitter).
SLOT_EARLY_TOLERANCE = timedelta(minutes=5)
# Extra time after a slot (on top of internet_wait_minutes) before an
# absent run is called "missed" rather than "not started yet".
MISSED_GRACE = timedelta(minutes=60)


def start_scheduled_run(database_path) -> int | None:
    try:
        with get_session(database_path) as session:
            run = ScheduledRun()
            session.add(run)
            session.commit()
            return run.id
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not record scheduled run start: %s", exc)
        return None


def finish_scheduled_run(
    database_path,
    run_id: int | None,
    status: ScheduledRunStatus,
    detail: str = "",
    stage_results: dict | None = None,
    summary_text: str = "",
) -> None:
    if run_id is None:
        return
    try:
        with get_session(database_path) as session:
            run = session.get(ScheduledRun, run_id)
            if run is None:
                return
            run.ended_at = datetime.now(UTC)
            run.status = status
            run.detail = detail
            run.summary_text = summary_text
            for stage in ("discover", "score", "tailor"):
                value = (stage_results or {}).get(stage)
                if isinstance(value, int):
                    setattr(run, {"discover": "discovered", "score": "scored", "tailor": "tailored"}[stage], value)
            session.add(run)
            session.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not record scheduled run result: %s", exc)


def status_from_stage_results(stage_results: dict | None) -> tuple[ScheduledRunStatus, str]:
    errors = {k: v for k, v in (stage_results or {}).items() if not isinstance(v, int)}
    if not errors:
        return ScheduledRunStatus.SUCCESS, ""
    detail = "; ".join(f"{stage} failed: {msg}" for stage, msg in errors.items())
    if len(errors) == len(stage_results):
        return ScheduledRunStatus.FAILED, detail
    return ScheduledRunStatus.PARTIAL, detail


def _as_utc(value: datetime) -> datetime:
    # SQLite hands datetimes back naive; they were written as UTC.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _parse_hhmm(value: str) -> tuple[int, int]:
    hour, minute = value.split(":")
    return int(hour), int(minute)


def last_expected_slot(now: datetime, settings: Settings) -> datetime:
    """The most recent scheduled time at or before `now`, in `now`'s own
    timezone (the Mac's local time, same as launchd uses)."""
    candidates = []
    for day_offset in (0, -1):
        day = (now + timedelta(days=day_offset)).date()
        for hhmm in (settings.schedule.morning_time, settings.schedule.evening_time):
            hour, minute = _parse_hhmm(hhmm)
            slot = datetime(day.year, day.month, day.day, hour, minute, tzinfo=now.tzinfo)
            if slot <= now:
                candidates.append(slot)
    return max(candidates)


def _local_time(value: datetime) -> str:
    local = _as_utc(value).astimezone()
    return local.strftime("%a %b %-d, %-I:%M %p")


@dataclass
class RunStatusCard:
    # ok | running | warn | bad | none -- drives the card's colour.
    level: str
    headline: str
    detail: str
    # Changes whenever the card says something new, so a dismissed card
    # comes back on the next run (or the next missed slot).
    key: str


def build_run_status(
    session: Session, settings: Settings, now: datetime | None = None
) -> RunStatusCard:
    # Slots are computed in `now`'s timezone; by default that's the Mac's
    # local time, the same clock launchd's StartCalendarInterval uses.
    now = now or datetime.now(UTC).astimezone()
    latest = session.exec(
        select(ScheduledRun).order_by(ScheduledRun.started_at.desc())
    ).first()

    if latest is None:
        return RunStatusCard(
            level="none",
            headline="No scheduled runs recorded yet",
            detail="Run `python -m job_agent schedule install`, then `schedule run-now` to test it.",
            key="none",
        )

    started = _as_utc(latest.started_at)
    slot = last_expected_slot(now, settings)
    grace = MISSED_GRACE + timedelta(minutes=settings.schedule.internet_wait_minutes)
    if now > slot + grace and started < slot - SLOT_EARLY_TOLERANCE:
        return RunStatusCard(
            level="bad",
            headline=f"Scheduled run missed at {slot.strftime('%-I:%M %p')}",
            detail=(
                f"Nothing has run since {_local_time(started)}. The Mac may have been off or "
                "asleep, or the schedule isn't loaded (check `schedule status`)."
            ),
            key=f"missed:{slot.isoformat()}",
        )

    when = _local_time(started)
    counts = f"{latest.discovered} discovered, {latest.scored} scored, {latest.tailored} tailored"
    key = f"{latest.id}:{latest.status.value}"

    if latest.status == ScheduledRunStatus.RUNNING:
        if now - started > STUCK_AFTER:
            return RunStatusCard(
                "bad",
                "Scheduled run didn't finish",
                f"Started {when} and never reported back. Check logs/scheduled.log.",
                key + ":stuck",
            )
        return RunStatusCard("running", "Scheduled run in progress", f"Started {when}.", key)
    if latest.status == ScheduledRunStatus.SUCCESS:
        return RunStatusCard(
            "ok", "Scheduled run succeeded", f"{when}: {counts}. {latest.summary_text}".strip(), key
        )
    if latest.status == ScheduledRunStatus.PARTIAL:
        return RunStatusCard(
            "warn", "Scheduled run finished with errors", f"{when}: {counts}. {latest.detail}", key
        )
    if latest.status == ScheduledRunStatus.SKIPPED:
        return RunStatusCard("warn", "Scheduled run skipped", f"{when}: {latest.detail}", key)
    return RunStatusCard("bad", "Scheduled run failed", f"{when}: {latest.detail}", key)


def recent_runs(session: Session, limit: int = 50) -> list[ScheduledRun]:
    return list(
        session.exec(
            select(ScheduledRun).order_by(ScheduledRun.started_at.desc()).limit(limit)
        ).all()
    )


def format_local_time(value: datetime | None) -> str:
    return _local_time(value) if value else ""
