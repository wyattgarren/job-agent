from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from sqlmodel import Session

from job_agent.apply.runner import prefill_tailored_jobs
from job_agent.config import Settings
from job_agent.db import get_session
from job_agent.discover.pipeline import run_discovery
from job_agent.models import RunLog
from job_agent.notify.ntfy import send_notification
from job_agent.runner.summary import build_summary
from job_agent.score import score_pending_jobs
from job_agent.tailor.pipeline import tailor_scored_jobs

logger = logging.getLogger(__name__)

DEFAULT_CYCLE_SECONDS = 300


def run_cycle(settings: Settings) -> None:
    # Opens its own session rather than reusing one created on another
    # thread: APScheduler's executor runs this on a worker thread, and a
    # SQLite connection (check_same_thread defaults to True) shared across
    # threads deadlocks rather than raising a clean error.
    with get_session(settings.database_path) as session:
        stages = [
            ("discover", lambda: run_discovery(session, settings)),
            ("score", lambda: score_pending_jobs(session, settings)),
            ("tailor", lambda: tailor_scored_jobs(session, settings)),
            ("prefill", lambda: prefill_tailored_jobs(session, settings, headless=True)),
        ]
        for name, stage_fn in stages:
            try:
                result = stage_fn()
                logger.info("Stage %s processed %d item(s)", name, len(result))
            except Exception as exc:  # noqa: BLE001 -- one bad cycle must not kill the loop
                logger.error("Stage %s failed: %s", name, exc)


def run_for_duration(
    session: Session,
    settings: Settings,
    hours: float,
    cycle_seconds: int = DEFAULT_CYCLE_SECONDS,
) -> RunLog:
    run_log = RunLog(hours_requested=hours)
    session.add(run_log)
    session.commit()
    run_log_id = run_log.id

    scheduler = BackgroundScheduler()
    # run_cycle opens its own session per invocation (see above) -- this
    # job's args carry only `settings`, never a Session, so nothing
    # SQLite-connection-shaped ever crosses from this thread into the
    # scheduler's worker thread.
    scheduler.add_job(
        run_cycle, "interval", seconds=cycle_seconds, args=[settings], next_run_time=datetime.now()
    )
    scheduler.start()

    end_time = datetime.now(UTC) + timedelta(hours=hours)
    try:
        while datetime.now(UTC) < end_time:
            remaining = (end_time - datetime.now(UTC)).total_seconds()
            time.sleep(max(0.0, min(2.0, remaining)))
    finally:
        scheduler.shutdown(wait=True)

    summary_text, counts = build_summary(session)
    run_log = session.get(RunLog, run_log_id)
    run_log.ended_at = datetime.now(UTC)
    run_log.jobs_discovered = counts["total"]
    run_log.jobs_ready_for_approval = counts["pending_approval"]
    run_log.jobs_needs_human = counts["needs_human"]
    run_log.jobs_failed = counts["failed"]
    run_log.summary_text = summary_text
    session.add(run_log)
    session.commit()

    logger.info(summary_text)
    send_notification(settings, summary_text)
    return run_log
