from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta

from sqlmodel import Session, select

from job_agent.config import Settings, load_sources
from job_agent.discover.base import RawJob
from job_agent.discover.filters import filter_jobs
from job_agent.discover.greenhouse import GreenhouseFetcher
from job_agent.discover.lever import LeverFetcher
from job_agent.discover.workday import WorkdayFetcher
from job_agent.models import ApplyMode, ATSType, Job, JobState, StateTransition

logger = logging.getLogger(__name__)

FETCHERS = {
    ATSType.GREENHOUSE: GreenhouseFetcher,
    ATSType.LEVER: LeverFetcher,
    ATSType.WORKDAY: WorkdayFetcher,
}

_BASE_BACKOFF_SECONDS = 60
_MAX_BACKOFF_SECONDS = 3600

# Per-source failure/backoff state, process-lifetime only -- resetting it
# on restart is fine, since a restart is itself a fresh chance to retry.
_source_backoff: dict[str, dict] = {}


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


def run_discovery(session: Session, settings: Settings) -> list[Job]:
    sources_cfg = load_sources()
    discovered: list[Job] = []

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
        try:
            raw_jobs = fetcher_cls().fetch_jobs(source_cfg)
        except Exception as exc:  # noqa: BLE001 -- one bad source must not block the rest
            logger.error("Fetch failed for %s: %s", source_name, exc)
            _record_failure(source_name)
            continue
        _record_success(source_name)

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
