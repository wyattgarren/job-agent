from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlmodel import Session

from job_agent.config import Settings, load_sources
from job_agent.dashboard.deps import session_dependency, settings_dependency
from job_agent.dashboard.templating import templates
from job_agent.dashboard.view_helpers import applied_count, ready_to_apply_count
from job_agent.discover.source_health import build_source_health, configured_sources
from job_agent.runner.run_history import build_run_status, format_local_time, recent_runs
from job_agent.runner.run_now import run_in_progress, start_run_now

router = APIRouter()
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
        request,
        "_run_status_card.html.jinja",
        {"card": build_run_status(session, settings), "busy": run_in_progress()},
    )


# Messages for /runs?run=<key> after the Run now button redirects back.
RUN_NOW_NOTICES = {
    "started": "Run started. This page refreshes until it finishes.",
    "busy": "A run is already in progress, so a second one wasn't started.",
    "error": "Could not start a run. Check logs/dashboard.log.",
}


@router.post("/runs/start")
def start_run():
    # Always lands on the Runs page, which shows the run's progress.
    return RedirectResponse(url=f"/runs?run={start_run_now().outcome}", status_code=303)


@router.get("/runs", response_class=HTMLResponse)
def runs_page(
    request: Request,
    run: str = "",
    session: Session = Depends(session_dependency),
    settings: Settings = Depends(settings_dependency),
):
    return templates.TemplateResponse(
        request,
        "runs.html.jinja",
        {
            "card": build_run_status(session, settings),
            "busy": run_in_progress(),
            "notice": RUN_NOW_NOTICES.get(run, ""),
            # The run may not hold the lock yet; refresh anyway.
            "just_started": run == "started",
            "runs": recent_runs(session),
            "source_problems": sum(1 for r in _source_rows(session, settings) if r.level in ("dead", "warn")),
            "schedule": settings.schedule,
            "applied_count": applied_count(session),
            "ready_to_apply_count": ready_to_apply_count(session),
        },
    )


def _source_rows(session: Session, settings: Settings):
    sources = configured_sources(load_sources(), settings.filters.location.accept_remote_us)
    return build_source_health(session, sources)


@router.get("/sources", response_class=HTMLResponse)
def sources_page(
    request: Request,
    session: Session = Depends(session_dependency),
    settings: Settings = Depends(settings_dependency),
):
    rows = _source_rows(session, settings)
    return templates.TemplateResponse(
        request,
        "sources.html.jinja",
        {
            "rows": rows,
            "dead": sum(1 for r in rows if r.level == "dead"),
            "warn": sum(1 for r in rows if r.level == "warn"),
            "applied_count": applied_count(session),
            "ready_to_apply_count": ready_to_apply_count(session),
        },
    )
