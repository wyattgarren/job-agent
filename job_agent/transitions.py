from __future__ import annotations

from datetime import datetime

from sqlmodel import Session

from job_agent.config import Settings
from job_agent.models import Job, JobState, StateTransition, utcnow
from job_agent.notify.ntfy import send_notification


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
