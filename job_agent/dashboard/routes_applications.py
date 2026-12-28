from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlmodel import Session, func, select

from job_agent.config import Settings
from job_agent.dashboard.deps import session_dependency, settings_dependency
from job_agent.dashboard.templating import templates
from job_agent.dashboard.view_helpers import (
    applied_count,
    current_track,
    for_track,
    ready_to_apply_count,
)
from job_agent.models import (
    Application,
    ATSType,
    Job,
    JobState,
    JobTrack,
    OutcomeKind,
    StateTransition,
)
from job_agent.outcomes import (
    OUTCOME_LABELS,
    application_status,
    build_funnel,
    events_by_job,
    record_event,
    undo_last_event,
)
from job_agent.outside import (
    add_outside_application,
    clean_url,
    find_by_url,
    find_similar,
    mark_existing_applied,
    remove_outside_application,
)

router = APIRouter()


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
    # Employer rejections after applying are outcomes (see outcomes.py),
    # counted in the funnel instead.
    return session.exec(
        for_track(select(func.count()).select_from(Job).where(Job.state == JobState.REJECTED), track)
    ).one()


def _start_of_week(now: datetime) -> datetime:
    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start_of_day - timedelta(days=start_of_day.weekday())


def _start_of_month(now: datetime) -> datetime:
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


@router.get("/applications", response_class=HTMLResponse)
def applications(
    request: Request,
    follow_up: bool = False,
    added: int | None = None,
    session: Session = Depends(session_dependency),
    settings: Settings = Depends(settings_dependency),
):
    added_job = session.get(Job, added) if added is not None else None
    return _applications_page(request, session, settings, follow_up=follow_up, added_job=added_job)


def _applications_page(
    request: Request,
    session: Session,
    settings: Settings,
    follow_up: bool = False,
    added_job: Job | None = None,
    form: dict | None = None,
    form_error: str = "",
    similar_jobs: list[Job] | None = None,
    status_code: int = 200,
):
    """The page itself. The add form (POST /applications/add) also renders
    it, to show a problem without losing what was typed."""
    track = current_track(request)
    jobs = session.exec(for_track(select(Job).where(Job.state == JobState.APPLIED), track)).all()
    now = datetime.now(UTC)
    events = events_by_job(session, (job.id for job in jobs))

    entries = []
    for job in jobs:
        applied_at = _applied_transition_at(session, job.id)
        application = _latest_application(session, job.id)
        status = application_status(
            events[job.id], applied_at, now, settings.applications.follow_up_days
        )
        entries.append(
            {"job": job, "applied_at": applied_at, "application": application, "status": status}
        )

    # Oldest first to assign order numbers (#1 = first application),
    # falling back to job id for any row with no recorded transition
    # (shouldn't normally happen, but avoids a sort crash on None).
    entries.sort(key=lambda e: e["applied_at"] or datetime.min.replace(tzinfo=UTC))
    for i, entry in enumerate(entries, start=1):
        entry["order_number"] = i
    entries.reverse()  # newest first for display, order_number kept

    # Funnels cover every application in the current track, even when the
    # table below is narrowed to follow-ups.
    track_names = {
        JobTrack.IT: "IT support", JobTrack.AI: "AI & automation",
        JobTrack.SALES: "Sales", JobTrack.OT: "Controls & networks",
    }
    funnel_by_track = build_funnel(entries, lambda e: track_names[e["job"].track])
    # Each board in sources.yaml is named after its company, so this is
    # also "which boards lead to interviews". Outside applications are
    # grouped by the company typed in.
    funnel_by_company = build_funnel(entries, lambda e: e["job"].company)
    follow_up_count = sum(1 for e in entries if e["status"].follow_up_due)
    shown = [e for e in entries if e["status"].follow_up_due] if follow_up else entries

    week_start = _start_of_week(now)
    month_start = _start_of_month(now)

    total_applied = len(entries)
    this_week = sum(1 for e in entries if e["applied_at"] and e["applied_at"] >= week_start)
    this_month = sum(1 for e in entries if e["applied_at"] and e["applied_at"] >= month_start)

    return templates.TemplateResponse(
        request,
        "applications.html.jinja",
        {
            "entries": shown,
            "follow_up_only": follow_up,
            "follow_up_count": follow_up_count,
            "follow_up_days": settings.applications.follow_up_days,
            "funnel_by_track": funnel_by_track if track is None else [],
            "funnel_by_company": funnel_by_company,
            "outcome_labels": OUTCOME_LABELS,
            "total_applied": total_applied,
            "added_by_hand": sum(1 for e in entries if e["job"].ats_type == ATSType.OUTSIDE),
            "today": date.today().isoformat(),
            "added_job": added_job,
            "form": form or {"track": (track or JobTrack.IT).value},
            "form_error": form_error,
            "similar_jobs": similar_jobs or [],
            "this_week": this_week,
            "this_month": this_month,
            "total_rejected": _rejected_count(session, track),
            "other_status_counts": _other_status_counts(session, track),
            "applied_count": applied_count(session),
            "ready_to_apply_count": ready_to_apply_count(session),
        },
        status_code=status_code,
    )


@router.post("/applications/add")
def add_application(
    request: Request,
    company: str = Form(default=""),
    title: str = Form(default=""),
    applied_on: str = Form(default=""),
    url: str = Form(default=""),
    location: str = Form(default=""),
    track: JobTrack = Form(default=JobTrack.IT),
    # Answer to "is it one of these?": "new", or the id of the stored job.
    same_as: str = Form(default=""),
    session: Session = Depends(session_dependency),
    settings: Settings = Depends(settings_dependency),
):
    """Log an application made without job-agent."""
    company, title, location = (" ".join(v.split()) for v in (company, title, location))
    form = {
        "company": company, "title": title, "applied_on": applied_on,
        "url": url.strip(), "location": location, "track": track.value,
    }

    def show_again(error: str = "", similar: list[Job] | None = None, status_code: int = 422):
        return _applications_page(
            request, session, settings, form=form, form_error=error,
            similar_jobs=similar, status_code=status_code,
        )

    def done(job: Job) -> RedirectResponse:
        return RedirectResponse(url=f"/applications?added={job.id}", status_code=303)

    if not company or not title:
        return show_again("Company and job title are both needed.")
    try:
        applied_date = date.fromisoformat(applied_on)
    except ValueError:
        return show_again("Pick the date you applied.")
    if applied_date > date.today():
        return show_again("The date applied can't be in the future.")
    try:
        link = clean_url(url) if url.strip() else None
    except ValueError:
        return show_again("That link doesn't look like a web address. Fix it or leave it blank.")

    # Same posting link: it's certainly the same job, so no need to ask.
    existing = find_by_url(session, link) if link else None
    similar = find_similar(session, company, title) if existing is None else []
    if existing is None and same_as != "new":
        existing = next((job for job in similar if str(job.id) == same_as), None)
    if existing is not None:
        if existing.state == JobState.APPLIED:
            return show_again(
                f"Already on your list: {existing.title} at {existing.company}.", status_code=409
            )
        mark_existing_applied(session, existing, applied_date)
        return done(existing)

    # Same company and title but no matching link: could be the same job or
    # a second opening, so ask rather than count it twice.
    if similar and same_as != "new":
        return show_again(similar=similar, status_code=409)

    return done(
        add_outside_application(
            session, company, title, applied_date, url=link, location=location or None, track=track
        )
    )


@router.post("/jobs/{job_id}/remove")
def remove_application(job_id: int, session: Session = Depends(session_dependency)):
    job = session.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.ats_type != ATSType.OUTSIDE:
        raise HTTPException(status_code=409, detail="only applications added by hand can be removed")
    remove_outside_application(session, job)
    return RedirectResponse(url="/applications", status_code=303)


def _back_to(next_url: str, job_id: int) -> RedirectResponse:
    # Only the Applications page (optionally its follow-up view) is an
    # allowed return target besides the job itself, so this can't be an
    # open redirect.
    allowed = ("/applications", "/applications?follow_up=true")
    url = next_url if next_url in allowed else f"/jobs/{job_id}"
    return RedirectResponse(url=url, status_code=303)


@router.post("/jobs/{job_id}/outcome")
def set_outcome(
    job_id: int,
    kind: OutcomeKind = Form(...),
    next: str = Form(default=""),
    session: Session = Depends(session_dependency),
):
    job = session.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.state != JobState.APPLIED:
        raise HTTPException(status_code=409, detail=f"cannot record an outcome from state {job.state.value}")
    record_event(session, job, kind)
    return _back_to(next, job_id)


@router.post("/jobs/{job_id}/outcome/undo")
def undo_outcome(
    job_id: int, next: str = Form(default=""), session: Session = Depends(session_dependency)
):
    if session.get(Job, job_id) is None:
        raise HTTPException(status_code=404, detail="Job not found")
    undo_last_event(session, job_id)
    return _back_to(next, job_id)
