from __future__ import annotations

import logging
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta

from sqlmodel import Session, select

from job_agent.config import Settings
from job_agent.discover.filters import has_whole_word
from job_agent.models import FitTier, Job, JobState, JobTrack, StateTransition
from job_agent.tailor.validator import normalize
from job_agent.transitions import was_brought_back

logger = logging.getLogger(__name__)

# The scoring call lists "Valid driver's license" under certifications,
# but it isn't one, and field tech postings often ask for it. A commercial
# license (CDL) is a real credential, so that still blocks.
_DRIVERS_LICENSE_RE = re.compile(r"\bdriv(?:er|ing)\b.*\blicen[cs]e", re.IGNORECASE)
_COMMERCIAL_LICENSE_RE = re.compile(r"\bcdl\b|commercial", re.IGNORECASE)

# "Fluent Spanish for sales calls" mentions sales but is its own gap.
_SEPARATE_GAP_RE = re.compile(r"\bfluen|\bbilingual|\blanguage|\blicen[cs]e|\bdegree", re.IGNORECASE)

_CAP_COUNTED_STATES = {
    JobState.SCORED,
    JobState.TAILORED,
    JobState.PENDING_APPROVAL,
    JobState.APPROVED,
    JobState.APPLIED,
}


def _transition(session: Session, job: Job, new_state: JobState, reason: str) -> None:
    old_state = job.state
    job.state = new_state
    session.add(job)
    session.add(
        StateTransition(job_id=job.id, from_state=old_state, to_state=new_state, reason=reason)
    )
    session.commit()


def _held_certification_names(master_resume: dict) -> set[str]:
    return {
        normalize(c.get("name", ""))
        for c in (master_resume.get("certifications", []) or [])
        if c.get("status") == "earned"
    }


def _is_ordinary_drivers_license(cert: str) -> bool:
    return bool(_DRIVERS_LICENSE_RE.search(cert)) and not _COMMERCIAL_LICENSE_RE.search(cert)


def check_hard_blockers(parsed: dict, settings: Settings, master_resume: dict) -> str | None:
    """Returns a human-readable rejection reason if a configured hard
    blocker fires, else None. Blockers apply regardless of score."""
    blockers = settings.hard_blockers

    if blockers.reject_if_clearance_required and parsed.get("requires_clearance"):
        return "requires an active security clearance"

    required_years = parsed.get("required_min_years_experience")
    if required_years is not None and required_years > blockers.max_required_years_experience:
        return (
            f"requires {required_years}+ years of experience "
            f"(blocker threshold: {blockers.max_required_years_experience})"
        )

    if blockers.require_held_certifications:
        required_certs = [
            c for c in parsed.get("required_certifications") or [] if not _is_ordinary_drivers_license(c)
        ]
        if required_certs:
            held = _held_certification_names(master_resume)
            missing = [c for c in required_certs if normalize(c) not in held]
            if missing:
                return f"requires certification(s) not held: {', '.join(missing)}"

    if (
        blockers.reject_internship_requiring_enrollment
        and parsed.get("is_internship")
        and parsed.get("requires_current_enrollment")
    ):
        return "requires current student enrollment"

    return None


def classify_tier(score: int, settings: Settings) -> FitTier | None:
    """None means below stretch_threshold -- reject on score alone."""
    if score >= settings.score_threshold:
        return FitTier.GOOD_FIT
    if score >= settings.stretch_threshold:
        return FitTier.STRETCH
    return None


def is_one_year_sales_stretch(job: Job, parsed: dict, settings: Settings) -> bool:
    """True for an entry-level tech sales job whose only gap is about a year
    of sales experience. The model scores these just under
    stretch_threshold, but employers often hire new graduates into them."""
    rule = settings.sales_stretch
    years = parsed.get("required_min_years_experience")
    if job.track != JobTrack.SALES or not parsed.get("is_tech_sales"):
        return False
    if not years or years > rule.max_required_years or not has_whole_word(job.title, rule.titles):
        return False
    return all(
        _is_ordinary_drivers_license(skill)
        or (has_whole_word(skill, rule.experience_terms) and not _SEPARATE_GAP_RE.search(skill))
        for skill in parsed.get("missing_required_skills") or []
    )


def _most_recent_scored_at(session: Session, job_id: int) -> datetime | None:
    row = session.exec(
        select(StateTransition)
        .where(StateTransition.job_id == job_id, StateTransition.to_state == JobState.SCORED)
        .order_by(StateTransition.timestamp.desc())
    ).first()
    return row.timestamp if row else None


def enforce_company_caps(session: Session, settings: Settings) -> list[Job]:
    """For each company, among jobs currently in _CAP_COUNTED_STATES whose
    most recent transition to SCORED falls within application_cap.window_days,
    keep only the top max_per_company by score (or the company's own limit
    in max_per_company_overrides). Demotes the rest to REJECTED
    -- but only ones still sitting in SCORED, never undoing TAILORED+ work
    that already happened. Returns the demoted jobs."""
    window = timedelta(days=settings.application_cap.window_days)
    now = datetime.now(UTC)

    candidates = session.exec(select(Job).where(Job.state.in_(_CAP_COUNTED_STATES))).all()

    by_company: dict[str, list[tuple[Job, datetime]]] = defaultdict(list)
    for job in candidates:
        scored_at = _most_recent_scored_at(session, job.id)
        if scored_at is None:
            continue
        if scored_at.tzinfo is None:
            scored_at = scored_at.replace(tzinfo=UTC)
        if now - scored_at <= window:
            by_company[job.company].append((job, scored_at))

    demoted: list[Job] = []
    for company, entries in by_company.items():
        cap = settings.application_cap.max_per_company_overrides.get(
            company, settings.application_cap.max_per_company
        )
        jobs = [job for job, _scored_at in entries]
        # Jobs already past SCORED are protected (that work already
        # happened) but still occupy a cap slot -- they're not up for
        # ranking against the still-SCORED candidates, they just reduce
        # how many slots are left for those candidates.
        # A job Wyatt brought back is protected too.
        brought_back = {j.id for j in jobs if was_brought_back(session, j.id)}
        protected = [j for j in jobs if j.state != JobState.SCORED or j.id in brought_back]
        demotable = [j for j in jobs if j.state == JobState.SCORED and j.id not in brought_back]
        remaining_slots = max(0, cap - len(protected))

        demotable.sort(key=lambda j: j.score or 0, reverse=True)
        for job in demotable[remaining_slots:]:
            reason = (
                f"company application cap reached ({cap} per "
                f"{settings.application_cap.window_days}d) for {company}"
            )
            _transition(session, job, JobState.REJECTED, reason)
            demoted.append(job)
            logger.info("Capped %s (score %s) for %s: %s", job.title, job.score, company, reason)

    return demoted
