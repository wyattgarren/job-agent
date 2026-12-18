from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlmodel import Session

from job_agent.config import load_sources
from job_agent.dashboard.deps import session_dependency
from job_agent.dashboard.view_helpers import applied_count, ready_to_apply_count
from job_agent.discover.source_health import configured_sources
from job_agent.network import network_companies, owner_counts

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


@router.get("/network", response_class=HTMLResponse)
def network_page(request: Request, session: Session = Depends(session_dependency)):
    """Companies your imported LinkedIn networks work at: the ones with
    open jobs, and the ones that aren't a job source yet (ideas for new
    boards to add to sources.yaml)."""
    source_names = [name for name, _ats in configured_sources(load_sources())]
    companies = network_companies(session, source_names)
    return templates.TemplateResponse(
        request,
        "network.html.jinja",
        {
            "owners": owner_counts(session),
            "with_jobs": [c for c in companies if c.open_jobs],
            "ideas": [c for c in companies if not c.is_source],
            "sources_without_jobs": sum(1 for c in companies if c.is_source and not c.open_jobs),
            "applied_count": applied_count(session),
            "ready_to_apply_count": ready_to_apply_count(session),
        },
    )
