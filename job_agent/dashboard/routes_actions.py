from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import RedirectResponse
from sqlmodel import Session, select

from job_agent.apply.base import ScreeningQuestion
from job_agent.apply.hold_open import open_and_hold
from job_agent.apply.runner import FORM_FILLERS, submit_job
from job_agent.config import Settings
from job_agent.dashboard.deps import session_dependency, settings_dependency
from job_agent.db import get_session
from job_agent.discover.liveness import expire_if_dead
from job_agent.models import Application, Job, JobState, StateTransition
from job_agent.resume import load_master_resume
from job_agent.tailor.render_pdf import render_cover_letter_pdf, render_resume_pdf
from job_agent.transitions import transition as _transition

logger = logging.getLogger(__name__)

router = APIRouter()


def _get_job_or_404(session: Session, job_id: int) -> Job:
    job = session.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


def _latest_application(session: Session, job_id: int) -> Application | None:
    apps = session.exec(
        select(Application).where(Application.job_id == job_id).order_by(Application.created_at.desc())
    ).all()
    return apps[0] if apps else None


@router.post("/jobs/{job_id}/approve")
def approve_job(
    job_id: int,
    session: Session = Depends(session_dependency),
    settings: Settings = Depends(settings_dependency),
):
    job = _get_job_or_404(session, job_id)
    _transition(session, job, JobState.APPROVED, "approved via dashboard", settings)
    # Per the hard rule that nothing submits without a visible browser:
    # Approve directly launches the headed submit flow inline, rather
    # than silently submitting in the background.
    submit_job(session, settings, job)
    return RedirectResponse(url=f"/jobs/{job_id}", status_code=303)


@router.post("/jobs/{job_id}/reject")
def reject_job(
    job_id: int, reason: str = Form(default=""), session: Session = Depends(session_dependency)
):
    job = _get_job_or_404(session, job_id)
    _transition(session, job, JobState.REJECTED, reason or "rejected via dashboard")
    return RedirectResponse(url="/queue", status_code=303)


@router.post("/jobs/{job_id}/mark_applied")
def mark_applied(
    job_id: int, reason: str = Form(default=""), session: Session = Depends(session_dependency)
):
    job = _get_job_or_404(session, job_id)
    if job.state != JobState.NEEDS_HUMAN:
        raise HTTPException(
            status_code=409, detail=f"cannot mark applied from state {job.state.value}"
        )
    application = _latest_application(session, job_id)
    if application is not None:
        application.submitted_at = datetime.now(UTC)
        session.add(application)
        session.commit()
    _transition(session, job, JobState.APPLIED, reason or "marked applied manually via dashboard")
    return RedirectResponse(url=f"/jobs/{job_id}", status_code=303)


@router.post("/jobs/{job_id}/resume_form")
def resume_form(
    job_id: int,
    session: Session = Depends(session_dependency),
    settings: Settings = Depends(settings_dependency),
):
    job = _get_job_or_404(session, job_id)
    if job.state != JobState.NEEDS_HUMAN:
        raise HTTPException(
            status_code=409, detail=f"cannot resume form from state {job.state.value}"
        )

    if expire_if_dead(session, settings, job):
        return RedirectResponse(url=f"/jobs/{job_id}", status_code=303)

    application = _latest_application(session, job_id)
    if application is None:
        raise HTTPException(status_code=400, detail="No application to resume")

    form_filler = FORM_FILLERS.get(job.ats_type)
    if form_filler is None:
        raise HTTPException(status_code=400, detail=f"No form filler for ATS type {job.ats_type}")

    master_resume = load_master_resume()
    screening_questions = [
        ScreeningQuestion(**q) for q in json.loads(application.screening_answers_json or "[]")
    ]

    # Reopens the posting in a fresh headed session, re-fills everything
    # already known, and highlights what's left -- never auto-submits.
    # Non-blocking: hands off to a background thread immediately, same
    # mechanism prefill/submit use when they hit NEEDS_HUMAN.
    open_and_hold(
        job.id,
        job.url,
        form_filler,
        master_resume,
        application.resume_pdf_path,
        application.cover_letter_pdf_path,
        screening_questions,
        session_factory=lambda: get_session(settings.database_path),
        timeout_seconds=settings.held_sessions.idle_timeout_minutes * 60,
        max_concurrent=settings.held_sessions.max_concurrent,
    )
    return RedirectResponse(url=f"/jobs/{job_id}", status_code=303)


def _state_before_expiry(session: Session, job_id: int) -> JobState | None:
    transition = session.exec(
        select(StateTransition)
        .where(StateTransition.job_id == job_id, StateTransition.to_state == JobState.EXPIRED)
        .order_by(StateTransition.id.desc())
    ).first()
    return transition.from_state if transition else None


@router.post("/jobs/{job_id}/restore")
def restore_job(
    job_id: int,
    session: Session = Depends(session_dependency),
    settings: Settings = Depends(settings_dependency),
):
    job = _get_job_or_404(session, job_id)
    if job.state != JobState.EXPIRED:
        raise HTTPException(status_code=409, detail=f"cannot restore from state {job.state.value}")

    prior_state = _state_before_expiry(session, job_id)
    if prior_state is None:
        raise HTTPException(status_code=400, detail="No prior state found to restore to")

    _transition(session, job, prior_state, "restored: false expiry", settings)
    return RedirectResponse(url=f"/jobs/{job_id}", status_code=303)


@router.post("/jobs/{job_id}/mark_expired")
def mark_expired(
    job_id: int,
    session: Session = Depends(session_dependency),
    settings: Settings = Depends(settings_dependency),
):
    job = _get_job_or_404(session, job_id)
    if job.state in (JobState.APPLIED, JobState.EXPIRED):
        raise HTTPException(
            status_code=409, detail=f"cannot mark expired from state {job.state.value}"
        )
    _transition(session, job, JobState.EXPIRED, "marked expired manually via dashboard", settings)
    return RedirectResponse(url=f"/jobs/{job_id}", status_code=303)


@router.post("/jobs/{job_id}/edit")
def edit_job(
    job_id: int,
    summary: str = Form(...),
    skills: str = Form(...),
    cover_letter: str = Form(...),
    bullets_json: str = Form(...),
    session: Session = Depends(session_dependency),
    settings: Settings = Depends(settings_dependency),
):
    job = _get_job_or_404(session, job_id)
    application = _latest_application(session, job_id)
    if application is None or not application.tailored_content_json:
        raise HTTPException(status_code=400, detail="No tailored content to edit")

    content = json.loads(application.tailored_content_json)
    content["summary"] = summary
    content["cover_letter"] = cover_letter
    content["skills"] = [s.strip() for s in skills.split(",") if s.strip()]

    bullets_by_key: dict[str, list[str]] = json.loads(bullets_json)
    for exp in content.get("experience", []):
        key = f"{exp.get('company')}|{exp.get('title')}"
        if key in bullets_by_key:
            exp["bullets"] = [b for b in bullets_by_key[key] if b.strip()]

    application.tailored_content_json = json.dumps(content)

    master_resume = load_master_resume()
    output_dir = settings.output_dir / str(job.id)
    resume_path = render_resume_pdf(content, master_resume, output_dir / "resume.pdf")
    cover_letter_path = render_cover_letter_pdf(
        content, master_resume, job.title, job.company, output_dir / "cover_letter.pdf"
    )
    application.resume_pdf_path = str(resume_path)
    application.cover_letter_pdf_path = str(cover_letter_path)

    session.add(application)
    session.add(
        StateTransition(
            job_id=job.id, from_state=job.state, to_state=job.state, reason="edited via dashboard"
        )
    )
    session.commit()

    return RedirectResponse(url=f"/jobs/{job_id}", status_code=303)
