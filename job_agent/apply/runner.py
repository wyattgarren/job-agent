from __future__ import annotations

import json
import logging
from dataclasses import asdict

from playwright.sync_api import sync_playwright
from sqlmodel import Session, select

from job_agent.apply.base import FormFiller
from job_agent.apply.detection import detect_blocking_obstacle
from job_agent.apply.greenhouse_form import GreenhouseFormFiller
from job_agent.config import Settings
from job_agent.llm import get_llm_client
from job_agent.models import ATSType, Application, Job, JobState, StateTransition
from job_agent.resume import load_master_resume

logger = logging.getLogger(__name__)

USER_AGENT = "job-agent/0.1 (personal job search tool; contact: wyattgarren@proton.me)"

FORM_FILLERS: dict[ATSType, FormFiller] = {
    ATSType.GREENHOUSE: GreenhouseFormFiller(),
}


def _transition(session: Session, job: Job, new_state: JobState, reason: str) -> None:
    old_state = job.state
    job.state = new_state
    session.add(job)
    session.add(
        StateTransition(job_id=job.id, from_state=old_state, to_state=new_state, reason=reason)
    )
    session.commit()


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

    screenshots_dir = settings.output_dir / str(job.id) / "screenshots"
    screenshots_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        page = browser.new_page(user_agent=USER_AGENT)
        try:
            page.goto(job.url, wait_until="networkidle", timeout=30000)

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
