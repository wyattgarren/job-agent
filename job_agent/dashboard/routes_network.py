from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlmodel import Session

from job_agent.config import Settings, load_sources
from job_agent.dashboard.deps import session_dependency, settings_dependency
from job_agent.dashboard.templating import templates
from job_agent.dashboard.view_helpers import applied_count, ready_to_apply_count
from job_agent.discover.source_health import configured_sources
from job_agent.models import OutreachStatus
from job_agent.network import (
    KIND_LABELS,
    applied_companies,
    linkedin_people_search_url,
    network_companies,
    owner_counts,
    people_to_talk_to,
)
from job_agent.outreach import (
    NOTE_MAX,
    OUTREACH_LABELS,
    contact_key,
    get_outreach,
    outreach_by_key,
    outreach_rows,
    start_tracking,
    stop_tracking,
    update_outreach,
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
    outreach = outreach_rows(session, date.today())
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
            "outreach": outreach,
            "outreach_due": sum(r.due for r in outreach),
            "outreach_labels": OUTREACH_LABELS,
            "note_max": NOTE_MAX,
            "tracked": outreach_by_key(session),
            "contact_key": contact_key,
            "find_url": lambda company: linkedin_people_search_url(company, settings.network.school),
            "with_jobs": [c for c in companies if c.open_jobs],
            "ideas": [c for c in companies if not c.is_source],
            "sources_without_jobs": sum(1 for c in companies if c.is_source and not c.open_jobs),
            "applied_count": applied_count(session),
            "ready_to_apply_count": ready_to_apply_count(session),
        },
    )


def _back(job_id: int | None = None) -> RedirectResponse:
    url = f"/jobs/{job_id}" if job_id is not None else "/network#outreach"
    return RedirectResponse(url=url, status_code=303)


@router.post("/network/outreach/track")
def track_person(
    key: str = Form(...),
    # Set when the button was on a job page, to go back there.
    job_id: int | None = Form(default=None),
    session: Session = Depends(session_dependency),
):
    if start_tracking(session, key) is None:
        raise HTTPException(status_code=404, detail="That person isn't in your imported connections")
    return _back(job_id)


@router.post("/network/outreach/update")
def save_outreach(
    key: str = Form(...),
    status: OutreachStatus = Form(...),
    note: str = Form(default=""),
    follow_up_on: str = Form(default=""),
    session: Session = Depends(session_dependency),
    settings: Settings = Depends(settings_dependency),
):
    row = get_outreach(session, key)
    if row is None:
        raise HTTPException(status_code=404, detail="Not on the outreach list")
    try:
        follow_up = date.fromisoformat(follow_up_on) if follow_up_on else None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="follow_up_on must be a date") from exc
    update_outreach(
        session, row, status, note, follow_up, date.today(), settings.network.follow_up_days
    )
    return _back()


@router.post("/network/outreach/remove")
def remove_outreach(key: str = Form(...), session: Session = Depends(session_dependency)):
    row = get_outreach(session, key)
    if row is not None:
        stop_tracking(session, row)
    return _back()
