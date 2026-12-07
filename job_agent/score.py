from __future__ import annotations

import logging

from sqlmodel import Session, select

from job_agent.config import Settings
from job_agent.llm import get_llm_client
from job_agent.llm.base import LLMError
from job_agent.llm.prompts import SCORE_RESPONSE_SCHEMA, SCORE_SYSTEM_PROMPT, build_score_prompt
from job_agent.models import Job, JobState, StateTransition
from job_agent.resume import load_master_resume, summarize_master_resume

logger = logging.getLogger(__name__)


def _transition(session: Session, job: Job, new_state: JobState, reason: str) -> None:
    old_state = job.state
    job.state = new_state
    session.add(job)
    session.add(
        StateTransition(job_id=job.id, from_state=old_state, to_state=new_state, reason=reason)
    )
    session.commit()


def score_job(session: Session, settings: Settings, job: Job, resume_summary: str) -> Job:
    llm = get_llm_client(settings)
    prompt = build_score_prompt(resume_summary, job.title, job.company, job.description_raw)

    try:
        response = llm.complete(
            prompt, system=SCORE_SYSTEM_PROMPT, response_schema=SCORE_RESPONSE_SCHEMA
        )
    except LLMError as exc:
        logger.error("Scoring failed for job %s: %s", job.id, exc)
        _transition(session, job, JobState.FAILED, f"LLM scoring error: {exc}")
        return job

    parsed = response.parsed
    if not parsed or "score" not in parsed or "reason" not in parsed:
        logger.error("Scoring for job %s returned no structured output: %r", job.id, response.text)
        _transition(session, job, JobState.FAILED, "LLM did not return structured score output")
        return job

    job.score = int(parsed["score"])
    job.score_reason = parsed["reason"]

    if job.score < settings.score_threshold:
        reason = f"score {job.score} below threshold {settings.score_threshold}"
        _transition(session, job, JobState.REJECTED, reason)
    else:
        _transition(session, job, JobState.SCORED, f"score {job.score}")

    return job


def score_pending_jobs(session: Session, settings: Settings) -> list[Job]:
    jobs = session.exec(select(Job).where(Job.state == JobState.DISCOVERED)).all()
    resume_summary = summarize_master_resume(load_master_resume())
    return [score_job(session, settings, job, resume_summary) for job in jobs]
