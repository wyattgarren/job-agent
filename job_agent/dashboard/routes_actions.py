from __future__ import annotations

import json
import logging
import threading
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import RedirectResponse
from sqlmodel import Session, select

from job_agent.apply.base import ScreeningQuestion
from job_agent.apply.hold_open import open_and_hold
from job_agent.apply.runner import FORM_FILLERS, prefill_job, submit_job
from job_agent.config import Settings
from job_agent.dashboard.deps import session_dependency, settings_dependency
from job_agent.db import get_session
from job_agent.discover.liveness import expire_if_dead
from job_agent.models import Application, Job, JobState, StateTransition
from job_agent.resume import load_master_resume
from job_agent.runner.lock import RUN_LOCK_PATH, release_run_lock, run_lock, try_acquire_run_lock
from job_agent.tailor.pipeline import tailor_job
from job_agent.tailor.render_pdf import render_cover_letter_pdf, render_resume_pdf_one_page
from job_agent.transitions import transition as _transition

logger = logging.getLogger(__name__)

router = APIRouter()

# Guards _prefill_all_status, touched by both the request thread (start)
# and the background worker thread (progress/completion).
_prefill_all_lock = threading.Lock()
_prefill_all_status: dict = {"running": False, "total": 0, "done": 0}


def get_prefill_all_status() -> dict:
    with _prefill_all_lock:
        return dict(_prefill_all_status)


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
    try:
        submit_job(session, settings, job)
    except Exception as exc:
        if not _is_browser_missing(exc):
            raise
        logger.error("Approve for job %s needs Playwright Chromium: %s", job_id, exc)
        # Put it back so the Approve button shows again once Chromium is installed.
        _transition(session, job, JobState.PENDING_APPROVAL, "approve failed: Chromium not installed")
        return RedirectResponse(url=f"/jobs/{job_id}?error=browser_missing", status_code=303)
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
    # manual-apply sources (Ashby, Workday) and without prefill, so the
    # job can be anywhere in the pipeline when he does.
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

    form_filler = FORM_FILLERS.get(job.ats_type)
    if form_filler is None:
        # Manual-apply sources (Workday, Ashby, iCIMS, ...) have no filler.
        # The job page hides the button for them; if it's hit anyway, fall
        # back to the posting so Wyatt can apply by hand.
        return RedirectResponse(url=job.url, status_code=303)

    application = _latest_application(session, job_id)
    if application is None:
        raise HTTPException(status_code=400, detail="No application to resume")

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
    if application is not None and application.resume_pdf_path:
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

    master_resume = load_master_resume()
    output_dir = settings.output_dir / str(job.id)
    resume = render_resume_pdf_one_page(content, master_resume, output_dir / "resume.pdf")
    resume_path = resume.path
    content = resume.content  # what's on the PDF, after any one-page trimming
    application.tailored_content_json = json.dumps(content)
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


@router.post("/jobs/{job_id}/prefill")
def prefill_one(
    job_id: int,
    session: Session = Depends(session_dependency),
    settings: Settings = Depends(settings_dependency),
):
    job = _get_job_or_404(session, job_id)
    if job.state != JobState.TAILORED:
        raise HTTPException(status_code=409, detail=f"cannot prefill from state {job.state.value}")

    with run_lock(RUN_LOCK_PATH) as acquired:
        if not acquired:
            return RedirectResponse(url="/queue?error=run_in_progress", status_code=303)
        try:
            prefill_job(session, settings, job, headless=True)
        except Exception as exc:
            if not _is_browser_missing(exc):
                raise
            logger.error("Prefill for job %s needs Playwright Chromium: %s", job_id, exc)
            return RedirectResponse(url="/queue?error=browser_missing", status_code=303)

    return RedirectResponse(url="/queue", status_code=303)


def _is_browser_missing(exc: Exception) -> bool:
    # Playwright raises this when `playwright install chromium` was never run
    # (or a Playwright upgrade bumped the browser build). Without this guard
    # the dashboard shows a bare "Internal Server Error".
    return "Executable doesn't exist" in str(exc)


def _run_prefill_all_in_background(run_lock_fd, settings: Settings) -> None:
    try:
        with get_session(settings.database_path) as session:
            jobs = session.exec(select(Job).where(Job.state == JobState.TAILORED)).all()
            with _prefill_all_lock:
                _prefill_all_status["total"] = len(jobs)
            for job in jobs:
                try:
                    prefill_job(session, settings, job, headless=True)
                except Exception as exc:  # noqa: BLE001 -- one bad job must not stop the rest
                    if _is_browser_missing(exc):
                        logger.error("Prefill-all stopped: run `playwright install chromium`")
                        break
                    logger.error("Prefill failed for job %s during prefill-all: %s", job.id, exc)
                with _prefill_all_lock:
                    _prefill_all_status["done"] += 1
    finally:
        release_run_lock(run_lock_fd)
        with _prefill_all_lock:
            _prefill_all_status["running"] = False


@router.post("/queue/prefill_all")
def prefill_all(settings: Settings = Depends(settings_dependency)):
    with _prefill_all_lock:
        if _prefill_all_status["running"]:
            return RedirectResponse(url="/queue", status_code=303)

    run_lock_fd = try_acquire_run_lock(RUN_LOCK_PATH)
    if run_lock_fd is None:
        return RedirectResponse(url="/queue?error=run_in_progress", status_code=303)

    with _prefill_all_lock:
        _prefill_all_status.update(running=True, total=0, done=0)

    thread = threading.Thread(
        target=_run_prefill_all_in_background, args=(run_lock_fd, settings), daemon=True
    )
    thread.start()

    return RedirectResponse(url="/queue", status_code=303)
