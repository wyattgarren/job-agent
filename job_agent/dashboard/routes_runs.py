from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlmodel import Session

from job_agent.config import Settings, load_sources
from job_agent.dashboard.deps import session_dependency, settings_dependency
from job_agent.dashboard.view_helpers import applied_count, ready_to_prefill_count
from job_agent.discover.source_health import build_source_health, configured_sources
from job_agent.runner.run_history import build_run_status, format_local_time, recent_runs

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.filters["local_time"] = format_local_time


@router.get("/runs/status-card", response_class=HTMLResponse)
def run_status_card(
    request: Request,
    session: Session = Depends(session_dependency),
    settings: Settings = Depends(settings_dependency),
):
    # Fetched by base.html.jinja's script on every page (and re-polled),
    # so no other route has to compute run status into its own context.
    return templates.TemplateResponse(
        request, "_run_status_card.html.jinja", {"card": build_run_status(session, settings)}
    )


@router.get("/runs", response_class=HTMLResponse)
def runs_page(
    request: Request,
    session: Session = Depends(session_dependency),
    settings: Settings = Depends(settings_dependency),
):
    return templates.TemplateResponse(
        request,
        "runs.html.jinja",
        {
            "card": build_run_status(session, settings),
            "runs": recent_runs(session),
            "source_problems": sum(1 for r in _source_rows(session) if r.level in ("dead", "warn")),
            "schedule": settings.schedule,
            "applied_count": applied_count(session),
            "ready_to_prefill_count": ready_to_prefill_count(session),
        },
    )


def _source_rows(session: Session):
    return build_source_health(session, configured_sources(load_sources()))


@router.get("/sources", response_class=HTMLResponse)
def sources_page(request: Request, session: Session = Depends(session_dependency)):
    rows = _source_rows(session)
    return templates.TemplateResponse(
        request,
        "sources.html.jinja",
        {
            "rows": rows,
            "dead": sum(1 for r in rows if r.level == "dead"),
            "warn": sum(1 for r in rows if r.level == "warn"),
            "applied_count": applied_count(session),
            "ready_to_prefill_count": ready_to_prefill_count(session),
        },
    )
