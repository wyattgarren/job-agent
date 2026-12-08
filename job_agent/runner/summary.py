from __future__ import annotations

from sqlmodel import Session, select

from job_agent.discover.pipeline import get_safety_brake_events
from job_agent.models import Job, JobState


def compute_counts(session: Session) -> dict:
    def count(state: JobState) -> int:
        return len(session.exec(select(Job).where(Job.state == state)).all())

    return {
        "total": len(session.exec(select(Job)).all()),
        "pending_approval": count(JobState.PENDING_APPROVAL),
        "needs_human": count(JobState.NEEDS_HUMAN),
        "failed": count(JobState.FAILED),
        "applied": count(JobState.APPLIED),
        "expired": count(JobState.EXPIRED),
    }


def build_summary(session: Session) -> tuple[str, dict]:
    counts = compute_counts(session)
    text = (
        f"{counts['pending_approval']} ready for approval, "
        f"{counts['needs_human']} need you, "
        f"{counts['failed']} failed, "
        f"{counts['expired']} expired."
    )
    brake_events = get_safety_brake_events()
    if brake_events:
        text += " " + " ".join(brake_events)
    return text, counts
