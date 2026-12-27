"""JazzHR career pages (<company>.applytojob.com), used by many small and
mid-size employers.

Two public pages, no login (checked live on mckenneys.applytojob.com
2026-12-27). robots.txt there only disallows ``/cb``; it is also read at
runtime (see ``robots_allows``), so a rule added later is obeyed:

1. ``/apply`` -- one request lists every open posting with its title, link
   and location (44 at McKenney's when checked, all on one page).
2. ``/apply/<id>/<title-slug>`` -- the posting page, with the description
   in ``<div id="job-description">``. Only postings whose title and
   location already match get this call, one at a time with a pause. A
   closed or unknown posting returns HTTP 410.

Neither page gives a posted date, so these jobs have an unknown age and
the age filter can't drop an old one.
"""

from __future__ import annotations

import logging
import re
import time
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import httpx

from job_agent.config import LocationFilterSettings, get_settings
from job_agent.discover.base import RawJob, SourceFetcher
from job_agent.discover.filters import (
    matches_ai_title,
    matches_location,
    mentions_remote,
    title_phrases,
)
from job_agent.discover.greenhouse import USER_AGENT
from job_agent.discover.icims import RobotsDisallowedError, _title_matches_keywords, robots_allows
from job_agent.discover.successfactors import element_text
from job_agent.models import ATSType

logger = logging.getLogger(__name__)

_JOB_PATH_RE = re.compile(r"^/apply/(\w+)/[^/]+/?$")
_DETAIL_PAUSE_SECONDS = 1.0


class _JobList(HTMLParser):
    """Collects {url, title, location} from the /apply page. Each posting
    is a link to /apply/<id>/<slug>, followed by a map-marker icon and the
    location text. Department headings and other links are ignored."""

    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self._base_url = base_url
        self._field: str | None = None  # which field the current text belongs to
        self.postings: list[dict] = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "a":
            url = urljoin(f"{self._base_url}/", attributes.get("href") or "").split("?", 1)[0]
            match = _JOB_PATH_RE.match(urlparse(url).path)
            if match and urlparse(url).netloc == urlparse(self._base_url).netloc:
                self.postings.append({"id": match.group(1), "url": url, "title": "", "location": ""})
                self._field = "title"
        elif tag == "i" and self.postings and "fa-map-marker" in (attributes.get("class") or ""):
            self._field = "location"

    def handle_endtag(self, tag):
        if tag in ("a", "li"):
            self._field = None

    def handle_data(self, data):
        if self._field:
            self.postings[-1][self._field] += data


def parse_job_list(page: str, base_url: str) -> list[dict]:
    """[{id, url, title, location}] for every posting on the /apply page."""
    parser = _JobList(base_url)
    parser.feed(page)
    parser.close()
    postings: dict[str, dict] = {}
    for posting in parser.postings:
        for field in ("title", "location"):
            posting[field] = re.sub(r"\s+", " ", posting[field]).strip()
        if posting["title"]:
            postings.setdefault(posting["id"], posting)
    return list(postings.values())


def job_description(page: str) -> str:
    """The posting page's description as plain text, or "" without one."""
    return element_text(page, "id", "job-description")


class JazzHrFetcher(SourceFetcher):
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
        base_url = source_cfg["board_token"].rstrip("/")
        company = source_cfg.get("name", base_url)
        keywords = title_phrases(source_cfg)
        ai_keywords = source_cfg.get("ai_keywords", [])

        list_url = f"{base_url}/apply"
        if not robots_allows(self._client, list_url):
            # Raise rather than return [] so the run is recorded as an
            # error and no stored job is expired as "gone".
            raise RobotsDisallowedError(f"{company}: robots.txt disallows {list_url}")
        response = self._client.get(list_url)
        response.raise_for_status()
        postings = parse_job_list(response.text, base_url)
        if not postings:
            # Far more likely an outage page or a layout change than
            # "every job closed"; don't expire stored jobs on it.
            raise ValueError(f"{company}: JazzHR page listed no jobs")
        self.listing = [self._to_raw_job(posting, company) for posting in postings]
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
        raw_jobs: list[RawJob] = []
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
    def _to_raw_job(posting: dict, company: str) -> RawJob:
        return RawJob(
            external_id=posting["id"],
            ats_type=ATSType.JAZZHR,
            company=company,
            title=posting["title"],
            url=posting["url"],
            location=posting["location"] or None,
            remote=mentions_remote(posting["location"]),
            description_raw="",
        )

    def _fetch_description(self, url: str) -> str | None:
        try:
            if not robots_allows(self._client, url):
                logger.warning("robots.txt disallows %s, skipping", url)
                return None
            response = self._client.get(url)
            if response.status_code in (404, 410):
                return None  # closed since the list was read
            response.raise_for_status()
        except Exception as exc:  # noqa: BLE001 -- one bad posting must not block the rest
            logger.warning("JazzHR detail fetch failed for %s: %s", url, exc)
            return None
        description = job_description(response.text)
        if not description:
            logger.warning("No job description on %s", url)
        return description or None
