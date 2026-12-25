"""Bringing back a job that scoring screened out, and what those choices say
about the rules. No LLM calls here: a job that was already scored keeps
its score and goes straight on to tailoring in the next run. (Postings the
filters dropped before scoring are handled in discover/near_miss.py.)

The reason text on the state transition is the record, like everywhere
else in job-agent, so no extra columns are needed.
"""

from __future__ import annotations

import json
from collections import Counter

from sqlmodel import Session, func, select

from job_agent.config import Settings
from job_agent.models import FitTier, Job, JobState, NearMiss, ScoreDetail, StateTransition
from job_agent.score_rules import classify_tier
from job_agent.transitions import BROUGHT_BACK_PREFIX, brought_back_reason, transition

LOW_SCORE = "low score"
REQUIREMENT = "requirement"
COMPANY_LIMIT = "company limit"


def screen_out_rule(reason: str | None) -> str | None:
    """Which scoring rule wrote this rejection, or None if Wyatt rejected
    the job by hand."""
    reason = reason or ""
    if reason.startswith("blocked: "):
        return REQUIREMENT
    if reason.startswith("score "):
        return LOW_SCORE
    if reason.startswith("company application cap"):
        return COMPANY_LIMIT
    return None


def _latest_transition(session: Session, job_id: int, to_state: JobState | None = None):
    query = select(StateTransition).where(StateTransition.job_id == job_id)
    if to_state is not None:
        query = query.where(StateTransition.to_state == to_state)
    return session.exec(query.order_by(StateTransition.id.desc())).first()


def model_reason(session: Session, job_id: int) -> str:
    """The scoring model's own sentence. Rejecting a job replaces
    job.score_reason with the rule, so read it from the saved output."""
    detail = session.exec(select(ScoreDetail).where(ScoreDetail.job_id == job_id)).first()
    if detail is None:
        return ""
    try:
        return str(json.loads(detail.details_json).get("reason") or "")
    except (ValueError, AttributeError):
        return ""


def bring_back_job(session: Session, settings: Settings, job: Job) -> bool:
    """REJECTED by scoring -> SCORED, ready for the next run to tailor.
    False if the job isn't one scoring screened out."""
    if job.state != JobState.REJECTED:
        return False
    rejection = _latest_transition(session, job.id, JobState.REJECTED)
    rule = screen_out_rule(rejection.reason if rejection else None)
    if rule is None:
        return False
    tier = classify_tier(job.score, settings) if job.score is not None else None
    job.fit_tier = tier or FitTier.STRETCH
    job.score_reason = model_reason(session, job.id) or job.score_reason
    transition(session, job, JobState.SCORED, brought_back_reason(rule), settings)
    return True


def brought_back_counts(session: Session) -> list[tuple[str, int]]:
    """[(rule, times brought back)], most first: the rules to loosen."""
    rows = session.exec(
        select(StateTransition.reason, func.count())
        .where(StateTransition.reason.startswith(BROUGHT_BACK_PREFIX))
        .group_by(StateTransition.reason)
    ).all()
    counts = Counter({reason.removeprefix(BROUGHT_BACK_PREFIX): n for reason, n in rows})
    # Near misses still waiting for the next run have no transition yet.
    waiting = session.exec(
        select(NearMiss.rule).where(NearMiss.requested_at.is_not(None), NearMiss.job_id.is_(None))
    ).all()
    counts.update(waiting)
    return counts.most_common()
