from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlmodel import Session, func, select

from job_agent.dashboard.deps import session_dependency
from job_agent.dashboard.view_helpers import (
    applied_count,
    current_track,
    for_track,
    ready_to_prefill_count,
)
from job_agent.models import Application, Job, JobState, StateTransition

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _applied_transition_at(session: Session, job_id: int) -> datetime | None:
    transition = session.exec(
        select(StateTransition)
        .where(StateTransition.job_id == job_id, StateTransition.to_state == JobState.APPLIED)
        .order_by(StateTransition.id.desc())
    ).first()
    return transition.timestamp if transition else None


def _latest_application(session: Session, job_id: int) -> Application | None:
    apps = session.exec(
        select(Application).where(Application.job_id == job_id).order_by(Application.created_at.desc())
    ).all()
    return apps[0] if apps else None


def _other_status_counts(session: Session, track=None) -> list[dict]:
    query = (
        select(Job.state, func.count())
        # APPLIED and REJECTED have their own counters at the top of the page.
        .where(Job.state.not_in([JobState.APPLIED, JobState.REJECTED]))
    )
    rows = session.exec(for_track(query, track).group_by(Job.state)).all()
    return sorted(
        ({"state": state.value, "count": count} for state, count in rows),
        key=lambda r: r["state"],
    )


def _rejected_count(session: Session, track=None) -> int:
    # REJECTED = jobs the agent screened out (hard blocker, low score,
    # per-company cap) or that were rejected by hand on the dashboard.
    # The app doesn't track employer rejections, so this is the only kind.
    return session.exec(
        for_track(select(func.count()).select_from(Job).where(Job.state == JobState.REJECTED), track)
    ).one()


def _start_of_week(now: datetime) -> datetime:
    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start_of_day - timedelta(days=start_of_day.weekday())


def _start_of_month(now: datetime) -> datetime:
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


@router.get("/applications", response_class=HTMLResponse)
def applications(request: Request, session: Session = Depends(session_dependency)):
    track = current_track(request)
    jobs = session.exec(for_track(select(Job).where(Job.state == JobState.APPLIED), track)).all()

    entries = []
    for job in jobs:
        applied_at = _applied_transition_at(session, job.id)
        application = _latest_application(session, job.id)
        entries.append({"job": job, "applied_at": applied_at, "application": application})

    # Oldest first to assign order numbers (#1 = first application),
    # falling back to job id for any row with no recorded transition
    # (shouldn't normally happen, but avoids a sort crash on None).
    entries.sort(key=lambda e: e["applied_at"] or datetime.min.replace(tzinfo=UTC))
    for i, entry in enumerate(entries, start=1):
        entry["order_number"] = i
    entries.reverse()  # newest first for display, order_number kept

    now = datetime.now(UTC)
    week_start = _start_of_week(now)
    month_start = _start_of_month(now)

    total_applied = len(entries)
    this_week = sum(1 for e in entries if e["applied_at"] and e["applied_at"] >= week_start)
    this_month = sum(1 for e in entries if e["applied_at"] and e["applied_at"] >= month_start)

    return templates.TemplateResponse(
        request,
        "applications.html.jinja",
        {
            "entries": entries,
            "total_applied": total_applied,
            "this_week": this_week,
            "this_month": this_month,
            "total_rejected": _rejected_count(session, track),
            "other_status_counts": _other_status_counts(session, track),
            "applied_count": applied_count(session),
            "ready_to_prefill_count": ready_to_prefill_count(session),
        },
    )
