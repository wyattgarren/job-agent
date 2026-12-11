from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI

from job_agent.apply.hold_open import close_all_held_sessions
from job_agent.dashboard import (
    routes_actions,
    routes_applications,
    routes_gaps,
    routes_queue,
    routes_runs,
    routes_settings,
)


@asynccontextmanager
async def _lifespan(app: FastAPI):
    yield
    # Fires on a clean uvicorn stop (SIGTERM from `launchctl bootout`, or
    # Ctrl+C) -- a stopped dashboard must not leave an orphaned headed
    # browser with unsaved answers sitting open.
    close_all_held_sessions()


def create_app() -> FastAPI:
    app = FastAPI(title="job-agent dashboard", lifespan=_lifespan)
    app.include_router(routes_queue.router)
    app.include_router(routes_actions.router)
    app.include_router(routes_settings.router)
    app.include_router(routes_applications.router)
    app.include_router(routes_gaps.router)
    app.include_router(routes_runs.router)
    return app


app = create_app()
