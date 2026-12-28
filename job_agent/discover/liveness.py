from __future__ import annotations

import logging
import re
from urllib.parse import urlparse

import httpx
from sqlmodel import Session

from job_agent.config import Settings, load_sources
from job_agent.discover.ashby import BOARD_URL_TEMPLATE as ASHBY_BOARD_URL_TEMPLATE
from job_agent.discover.ashby import ashby_job_id
from job_agent.discover.greenhouse import USER_AGENT
from job_agent.discover.himalayas import JOB_URL as HIMALAYAS_JOB_URL
from job_agent.discover.icims import extract_job_posting, iframe_url, robots_allows
from job_agent.discover.jazzhr import job_description as jazzhr_description
from job_agent.discover.paylocity import CLOSED_RE as PAYLOCITY_CLOSED_RE
from job_agent.discover.smartrecruiters import API_BASE as SMARTRECRUITERS_API_BASE
from job_agent.discover.successfactors import extract_posting as extract_csb_posting
from job_agent.discover.workday import _parse_workday_base_url
from job_agent.models import ATSType, Job, JobState
from job_agent.transitions import transition

logger = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 10


def check_greenhouse_alive(client: httpx.Client, board_token: str, external_id: str) -> bool | None:
    url = f"https://boards-api.greenhouse.io/v1/boards/{board_token}/jobs/{external_id}"
    try:
        response = client.get(url, timeout=_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 -- a network problem is not proof it's gone
        logger.warning("Liveness check failed for %s: %s", url, exc)
        return None
    if response.status_code == 404:
        return False
    if response.is_success:
        return True
    logger.warning("Liveness check for %s returned unexpected status %d", url, response.status_code)
    return None


def check_lever_alive(client: httpx.Client, board_token: str, external_id: str) -> bool | None:
    url = f"https://api.lever.co/v0/postings/{board_token}/{external_id}?mode=json"
    try:
        response = client.get(url, timeout=_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Liveness check failed for %s: %s", url, exc)
        return None
    if response.status_code == 404:
        return False
    if response.is_success:
        return True
    logger.warning("Liveness check for %s returned unexpected status %d", url, response.status_code)
    return None


def check_workday_alive(client: httpx.Client, board_token: str, job_url: str) -> bool | None:
    host, _site, cxs_base = _parse_workday_base_url(board_token)
    parsed = urlparse(job_url)
    if parsed.netloc != host:
        # A custom externalUrl was set for this posting -- can't
        # reliably reconstruct the detail-endpoint path from it, so
        # there's nothing to check. Inconclusive, not proof of anything.
        logger.warning("Cannot derive a Workday detail path for %s (host mismatch)", job_url)
        return None
    url = f"{cxs_base}{parsed.path}"
    try:
        response = client.get(url, timeout=_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Liveness check failed for %s: %s", url, exc)
        return None
    if response.status_code == 404:
        return False
    if not response.is_success:
        logger.warning("Liveness check for %s returned unexpected status %d", url, response.status_code)
        return None
    try:
        data = response.json()
    except ValueError:
        logger.warning("Liveness check for %s returned non-JSON response", url)
        return None
    return "jobPostingInfo" in data


def check_ashby_alive(client: httpx.Client, board_token: str, external_id: str) -> bool | None:
    """Ashby's public API has no per-posting endpoint, so re-read the
    board (one small request) and look for the posting's id."""
    url = ASHBY_BOARD_URL_TEMPLATE.format(board_token=board_token)
    try:
        response = client.get(url, timeout=_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Liveness check failed for %s: %s", url, exc)
        return None
    if response.status_code == 404:
        # The whole board is gone (or renamed) -- that's a config problem,
        # not proof this one posting closed.
        logger.warning("Ashby board %s returned 404", board_token)
        return None
    if not response.is_success:
        logger.warning("Liveness check for %s returned unexpected status %d", url, response.status_code)
        return None
    try:
        jobs = response.json().get("jobs", [])
    except ValueError:
        logger.warning("Liveness check for %s returned non-JSON response", url)
        return None
    return any(ashby_job_id(job) == external_id and job.get("isListed") is not False for job in jobs)


def check_smartrecruiters_alive(client: httpx.Client, board_token: str, external_id: str) -> bool | None:
    url = f"{SMARTRECRUITERS_API_BASE.format(company=board_token)}/{external_id}"
    try:
        response = client.get(url, timeout=_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Liveness check failed for %s: %s", url, exc)
        return None
    if response.status_code == 404:
        return False
    if response.is_success:
        return True
    logger.warning("Liveness check for %s returned unexpected status %d", url, response.status_code)
    return None


def check_icims_alive(client: httpx.Client, job_url: str) -> bool | None:
    """iCIMS answers a closed posting with HTTP 410 (checked live 2026-12-17),
    and an open one with a page carrying JobPosting JSON-LD."""
    url = iframe_url(job_url)
    try:
        if not robots_allows(client, url):
            logger.warning("robots.txt disallows %s; skipping liveness check", url)
            return None
        response = client.get(url, timeout=_TIMEOUT_SECONDS, follow_redirects=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Liveness check failed for %s: %s", url, exc)
        return None
    if response.status_code in (404, 410):
        return False
    if not response.is_success:
        logger.warning("Liveness check for %s returned unexpected status %d", url, response.status_code)
        return None
    if extract_job_posting(response.text) is not None:
        return True
    # A 200 without the JSON-LD is more likely a page-layout change than a
    # closed posting, so don't expire on it.
    logger.warning("Liveness check for %s found no JobPosting data", url)
    return None


_CSB_FILLED_RE = re.compile(r"this position has been filled|job is no longer available", re.IGNORECASE)


def check_successfactors_alive(client: httpx.Client, job_url: str) -> bool | None:
    """A closed SuccessFactors posting still answers 200, but with "Sorry,
    this position has been filled." and no JobPosting microdata (checked
    live on careers.aflac.com 2026-12-21)."""
    try:
        if not robots_allows(client, job_url):
            logger.warning("robots.txt disallows %s; skipping liveness check", job_url)
            return None
        response = client.get(job_url, timeout=_TIMEOUT_SECONDS, follow_redirects=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Liveness check failed for %s: %s", job_url, exc)
        return None
    if response.status_code in (404, 410):
        return False
    if not response.is_success:
        logger.warning("Liveness check for %s returned unexpected status %d", job_url, response.status_code)
        return None
    if extract_csb_posting(response.text) is not None:
        return True
    if _CSB_FILLED_RE.search(response.text):
        return False
    logger.warning("Liveness check for %s found no JobPosting data", job_url)
    return None


def check_paylocity_alive(client: httpx.Client, job_url: str) -> bool | None:
    """A closed Paylocity posting still answers 200, but says the job isn't
    active (checked live 2026-12-27)."""
    try:
        if not robots_allows(client, job_url):
            logger.warning("robots.txt disallows %s; skipping liveness check", job_url)
            return None
        response = client.get(job_url, timeout=_TIMEOUT_SECONDS, follow_redirects=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Liveness check failed for %s: %s", job_url, exc)
        return None
    if response.status_code in (404, 410):
        return False
    if not response.is_success:
        logger.warning("Liveness check for %s returned unexpected status %d", job_url, response.status_code)
        return None
    if extract_job_posting(response.text) is not None:
        return True
    if PAYLOCITY_CLOSED_RE.search(response.text):
        return False
    logger.warning("Liveness check for %s found no JobPosting data", job_url)
    return None


def check_jazzhr_alive(client: httpx.Client, job_url: str) -> bool | None:
    """JazzHR answers 410 for a posting id it doesn't list (checked live on
    mckenneys.applytojob.com 2026-12-27)."""
    try:
        if not robots_allows(client, job_url):
            logger.warning("robots.txt disallows %s; skipping liveness check", job_url)
            return None
        response = client.get(job_url, timeout=_TIMEOUT_SECONDS, follow_redirects=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Liveness check failed for %s: %s", job_url, exc)
        return None
    if response.status_code in (404, 410):
        return False
    if response.is_success and jazzhr_description(response.text):
        return True
    logger.warning("Liveness check for %s found no job (status %d)", job_url, response.status_code)
    return None


def check_himalayas_alive(client: httpx.Client, external_id: str) -> bool | None:
    """Himalayas answers 200 for an open job, 410 for a closed one and 404
    for one it no longer has (himalayas.app/api)."""
    company, _, slug = external_id.partition("/")
    url = HIMALAYAS_JOB_URL.format(company=company, slug=slug)
    try:
        response = client.get(url, timeout=_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Liveness check failed for %s: %s", url, exc)
        return None
    if response.status_code in (404, 410):
        return False
    if response.is_success:
        return True
    logger.warning("Liveness check for %s returned unexpected status %d", url, response.status_code)
    return None


def check_job_alive(job: Job, client: httpx.Client | None = None) -> bool | None:
    if job.ats_type == ATSType.HIMALAYAS:
        # job.company is the real employer, not a sources.yaml name.
        with httpx.Client(headers={"User-Agent": USER_AGENT}) as own_client:
            return check_himalayas_alive(client or own_client, job.external_id)

    sources_by_name = {s["name"]: s for s in load_sources().get("sources", [])}
    source_cfg = sources_by_name.get(job.company)
    if source_cfg is None:
        logger.warning("No sources.yaml entry for company %r; cannot check liveness", job.company)
        return None

    owns_client = client is None
    client = client or httpx.Client(headers={"User-Agent": USER_AGENT})
    try:
        board_token = source_cfg["board_token"]
        if job.ats_type == ATSType.GREENHOUSE:
            return check_greenhouse_alive(client, board_token, job.external_id)
        if job.ats_type == ATSType.LEVER:
            return check_lever_alive(client, board_token, job.external_id)
        if job.ats_type == ATSType.ASHBY:
            return check_ashby_alive(client, board_token, job.external_id)
        if job.ats_type == ATSType.SMARTRECRUITERS:
            return check_smartrecruiters_alive(client, board_token, job.external_id)
        if job.ats_type == ATSType.WORKDAY:
            return check_workday_alive(client, board_token, job.url)
        if job.ats_type == ATSType.ICIMS:
            return check_icims_alive(client, job.url)
        if job.ats_type == ATSType.SUCCESSFACTORS:
            return check_successfactors_alive(client, job.url)
        if job.ats_type == ATSType.PAYLOCITY:
            return check_paylocity_alive(client, job.url)
        if job.ats_type == ATSType.JAZZHR:
            return check_jazzhr_alive(client, job.url)
        if job.ats_type == ATSType.ONEUSG:
            # A posting page needs a PeopleSoft session first, and a
            # closed one has no known marker yet. Each run's full listing
            # already expires delisted jobs (pipeline._missing_from_fetch).
            return None
        if job.ats_type == ATSType.RSS:
            # The job's URL is a news post, which stays up after the
            # opening closes, so there's nothing reliable to check.
            return None
        logger.warning("No liveness check implemented for ATS type %s", job.ats_type)
        return None
    finally:
        if owns_client:
            client.close()


def expire_if_dead(session: Session, settings: Settings, job: Job, client: httpx.Client | None = None) -> bool:
    """Cheap liveness check right before spending real effort (tailoring)
    on a job. Returns True (and transitions the job to EXPIRED) only on a
    confirmed-gone result;
    a network error/timeout or an unresolvable source is left exactly
    as-is -- not proof of anything, per check_job_alive's contract."""
    alive = check_job_alive(job, client)
    if alive is False:
        transition(session, job, JobState.EXPIRED, f"no longer listed on {job.company}", settings)
        return True
    return False
