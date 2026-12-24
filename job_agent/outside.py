"""Applications Wyatt made without job-agent (LinkedIn, a company site, a
referral...), typed in on the Applications page so every application is
counted and followed up on in one place.

Each one is a normal Job that starts out APPLIED, so the counters,
outcomes, follow-up badges and funnel treat it like any other. It never
goes through scoring or tailoring. No network or LLM calls: the link is
only stored, never opened.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

from sqlmodel import Session, delete, select

from job_agent.models import (
    Application,
    ApplicationEvent,
    ApplyMode,
    ATSType,
    Job,
    JobState,
    JobTrack,
    ScoreDetail,
    StateTransition,
)
from job_agent.network import company_key
from job_agent.transitions import transition

ADDED_REASON = "applied outside job-agent, added by hand"

# Discovery skips a posting that looks like one Wyatt already applied to
# outside job-agent. After this long, the same title at the same company
# is more likely a new opening, so it's let through again.
SAME_JOB_DAYS = 90


def same_job_key(company: str, title: str) -> tuple[str, str]:
    """Company and title, ignoring case, spacing and endings like Inc or LLC."""
    return company_key(company), " ".join(title.casefold().split())


def clean_url(raw: str) -> str:
    """The pasted link with https:// added if missing and utm_* tracking
    removed, so it matches the same posting found by discovery. Raises
    ValueError when it isn't a web link."""
    url = raw.strip()
    if "://" not in url:
        url = f"https://{url}"
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or "." not in parts.netloc or " " in url:
        raise ValueError("not a web link")
    query = parts.query
    if "utm_" in query:
        pairs = parse_qsl(query, keep_blank_values=True)
        query = urlencode([(k, v) for k, v in pairs if not k.startswith("utm_")])
    return urlunsplit(parts._replace(netloc=parts.netloc.lower(), query=query))


def applied_datetime(applied_on: date, now: datetime | None = None) -> datetime:
    """Noon UTC on that day, which is the same calendar date in every US
    time zone, but never later than now."""
    noon = datetime.combine(applied_on, time(12), tzinfo=UTC)
    return min(noon, now or datetime.now(UTC))


def find_by_url(session: Session, url: str) -> Job | None:
    # With and without a trailing slash is the same posting.
    base = url.rstrip("/")
    return session.exec(select(Job).where(Job.url.in_([base, f"{base}/"]))).first()


def find_similar(session: Session, company: str, title: str) -> list[Job]:
    """Stored jobs with the same company and title (see same_job_key)."""
    wanted = same_job_key(company, title)
    return [
        job
        for job in session.exec(select(Job).order_by(Job.id.desc())).all()
        if same_job_key(job.company, job.title) == wanted
    ]


def recent_outside_keys(session: Session, now: datetime) -> set[tuple[str, str]]:
    """same_job_key of every application added by hand and made in the
    last SAME_JOB_DAYS, for discovery to skip."""
    rows = session.exec(
        select(Job.company, Job.title)
        .join(StateTransition, StateTransition.job_id == Job.id)
        .where(
            Job.ats_type == ATSType.OUTSIDE,
            StateTransition.to_state == JobState.APPLIED,
            StateTransition.timestamp >= now - timedelta(days=SAME_JOB_DAYS),
        )
    ).all()
    return {same_job_key(company, title) for company, title in rows}


def add_outside_application(
    session: Session,
    company: str,
    title: str,
    applied_on: date,
    url: str | None = None,
    location: str | None = None,
    track: JobTrack = JobTrack.IT,
) -> Job:
    job = Job(
        ats_type=ATSType.OUTSIDE,
        company=company,
        title=title,
        # Job.url is required and unique, so one with no link gets a
        # placeholder. Job.has_posting_link is False for these.
        url=url or f"outside:{uuid4()}",
        location=location,
        track=track,
        apply_mode=ApplyMode.MANUAL,
        state=JobState.APPLIED,
    )
    session.add(job)
    session.flush()
    session.add(
        StateTransition(
            job_id=job.id,
            from_state=None,
            to_state=JobState.APPLIED,
            reason=ADDED_REASON,
            timestamp=applied_datetime(applied_on),
        )
    )
    session.commit()
    session.refresh(job)
    return job


def mark_existing_applied(session: Session, job: Job, applied_on: date) -> None:
    """For a job job-agent had already found: move that one to APPLIED
    instead of storing the same job twice."""
    applied_at = applied_datetime(applied_on)
    application = session.exec(
        select(Application)
        .where(Application.job_id == job.id)
        .order_by(Application.created_at.desc())
    ).first()
    if application is not None:
        application.submitted_at = applied_at
        session.add(application)
    transition(session, job, JobState.APPLIED, ADDED_REASON, at=applied_at)


def remove_outside_application(session: Session, job: Job) -> None:
    """Delete a hand-added application (a typo or a duplicate). Jobs that
    discovery found are refused, since deleting one would only make the
    next run find it again."""
    if job.ats_type != ATSType.OUTSIDE:
        raise ValueError("only applications added by hand can be removed")
    for table in (ApplicationEvent, StateTransition, Application, ScoreDetail):
        session.exec(delete(table).where(table.job_id == job.id))
    session.delete(job)
    session.commit()
