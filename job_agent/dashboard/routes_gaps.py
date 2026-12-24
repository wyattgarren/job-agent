from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlmodel import Session

from job_agent.dashboard.deps import session_dependency
from job_agent.dashboard.view_helpers import applied_count, current_track, ready_to_apply_count
from job_agent.gaps import CERT, SKILL, YEARS, build_gap_report
from job_agent.resume import load_master_resume

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

# The time-window links at the top of the page. None = all time.
WINDOW_CHOICES = [(None, "All time"), (90, "Last 90 days"), (30, "Last 30 days")]


@router.get("/gaps", response_class=HTMLResponse)
def skill_gaps(
    request: Request, days: int | None = None, session: Session = Depends(session_dependency)
):
    # IT support and AI jobs only. Under the Sales toggle the page says so
    # instead of showing a report (see gaps.html.jinja).
    track = current_track(request)
    report = build_gap_report(session, load_master_resume(), days=days, track=track)
    sections = [
        {"kind": CERT, "title": "Certifications", "rows": report.by_kind(CERT)},
        {"kind": SKILL, "title": "Skills & experience", "rows": report.by_kind(SKILL)},
        {"kind": YEARS, "title": "Years of experience required", "rows": report.by_kind(YEARS)},
    ]
    return templates.TemplateResponse(
        request,
        "gaps.html.jinja",
        {
            "report": report,
            "sections": sections,
            "days": days,
            "track": track,
            "window_choices": WINDOW_CHOICES,
            "applied_count": applied_count(session),
            "ready_to_apply_count": ready_to_apply_count(session),
        },
    )
