from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlmodel import Session

from job_agent.config import Settings, load_sources
from job_agent.dashboard.deps import session_dependency, settings_dependency
from job_agent.dashboard.templating import templates
from job_agent.dashboard.view_helpers import applied_count, ready_to_apply_count
from job_agent.discover.source_health import configured_sources
from job_agent.network import (
    KIND_LABELS,
    applied_companies,
    linkedin_people_search_url,
    network_companies,
    owner_counts,
    people_to_talk_to,
)

router = APIRouter()


@router.get("/network", response_class=HTMLResponse)
def network_page(
    request: Request,
    show: str = "",
    session: Session = Depends(session_dependency),
    settings: Settings = Depends(settings_dependency),
):
    """Who to talk to, who you know where you've applied, then the
    companies your imported LinkedIn networks work at: the ones with open
    jobs, and the ones that aren't a job source yet (ideas for new boards
    to add to sources.yaml). ?show=it|recruiter|sales narrows the people."""
    source_names = [name for name, _ats in configured_sources(load_sources())]
    companies = network_companies(session, source_names)
    applied = applied_companies(session)
    people = people_to_talk_to(companies, applied)
    kind_counts = [(k, label, sum(p.kind == k for p in people)) for k, label in KIND_LABELS.items()]
    if show not in KIND_LABELS:
        show = ""
    return templates.TemplateResponse(
        request,
        "network.html.jinja",
        {
            "owners": owner_counts(session),
            "people": [p for p in people if not show or p.kind == show],
            "people_total": len(people),
            "kind_counts": kind_counts,
            "show": show,
            "applied": applied,
            "find_url": lambda company: linkedin_people_search_url(company, settings.network.school),
            "with_jobs": [c for c in companies if c.open_jobs],
            "ideas": [c for c in companies if not c.is_source],
            "sources_without_jobs": sum(1 for c in companies if c.is_source and not c.open_jobs),
            "applied_count": applied_count(session),
            "ready_to_apply_count": ready_to_apply_count(session),
        },
    )
