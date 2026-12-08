from __future__ import annotations

import json

from sqlmodel import Session, select

from job_agent.config import Settings
from job_agent.models import Application, Job, JobState, StateTransition
from job_agent.notify.ntfy import send_notification


def _remaining_question_count(session: Session, job_id: int) -> int:
    application = session.exec(
        select(Application).where(Application.job_id == job_id).order_by(Application.created_at.desc())
    ).first()
    if not application or not application.screening_answers_json:
        return 0
    questions = json.loads(application.screening_answers_json)
    return sum(1 for q in questions if q.get("requires_human") and not q.get("answer"))


def transition(
    session: Session, job: Job, new_state: JobState, reason: str, settings: Settings | None = None
) -> None:
    old_state = job.state
    job.state = new_state
    session.add(job)
    session.add(
        StateTransition(job_id=job.id, from_state=old_state, to_state=new_state, reason=reason)
    )
    session.commit()

    if new_state == JobState.NEEDS_HUMAN and settings is not None:
        remaining = _remaining_question_count(session, job.id)
        send_notification(
            settings,
            f"NEEDS_HUMAN: {job.company} -- {job.title} "
            f"({remaining} question{'s' if remaining != 1 else ''} left). {reason}",
        )
