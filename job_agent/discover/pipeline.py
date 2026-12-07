from __future__ import annotations

import logging
import time

from sqlmodel import Session, select

from job_agent.config import Settings, load_sources
from job_agent.discover.base import RawJob
from job_agent.discover.filters import filter_jobs
from job_agent.discover.greenhouse import GreenhouseFetcher
from job_agent.models import ATSType, Job, JobState, StateTransition

logger = logging.getLogger(__name__)

FETCHERS = {
    ATSType.GREENHOUSE: GreenhouseFetcher,
}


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
        description_raw=raw.description_raw,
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
        ats = ATSType(source_cfg["ats"])
        fetcher_cls = FETCHERS.get(ats)
        if fetcher_cls is None:
            logger.warning("No fetcher implemented for ATS type %s, skipping", ats)
            continue

        logger.info("Fetching jobs from %s (%s)", source_cfg.get("name"), ats.value)
        raw_jobs = fetcher_cls().fetch_jobs(source_cfg)

        filtered = filter_jobs(
            raw_jobs,
            keywords=source_cfg.get("keywords", []),
            location_allow=settings.filters.location_allow,
        )

        new_jobs = [j for j in filtered if j.url not in _existing_urls(session)]
        for raw in new_jobs:
            discovered.append(_upsert_job(session, raw))
        session.commit()

        logger.info(
            "%s: %d fetched, %d matched filters, %d new",
            source_cfg.get("name"),
            len(raw_jobs),
            len(filtered),
            len(new_jobs),
        )

        time.sleep(settings.rate_limit_seconds)

    return discovered
