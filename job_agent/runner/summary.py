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

    def tailored_in(track: JobTrack) -> int:
        return len(
            session.exec(select(Job).where(Job.state == JobState.TAILORED, Job.track == track)).all()
        )

    return {
        "total": len(session.exec(select(Job)).all()),
        "pending_approval": count(JobState.PENDING_APPROVAL),
        # The dashboard's review queue: tailored jobs, plus any left in the
        # old post-prefill PENDING_APPROVAL state.
        "to_review": count(JobState.TAILORED) + count(JobState.PENDING_APPROVAL),
        "needs_human": count(JobState.NEEDS_HUMAN),
        "failed": count(JobState.FAILED),
        "applied": count(JobState.APPLIED),
        "expired": count(JobState.EXPIRED),
        "tailored": count(JobState.TAILORED),
        "tailored_sales": tailored_in(JobTrack.SALES),
        "tailored_ai": tailored_in(JobTrack.AI),
        "tailored_ot": tailored_in(JobTrack.OT),
    }


def build_summary(session: Session) -> tuple[str, dict]:
    counts = compute_counts(session)
    text = (
        f"{counts['to_review']} to review, "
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
    # "new jobs ready" is the current TAILORED backlog (the dashboard's
    # review queue), deliberately a snapshot, not a
    # this-run-only delta, matching how "need you"/"expired" are also
    # snapshot totals rather than deltas.
    counts = compute_counts(session)
    failed = get_failed_sources()
    by_track = [
        (counts["tailored_ai"], "AI"),
        (counts["tailored_sales"], "sales"),
        (counts["tailored_ot"], "controls/networks"),
    ]
    notes = ", ".join(f"{n} {label}" for n, label in by_track if n)
    track_note = f" ({notes})" if notes else ""
    text = (
        f"{counts['tailored']} new jobs ready{track_note}, "
        f"{counts['needs_human']} need you, "
        f"{counts['expired']} expired, "
        f"{len(failed)} sources failed."
    )
    stale = get_stale_boards()
    if stale:
        text += f" {len(stale)} stale boards skipped."
    return text
