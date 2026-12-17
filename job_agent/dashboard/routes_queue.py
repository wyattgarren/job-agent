from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlmodel import Session, select

from job_agent.apply.runner import FORM_FILLERS
from job_agent.dashboard.deps import session_dependency
from job_agent.dashboard.view_helpers import (
    TRACK_CHOICES,
    TRACK_COOKIE,
    applied_count,
    build_resume_diff,
    current_track,
    for_track,
    ready_to_prefill_count,
    track_counts,
)
from job_agent.models import Application, Job, JobState, StateTransition
from job_agent.resume import load_master_resume

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

# Jobs show up for review once prefill has run and is awaiting approval.
QUEUE_STATE = JobState.PENDING_APPROVAL


def _queue_jobs(session: Session, track=None) -> list[Job]:
    return session.exec(
        for_track(select(Job).where(Job.state == QUEUE_STATE), track).order_by(Job.score.desc())
    ).all()


def _tailored_jobs(session: Session, track=None) -> list[Job]:
    return session.exec(
        for_track(select(Job).where(Job.state == JobState.TAILORED), track).order_by(Job.score.desc())
    ).all()


@router.get("/track/{key}")
def set_track(key: str, next: str = "/queue"):
    """The nav's All / IT support / Sales toggle. Remembers the choice in
    a cookie and goes back to the page it was clicked on."""
    if key not in dict(TRACK_CHOICES):
        raise HTTPException(status_code=404, detail="Unknown track")
    # Only same-site paths -- never bounce to another host.
    if not next.startswith("/") or next.startswith("//"):
        next = "/queue"
    response = RedirectResponse(next, status_code=303)
    response.set_cookie(TRACK_COOKIE, key, max_age=60 * 60 * 24 * 365, samesite="lax")
    return response


def _queue_live_context(session: Session, request: Request) -> dict:
    # Shared by the full page and the 10s-polled partial. Imported here
    # rather than at module level purely to keep routes_actions's own
    # prefill-all state as its own module's concern, not pulled into
    # routes_queue's top-level namespace.
    from job_agent.dashboard.routes_actions import get_prefill_all_status

    track = current_track(request)
    return {
        "jobs": _queue_jobs(session, track),
        "tailored_jobs": _tailored_jobs(session, track),
        "prefill_all_status": get_prefill_all_status(),
    }


@router.get("/", response_class=HTMLResponse)
def index(request: Request, session: Session = Depends(session_dependency)):
    return queue(request, session)


@router.get("/queue", response_class=HTMLResponse)
def queue(request: Request, session: Session = Depends(session_dependency)):
    return templates.TemplateResponse(
        request,
        "queue.html.jinja",
        {
            **_queue_live_context(session, request),
            "track_counts": track_counts(session),
            "needs_human_count": _needs_human_count(session),
            "needs_human_entries": _needs_human_entries(session, current_track(request)),
            "applied_count": applied_count(session),
            "ready_to_prefill_count": ready_to_prefill_count(session),
        },
    )


@router.get("/queue/partial", response_class=HTMLResponse)
def queue_partial(request: Request, session: Session = Depends(session_dependency)):
    return templates.TemplateResponse(request, "_queue_rows.html.jinja", _queue_live_context(session, request))


def _needs_human_count(session: Session) -> int:
    return len(session.exec(select(Job).where(Job.state == JobState.NEEDS_HUMAN)).all())


def _last_transition(session: Session, job_id: int) -> StateTransition | None:
    # Order by id, not timestamp: timestamp is stored as a string and a
    # naive vs timezone-aware datetime mix (or any clock skew) can sort
    # incorrectly as text, while id is a reliable monotonic insertion order.
    return session.exec(
        select(StateTransition)
        .where(StateTransition.job_id == job_id)
        .order_by(StateTransition.id.desc())
    ).first()


def _needs_human_jobs(session: Session, track=None) -> list[Job]:
    return session.exec(
        for_track(select(Job).where(Job.state == JobState.NEEDS_HUMAN), track).order_by(
            Job.score.desc()
        )
    ).all()


def _needs_human_entries(session: Session, track=None) -> list[dict]:
    entries = []
    for job in _needs_human_jobs(session, track):
        last_transition = _last_transition(session, job.id)
        entries.append({"job": job, "reason": last_transition.reason if last_transition else None})
    return entries


def _latest_application(session: Session, job_id: int) -> Application | None:
    apps = session.exec(
        select(Application).where(Application.job_id == job_id).order_by(Application.created_at.desc())
    ).all()
    return apps[0] if apps else None


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_detail(request: Request, job_id: int, session: Session = Depends(session_dependency)):
    job = session.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    application = _latest_application(session, job_id)
    diff = None
    tailored_content = None
    if application and application.tailored_content_json:
        master_resume = load_master_resume()
        tailored_content = json.loads(application.tailored_content_json)
        diff = build_resume_diff(tailored_content, master_resume)

    validator_report = (
        json.loads(application.validator_report) if application and application.validator_report else None
    )
    screening_questions = (
        json.loads(application.screening_answers_json)
        if application and application.screening_answers_json
        else None
    )
    screenshot_names = _screenshot_names(application)
    last_transition = _last_transition(session, job_id)

    return templates.TemplateResponse(
        request,
        "job_detail.html.jinja",
        {
            "job": job,
            "application": application,
            "diff": diff,
            "tailored_content": tailored_content,
            "validator_report": validator_report,
            "screening_questions": screening_questions,
            "screenshot_names": screenshot_names,
            "needs_human_count": _needs_human_count(session),
            "has_form_filler": job.ats_type in FORM_FILLERS,
            "can_retailor": job.state == JobState.NEEDS_HUMAN
            and not (application and application.resume_pdf_path),
            "last_transition_reason": last_transition.reason if last_transition else None,
            "last_transition_at": last_transition.timestamp if last_transition else None,
            "applied_count": applied_count(session),
            "ready_to_prefill_count": ready_to_prefill_count(session),
        },
    )


def _screenshot_names(application: Application | None) -> list[str]:
    if not application or not application.screenshots_dir:
        return []
    directory = Path(application.screenshots_dir)
    if not directory.is_dir():
        return []
    return sorted(p.name for p in directory.glob("*.png"))


@router.get("/jobs/{job_id}/screenshots/{filename}")
def download_screenshot(job_id: int, filename: str, session: Session = Depends(session_dependency)):
    application = _latest_application(session, job_id)
    if not application or not application.screenshots_dir:
        raise HTTPException(status_code=404, detail="No screenshots for this job")
    directory = Path(application.screenshots_dir).resolve()
    path = (directory / filename).resolve()
    if path.parent != directory or not path.is_file():
        raise HTTPException(status_code=404, detail="Screenshot not found")
    return FileResponse(path, media_type="image/png")


@router.get("/jobs/{job_id}/resume.pdf")
def download_resume(job_id: int, session: Session = Depends(session_dependency)):
    application = _latest_application(session, job_id)
    if not application or not application.resume_pdf_path:
        raise HTTPException(status_code=404, detail="No resume PDF for this job")
    return FileResponse(application.resume_pdf_path, media_type="application/pdf")


@router.get("/jobs/{job_id}/cover_letter.pdf")
def download_cover_letter(job_id: int, session: Session = Depends(session_dependency)):
    application = _latest_application(session, job_id)
    if not application or not application.cover_letter_pdf_path:
        raise HTTPException(status_code=404, detail="No cover letter PDF for this job")
    return FileResponse(application.cover_letter_pdf_path, media_type="application/pdf")
