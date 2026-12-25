from __future__ import annotations

from fastapi import FastAPI

from job_agent.dashboard import (
    routes_actions,
    routes_applications,
    routes_gaps,
    routes_network,
    routes_queue,
    routes_runs,
    routes_screened,
)


def create_app() -> FastAPI:
    app = FastAPI(title="job-agent dashboard")
    app.include_router(routes_queue.router)
    app.include_router(routes_actions.router)
    app.include_router(routes_applications.router)
    app.include_router(routes_gaps.router)
    app.include_router(routes_network.router)
    app.include_router(routes_runs.router)
    app.include_router(routes_screened.router)
    return app


app = create_app()
