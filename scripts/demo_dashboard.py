"""Serve the dashboard on the seeded demo database, to click around in or
to record with capture_demo.py:

    python scripts/demo_dashboard.py    # http://127.0.0.1:8732

It's the real dashboard code, pointed at output/demo/ and the example
resume. Two buttons are stand-ins, because the real ones make network or
LLM calls: Run now "finds" one made-up job after a few seconds, and Retry
tailoring does nothing.
Not part of the installed package -- a standalone dev utility.
"""

from __future__ import annotations

import threading

import uvicorn
from dev_seed import NEW_JOB, add_new_job, demo_resume, demo_sources, seed
from fastapi import FastAPI
from sqlmodel import select

from job_agent.config import Settings
from job_agent.dashboard import app as dashboard_app
from job_agent.dashboard import (
    deps,
    routes_actions,
    routes_gaps,
    routes_network,
    routes_queue,
    routes_runs,
)
from job_agent.db import get_session
from job_agent.models import Job, ScheduledRun, ScheduledRunStatus
from job_agent.runner.run_history import finish_scheduled_run, start_scheduled_run
from job_agent.runner.run_now import StartResult

HOST = "127.0.0.1"
PORT = 8732
DEMO_RUN_SECONDS = 3.0


class DemoRunNow:
    """Stands in for run_now.py, which would start a real run."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def in_progress(self) -> bool:
        with get_session(self.settings.database_path) as session:
            running = select(ScheduledRun).where(ScheduledRun.status == ScheduledRunStatus.RUNNING)
            return session.exec(running).first() is not None

    def start(self) -> StartResult:
        if self.in_progress():
            return StartResult("busy", "")
        run_id = start_scheduled_run(self.settings.database_path)
        timer = threading.Timer(DEMO_RUN_SECONDS, self._finish, args=(run_id,))
        timer.daemon = True
        timer.start()
        return StartResult("started", "")

    def _finish(self, run_id: int | None) -> None:
        with get_session(self.settings.database_path) as session:
            # Only the first press finds something new.
            found = session.exec(select(Job).where(Job.company == NEW_JOB[0])).first()
            new = 0 if found else 1
            if new:
                add_new_job(session, self.settings)
        finish_scheduled_run(
            self.settings.database_path, run_id, ScheduledRunStatus.SUCCESS,
            stage_results={"discover": new, "score": new, "tailor": new},
        )


def create_demo_app(settings: Settings) -> FastAPI:
    # Every place the dashboard reads settings, the resume, sources or run state.
    deps.get_settings = lambda: settings
    for module in (routes_actions, routes_gaps, routes_queue):
        module.load_master_resume = demo_resume
    for module in (routes_network, routes_runs):
        module.load_sources = demo_sources
    routes_actions.tailor_job = lambda *args, **kwargs: None
    run_now = DemoRunNow(settings)
    routes_runs.start_run_now = run_now.start
    routes_runs.run_in_progress = run_now.in_progress
    return dashboard_app.create_app()


if __name__ == "__main__":
    app = create_demo_app(seed())
    print(f"Demo dashboard: http://{HOST}:{PORT}")
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")
