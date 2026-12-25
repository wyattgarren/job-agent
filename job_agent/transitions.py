from __future__ import annotations

from datetime import datetime

from sqlmodel import Session, select

from job_agent.config import Settings
from job_agent.models import Job, JobState, StateTransition, utcnow
from job_agent.notify.ntfy import send_notification

# Starts the reason on every "Bring back" (see bring_back.py). The rule
# that had dropped the job follows it.
BROUGHT_BACK_PREFIX = "brought back: "


def brought_back_reason(rule: str) -> str:
    return f"{BROUGHT_BACK_PREFIX}{rule}"


def was_brought_back(session: Session, job_id: int) -> bool:
    """True if Wyatt ever brought this job back, so the age limit and the
    company limit leave it alone."""
    return (
        session.exec(
            select(StateTransition.id).where(
                StateTransition.job_id == job_id,
                StateTransition.reason.startswith(BROUGHT_BACK_PREFIX),
            )
        ).first()
        is not None
    )


def transition(
    session: Session,
    job: Job,
    new_state: JobState,
    reason: str,
    settings: Settings | None = None,
    at: datetime | None = None,
) -> None:
    """`at` backdates the transition (an application made days ago); the
    default is now."""
    old_state = job.state
    job.state = new_state
    session.add(job)
    session.add(
        StateTransition(
            job_id=job.id,
            from_state=old_state,
            to_state=new_state,
            reason=reason,
            timestamp=at or utcnow(),
        )
    )
    session.commit()

    if new_state == JobState.NEEDS_HUMAN and settings is not None:
        send_notification(settings, f"NEEDS_HUMAN: {job.company} -- {job.title}. {reason}")
