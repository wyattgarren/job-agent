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
from job_agent.apply.lever_form import LeverFormFiller
from job_agent.config import Settings
from job_agent.llm import get_llm_client
from job_agent.models import Application, ATSType, Job, JobState, StandardAnswer, StateTransition
from job_agent.resume import load_master_resume

logger = logging.getLogger(__name__)

USER_AGENT = "job-agent/0.1 (personal job search tool; contact: wyattgarren@proton.me)"

FORM_FILLERS: dict[ATSType, FormFiller] = {
    ATSType.GREENHOUSE: GreenhouseFormFiller(),
    ATSType.LEVER: LeverFormFiller(),
}


def _transition(session: Session, job: Job, new_state: JobState, reason: str) -> None:
    old_state = job.state
    job.state = new_state
    session.add(job)
    session.add(
        StateTransition(job_id=job.id, from_state=old_state, to_state=new_state, reason=reason)
    )
    session.commit()


def _load_standard_answers(session: Session) -> dict[str, str]:
    rows = session.exec(select(StandardAnswer)).all()
    return {row.category: row.value for row in rows if row.value}


def _latest_application(session: Session, job_id: int) -> Application | None:
    apps = session.exec(
        select(Application).where(Application.job_id == job_id).order_by(Application.created_at.desc())
    ).all()
    return apps[0] if apps else None


def prefill_job(session: Session, settings: Settings, job: Job, headless: bool = True) -> Job:
    application = _latest_application(session, job.id)
    if application is None:
        _transition(session, job, JobState.NEEDS_HUMAN, "no tailored application to prefill")
        return job

    form_filler = FORM_FILLERS.get(job.ats_type)
    if form_filler is None:
        _transition(session, job, JobState.NEEDS_HUMAN, f"no form filler for ATS type {job.ats_type}")
        return job

    master_resume = load_master_resume()
    llm = get_llm_client(settings)
    standard_answers = _load_standard_answers(session)

    screenshots_dir = settings.output_dir / str(job.id) / "screenshots"
    screenshots_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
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
                _transition(session, job, JobState.NEEDS_HUMAN, blocking_reason)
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

            _transition(session, job, JobState.PENDING_APPROVAL, "prefilled, awaiting approval")
            return job
        except Exception as exc:  # noqa: BLE001 -- any unexpected automation failure is "unexpected"
            logger.error("Prefill failed for job %s: %s", job.id, exc)
            try:
                page.screenshot(path=str(screenshots_dir / "error.png"), full_page=True)
            except Exception:
                logger.debug("Could not capture error screenshot for job %s", job.id)
            _transition(session, job, JobState.NEEDS_HUMAN, f"unexpected error during prefill: {exc}")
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
        _transition(session, job, JobState.NEEDS_HUMAN, f"cannot submit job in state {job.state}")
        return job

    application = _latest_application(session, job.id)
    if application is None:
        _transition(session, job, JobState.NEEDS_HUMAN, "no application to submit")
        return job

    outstanding = _unanswered_required_questions(application)
    if outstanding:
        reason = "unanswered required question(s): " + "; ".join(
            q.get("question_text", q.get("field_id", "")) for q in outstanding
        )
        _transition(session, job, JobState.NEEDS_HUMAN, reason)
        return job

    form_filler = FORM_FILLERS.get(job.ats_type)
    if form_filler is None:
        _transition(session, job, JobState.NEEDS_HUMAN, f"no form filler for ATS type {job.ats_type}")
        return job

    master_resume = load_master_resume()
    screening_questions = [
        ScreeningQuestion(**q) for q in json.loads(application.screening_answers_json or "[]")
    ]

    screenshots_dir = settings.output_dir / str(job.id) / "screenshots"
    screenshots_dir.mkdir(parents=True, exist_ok=True)

    # Submit must always run headed per the hard rule: the final click
    # happens in a visible browser, never silently in the background.
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        page = browser.new_page(user_agent=USER_AGENT)
        try:
            page.goto(job.url, wait_until="load", timeout=30000)

            blocking_reason = detect_blocking_obstacle(page)
            if blocking_reason:
                page.screenshot(path=str(screenshots_dir / "submit_blocked.png"), full_page=True)
                _transition(session, job, JobState.NEEDS_HUMAN, blocking_reason)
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

            _transition(session, job, JobState.APPLIED, "submitted")
            return job
        except Exception as exc:  # noqa: BLE001
            logger.error("Submit failed for job %s: %s", job.id, exc)
            try:
                page.screenshot(path=str(screenshots_dir / "submit_error.png"), full_page=True)
            except Exception:
                logger.debug("Could not capture error screenshot for job %s", job.id)
            _transition(session, job, JobState.FAILED, f"submit error: {exc}")
            return job
        finally:
            browser.close()


def submit_approved_jobs(session: Session, settings: Settings) -> list[Job]:
    jobs = session.exec(select(Job).where(Job.state == JobState.APPROVED)).all()
    return [submit_job(session, settings, job) for job in jobs]
