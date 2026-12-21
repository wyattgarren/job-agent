"""What happened after applying: employer outcomes, follow-up nudges and
the application funnel on the Applications page.

Everything here is recorded by hand with dashboard buttons. Nothing reads
email or checks employer sites, and there are no LLM calls.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlmodel import Session, select

from job_agent.models import ApplicationEvent, Job, JobState, OutcomeKind

# Button / badge text, in the order the buttons are shown.
OUTCOME_LABELS: dict[OutcomeKind, str] = {
    OutcomeKind.INTERVIEW: "Interview",
    OutcomeKind.OFFER: "Offer",
    OutcomeKind.EMPLOYER_REJECTED: "Rejected by employer",
    OutcomeKind.NO_RESPONSE: "No response",
    OutcomeKind.FOLLOWED_UP: "Followed up",
}

# Kinds that count as "this application got as far as an interview".
_INTERVIEW_KINDS = (OutcomeKind.INTERVIEW, OutcomeKind.OFFER)


def _aware(value: datetime) -> datetime:
    # SQLite gives datetimes back without a timezone; everything here is UTC.
    return value if value.tzinfo else value.replace(tzinfo=UTC)


@dataclass
class ApplicationStatus:
    outcome: OutcomeKind | None = None
    outcome_at: datetime | None = None
    reached_interview: bool = False
    got_offer: bool = False
    last_followed_up_at: datetime | None = None
    follow_up_due: bool = False
    has_events: bool = False

    @property
    def outcome_label(self) -> str | None:
        return OUTCOME_LABELS[self.outcome] if self.outcome else None


def record_event(session: Session, job: Job, kind: OutcomeKind) -> ApplicationEvent:
    """Log one outcome (or a follow-up) for an applied job."""
    if job.state != JobState.APPLIED:
        raise ValueError(f"can only record an outcome for an APPLIED job, not {job.state.value}")
    event = ApplicationEvent(job_id=job.id, kind=kind)
    session.add(event)
    session.commit()
    session.refresh(event)
    return event


def undo_last_event(session: Session, job_id: int) -> bool:
    """Delete the newest event for a job (to fix a misclick). False if none."""
    event = session.exec(
        select(ApplicationEvent)
        .where(ApplicationEvent.job_id == job_id)
        .order_by(ApplicationEvent.created_at.desc(), ApplicationEvent.id.desc())
    ).first()
    if event is None:
        return False
    session.delete(event)
    session.commit()
    return True


def events_by_job(session: Session, job_ids: Iterable[int]) -> dict[int, list[ApplicationEvent]]:
    """Each job's events, oldest first, in one query."""
    ids = list(job_ids)
    grouped: dict[int, list[ApplicationEvent]] = {job_id: [] for job_id in ids}
    if not ids:
        return grouped
    rows = session.exec(
        select(ApplicationEvent)
        .where(ApplicationEvent.job_id.in_(ids))
        .order_by(ApplicationEvent.created_at, ApplicationEvent.id)
    ).all()
    for event in rows:
        grouped[event.job_id].append(event)
    return grouped


def application_status(
    events: list[ApplicationEvent],
    applied_at: datetime | None,
    now: datetime,
    follow_up_days: int,
) -> ApplicationStatus:
    """Sum up one job's events (oldest first). The current outcome is the
    newest non-follow-up event. Follow-up is due when there's no outcome
    yet and it's been follow_up_days since applying or the last follow-up."""
    status = ApplicationStatus(has_events=bool(events))
    for event in events:
        if event.kind == OutcomeKind.FOLLOWED_UP:
            status.last_followed_up_at = _aware(event.created_at)
            continue
        status.outcome = event.kind
        status.outcome_at = _aware(event.created_at)
        if event.kind in _INTERVIEW_KINDS:
            status.reached_interview = True
        if event.kind == OutcomeKind.OFFER:
            status.got_offer = True

    clock_start = status.last_followed_up_at or (_aware(applied_at) if applied_at else None)
    status.follow_up_due = (
        status.outcome is None
        and clock_start is not None
        and now - clock_start >= timedelta(days=follow_up_days)
    )
    return status


@dataclass
class FunnelRow:
    label: str
    applied: int = 0
    interviews: int = 0
    offers: int = 0
    rejected: int = 0
    no_response: int = 0
    waiting: int = 0

    @property
    def interview_rate(self) -> int:
        """Percent of applications that reached an interview, rounded."""
        return round(100 * self.interviews / self.applied) if self.applied else 0


def build_funnel(
    entries: list[dict], key: Callable[[dict], str]
) -> list[FunnelRow]:
    """Group Applications-page entries (each with "job" and "status") by
    key(entry) and count how far each group's applications got. Sorted
    by interviews, then applications, most first."""
    rows: dict[str, FunnelRow] = {}
    for entry in entries:
        label = key(entry)
        row = rows.setdefault(label, FunnelRow(label=label))
        status: ApplicationStatus = entry["status"]
        row.applied += 1
        if status.reached_interview:
            row.interviews += 1
        if status.got_offer:
            row.offers += 1
        if status.outcome == OutcomeKind.EMPLOYER_REJECTED:
            row.rejected += 1
        elif status.outcome == OutcomeKind.NO_RESPONSE:
            row.no_response += 1
        elif status.outcome is None:
            row.waiting += 1
    return sorted(rows.values(), key=lambda r: (-r.interviews, -r.applied, r.label))
