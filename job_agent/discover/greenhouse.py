from __future__ import annotations

import html
import re

import httpx

from job_agent.discover.base import RawJob, SourceFetcher
from job_agent.discover.ghost import parse_posted_at
from job_agent.models import ATSType

# Sent to every job site, so it holds no name or email address.
USER_AGENT = "job-agent/0.1 (personal job search tool)"
BOARD_URL_TEMPLATE = "https://boards-api.greenhouse.io/v1/boards/{board_token}/jobs"

_TAG_RE = re.compile(r"<[^>]+>")


def strip_html(raw: str) -> str:
    text = html.unescape(raw)
    text = _TAG_RE.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


class GreenhouseFetcher(SourceFetcher):
    def __init__(self, client: httpx.Client | None = None):
        self._client = client or httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=20)

    def fetch_jobs(self, source_cfg: dict) -> list[RawJob]:
        board_token = source_cfg["board_token"]
        company = source_cfg.get("name", board_token)
        url = BOARD_URL_TEMPLATE.format(board_token=board_token)

        response = self._client.get(url, params={"content": "true"})
        response.raise_for_status()
        payload = response.json()

        return [self._to_raw_job(job, company) for job in payload.get("jobs", [])]

    @staticmethod
    def _to_raw_job(job: dict, company: str) -> RawJob:
        location_name = (job.get("location") or {}).get("name")
        remote = bool(location_name and "remote" in location_name.lower())
        return RawJob(
            external_id=str(job["id"]),
            ats_type=ATSType.GREENHOUSE,
            company=company,
            title=job["title"],
            url=job["absolute_url"],
            location=location_name,
            remote=remote,
            description_raw=strip_html(job.get("content", "")),
            # first_published is the original post date. updated_at moves
            # on every edit, so it is only a fallback: it can make a
            # posting look newer than it is, never older.
            posted_at=parse_posted_at(job.get("first_published") or job.get("updated_at")),
        )
