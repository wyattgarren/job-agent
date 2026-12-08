from __future__ import annotations

from fastapi import FastAPI

from job_agent.dashboard import routes_actions, routes_queue, routes_settings


def create_app() -> FastAPI:
    app = FastAPI(title="job-agent dashboard")
    app.include_router(routes_queue.router)
    app.include_router(routes_actions.router)
    app.include_router(routes_settings.router)
    return app


app = create_app()
