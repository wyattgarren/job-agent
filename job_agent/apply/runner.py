from __future__ import annotations

import json
import logging
from dataclasses import asdict
from datetime import UTC, datetime

from playwright.sync_api import sync_playwright
from sqlmodel import Session, select

from job_agent.apply.base import FormFiller, ScreeningQuestion
from job_agent.apply.detection import detect_blocking_obstacle
from job_agent.apply.greenhouse_form import GreenhouseFormFiller
from job_agent.apply.hold_open import open_and_hold
from job_agent.apply.lever_form import LeverFormFiller
from job_agent.config import Settings
from job_agent.db import get_session
from job_agent.discover.liveness import expire_if_dead
from job_agent.env_utils import launch_env
from job_agent.llm import get_llm_client
from job_agent.models import Application, ATSType, Job, JobState, StandardAnswer
from job_agent.resume import load_master_resume
from job_agent.transitions import transition as _transition

logger = logging.getLogger(__name__)

USER_AGENT = "job-agent/0.1 (personal job search tool; contact: wyattgarren@proton.me)"

FORM_FILLERS: dict[ATSType, FormFiller] = {
    ATSType.GREENHOUSE: GreenhouseFormFiller(),
    ATSType.LEVER: LeverFormFiller(),
}


def _load_standard_answers(session: Session) -> dict[str, str]:
    rows = session.exec(select(StandardAnswer)).all()
    return {row.category: row.value for row in rows if row.value}


def _latest_application(session: Session, job_id: int) -> Application | None:
    apps = session.exec(
        select(Application).where(Application.job_id == job_id).order_by(Application.created_at.desc())
    ).all()
    return apps[0] if apps else None


def _hold_open_for_job(
    settings: Settings,
    job: Job,
    form_filler: FormFiller,
    master_resume: dict,
    application: Application,
    screening_questions: list[ScreeningQuestion],
) -> None:
    """Relaunches a fresh headed session on a background thread and hands
    off immediately, instead of just closing the browser on NEEDS_HUMAN --
    keeps the form open, filled with everything already known, highlighted
    at what's left, and never auto-submits. A fresh session rather than
    the exact tab that was just open: Playwright's sync API ties a
    page/browser to the thread that created it, so handing the literal
    object to a background thread isn't supported -- re-navigating is the
    safe way to show a live, interactive window on its own thread."""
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


def _finish(session: Session, settings: Settings, job: Job, new_state: JobState, reason: str) -> bool:
    """Final transition after the (slow) browser work. The job may have been
    marked applied by hand from the dashboard meanwhile -- prefill-all runs in
    a background thread -- so re-read it and never overwrite APPLIED."""
    session.refresh(job)
    if job.state == JobState.APPLIED:
        logger.info("Job %s was marked applied during automation; leaving it APPLIED (skipped: %s)", job.id, reason)
        return False
    _transition(session, job, new_state, reason, settings)
    return True


def prefill_job(session: Session, settings: Settings, job: Job, headless: bool = True) -> Job:
    if expire_if_dead(session, settings, job):
        return job

    application = _latest_application(session, job.id)
    if application is None:
        _transition(session, job, JobState.NEEDS_HUMAN, "no tailored application to prefill", settings)
        return job

    form_filler = FORM_FILLERS.get(job.ats_type)
    if form_filler is None:
        _transition(session, job, JobState.NEEDS_HUMAN, f"no form filler for ATS type {job.ats_type}", settings)
        return job

    master_resume = load_master_resume()
    llm = get_llm_client(settings)
    standard_answers = _load_standard_answers(session)

    screenshots_dir = settings.output_dir / str(job.id) / "screenshots"
    screenshots_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless, env=launch_env())
        page = browser.new_page(user_agent=USER_AGENT)
        try:
            # "networkidle" is unreliable here -- some boards keep a
            # persistent background connection (chat widget, analytics
            # beacon) open indefinitely, so networkidle never fires even
            # though the page and form are fully usable within a second.
            # Confirmed live against a real board: load fires in <1s while
            # networkidle still hadn't fired 10s later.
            page.goto(job.url, wait_until="load", timeout=30000)

            blocking_reason = detect_blocking_obstacle(page)
            if blocking_reason:
                page.screenshot(path=str(screenshots_dir / "blocked.png"), full_page=True)
                application.screenshots_dir = str(screenshots_dir)
                session.add(application)
                session.commit()
                if _finish(session, settings, job, JobState.NEEDS_HUMAN, blocking_reason) and not headless:
                    _hold_open_for_job(settings, job, form_filler, master_resume, application, [])
                return job

            result = form_filler.prefill(
                page,
                job,
                master_resume,
                application.resume_pdf_path,
                application.cover_letter_pdf_path,
                llm,
                standard_answers,
            )

            page.screenshot(path=str(screenshots_dir / "prefilled.png"), full_page=True)

            application.screening_answers_json = json.dumps(
                [asdict(q) for q in result.screening_questions]
            )
            application.screenshots_dir = str(screenshots_dir)
            session.add(application)
            session.commit()

            _finish(session, settings, job, JobState.PENDING_APPROVAL, "prefilled, awaiting approval")
            return job
        except Exception as exc:  # noqa: BLE001 -- any unexpected automation failure is "unexpected"
            logger.error("Prefill failed for job %s: %s", job.id, exc)
            try:
                page.screenshot(path=str(screenshots_dir / "error.png"), full_page=True)
            except Exception:
                logger.debug("Could not capture error screenshot for job %s", job.id)
            reason = f"unexpected error during prefill: {exc}"
            if _finish(session, settings, job, JobState.NEEDS_HUMAN, reason) and not headless:
                _hold_open_for_job(settings, job, form_filler, master_resume, application, [])
            return job
        finally:
            browser.close()


def prefill_tailored_jobs(session: Session, settings: Settings, headless: bool = True) -> list[Job]:
    jobs = session.exec(select(Job).where(Job.state == JobState.TAILORED)).all()
    return [prefill_job(session, settings, job, headless=headless) for job in jobs]


def _unanswered_required_questions(application: Application) -> list[dict]:
    if not application.screening_answers_json:
        return []
    questions = json.loads(application.screening_answers_json)
    return [q for q in questions if q.get("requires_human") and not q.get("answer")]


def submit_job(session: Session, settings: Settings, job: Job) -> Job:
    if job.state != JobState.APPROVED:
        _transition(session, job, JobState.NEEDS_HUMAN, f"cannot submit job in state {job.state}", settings)
        return job

    if expire_if_dead(session, settings, job):
        return job

    application = _latest_application(session, job.id)
    if application is None:
        _transition(session, job, JobState.NEEDS_HUMAN, "no application to submit", settings)
        return job

    form_filler = FORM_FILLERS.get(job.ats_type)
    if form_filler is None:
        _transition(session, job, JobState.NEEDS_HUMAN, f"no form filler for ATS type {job.ats_type}", settings)
        return job

    master_resume = load_master_resume()
    screening_questions = [
        ScreeningQuestion(**q) for q in json.loads(application.screening_answers_json or "[]")
    ]

    outstanding = _unanswered_required_questions(application)
    if outstanding:
        reason = "unanswered required question(s): " + "; ".join(
            q.get("question_text", q.get("field_id", "")) for q in outstanding
        )
        _transition(session, job, JobState.NEEDS_HUMAN, reason, settings)
        # Open a fresh headed session filled with everything already
        # known and highlight what's left, instead of leaving the human
        # with nothing but the dashboard's text summary of what's
        # missing -- this is the real case that motivated holding forms
        # open: Approve already runs this inline and used to just vanish
        # the window the moment it found something unanswered.
        _hold_open_for_job(settings, job, form_filler, master_resume, application, screening_questions)
        return job

    screenshots_dir = settings.output_dir / str(job.id) / "screenshots"
    screenshots_dir.mkdir(parents=True, exist_ok=True)

    # Submit must always run headed per the hard rule: the final click
    # happens in a visible browser, never silently in the background.
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False, env=launch_env())
        page = browser.new_page(user_agent=USER_AGENT)
        try:
            page.goto(job.url, wait_until="load", timeout=30000)

            blocking_reason = detect_blocking_obstacle(page)
            if blocking_reason:
                page.screenshot(path=str(screenshots_dir / "submit_blocked.png"), full_page=True)
                if _finish(session, settings, job, JobState.NEEDS_HUMAN, blocking_reason):
                    _hold_open_for_job(settings, job, form_filler, master_resume, application, screening_questions)
                return job

            form_filler.refill_from_saved(
                page,
                job,
                master_resume,
                application.resume_pdf_path,
                application.cover_letter_pdf_path,
                screening_questions,
            )
            page.screenshot(path=str(screenshots_dir / "pre_submit.png"), full_page=True)

            form_filler.submit(page, job)
            page.wait_for_load_state("load", timeout=30000)

            confirmation_path = screenshots_dir / "confirmation.png"
            page.screenshot(path=str(confirmation_path), full_page=True)

            application.submitted_at = datetime.now(UTC)
            application.confirmation_screenshot_path = str(confirmation_path)
            session.add(application)
            session.commit()

            _finish(session, settings, job, JobState.APPLIED, "submitted")
            return job
        except Exception as exc:  # noqa: BLE001
            logger.error("Submit failed for job %s: %s", job.id, exc)
            try:
                page.screenshot(path=str(screenshots_dir / "submit_error.png"), full_page=True)
            except Exception:
                logger.debug("Could not capture error screenshot for job %s", job.id)
            _finish(session, settings, job, JobState.FAILED, f"submit error: {exc}")
            return job
        finally:
            browser.close()


def submit_approved_jobs(session: Session, settings: Settings) -> list[Job]:
    jobs = session.exec(select(Job).where(Job.state == JobState.APPROVED)).all()
    return [submit_job(session, settings, job) for job in jobs]
