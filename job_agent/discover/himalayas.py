"""Remote jobs from many employers, through Himalayas' public jobs API.

Every other source is one employer's own board. Himalayas
(himalayas.app/api) lists remote jobs from thousands of companies, so one
source reaches small IT service firms we'd never add by hand. The API
needs no key or login, and clause 113 of its terms (read 2026-12-25)
allows using it in your own app if you:
- send people to its applicationLink unchanged, so that is each job's URL;
- name Himalayas with a visible link (the job page does);
- remove closed jobs (pipeline._expire_closed_himalayas_jobs does).

A run sends each of the source's ``search_queries`` for each of its
``seniority`` levels, newest first. That is a sample of recent jobs, never
a full list, so every fetch is ``truncated`` and a job missing from it is
checked on its own instead of being treated as closed.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import httpx

from job_agent.discover.base import REMOTE, RawJob, SourceFetcher
from job_agent.discover.filters import _OTHER_STATE_NAMES, classify_track
from job_agent.discover.ghost import parse_posted_at
from job_agent.discover.greenhouse import USER_AGENT, strip_html
from job_agent.models import ATSType

logger = logging.getLogger(__name__)

SEARCH_URL = "https://himalayas.app/jobs/api/search"
JOB_URL = "https://himalayas.app/jobs/api/companies/{company}/jobs/{slug}"
_PAUSE_SECONDS = 1.0
_DEFAULT_MAX_PAGES = 2
# Past this age the ghost filter would drop the posting anyway.
_OLDEST_DAYS = 60

# "You must live in one of these states: Arizona, California, ..."
_STATE_LIST_INTRO_RE = re.compile(
    r"(?:reside|live|located|based|hiring|hire|eligible|open)\b[^.:]{0,80}\bstates?\b[^.:]{0,40}:", re.IGNORECASE
)
_STATE_NAME_RE = re.compile(r"\b(?:" + "|".join(_OTHER_STATE_NAMES) + r")\b")
_STATE_CODE_RE = re.compile(r"\b(?:A[KLRZ]|C[AOT]|D[CE]|FL|HI|I[ADLN]|K[SY]|LA|M[ADEINOST]|N[CDEHJMVY]|O[HKR]|PA|RI|S[CD]|T[NX]|UT|V[AT]|W[AIVY])\b")
# The name in any case, but the code only in capitals.
_GEORGIA_RE = re.compile(r"\bGA\b|\b(?i:Georgia)\b")


def excludes_georgia(description: str) -> bool:
    """True if the posting lists the states it hires in and Georgia isn't
    one of them. Needs three other states, so a passing mention of one or
    two places never drops a job."""
    for intro in _STATE_LIST_INTRO_RE.finditer(description):
        listed = description[intro.end() : intro.end() + 500]
        others = set(_STATE_NAME_RE.findall(listed.lower())) | set(_STATE_CODE_RE.findall(listed))
        if len(others) >= 3 and not _GEORGIA_RE.search(listed):
            return True
    return False


def himalayas_job_id(guid: str) -> str | None:
    """"<company>/<job>" from a posting's guid, the two parts the
    single-job endpoint needs."""
    parts = urlparse(guid or "").path.strip("/").split("/")
    if len(parts) == 4 and parts[0] == "companies" and parts[2] == "jobs":
        return f"{parts[1]}/{parts[3]}"
    return None


class HimalayasFetcher(SourceFetcher):
    def __init__(self, client: httpx.Client | None = None):
        self._client = client or httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=20)
        # Always True: see the module docstring.
        self.truncated = True
        # Every posting seen, before filtering, so the /sources page shows
        # a live feed even in a run where nothing matches.
        self.listed_ids: set[str] = set()

    def fetch_jobs(self, source_cfg: dict) -> list[RawJob]:
        max_pages = source_cfg.get("max_pages", _DEFAULT_MAX_PAGES)
        skipped_companies = {c.lower() for c in source_cfg.get("exclude_companies", [])}
        found: dict[str, RawJob] = {}
        for query in source_cfg["search_queries"]:
            for seniority in source_cfg.get("seniority", ["Entry-level"]):
                try:
                    postings = self._search(query, seniority, max_pages)
                except httpx.HTTPStatusError as exc:
                    # Over the request limit: stop asking, keep what we have.
                    if exc.response.status_code == 429 and self.listed_ids:
                        logger.warning("Himalayas rate limit reached; keeping this run's results so far")
                        return list(found.values())
                    raise
                for posting in postings:
                    raw = self._to_raw_job(posting)
                    if raw is None:
                        continue
                    self.listed_ids.add(raw.external_id)
                    if raw.company.lower() not in skipped_companies and self._wanted(raw, source_cfg):
                        found[raw.external_id] = raw
        return list(found.values())

    def _search(self, query: str, seniority: str, max_pages: int) -> list[dict]:
        cutoff = datetime.now(UTC) - timedelta(days=_OLDEST_DAYS)
        postings: list[dict] = []
        for page in range(1, max_pages + 1):
            params = {"q": query, "country": "US", "seniority": seniority, "sort": "recent", "page": page}
            response = self._client.get(SEARCH_URL, params=params)
            response.raise_for_status()
            batch = response.json().get("jobs") or []
            postings.extend(batch)
            time.sleep(_PAUSE_SECONDS)
            oldest = _posted_at(batch[-1]) if batch else None
            if not batch or (oldest and oldest < cutoff):
                break
        return postings

    @staticmethod
    def _wanted(raw: RawJob, source_cfg: dict) -> bool:
        """Title only. The pipeline's filter also reads the description of
        vague titles like "Customer Service Representative", which is fine
        for one employer's board but lets in call-center jobs by the dozen
        across a whole job site."""
        track = classify_track(
            raw,
            source_cfg.get("keywords", []),
            [],
            source_cfg.get("sales_keywords", []),
            source_cfg.get("ai_keywords", []),
        )
        return track is not None and not excludes_georgia(raw.description_raw)

    @staticmethod
    def _to_raw_job(posting: dict) -> RawJob | None:
        external_id = himalayas_job_id(posting.get("guid", ""))
        url = posting.get("applicationLink")
        title = (posting.get("title") or "").strip()
        company = (posting.get("companyName") or "").strip()
        if not (external_id and url and title and company):
            return None
        # Countries, not states: "Georgia" here is the country. An empty
        # list means the job is open worldwide.
        countries = posting.get("locationRestrictions") or []
        if countries and "United States" not in countries:
            return None
        return RawJob(
            external_id=external_id,
            ats_type=ATSType.HIMALAYAS,
            company=company,
            title=title,
            url=url,
            location="Remote, United States" if countries else "Remote",
            remote=True,
            workplace=REMOTE,
            description_raw=strip_html(posting.get("description") or ""),
            posted_at=_posted_at(posting),
        )


def _posted_at(posting: dict) -> datetime | None:
    # Seconds since 1970; parse_posted_at expects milliseconds.
    seconds = posting.get("pubDate")
    return parse_posted_at(seconds * 1000) if isinstance(seconds, (int, float)) else None
