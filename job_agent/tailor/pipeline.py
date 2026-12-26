from __future__ import annotations

import json
import logging

from sqlmodel import Session, select

from job_agent.config import Settings
from job_agent.discover.liveness import expire_if_dead
from job_agent.llm import get_llm_client
from job_agent.models import ApplyMode, ATSType, Application, Job, JobState
from job_agent.resume import (
    UNCATEGORIZED_SKILLS,
    featured_experience,
    has_uncategorized_skills,
    load_master_resume,
)
from job_agent.tailor.render_pdf import (
    ResumeRender,
    render_cover_letter_pdf,
    render_resume_pdf_one_page,
)
from job_agent.tailor.tailor import (
    ensure_featured_experience,
    leads_with_projects,
    tailor_with_retry,
    track_emphasis,
)
from job_agent.transitions import transition as _transition

logger = logging.getLogger(__name__)

# Every job is applied to by hand now, so a manual-apply source no longer
# routes anywhere special. Where a site needs an account, the tailored
# job's history notes it so it's visible before opening the posting.
_APPLY_NOTES = {
    ATSType.WORKDAY: "Workday requires an account",
    ATSType.USAJOBS: "USAJobs requires a login to apply",
    ATSType.ICIMS: "iCIMS requires a candidate account",
    ATSType.SUCCESSFACTORS: "SuccessFactors requires a candidate account",
    ATSType.ONEUSG: "OneUSG requires an applicant account",
}


def _apply_note(job: Job) -> str:
    note = job.manual_apply_reason if job.apply_mode == ApplyMode.MANUAL else None
    note = note or _APPLY_NOTES.get(job.ats_type)
    return f"; {note}" if note else ""


def _fit_note(resume: ResumeRender) -> str:
    """Short note for the job's history when the one-page fit trimmed
    content, so it's visible on the job page."""
    if resume.trimmed:
        return f"; trimmed {len(resume.trimmed)} item(s) to fit one page"
    return ""


def tailor_job(session: Session, settings: Settings, job: Job, master_resume: dict | None = None) -> Job:
    if expire_if_dead(session, settings, job):
        return job

    master_resume = master_resume if master_resume is not None else load_master_resume()
    if has_uncategorized_skills(master_resume):
        # The validator would flag this every time, so don't spend LLM calls on it.
        _transition(session, job, JobState.NEEDS_HUMAN, UNCATEGORIZED_SKILLS, settings)
        return job

    llm = get_llm_client(settings)

    emphasis = track_emphasis(job.track, master_resume)
    result = tailor_with_retry(
        llm, master_resume, job.title, job.company, job.description_raw, emphasis=emphasis
    )

    application = Application(job_id=job.id)

    if result.content is None:
        application.validator_passed = False
        application.validator_report = json.dumps({"error": "LLM failed or returned no output"})
        session.add(application)
        session.commit()
        _transition(session, job, JobState.NEEDS_HUMAN, "tailoring produced no usable output", settings)
        return job

    application.tailored_content_json = json.dumps(result.content)
    application.validator_passed = result.report.passed if result.report else False
    application.validator_report = json.dumps(result.report.to_dict()) if result.report else None

    if not application.validator_passed:
        session.add(application)
        session.commit()
        flagged = sorted({f.token for f in result.report.flags}) if result.report else []
        reason = "tailored content failed no-fabrication validation twice"
        if flagged:
            shown = ", ".join(repr(t) for t in flagged[:5])
            reason += f" (flagged: {shown}{', ...' if len(flagged) > 5 else ''})"
        _transition(session, job, JobState.NEEDS_HUMAN, reason, settings)
        return job

    output_dir = settings.output_dir / str(job.id)
    resume = render_resume_pdf_one_page(
        ensure_featured_experience(result.content, master_resume, job.track),
        master_resume,
        output_dir / "resume.pdf",
        projects_first=leads_with_projects(job.track),
        featured=featured_experience(master_resume, job.track.value),
    )
    # Save what's actually on the PDF (after any one-page trimming).
    application.tailored_content_json = json.dumps(resume.content)
    application.resume_pdf_path = str(resume.path)

    if not resume.fits_one_page:
        # The deterministic trim above has already cut everything it can
        # (education/certs/contact are never trimmed) -- a second LLM
        # attempt has no lever left to pull, so this goes straight to a
        # human instead of spending another retry on an unfixable case.
        session.add(application)
        session.commit()
        _transition(
            session, job, JobState.NEEDS_HUMAN,
            f"resume is {resume.pages} pages even after trimming everything allowed; needs a manual trim",
            settings,
        )
        return job

    cover_letter_path = render_cover_letter_pdf(
        result.content, master_resume, job.title, job.company, output_dir / "cover_letter.pdf"
    )
    application.cover_letter_pdf_path = str(cover_letter_path)

    session.add(application)
    session.commit()

    _transition(
        session, job, JobState.TAILORED,
        f"tailored in {result.attempts} attempt(s){_fit_note(resume)}{_apply_note(job)}", settings,
    )
    return job


def tailor_scored_jobs(session: Session, settings: Settings) -> list[Job]:
    jobs = session.exec(select(Job).where(Job.state == JobState.SCORED)).all()
    master_resume = load_master_resume()
    return [tailor_job(session, settings, job, master_resume) for job in jobs]
