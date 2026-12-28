from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import httpx
from sqlmodel import Session, select

from job_agent.config import Settings, load_sources
from job_agent.discover.ashby import AshbyFetcher
from job_agent.discover.base import RawJob
from job_agent.discover.filters import filter_jobs, is_stored_job_remote
from job_agent.discover.ghost import (
    check_red_flags,
    collapse_reposts,
    is_too_old,
    posting_age_days,
    repost_key,
    stale_board_reason,
)
from job_agent.discover.greenhouse import USER_AGENT, GreenhouseFetcher
from job_agent.discover.himalayas import HimalayasFetcher
from job_agent.discover.icims import IcimsFetcher
from job_agent.discover.jazzhr import JazzHrFetcher
from job_agent.discover.lever import LeverFetcher
from job_agent.discover.liveness import check_job_alive
from job_agent.discover.near_miss import requested_keys, sync_near_misses
from job_agent.discover.oneusg import OneUsgFetcher
from job_agent.discover.paylocity import PaylocityFetcher
from job_agent.discover.rss import RssFetcher
from job_agent.discover.smartrecruiters import SmartRecruitersFetcher
from job_agent.discover.source_health import prune_source_runs, record_source_run
from job_agent.discover.successfactors import SuccessFactorsFetcher
from job_agent.discover.usajobs import UsaJobsFetcher
from job_agent.discover.workday import WorkdayFetcher, _parse_workday_base_url, workday_path_suffix
from job_agent.models import (
    ApplyMode,
    ATSType,
    Job,
    JobState,
    JobTrack,
    NearMiss,
    SourceRunStatus,
    StateTransition,
    utcnow,
)
from job_agent.outside import recent_outside_keys, same_job_key
from job_agent.transitions import brought_back_reason, transition, was_brought_back

logger = logging.getLogger(__name__)

FETCHERS = {
    ATSType.GREENHOUSE: GreenhouseFetcher,
    ATSType.LEVER: LeverFetcher,
    ATSType.ASHBY: AshbyFetcher,
    ATSType.SMARTRECRUITERS: SmartRecruitersFetcher,
    ATSType.WORKDAY: WorkdayFetcher,
    ATSType.USAJOBS: UsaJobsFetcher,
    ATSType.ICIMS: IcimsFetcher,
    ATSType.RSS: RssFetcher,
    ATSType.SUCCESSFACTORS: SuccessFactorsFetcher,
    ATSType.ONEUSG: OneUsgFetcher,
    ATSType.HIMALAYAS: HimalayasFetcher,
    ATSType.PAYLOCITY: PaylocityFetcher,
    ATSType.JAZZHR: JazzHrFetcher,
}

# Himalayas jobs asked about per run (see _expire_closed_himalayas_jobs).
_MAX_LIVENESS_CHECKS = 30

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

# Aging out only clears jobs nothing has been built for yet. A TAILORED
# or later job already has a tailored resume, so it
# stays until the posting is actually delisted.
_AGE_EXPIRABLE_STATES = {
    JobState.DISCOVERED,
    JobState.SCORED,
}

# Jobs still waiting on the agent or on Wyatt's review. APPROVED is left
# out: he already said yes to those.
_REMOTE_CLEANUP_STATES = _EXPIRABLE_STATES - {JobState.APPROVED}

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


# Boards skipped as stale (newest posting too old) on the most recent
# run_discovery() call only -- reset at the top of every call.
_stale_boards: list[str] = []

# Fetchers whose raw list is already title/location filtered, so "newest
# posting is old" says nothing about the board as a whole. RSS feeds
# return only the openings among their news posts, and a school can go
# months between openings.
_PREFILTERED_ATS = {
    ATSType.WORKDAY,
    ATSType.USAJOBS,
    ATSType.ICIMS,
    ATSType.RSS,
    ATSType.SUCCESSFACTORS,
    ATSType.ONEUSG,
    ATSType.PAYLOCITY,
    ATSType.JAZZHR,
}


def _error_text(exc: BaseException) -> str:
    # First line only: httpx appends a "For more information" docs link.
    text = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def get_stale_boards() -> list[str]:
    return list(_stale_boards)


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


def _upsert_job(session: Session, raw: RawJob, reason: str = "discovered") -> Job:
    job = Job(
        external_id=raw.external_id,
        ats_type=raw.ats_type,
        company=raw.company,
        title=raw.title,
        url=raw.url,
        location=raw.location,
        remote=raw.remote,
        workplace=raw.workplace,
        location_verified=raw.location_verified,
        is_pathways=raw.is_pathways,
        low_grade=raw.grade_low,
        high_grade=raw.grade_high,
        pay_plan=raw.pay_plan,
        description_raw=raw.description_raw,
        posted_at=raw.posted_at,
        ghost_flags=json.dumps(raw.ghost_flags),
        track=raw.track,
        apply_mode=raw.apply_mode,
        manual_apply_reason=raw.manual_apply_reason,
        state=JobState.DISCOVERED,
    )
    session.add(job)
    session.flush()
    session.add(
        StateTransition(job_id=job.id, from_state=None, to_state=JobState.DISCOVERED, reason=reason)
    )
    return job


def _expirable_candidates_by_type(session: Session, ats: ATSType) -> list[Job]:
    return list(session.exec(select(Job).where(Job.ats_type == ats, Job.state.in_(_EXPIRABLE_STATES))).all())


def _expirable_candidates(session: Session, company: str, ats: ATSType) -> list[Job]:
    if ats == ATSType.USAJOBS:
        # USAJOBS postings carry the hiring *agency* as company (OrganizationName
        # from the API), not a fixed source name like every other ATS -- there's
        # no single `company` value to filter on, so match on ats_type alone.
        # This assumes exactly one USAJOBS entry in sources.yaml; a second one
        # would have its candidates mixed in with this one's.
        return _expirable_candidates_by_type(session, ats)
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

    if ats in (ATSType.ICIMS, ATSType.SUCCESSFACTORS, ATSType.ONEUSG, ATSType.PAYLOCITY, ATSType.JAZZHR):
        # Like Workday, fetch_jobs() only returns keyword matches, so diff
        # against every posting id in the full listing (the sitemap,
        # OneUSG's "View All Jobs" list, the Paylocity board page or the
        # JazzHR /apply page) instead. external_id is the
        # site's own posting id.
        listed_ids = getattr(fetcher, "listed_ids", set())
        return [job for job in candidates if job.external_id not in listed_ids]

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


def retire_source(session: Session, settings: Settings, company: str) -> int:
    """Expire every not-yet-applied job from one source (by its
    sources.yaml name), for a board that was removed from the config.
    Applied and rejected jobs keep their state. Returns how many changed."""
    jobs = session.exec(
        select(Job).where(Job.company == company, Job.state.in_(_EXPIRABLE_STATES))
    ).all()
    for job in jobs:
        transition(session, job, JobState.EXPIRED, f"source {company!r} retired", settings)
    return len(jobs)


def _existing_repost_keys(session: Session, companies: set[str]) -> set[str]:
    """Repost keys of jobs already stored for these companies. Expired
    jobs don't count: a company relisting the same text after taking a
    posting down is a real new opening, not a repost."""
    if not companies:
        return set()
    rows = session.exec(
        select(Job.company, Job.title, Job.description_raw).where(
            Job.company.in_(list(companies)), Job.state != JobState.EXPIRED
        )
    ).all()
    return {repost_key(c, t, d) for c, t, d in rows if (d or "").strip()}


def _expire_aged_out_jobs(session: Session, settings: Settings, raw_jobs: list[RawJob], now: datetime) -> None:
    """A job already in the DB whose posting has since aged past the
    cutoff is expired, the same way a delisted one is -- otherwise a
    zombie posting imported before this filter existed stays in the
    queue forever."""
    max_age = settings.filters.ghost.max_posting_age_days
    old_urls = {r.url: posting_age_days(r, now) for r in raw_jobs if is_too_old(r, now, max_age)}
    if not old_urls:
        return
    for job in session.exec(
        select(Job).where(Job.url.in_(list(old_urls)), Job.state.in_(_AGE_EXPIRABLE_STATES))
    ).all():
        if was_brought_back(session, job.id):
            continue  # Wyatt asked for this one, old or not
        transition(
            session, job, JobState.EXPIRED, f"posting is {old_urls[job.url]} days old", settings
        )


def _apply_ghost_checks(
    session: Session, settings: Settings, source_name: str, jobs: list[RawJob], now: datetime
) -> list[RawJob]:
    """Drop too-old, scam-flagged and reposted postings; attach soft
    warnings to the rest. Pure rules, no LLM."""
    cfg = settings.filters.ghost
    kept: list[RawJob] = []
    too_old = scam = 0
    for job in jobs:
        if is_too_old(job, now, cfg.max_posting_age_days):
            too_old += 1
            continue
        flags = check_red_flags(job, cfg)
        if flags.hard:
            scam += 1
            logger.info("%s: dropped %r (%s) -- %s", source_name, job.title, job.url, flags.hard)
            continue
        job.ghost_flags = flags.soft
        kept.append(job)
    reposts = 0
    if cfg.collapse_reposts and kept:
        # Every company in the batch: a USAJobs fetch spans many agencies.
        companies = {j.company for j in kept}
        kept, reposts = collapse_reposts(kept, _existing_repost_keys(session, companies))
    if too_old or scam or reposts:
        logger.info(
            "%s: ghost filter dropped %d too old, %d scam-flagged, %d reposts",
            source_name, too_old, scam, reposts,
        )
    return kept


def _check_brought_back(
    settings: Settings, source_name: str, jobs: list[RawJob], requested: dict[str, NearMiss]
) -> list[RawJob]:
    """Postings brought back from the Screened out page. They skip the
    title, location, age and repost rules, but never the scam check."""
    kept = []
    for job in jobs:
        row = requested[job.key]
        job.track = row.track
        cfg = settings.filters.ghost
        if cfg.enabled:
            flags = check_red_flags(job, cfg)
            if flags.hard:
                logger.info("%s: dropped brought-back %r -- %s", source_name, job.title, flags.hard)
                row.requested_at = None
                row.detail = f"dropped after you brought it back: {flags.hard}"
                continue
            job.ghost_flags = flags.soft
        kept.append(job)
    return kept


def _drop_already_applied(session: Session, source_name: str, jobs: list[RawJob], now: datetime) -> list[RawJob]:
    """Drop postings Wyatt already applied to without job-agent and added
    by hand (usually with a different link, or none), so they aren't
    scored, tailored and queued as if they were new."""
    applied = recent_outside_keys(session, now)
    kept = []
    for job in jobs:
        if same_job_key(job.company, job.title) in applied:
            logger.info(
                "%s: skipped %r (%s) -- already applied outside job-agent",
                source_name, job.title, job.url,
            )
        else:
            kept.append(job)
    return kept


def _drop_known_jobs(session: Session, source_name: str, jobs: list[RawJob]) -> list[RawJob]:
    """For a job site that reposts other employers' jobs: drop a posting
    whose company and title are already stored from any source, or that
    appears twice in this batch, so one job isn't scored under two links."""
    seen = {same_job_key(c, t) for c, t in session.exec(select(Job.company, Job.title)).all()}
    kept = []
    for job in jobs:
        key = same_job_key(job.company, job.title)
        if key not in seen:
            seen.add(key)
            kept.append(job)
    if len(kept) < len(jobs):
        logger.info("%s: skipped %d jobs already known by company and title", source_name, len(jobs) - len(kept))
    return kept


def _limit_new_jobs(source_cfg: dict, jobs: list[RawJob]) -> list[RawJob]:
    """Cap a big source's new jobs per run, newest first, since each one
    costs a scoring call. ``max_new_per_run`` maps a track to its limit;
    a track that isn't listed has none. The rest aren't stored, so later
    runs pick them up."""
    limits = source_cfg.get("max_new_per_run") or {}
    if not limits:
        return jobs
    oldest = datetime.min.replace(tzinfo=UTC)
    taken: dict[str, int] = {}
    kept = []
    for job in sorted(jobs, key=lambda j: j.posted_at or oldest, reverse=True):
        track = job.track.value
        if taken.get(track, 0) < limits.get(track, len(jobs)):
            taken[track] = taken.get(track, 0) + 1
            kept.append(job)
    return kept


def _expire_closed_himalayas_jobs(session: Session, settings: Settings, fetcher) -> None:
    """Himalayas' terms ask apps to remove closed jobs. Its fetch is only
    a sample, so ask about stored jobs that weren't in it: the ones that
    have gone longest without a check, up to a fixed number per run."""
    listed_ids = getattr(fetcher, "listed_ids", set())
    unlisted = []
    for job in _expirable_candidates_by_type(session, ATSType.HIMALAYAS):
        if job.external_id in listed_ids:
            job.liveness_checked_at = utcnow()
        else:
            unlisted.append(job)
    # Dates read back from SQLite are UTC but don't say so.
    unlisted.sort(key=lambda j: (j.liveness_checked_at or j.discovered_at).replace(tzinfo=UTC))

    with httpx.Client(headers={"User-Agent": USER_AGENT}) as client:
        for job in unlisted[:_MAX_LIVENESS_CHECKS]:
            alive = check_job_alive(job, client)
            # Set even when the check failed, so it can't block the queue.
            job.liveness_checked_at = utcnow()
            if alive is False:
                transition(session, job, JobState.EXPIRED, "no longer listed on Himalayas", settings)
            time.sleep(settings.rate_limit_seconds)


def _reject_stored_remote_jobs(session: Session, settings: Settings) -> None:
    """Clear out remote jobs found while they were still accepted. Ones
    Wyatt brought back himself stay."""
    count = 0
    for job in session.exec(select(Job).where(Job.state.in_(_REMOTE_CLEANUP_STATES))).all():
        if is_stored_job_remote(job) and not was_brought_back(session, job.id):
            transition(session, job, JobState.REJECTED, "fully remote (looking for hybrid or in-person)", settings)
            count += 1
    if count:
        logger.info("Rejected %d stored fully remote job(s)", count)


def run_discovery(session: Session, settings: Settings) -> list[Job]:
    sources_cfg = load_sources()
    discovered: list[Job] = []
    _safety_brake_events.clear()
    _failed_sources.clear()
    _stale_boards.clear()
    ghost_cfg = settings.filters.ghost
    run_started_at = datetime.now(UTC)
    prune_source_runs(session, run_started_at)

    def record(name: str, ats: ATSType, status: SourceRunStatus, **counts) -> None:
        record_source_run(session, run_started_at, name, ats.value, status, **counts)

    accept_remote = settings.filters.location.accept_remote_us
    if not accept_remote:
        _reject_stored_remote_jobs(session, settings)

    for source_cfg in sources_cfg.get("sources", []):
        if source_cfg.get("remote_only") and not accept_remote:
            continue
        source_name = source_cfg.get("name") or source_cfg.get("board_token", "unknown")

        ats = ATSType(source_cfg["ats"])
        fetcher_cls = FETCHERS.get(ats)
        if fetcher_cls is None:
            logger.warning("No fetcher implemented for ATS type %s, skipping", ats)
            continue

        if _is_backed_off(source_name):
            logger.info("Skipping %s: still in backoff after repeated failures", source_name)
            record(source_name, ats, SourceRunStatus.BACKOFF, error="backing off after repeated failures")
            continue

        logger.info("Fetching jobs from %s (%s)", source_name, ats.value)
        requested = requested_keys(session, source_name)
        if requested:
            source_cfg = {**source_cfg, "wanted_keys": list(requested)}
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
                record(source_name, ats, SourceRunStatus.ERROR, error=_error_text(retry_exc))
                continue
        except Exception as exc:  # noqa: BLE001 -- one bad source must not block the rest
            logger.error("Fetch failed for %s: %s", source_name, exc)
            _record_failure(source_name)
            _failed_sources.append(source_name)
            record(source_name, ats, SourceRunStatus.ERROR, error=_error_text(exc))
            continue
        _record_success(source_name)
        # Workday and iCIMS pre-filter by title before returning, so their
        # full listing size is the better "is this board alive" number.
        fetched_count = max(
            len(raw_jobs),
            len(getattr(fetcher, "listed_paths", ()) or ()),
            len(getattr(fetcher, "listed_ids", ()) or ()),
        )

        # A truncated fetch (Workday's max_postings cap) isn't the
        # complete current listing -- postings beyond the cap are still
        # live, just unseen this run. Never treat that as "gone" for any
        # DB row. A failed/excepted fetch above never reaches this point
        # at all, satisfying the same rule for that case.
        if not getattr(fetcher, "truncated", False):
            _expire_missing_jobs(session, settings, source_name, ats, source_cfg, fetcher, raw_jobs)
            session.commit()
        if ats == ATSType.HIMALAYAS:
            _expire_closed_himalayas_jobs(session, settings, fetcher)
            session.commit()

        now = datetime.now(UTC)
        if ghost_cfg.enabled:
            _expire_aged_out_jobs(session, settings, raw_jobs, now)
            session.commit()
            stale = (
                None
                if ats in _PREFILTERED_ATS
                else stale_board_reason(raw_jobs, now, ghost_cfg.stale_board_days)
            )
            if stale:
                message = f"{source_name} looks abandoned ({stale}); skipped. Consider removing it from sources.yaml."
                logger.warning(message)
                _stale_boards.append(message)
                record(source_name, ats, SourceRunStatus.STALE, fetched=fetched_count, error=stale)
                time.sleep(settings.rate_limit_seconds)
                continue

        apply_mode = ApplyMode(source_cfg.get("apply_mode", "automated"))
        manual_apply_reason = source_cfg.get("manual_apply_reason")
        for raw in raw_jobs:
            raw.apply_mode = apply_mode
            raw.manual_apply_reason = manual_apply_reason

        wanted_jobs = [j for j in raw_jobs if j.key in requested]
        filtered = filter_jobs(
            [j for j in raw_jobs if j.key not in requested],
            keywords=source_cfg.get("keywords", []),
            location_filter=settings.filters.location,
            ambiguous_titles=settings.filters.ambiguous_titles,
            title_exclude=settings.filters.title_exclude,
            title_exclude_override=settings.filters.title_exclude_override,
            sales_keywords=source_cfg.get("sales_keywords", []),
            sales_title_exclude=settings.filters.sales_title_exclude,
            ai_keywords=source_cfg.get("ai_keywords", []),
            ai_title_exclude=settings.filters.ai_title_exclude,
            ot_keywords=source_cfg.get("ot_keywords", []),
            ot_title_exclude=settings.filters.ot_title_exclude,
        )

        existing_urls = _existing_urls(session)
        new_jobs = [j for j in filtered if j.url not in existing_urls]
        new_jobs = _drop_already_applied(session, source_name, new_jobs, now)
        if ghost_cfg.enabled:
            new_jobs = _apply_ghost_checks(session, settings, source_name, new_jobs, now)
        if ats == ATSType.HIMALAYAS:
            new_jobs = _drop_known_jobs(session, source_name, new_jobs)
        new_jobs = _limit_new_jobs(source_cfg, new_jobs)
        for raw in new_jobs:
            discovered.append(_upsert_job(session, raw))
        for raw in _check_brought_back(settings, source_name, wanted_jobs, requested):
            row = requested[raw.key]
            job = session.exec(select(Job).where(Job.url == raw.url)).first()
            if job is None:
                job = _upsert_job(session, raw, brought_back_reason(row.rule))
                discovered.append(job)
                new_jobs.append(raw)
            elif job.state == JobState.EXPIRED:
                # An old copy with the same link: reopen it to be scored.
                transition(session, job, JobState.DISCOVERED, brought_back_reason(row.rule), settings)
                discovered.append(job)
            row.job_id = job.id
            session.add(row)
        session.commit()
        record(
            source_name, ats, SourceRunStatus.OK,
            fetched=fetched_count, matched=len(filtered) + len(wanted_jobs), new=len(new_jobs),
        )
        # Not for Himalayas: its fetch is a small sample, so closed near
        # misses would never drop off and Bring back might never see the job.
        if ats != ATSType.HIMALAYAS:
            # Detailed postings win over their bare listing entries.
            listing = {j.key: j for j in getattr(fetcher, "listing", ())}
            listing.update({j.key: j for j in raw_jobs})
            sync_near_misses(
                session, settings, source_cfg, source_name, list(listing.values()),
                matched_keys={j.key for j in filtered},
                existing_urls=existing_urls,
                listed_keys=set(getattr(fetcher, "listed_paths", ())) | set(getattr(fetcher, "listed_ids", ())),
                complete=not getattr(fetcher, "truncated", False),
                now=now,
            )

        logger.info(
            "%s: %d fetched, %d matched filters, %d new (%d sales, %d AI, %d OT)",
            source_name,
            len(raw_jobs),
            len(filtered),
            len(new_jobs),
            sum(1 for j in new_jobs if j.track == JobTrack.SALES),
            sum(1 for j in new_jobs if j.track == JobTrack.AI),
            sum(1 for j in new_jobs if j.track == JobTrack.OT),
        )

        time.sleep(settings.rate_limit_seconds)

    return discovered
