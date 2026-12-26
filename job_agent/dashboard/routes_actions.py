from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import RedirectResponse
from sqlmodel import Session, select

from job_agent.config import Settings
from job_agent.dashboard.deps import session_dependency, settings_dependency
from job_agent.models import Application, Job, JobState, StateTransition
from job_agent.resume import featured_experience, load_master_resume
from job_agent.runner.lock import RUN_LOCK_PATH, run_lock
from job_agent.tailor.pipeline import tailor_job
from job_agent.tailor.render_pdf import render_cover_letter_pdf, render_resume_pdf_one_page
from job_agent.tailor.tailor import leads_with_projects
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


# Jobs Approve/Reject act on: tailored and waiting for review.
# PENDING_APPROVAL is the old post-prefill state, kept so jobs left
# there before prefill was removed can still be reviewed.
REVIEWABLE_STATES = (JobState.TAILORED, JobState.PENDING_APPROVAL)


@router.post("/jobs/{job_id}/approve")
def approve_job(
    job_id: int,
    session: Session = Depends(session_dependency),
    settings: Settings = Depends(settings_dependency),
):
    # Approve means "worth applying to". Nothing is submitted: the job
    # moves to APPROVED and shows under "Ready to apply" with the posting
    # link and its tailored documents, until Mark applied.
    job = _get_job_or_404(session, job_id)
    if job.state not in REVIEWABLE_STATES:
        raise HTTPException(status_code=409, detail=f"cannot approve from state {job.state.value}")
    _transition(session, job, JobState.APPROVED, "approved via dashboard", settings)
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
    job_id: int,
    reason: str = Form(default=""),
    next: str = Form(default=""),
    session: Session = Depends(session_dependency),
):
    # Allowed from any state but APPLIED: Wyatt applies by hand to
    # every job, so it can be anywhere in the pipeline when he does.
    job = _get_job_or_404(session, job_id)
    if job.state == JobState.APPLIED:
        raise HTTPException(
            status_code=409, detail=f"cannot mark applied from state {job.state.value}"
        )
    application = _latest_application(session, job_id)
    if application is not None:
        application.submitted_at = datetime.now(UTC)
        session.add(application)
        session.commit()
    _transition(session, job, JobState.APPLIED, reason or "marked applied manually via dashboard")
    # Only the queue is an allowed return target, so this can't be an open redirect.
    url = "/queue" if next == "/queue" else f"/jobs/{job_id}"
    return RedirectResponse(url=url, status_code=303)


@router.post("/jobs/{job_id}/retailor")
def retailor(
    job_id: int,
    session: Session = Depends(session_dependency),
    settings: Settings = Depends(settings_dependency),
):
    # Re-runs tailoring for a job that stopped without documents (the
    # validator rejected the output, or the LLM returned nothing). Uses the
    # current master_resume.yaml, so it also picks up edits made since.
    job = _get_job_or_404(session, job_id)
    if job.state != JobState.NEEDS_HUMAN:
        raise HTTPException(status_code=409, detail=f"cannot retry tailoring from state {job.state.value}")
    application = _latest_application(session, job_id)
    # cover_letter_pdf_path (not resume_pdf_path) is what marks a fully
    # completed application -- a resume can be saved without one when a
    # job is flagged NEEDS_HUMAN for not fitting one page even after full
    # trimming, and that case should still be retryable.
    if application is not None and application.cover_letter_pdf_path:
        raise HTTPException(status_code=409, detail="This job already has a tailored resume")

    with run_lock(RUN_LOCK_PATH) as acquired:
        if not acquired:
            return RedirectResponse(url=f"/jobs/{job_id}?error=run_in_progress", status_code=303)
        tailor_job(session, settings, job, load_master_resume())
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
    skill_groups_json: str = Form(...),
    cover_letter: str = Form(...),
    bullets_json: str = Form(...),
    projects_json: str = Form(...),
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
    content["skill_groups"] = [
        {"label": g.get("label") or None, "skills": [s.strip() for s in g.get("skills", []) if s.strip()]}
        for g in json.loads(skill_groups_json)
    ]

    bullets_by_key: dict[str, list[str]] = json.loads(bullets_json)
    for exp in content.get("experience", []):
        key = f"{exp.get('company')}|{exp.get('title')}"
        if key in bullets_by_key:
            exp["bullets"] = [b for b in bullets_by_key[key] if b.strip()]

    project_bullets_by_name: dict[str, list[str]] = json.loads(projects_json)
    for proj in content.get("projects", []):
        name = proj.get("name")
        if name in project_bullets_by_name:
            proj["bullets"] = [b for b in project_bullets_by_name[name] if b.strip()]

    master_resume = load_master_resume()
    output_dir = settings.output_dir / str(job.id)
    resume = render_resume_pdf_one_page(
        content, master_resume, output_dir / "resume.pdf",
        projects_first=leads_with_projects(job.track),
        featured=featured_experience(master_resume, job.track.value),
    )
    content = resume.content  # what's on the PDF, after any one-page trimming
    application.tailored_content_json = json.dumps(content)
    cover_letter_path = render_cover_letter_pdf(
        content, master_resume, job.title, job.company, output_dir / "cover_letter.pdf"
    )
    application.resume_pdf_path = str(resume.path)
    application.cover_letter_pdf_path = str(cover_letter_path)

    session.add(application)
    session.add(
        StateTransition(
            job_id=job.id, from_state=job.state, to_state=job.state, reason="edited via dashboard"
        )
    )
    session.commit()

    return RedirectResponse(url=f"/jobs/{job_id}", status_code=303)

