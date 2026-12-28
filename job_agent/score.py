from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta

from sqlmodel import Session, select

from job_agent.config import Settings
from job_agent.llm import get_llm_client
from job_agent.llm.base import LLMError
from job_agent.llm.prompts import (
    AI_SCORE_SYSTEM_PROMPT,
    FIELD_SCORE_SYSTEM_PROMPT,
    OT_SCORE_SYSTEM_PROMPT,
    SALES_SCORE_RESPONSE_SCHEMA,
    SALES_SCORE_SYSTEM_PROMPT,
    SCORE_RESPONSE_SCHEMA,
    SCORE_SYSTEM_PROMPT,
    build_ai_score_prompt,
    build_field_score_prompt,
    build_ot_score_prompt,
    build_sales_score_prompt,
    build_score_prompt,
    is_field_network_title,
)
from job_agent.models import FitTier, Job, JobState, JobTrack, ScoreDetail, StateTransition
from job_agent.resume import load_master_resume, summarize_master_resume
from job_agent.score_rules import (
    check_hard_blockers,
    classify_tier,
    enforce_company_caps,
    is_one_year_sales_stretch,
)

logger = logging.getLogger(__name__)

# Known placeholder/non-answer values -- a real reason/gap_note from the
# model is never literally one of these. Observed live: a scoring call
# that returned "test" for both reason and gap_note with no grounding in
# the posting's actual text at all.
_PLACEHOLDER_VALUES = {"test", "n/a", "na", "todo", "tbd", "placeholder", "...", "lorem ipsum"}
# Consecutive degenerate runs (each already including its own one retry)
# before giving up and moving the job to FAILED instead of leaving it
# DISCOVERED forever.
_DEGENERATE_RUN_LIMIT = 3
# A job whose scoring call broke stays FAILED but is tried again on later
# runs. A claude CLI error or usage limit costs nothing, so it gets ten
# tries (five days of the twice-daily schedule). An answer we couldn't
# read did cost a call, so it gets three.
_LLM_ERROR_REASON = "LLM scoring error"
_NO_OUTPUT_REASON = "LLM did not return structured score output"
_RETRY_LIMITS = {_LLM_ERROR_REASON: 10, _NO_OUTPUT_REASON: 3}
# Older failures are left alone: the posting has probably closed.
_RETRY_WINDOW = timedelta(days=7)


def _is_placeholder(text: str | None) -> bool:
    return (text or "").strip().lower() in _PLACEHOLDER_VALUES


def _looks_degenerate(parsed: dict) -> bool:
    reason = parsed.get("reason") or ""
    if not reason.strip() or _is_placeholder(reason):
        return True
    # gap_note == "" is a legitimate, schema-documented "no gap" answer --
    # only a non-empty placeholder value counts against it.
    gap_note = parsed.get("gap_note")
    return bool(gap_note) and _is_placeholder(gap_note)


def _transition(session: Session, job: Job, new_state: JobState, reason: str) -> None:
    old_state = job.state
    job.state = new_state
    session.add(job)
    session.add(
        StateTransition(job_id=job.id, from_state=old_state, to_state=new_state, reason=reason)
    )
    session.commit()


def _save_score_detail(session: Session, job: Job, parsed: dict) -> None:
    """Keep the whole structured scoring output (required certs, missing
    skills, years, gap note) so the skill-gaps report can reuse it for
    free -- a rescore replaces the old row."""
    detail = session.exec(select(ScoreDetail).where(ScoreDetail.job_id == job.id)).first()
    if detail is None:
        detail = ScoreDetail(job_id=job.id)
    detail.details_json = json.dumps(parsed)
    session.add(detail)


def score_job(
    session: Session, settings: Settings, job: Job, resume_summary: str, master_resume: dict
) -> Job:
    llm = get_llm_client(settings)
    # One scoring call either way -- the sales, AI and controls/networks tracks
    # only swap in their own rubric (and, for sales, two extra output fields).
    if job.track == JobTrack.SALES:
        system, schema = SALES_SCORE_SYSTEM_PROMPT, SALES_SCORE_RESPONSE_SCHEMA
        prompt = build_sales_score_prompt(
            resume_summary, job.title, job.company, job.description_raw
        )
    elif job.track == JobTrack.AI:
        system, schema = AI_SCORE_SYSTEM_PROMPT, SCORE_RESPONSE_SCHEMA
        prompt = build_ai_score_prompt(resume_summary, job.title, job.company, job.description_raw)
    elif job.track == JobTrack.OT and is_field_network_title(job.title):
        system, schema = FIELD_SCORE_SYSTEM_PROMPT, SCORE_RESPONSE_SCHEMA
        prompt = build_field_score_prompt(resume_summary, job.title, job.company, job.description_raw)
    elif job.track == JobTrack.OT:
        system, schema = OT_SCORE_SYSTEM_PROMPT, SCORE_RESPONSE_SCHEMA
        prompt = build_ot_score_prompt(resume_summary, job.title, job.company, job.description_raw)
    else:
        system, schema = SCORE_SYSTEM_PROMPT, SCORE_RESPONSE_SCHEMA
        prompt = build_score_prompt(
            resume_summary,
            job.title,
            job.company,
            job.description_raw,
            job.low_grade,
            job.high_grade,
            job.pay_plan,
        )

    try:
        response = llm.complete(
            prompt, system=system, response_schema=schema
        )
    except LLMError as exc:
        logger.error("Scoring failed for job %s: %s", job.id, exc)
        _transition(session, job, JobState.FAILED, f"{_LLM_ERROR_REASON}: {exc}")
        return job

    parsed = response.parsed
    if not parsed or "score" not in parsed or "reason" not in parsed:
        logger.error("Scoring for job %s returned no structured output: %r", job.id, response.text)
        _transition(session, job, JobState.FAILED, _NO_OUTPUT_REASON)
        return job

    if _looks_degenerate(parsed):
        logger.warning(
            "Scoring for job %s returned a degenerate reason/gap_note (%r/%r) -- retrying once",
            job.id, parsed.get("reason"), parsed.get("gap_note"),
        )
        try:
            response = llm.complete(
                prompt, system=system, response_schema=schema
            )
            parsed = response.parsed
        except LLMError as exc:
            logger.error("Retry also failed for job %s: %s", job.id, exc)
            parsed = None

        if not parsed or "score" not in parsed or "reason" not in parsed or _looks_degenerate(parsed):
            job.degenerate_score_count += 1
            session.add(job)
            if job.degenerate_score_count >= _DEGENERATE_RUN_LIMIT:
                logger.error(
                    "Scoring for job %s degenerate for the %d. consecutive run -- moving to FAILED",
                    job.id, job.degenerate_score_count,
                )
                _transition(session, job, JobState.FAILED, "degenerate LLM output")
            else:
                logger.error(
                    "Scoring for job %s still degenerate after retry (%d/%d consecutive runs) -- "
                    "leaving DISCOVERED for the next cycle",
                    job.id, job.degenerate_score_count, _DEGENERATE_RUN_LIMIT,
                )
                session.commit()
            return job

    job.degenerate_score_count = 0
    _save_score_detail(session, job, parsed)
    job.score = int(parsed["score"])
    job.score_reason = parsed["reason"]
    if job.track == JobTrack.SALES:
        job.pay_structure = parsed.get("pay_structure") or "unknown"
        # No base pay is allowed (Wyatt wants high-upside roles) but
        # worth a second look, so it joins the CHECK POSTING badge.
        if job.pay_structure == "commission_only":
            flags = job.ghost_flag_list
            if "commission only, no base pay" not in flags:
                job.ghost_flags = json.dumps([*flags, "commission only, no base pay"])

    blocked_reason = check_hard_blockers(parsed, settings, master_resume)
    if blocked_reason:
        job.score_reason = f"Blocked: {blocked_reason}"
        session.add(job)
        _transition(session, job, JobState.REJECTED, f"blocked: {blocked_reason}")
        return job

    tier = classify_tier(job.score, settings)
    gap_note = parsed.get("gap_note") or ""
    rule_note = ""
    if tier is None and is_one_year_sales_stretch(job, parsed, settings):
        tier = FitTier.STRETCH
        rule_note = ", kept: only gap is 1 year of sales experience"
        gap_note = gap_note or "Asks for 1 year of sales experience, which your resume doesn't show."
    if tier is None:
        reason = f"score {job.score} below stretch threshold {settings.stretch_threshold}"
        job.score_reason = f"Rejected: {reason}"
        session.add(job)
        _transition(session, job, JobState.REJECTED, reason)
        return job

    job.fit_tier = tier
    job.fit_gap_note = gap_note if tier == FitTier.STRETCH else None
    session.add(job)
    _transition(session, job, JobState.SCORED, f"score {job.score} ({tier.value}{rule_note})")
    return job


def _jobs_to_retry(session: Session) -> list[Job]:
    """FAILED jobs that never got a score because the call itself broke.
    Before this, one bad call lost the job for good: its URL is already
    stored, so discovery never brings it back."""
    failed = session.exec(
        select(Job).where(Job.state == JobState.FAILED, Job.score.is_(None))
    ).all()
    retry = []
    for job in failed:
        failures = session.exec(
            select(StateTransition)
            .where(StateTransition.job_id == job.id, StateTransition.to_state == JobState.FAILED)
            .order_by(StateTransition.id)
        ).all()
        if not failures:
            continue
        failed_at = failures[-1].timestamp
        if failed_at.tzinfo is None:  # SQLite hands back naive UTC
            failed_at = failed_at.replace(tzinfo=UTC)
        if datetime.now(UTC) - failed_at > _RETRY_WINDOW:
            continue
        for reason, limit in _RETRY_LIMITS.items():
            tries = sum(1 for f in failures if (f.reason or "").startswith(reason))
            if (failures[-1].reason or "").startswith(reason) and tries < limit:
                retry.append(job)
    return retry


def score_pending_jobs(session: Session, settings: Settings) -> list[Job]:
    jobs = list(session.exec(select(Job).where(Job.state == JobState.DISCOVERED)).all())
    jobs += _jobs_to_retry(session)
    master_resume = load_master_resume()
    resume_summary = summarize_master_resume(master_resume)
    scored = [score_job(session, settings, job, resume_summary, master_resume) for job in jobs]
    enforce_company_caps(session, settings)
    return scored
