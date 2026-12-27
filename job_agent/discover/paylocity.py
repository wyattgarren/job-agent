"""Paylocity job boards (recruiting.paylocity.com), used by many small and
mid-size employers.

Two public pages, no login (checked live 2026-12-27). The host has no
robots.txt; it is still asked at runtime (see ``robots_allows``), so a
rule added later is obeyed:

1. ``/Recruiting/Jobs/All/<board id>`` -- one request. The page carries
   its whole listing as JSON in ``window.pageData``: id, title, location
   and published date of every open posting.
2. ``/Recruiting/Jobs/Details/<job id>`` -- the posting page, with a
   schema.org JobPosting JSON-LD block holding the description. Only
   postings whose title and location already match get this call, one at
   a time with a pause. A closed posting still answers 200, but says the
   job "does not exist or is not currently active".

These employers are small, so a board with no openings is normal.
"""

from __future__ import annotations

import json
import logging
import re
import time

import httpx

from job_agent.config import LocationFilterSettings, get_settings
from job_agent.discover.base import REMOTE, RawJob, SourceFetcher
from job_agent.discover.filters import matches_ai_title, matches_location
from job_agent.discover.ghost import parse_posted_at
from job_agent.discover.greenhouse import USER_AGENT, strip_html
from job_agent.discover.icims import (
    RobotsDisallowedError,
    _title_matches_keywords,
    extract_job_posting,
    robots_allows,
)
from job_agent.models import ATSType

logger = logging.getLogger(__name__)

BASE_URL = "https://recruiting.paylocity.com/Recruiting/Jobs"
CLOSED_RE = re.compile(r"job does not exist or is not currently active", re.IGNORECASE)
_PAGE_DATA_RE = re.compile(r"window\.pageData\s*=\s*")
_DETAIL_PAUSE_SECONDS = 1.0


def job_url(job_id: str) -> str:
    return f"{BASE_URL}/Details/{job_id}"


def parse_board(html: str) -> list[dict]:
    """Every posting on a board page. Raises if the page isn't a board, so
    a layout change is never mistaken for "everything closed"."""
    match = _PAGE_DATA_RE.search(html)
    if match is None:
        raise ValueError("no job list on the Paylocity board page")
    data, _end = json.JSONDecoder().raw_decode(html, match.end())
    jobs = data.get("Jobs")
    if not isinstance(jobs, list):
        raise ValueError("no job list on the Paylocity board page")
    return [j for j in jobs if j.get("JobId") and (j.get("JobTitle") or "").strip() and not j.get("IsInternal")]


def format_location(job: dict) -> str | None:
    """"Duluth, GA" from the address. LocationName is only a fallback: it
    is the employer's own label ("B - Duluth", "SOC Analyst I")."""
    place = job.get("JobLocation") or {}
    city, state = ((place.get(key) or "").strip() for key in ("City", "State"))
    if city:
        return f"{city}, {state}" if state else city
    return (job.get("LocationName") or "").strip() or state or None


class PaylocityFetcher(SourceFetcher):
    def __init__(
        self, client: httpx.Client | None = None, location_filter: LocationFilterSettings | None = None
    ):
        self._client = client or httpx.Client(
            headers={"User-Agent": USER_AGENT}, timeout=20, follow_redirects=True
        )
        self._location_filter = location_filter or get_settings().filters.location
        # Every open posting, before filtering: used for expiry, the
        # fetched count on the /sources page, and near misses.
        self.listed_ids: set[str] = set()
        self.listing: list[RawJob] = []

    def fetch_jobs(self, source_cfg: dict) -> list[RawJob]:
        board_url = f"{BASE_URL}/All/{source_cfg['board_token']}"
        company = source_cfg.get("name", source_cfg["board_token"])
        keywords = source_cfg.get("keywords", []) + source_cfg.get("sales_keywords", [])
        ai_keywords = source_cfg.get("ai_keywords", [])

        if not robots_allows(self._client, board_url):
            raise RobotsDisallowedError(f"{company}: robots.txt disallows {board_url}")
        response = self._client.get(board_url)
        response.raise_for_status()
        self.listing = [self._to_raw_job(job, company) for job in parse_board(response.text)]
        self.listed_ids = {job.external_id for job in self.listing}

        wanted = set(source_cfg.get("wanted_keys", ()))
        candidates = [
            job
            for job in self.listing
            if job.key in wanted
            or (
                (_title_matches_keywords(job.title, keywords) or matches_ai_title(job.title, ai_keywords))
                and matches_location(job, self._location_filter)
            )
        ]
        raw_jobs = []
        for index, job in enumerate(candidates):
            if index:
                time.sleep(_DETAIL_PAUSE_SECONDS)
            description = self._fetch_description(job.url)
            # Skipped, not stored without its text: the next run tries again.
            if description:
                job.description_raw = description
                raw_jobs.append(job)
        return raw_jobs

    @staticmethod
    def _to_raw_job(job: dict, company: str) -> RawJob:
        remote = bool(job.get("IsRemote"))
        return RawJob(
            external_id=str(job["JobId"]),
            ats_type=ATSType.PAYLOCITY,
            company=company,
            title=job["JobTitle"].strip(),
            url=job_url(str(job["JobId"])),
            location=format_location(job),
            remote=remote,
            workplace=REMOTE if remote else None,
            description_raw="",
            posted_at=parse_posted_at(job.get("PublishedDate")),
        )

    def _fetch_description(self, url: str) -> str | None:
        try:
            if not robots_allows(self._client, url):
                logger.warning("robots.txt disallows %s, skipping", url)
                return None
            response = self._client.get(url)
            response.raise_for_status()
        except Exception as exc:  # noqa: BLE001 -- one bad posting must not block the rest
            logger.warning("Paylocity detail fetch failed for %s: %s", url, exc)
            return None
        posting = extract_job_posting(response.text)
        if posting is None:
            logger.warning("No JobPosting JSON-LD on %s", url)
            return None
        return strip_html(posting.get("description") or "")
