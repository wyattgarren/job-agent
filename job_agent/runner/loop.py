from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta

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


def run_cycle(settings: Settings, include_prefill: bool = True) -> dict[str, int | str]:
    """Runs each stage and returns {stage name: items processed} for the
    stages that worked, or {stage name: error message} for ones that raised.
    """
    # Opens its own short-lived session rather than taking one as a
    # parameter, so each cycle's DB work is fully self-contained.
    results: dict[str, int | str] = {}
    with get_session(settings.database_path) as session:
        stages = [
            ("discover", lambda: run_discovery(session, settings)),
            ("score", lambda: score_pending_jobs(session, settings)),
            ("tailor", lambda: tailor_scored_jobs(session, settings)),
        ]
        if include_prefill:
            stages.append(("prefill", lambda: prefill_tailored_jobs(session, settings, headless=True)))
        for name, stage_fn in stages:
            try:
                result = stage_fn()
                logger.info("Stage %s processed %d item(s)", name, len(result))
                results[name] = len(result)
            except Exception as exc:  # noqa: BLE001 -- one bad cycle must not kill the loop
                logger.error("Stage %s failed: %s", name, exc)
                results[name] = str(exc) or type(exc).__name__
    return results


def run_for_duration(
    session: Session,
    settings: Settings,
    hours: float,
    cycle_seconds: int = DEFAULT_CYCLE_SECONDS,
    include_prefill: bool = True,
) -> RunLog:
    run_log = RunLog(hours_requested=hours)
    session.add(run_log)
    session.commit()
    run_log_id = run_log.id

    # A plain main-thread loop, not a background scheduler: a real hour-long
    # run showed APScheduler's BackgroundScheduler silently stops firing
    # further "interval" executions once one run_cycle() call overruns the
    # interval (our score stage legitimately takes longer than 5 minutes
    # whenever the LLM is slow) -- the scheduled job never fired again for
    # the rest of the hour, with no error logged. This loop can't silently
    # stop: it always knows when the next cycle is due and runs it as soon
    # as that time arrives, even if the previous cycle ran long.
    end_time = datetime.now(UTC) + timedelta(hours=hours)
    next_cycle_at = datetime.now(UTC)

    while datetime.now(UTC) < end_time:
        if datetime.now(UTC) >= next_cycle_at:
            run_cycle(settings, include_prefill=include_prefill)
            next_cycle_at = datetime.now(UTC) + timedelta(seconds=cycle_seconds)
        sleep_until = min(next_cycle_at, end_time)
        remaining = (sleep_until - datetime.now(UTC)).total_seconds()
        time.sleep(max(0.0, min(2.0, remaining)))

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
