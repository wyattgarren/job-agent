from __future__ import annotations

import httpx

from job_agent.discover.base import RawJob, SourceFetcher, parse_workplace
from job_agent.discover.ghost import parse_posted_at
from job_agent.discover.greenhouse import USER_AGENT, strip_html
from job_agent.models import ATSType

POSTINGS_URL_TEMPLATE = "https://api.lever.co/v0/postings/{company}?mode=json"


class LeverFetcher(SourceFetcher):
    def __init__(self, client: httpx.Client | None = None):
        self._client = client or httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=20)

    def fetch_jobs(self, source_cfg: dict) -> list[RawJob]:
        board_token = source_cfg["board_token"]
        company = source_cfg.get("name", board_token)
        url = POSTINGS_URL_TEMPLATE.format(company=board_token)

        response = self._client.get(url)
        response.raise_for_status()
        postings = response.json()  # Lever returns a bare list, not {"jobs": [...]}

        return [self._to_raw_job(job, company) for job in postings]

    @staticmethod
    def _to_raw_job(job: dict, company: str) -> RawJob:
        categories = job.get("categories") or {}
        location_name = categories.get("location")
        remote = job.get("workplaceType") == "remote" or bool(
            location_name and "remote" in location_name.lower()
        )
        description = job.get("descriptionPlain") or strip_html(job.get("description", ""))
        return RawJob(
            external_id=str(job["id"]),
            ats_type=ATSType.LEVER,
            company=company,
            title=job["text"],
            url=job["hostedUrl"],
            location=location_name,
            remote=remote,
            workplace=parse_workplace(job.get("workplaceType")),
            description_raw=description,
            posted_at=parse_posted_at(job.get("createdAt")),  # epoch ms
        )
