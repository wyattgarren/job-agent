from __future__ import annotations

import httpx

from job_agent.discover.base import RawJob, SourceFetcher, parse_workplace
from job_agent.discover.ghost import parse_posted_at
from job_agent.discover.greenhouse import USER_AGENT, strip_html
from job_agent.models import ATSType

# Ashby's public Job Postings API: no key, no login, one request per board.
# https://developers.ashbyhq.com/docs/public-job-posting-api
BOARD_URL_TEMPLATE = "https://api.ashbyhq.com/posting-api/job-board/{board_token}"


def ashby_job_id(job: dict) -> str | None:
    """A posting's stable id. The API returns `id` on each job, but the
    public docs don't list it, so fall back to the UUID at the end of the
    hosted jobUrl (https://jobs.ashbyhq.com/<board>/<uuid>), which is the
    same value."""
    if job.get("id"):
        return str(job["id"])
    job_url = (job.get("jobUrl") or "").split("?")[0].rstrip("/")
    tail = job_url.rsplit("/", 1)[-1] if job_url else ""
    return tail or None


def ashby_location(job: dict) -> str | None:
    """The primary location plus any secondary ones, joined so the
    pipeline's location filter sees every city a posting is open in (a
    remote-first posting often lists Atlanta only as a secondary site)."""
    names = [job.get("location")]
    names += [loc.get("location") for loc in job.get("secondaryLocations") or []]
    unique = [n for i, n in enumerate(names) if n and n not in names[:i]]
    return "; ".join(unique) or None


class AshbyFetcher(SourceFetcher):
    def __init__(self, client: httpx.Client | None = None):
        self._client = client or httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=20)

    def fetch_jobs(self, source_cfg: dict) -> list[RawJob]:
        board_token = source_cfg["board_token"]
        company = source_cfg.get("name", board_token)
        url = BOARD_URL_TEMPLATE.format(board_token=board_token)

        response = self._client.get(url, params={"includeCompensation": "false"})
        response.raise_for_status()
        payload = response.json()

        raw_jobs = []
        for job in payload.get("jobs", []):
            # isListed=false means "reachable by direct link only" -- the
            # company chose not to advertise it, so neither do we.
            if job.get("isListed") is False:
                continue
            raw = self._to_raw_job(job, company)
            if raw is not None:
                raw_jobs.append(raw)
        return raw_jobs

    @staticmethod
    def _to_raw_job(job: dict, company: str) -> RawJob | None:
        external_id = ashby_job_id(job)
        url = job.get("jobUrl")
        if not external_id or not url or not job.get("title"):
            return None
        location = ashby_location(job)
        # Ashby sets isRemote for Hybrid too, so trust workplaceType when
        # it's there -- a hybrid Atlanta job is not a remote job.
        workplace = job.get("workplaceType")
        if workplace:
            remote = workplace == "Remote"
        else:
            remote = bool(job.get("isRemote")) or bool(location and "remote" in location.lower())
        description = job.get("descriptionPlain") or strip_html(job.get("descriptionHtml", ""))
        return RawJob(
            external_id=external_id,
            ats_type=ATSType.ASHBY,
            company=company,
            title=job["title"],
            url=url,
            location=location,
            remote=remote,
            workplace=parse_workplace(workplace),
            description_raw=description,
            posted_at=parse_posted_at(job.get("publishedAt")),
        )
