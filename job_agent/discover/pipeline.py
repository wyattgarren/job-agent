from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import httpx
from sqlmodel import Session, select

from job_agent.config import Settings, load_sources
from job_agent.discover.ashby import AshbyFetcher
from job_agent.discover.base import RawJob
from job_agent.discover.filters import filter_jobs
from job_agent.discover.greenhouse import GreenhouseFetcher
from job_agent.discover.lever import LeverFetcher
from job_agent.discover.smartrecruiters import SmartRecruitersFetcher
from job_agent.discover.usajobs import UsaJobsFetcher
from job_agent.discover.workday import WorkdayFetcher, _parse_workday_base_url, workday_path_suffix
from job_agent.models import ApplyMode, ATSType, Job, JobState, StateTransition
from job_agent.transitions import transition

logger = logging.getLogger(__name__)

FETCHERS = {
    ATSType.GREENHOUSE: GreenhouseFetcher,
    ATSType.LEVER: LeverFetcher,
    ATSType.ASHBY: AshbyFetcher,
    ATSType.SMARTRECRUITERS: SmartRecruitersFetcher,
    ATSType.WORKDAY: WorkdayFetcher,
    ATSType.USAJOBS: UsaJobsFetcher,
}

# Every state except APPLIED (never touch -- postings close after people
# apply, that's normal), REJECTED (keep the rejection reason visible for
# tuning/stats rather than overwriting it with "also now gone"), and
# EXPIRED itself (idempotent).
_EXPIRABLE_STATES = {
    JobState.DISCOVERED,
    JobState.SCORED,
    JobState.TAILORED,
    JobState.PENDING_APPROVAL,
    JobState.APPROVED,
    JobState.NEEDS_HUMAN,
    JobState.FAILED,
}

_BASE_BACKOFF_SECONDS = 60
_MAX_BACKOFF_SECONDS = 3600

# A fetch that fails on a timeout or connection reset gets one retry after
# this many seconds before being counted as failed -- long enough to ride
# out a transient blip (e.g. the Mac waking from sleep mid-run) without
# meaningfully delaying the rest of the sources.
_RETRY_DELAY_SECONDS = 30
_RETRYABLE_EXCEPTIONS = (httpx.TimeoutException, httpx.NetworkError)

# Per-source failure/backoff state, process-lifetime only -- resetting it
# on restart is fine, since a restart is itself a fresh chance to retry.
_source_backoff: dict[str, dict] = {}

# Safety-brake messages from the most recent run_discovery() call only --
# reset at the top of every call. Read via get_safety_brake_events() by
# the run summary so a skipped source is visible beyond a log line.
_safety_brake_events: list[str] = []

# Sources whose fetch ultimately failed (after the retry below) on the
# most recent run_discovery() call only -- reset at the top of every call.
# Read via get_failed_sources() so network failures are visible in the
# scheduled-run summary, not just the log.
_failed_sources: list[str] = []


def get_safety_brake_events() -> list[str]:
    return list(_safety_brake_events)


def get_failed_sources() -> list[str]:
    return list(_failed_sources)


def reset_backoff() -> None:
    _source_backoff.clear()


def _is_backed_off(source_name: str) -> bool:
    state = _source_backoff.get(source_name)
    return bool(state) and datetime.now(UTC) < state["next_attempt"]


def _record_failure(source_name: str) -> None:
    state = _source_backoff.setdefault(source_name, {"failures": 0, "next_attempt": datetime.now(UTC)})
    state["failures"] += 1
    delay = min(_MAX_BACKOFF_SECONDS, _BASE_BACKOFF_SECONDS * (2 ** (state["failures"] - 1)))
    state["next_attempt"] = datetime.now(UTC) + timedelta(seconds=delay)
    logger.warning(
        "Source %s failed (%d consecutive), backing off %ds", source_name, state["failures"], delay
    )


def _record_success(source_name: str) -> None:
    _source_backoff.pop(source_name, None)


def _existing_urls(session: Session) -> set[str]:
    return set(session.exec(select(Job.url)).all())


def _upsert_job(session: Session, raw: RawJob) -> Job:
    job = Job(
        external_id=raw.external_id,
        ats_type=raw.ats_type,
        company=raw.company,
        title=raw.title,
        url=raw.url,
        location=raw.location,
        remote=raw.remote,
        location_verified=raw.location_verified,
        is_pathways=raw.is_pathways,
        low_grade=raw.grade_low,
        high_grade=raw.grade_high,
        pay_plan=raw.pay_plan,
        description_raw=raw.description_raw,
        apply_mode=raw.apply_mode,
        manual_apply_reason=raw.manual_apply_reason,
        state=JobState.DISCOVERED,
    )
    session.add(job)
    session.flush()
    session.add(
        StateTransition(job_id=job.id, from_state=None, to_state=JobState.DISCOVERED, reason="discovered")
    )
    return job


def _expirable_candidates(session: Session, company: str, ats: ATSType) -> list[Job]:
    if ats == ATSType.USAJOBS:
        # USAJOBS postings carry the hiring *agency* as company (OrganizationName
        # from the API), not a fixed source name like every other ATS -- there's
        # no single `company` value to filter on, so match on ats_type alone.
        # This assumes exactly one USAJOBS entry in sources.yaml; a second one
        # would have its candidates mixed in with this one's.
        return session.exec(
            select(Job).where(
                Job.ats_type == ats,
                Job.state.in_(_EXPIRABLE_STATES),
            )
        ).all()
    return session.exec(
        select(Job).where(
            Job.company == company,
            Job.ats_type == ats,
            Job.state.in_(_EXPIRABLE_STATES),
        )
    ).all()


def _missing_from_fetch(
    candidates: list[Job], ats: ATSType, source_cfg: dict, fetcher, raw_jobs: list[RawJob]
) -> list[Job]:
    """Which of `candidates` are no longer present in this fetch. Matches
    on external_id for Greenhouse/Lever (stable across e.g. a title-driven
    URL-slug change) -- never on URL. Workday is different in two ways:
    its own fetch_jobs() already pre-filters by title/location before
    returning, so raw_jobs is NOT the full current listing the way it is
    for the other two ATSes (the real "everything currently listed"
    signal is `fetcher.listed_paths`, captured by _list_postings before
    any filtering); and the detail endpoint's externalUrl uses a
    different human-readable slug than the list endpoint's externalPath
    for the same posting (verified in a real fixture), so full-path
    equality never matches even for a still-live job -- only the
    trailing `_<req-id>` suffix (see workday_path_suffix) is shared
    between the two forms. A stored job whose URL doesn't resolve to a
    path on this source's own host, or whose path (or any listed path)
    has no parsable suffix at all, can't be reliably checked this way --
    leave it alone rather than guess; the per-job liveness check before
    tailor is the backstop for those."""
    if ats == ATSType.WORKDAY:
        host, _site, _cxs_base = _parse_workday_base_url(source_cfg["board_token"])
        listed_paths = getattr(fetcher, "listed_paths", set())
        listed_suffixes = {
            suffix for suffix in (workday_path_suffix(p) for p in listed_paths) if suffix is not None
        }
        missing = []
        for job in candidates:
            parsed = urlparse(job.url)
            if parsed.netloc != host:
                continue
            suffix = workday_path_suffix(parsed.path)
            if suffix is None:
                continue
            if suffix not in listed_suffixes:
                missing.append(job)
        return missing

    live_external_ids = {r.external_id for r in raw_jobs}
    return [j for j in candidates if j.external_id not in live_external_ids]


def _expire_missing_jobs(
    session: Session,
    settings: Settings,
    company: str,
    ats: ATSType,
    source_cfg: dict,
    fetcher,
    raw_jobs: list[RawJob],
) -> None:
    candidates = _expirable_candidates(session, company, ats)
    if not candidates:
        return
    missing = _missing_from_fetch(candidates, ats, source_cfg, fetcher, raw_jobs)
    if not missing:
        return

    fraction = len(missing) / len(candidates)
    if (
        len(missing) >= settings.expiry.safety_brake_min_count
        and fraction > settings.expiry.safety_brake_fraction
    ):
        message = (
            f"{company}: safety brake tripped -- would expire {len(missing)}/{len(candidates)} "
            f"({fraction:.0%}) currently-expirable jobs; expiring none this run"
        )
        logger.warning(message)
        _safety_brake_events.append(message)
        return

    for job in missing:
        transition(session, job, JobState.EXPIRED, f"no longer listed on {company}", settings)


def run_discovery(session: Session, settings: Settings) -> list[Job]:
    sources_cfg = load_sources()
    discovered: list[Job] = []
    _safety_brake_events.clear()
    _failed_sources.clear()

    for source_cfg in sources_cfg.get("sources", []):
        source_name = source_cfg.get("name") or source_cfg.get("board_token", "unknown")

        ats = ATSType(source_cfg["ats"])
        fetcher_cls = FETCHERS.get(ats)
        if fetcher_cls is None:
            logger.warning("No fetcher implemented for ATS type %s, skipping", ats)
            continue

        if _is_backed_off(source_name):
            logger.info("Skipping %s: still in backoff after repeated failures", source_name)
            continue

        logger.info("Fetching jobs from %s (%s)", source_name, ats.value)
        fetcher = fetcher_cls()
        try:
            raw_jobs = fetcher.fetch_jobs(source_cfg)
        except _RETRYABLE_EXCEPTIONS as exc:
            logger.warning(
                "Fetch failed for %s (%s) -- retrying once in %ds",
                source_name, exc, _RETRY_DELAY_SECONDS,
            )
            time.sleep(_RETRY_DELAY_SECONDS)
            try:
                raw_jobs = fetcher.fetch_jobs(source_cfg)
            except Exception as retry_exc:  # noqa: BLE001 -- one bad source must not block the rest
                logger.error("Fetch failed for %s after retry: %s", source_name, retry_exc)
                _record_failure(source_name)
                _failed_sources.append(source_name)
                continue
        except Exception as exc:  # noqa: BLE001 -- one bad source must not block the rest
            logger.error("Fetch failed for %s: %s", source_name, exc)
            _record_failure(source_name)
            _failed_sources.append(source_name)
            continue
        _record_success(source_name)

        # A truncated fetch (Workday's 1500-posting cap) isn't the
        # complete current listing -- postings beyond the cap are still
        # live, just unseen this run. Never treat that as "gone" for any
        # DB row. A failed/excepted fetch above never reaches this point
        # at all, satisfying the same rule for that case.
        if not getattr(fetcher, "truncated", False):
            _expire_missing_jobs(session, settings, source_name, ats, source_cfg, fetcher, raw_jobs)
            session.commit()

        apply_mode = ApplyMode(source_cfg.get("apply_mode", "automated"))
        manual_apply_reason = source_cfg.get("manual_apply_reason")
        for raw in raw_jobs:
            raw.apply_mode = apply_mode
            raw.manual_apply_reason = manual_apply_reason

        filtered = filter_jobs(
            raw_jobs,
            keywords=source_cfg.get("keywords", []),
            location_filter=settings.filters.location,
            ambiguous_titles=settings.filters.ambiguous_titles,
            title_exclude=settings.filters.title_exclude,
            title_exclude_override=settings.filters.title_exclude_override,
        )

        new_jobs = [j for j in filtered if j.url not in _existing_urls(session)]
        for raw in new_jobs:
            discovered.append(_upsert_job(session, raw))
        session.commit()

        logger.info(
            "%s: %d fetched, %d matched filters, %d new",
            source_name,
            len(raw_jobs),
            len(filtered),
            len(new_jobs),
        )

        time.sleep(settings.rate_limit_seconds)

    return discovered
