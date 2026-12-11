from __future__ import annotations

from sqlmodel import Session, select

from job_agent.discover.pipeline import (
    get_failed_sources,
    get_safety_brake_events,
    get_stale_boards,
)
from job_agent.models import Job, JobState, JobTrack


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
        "tailored": count(JobState.TAILORED),
        "tailored_sales": len(
            session.exec(
                select(Job).where(Job.state == JobState.TAILORED, Job.track == JobTrack.SALES)
            ).all()
        ),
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
    stale_boards = get_stale_boards()
    if stale_boards:
        text += " " + " ".join(stale_boards)
    return text, counts


def build_scheduled_run_summary(session: Session) -> str:
    # "new jobs ready" is the same `tailored` count the dashboard's
    # "Ready to prefill" section shows -- a scheduled run never prefills,
    # so this is deliberately the current TAILORED backlog, not a
    # this-run-only delta, matching how "need you"/"expired" are also
    # snapshot totals rather than deltas.
    counts = compute_counts(session)
    failed = get_failed_sources()
    sales_note = f" ({counts['tailored_sales']} sales)" if counts["tailored_sales"] else ""
    text = (
        f"{counts['tailored']} new jobs ready{sales_note}, "
        f"{counts['needs_human']} need you, "
        f"{counts['expired']} expired, "
        f"{len(failed)} sources failed."
    )
    stale = get_stale_boards()
    if stale:
        text += f" {len(stale)} stale boards skipped."
    return text
