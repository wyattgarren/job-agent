from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlmodel import Session, func, select

from job_agent.bring_back import (
    bring_back_job,
    brought_back_counts,
    model_reason,
    screen_out_rule,
)
from job_agent.config import Settings
from job_agent.dashboard.deps import session_dependency, settings_dependency
from job_agent.dashboard.templating import templates
from job_agent.dashboard.view_helpers import (
    applied_count,
    current_track,
    for_track,
    ready_to_apply_count,
)
from job_agent.discover.filters import is_stored_job_remote, reads_as_remote
from job_agent.models import Job, JobState, NearMiss, StateTransition, utcnow

router = APIRouter()

WINDOW_CHOICES = [(14, "Last 14 days"), (30, "Last 30 days"), (0, "All time")]
MAX_ROWS = 100


@dataclass
class ScoredOut:
    job: Job
    rule: str
    # The rule's own text ("requires 5+ years...") and the model's sentence.
    rule_text: str
    reason: str
    rejected_at: datetime


def _scored_out(session: Session, track, days: int) -> list[ScoredOut]:
    """Jobs scoring rejected, newest first. Ones Wyatt rejected by hand
    aren't listed."""
    latest = (
        select(func.max(StateTransition.id))
        .where(StateTransition.to_state == JobState.REJECTED)
        .group_by(StateTransition.job_id)
    )
    query = for_track(
        select(Job, StateTransition)
        .join(StateTransition, StateTransition.job_id == Job.id)
        .where(Job.state == JobState.REJECTED, StateTransition.id.in_(latest)),
        track,
    )
    if days:
        query = query.where(StateTransition.timestamp >= datetime.now(UTC) - timedelta(days=days))
    rows = []
    for job, rejection in session.exec(query.order_by(StateTransition.timestamp.desc(), StateTransition.id.desc())).all():
        rule = screen_out_rule(rejection.reason)
        if rule is None:
            continue
        rows.append(
            ScoredOut(
                job=job,
                rule=rule,
                rule_text=rejection.reason.removeprefix("blocked: "),
                reason=model_reason(session, job.id),
                rejected_at=rejection.timestamp,
            )
        )
    return rows


@router.get("/screened-out", response_class=HTMLResponse)
def screened_out(
    request: Request,
    days: int = 14,
    session: Session = Depends(session_dependency),
    settings: Settings = Depends(settings_dependency),
):
    track = current_track(request)
    scored_out = _scored_out(session, track, days)
    query = select(NearMiss).where(NearMiss.job_id.is_(None))
    if track is not None:
        query = query.where(NearMiss.track == track)
    # Newest find first; the ones already brought back stay on top.
    near = session.exec(
        query.order_by(NearMiss.requested_at.is_(None), NearMiss.first_seen.desc(), NearMiss.id)
    ).all()
    if not settings.filters.location.accept_remote_us:
        # Hidden, not deleted, so turning remote jobs back on shows them again.
        scored_out = [row for row in scored_out if not is_stored_job_remote(row.job)]
        near = [row for row in near if row.requested_at or not reads_as_remote(row.title, row.location)]
    return templates.TemplateResponse(
        request,
        "screened_out.html.jinja",
        {
            "scored_out": scored_out[:MAX_ROWS],
            "scored_out_total": len(scored_out),
            "near_misses": near[:MAX_ROWS],
            "near_total": len(near),
            "brought_back": brought_back_counts(session),
            "days": days,
            "window_choices": WINDOW_CHOICES,
            "applied_count": applied_count(session),
            "ready_to_apply_count": ready_to_apply_count(session),
        },
    )


@router.post("/screened-out/jobs/{job_id}/bring-back")
def bring_back_scored(
    job_id: int,
    session: Session = Depends(session_dependency),
    settings: Settings = Depends(settings_dependency),
):
    job = session.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if not bring_back_job(session, settings, job):
        raise HTTPException(status_code=409, detail="Only a job that scoring rejected can be brought back")
    return RedirectResponse(url="/screened-out", status_code=303)


@router.post("/screened-out/near-misses/{near_miss_id}/bring-back")
def bring_back_near_miss(near_miss_id: int, session: Session = Depends(session_dependency)):
    row = session.get(NearMiss, near_miss_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Posting is no longer listed")
    if row.requested_at is None and row.job_id is None:
        row.requested_at = utcnow()
        session.add(row)
        session.commit()
    return RedirectResponse(url="/screened-out#near-misses", status_code=303)
