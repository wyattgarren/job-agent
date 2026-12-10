from __future__ import annotations

import logging
import time

import httpx

from job_agent.config import LocationFilterSettings, get_settings
from job_agent.discover.base import RawJob, SourceFetcher
from job_agent.discover.filters import _flatten_cities
from job_agent.discover.greenhouse import strip_html
from job_agent.models import ATSType

logger = logging.getLogger(__name__)

SEARCH_URL = "https://data.usajobs.gov/api/Search"

# Same retryable set as pipeline.py's source-level retry -- timeouts and
# connection resets only, never a bad request/HTTP error.
_RETRYABLE_EXCEPTIONS = (httpx.TimeoutException, httpx.NetworkError)

# No numeric rate limit is published (confirmed against
# developer.usajobs.gov/guides/rate-limiting -- only row-count caps are
# documented); this is a conservative, deliberately chosen pace, not a
# documented requirement.
_QUERY_PAUSE_SECONDS = 1.0
_PAGE_PAUSE_SECONDS = 1.0

_RESULTS_PER_PAGE = 500
# 20 pages * 500/page = 10,000 rows, the documented per-query cap.
_MAX_PAGES = 20

_HIRING_PATHS = (("PUBLIC", False), ("GRADUATES", True))


class UsaJobsFetcher(SourceFetcher):
    def __init__(
        self,
        client: httpx.Client | None = None,
        location_filter: LocationFilterSettings | None = None,
    ):
        self._client = client or httpx.Client(timeout=20)
        self._location_filter = location_filter or get_settings().filters.location
        # True if credentials are missing, or if any single sub-query hit
        # the page cap -- either way this run's result set isn't "the
        # complete current listing", so run_discovery must not treat it as
        # grounds to expire anything.
        self.truncated = False

    def fetch_jobs(self, source_cfg: dict) -> list[RawJob]:
        self.truncated = False
        settings = get_settings()
        api_key = settings.usajobs_api_key
        email = settings.usajobs_email
        if not api_key or not email:
            logger.warning(
                "USAJOBS_API_KEY/USAJOBS_EMAIL not configured -- skipping USAJobs fetch"
            )
            self.truncated = True
            return []

        headers = {"Host": "data.usajobs.gov", "User-Agent": email, "Authorization-Key": api_key}

        job_category_codes = source_cfg.get("job_category_codes", [])
        search_keywords = source_cfg.get("search_keywords", [])
        pay_grade_low = source_cfg.get("pay_grade_low", "05")
        pay_grade_high = source_cfg.get("pay_grade_high", "09")
        radius_miles = source_cfg.get("radius_miles", 25)
        location_names = ";".join(_flatten_cities(self._location_filter.georgia_cities))

        search_terms: list[dict] = [{"JobCategoryCode": code} for code in job_category_codes]
        search_terms += [{"Keyword": kw} for kw in search_keywords]

        location_modes: list[tuple[dict, bool]] = []
        if location_names:
            location_modes.append(({"LocationName": location_names, "Radius": str(radius_miles)}, False))
        location_modes.append(({"RemoteIndicator": "True"}, True))

        merged: dict[str, RawJob] = {}
        for term in search_terms:
            for location_params, is_remote in location_modes:
                for hiring_path, is_pathways in _HIRING_PATHS:
                    params = {
                        **term,
                        **location_params,
                        "PayGradeLow": pay_grade_low,
                        "PayGradeHigh": pay_grade_high,
                        "HiringPath": hiring_path,
                        "ResultsPerPage": str(_RESULTS_PER_PAGE),
                    }
                    for item in self._run_paged_query(headers, params):
                        raw = self._to_raw_job(item, remote=is_remote, is_pathways=is_pathways)
                        if raw is not None:
                            self._merge(merged, raw)
                    time.sleep(_QUERY_PAUSE_SECONDS)

        return list(merged.values())

    def _run_paged_query(self, headers: dict, params: dict) -> list[dict]:
        items: list[dict] = []
        page = 1
        while page <= _MAX_PAGES:
            data = self._get_with_retry(headers, {**params, "Page": str(page)})
            result = data.get("SearchResult", {})
            page_items = result.get("SearchResultItems", [])
            if not page_items:
                break
            items.extend(page_items)
            num_pages = int(result.get("UserArea", {}).get("NumberOfPages") or 1)
            if page >= num_pages:
                break
            page += 1
            time.sleep(_PAGE_PAUSE_SECONDS)
        else:
            self.truncated = True
        return items

    def _get_with_retry(self, headers: dict, params: dict) -> dict:
        # One retry, immediate, for a timeout/connection reset only. A
        # second failure (of any kind) propagates all the way out of
        # fetch_jobs -- never return a partial result set assembled from
        # only some of the queries, since run_discovery's expiry-diff
        # would treat that as "everything currently live" and wrongly
        # expire real postings from whichever queries failed.
        try:
            return self._get(headers, params)
        except _RETRYABLE_EXCEPTIONS as exc:
            logger.warning("USAJobs query failed (%s) -- retrying once", exc)
            return self._get(headers, params)

    def _get(self, headers: dict, params: dict) -> dict:
        response = self._client.get(SEARCH_URL, headers=headers, params=params)
        response.raise_for_status()
        return response.json()

    @staticmethod
    def _merge(merged: dict[str, RawJob], raw: RawJob) -> None:
        existing = merged.get(raw.external_id)
        if existing is None:
            merged[raw.external_id] = raw
            return
        # The same posting can legitimately appear under multiple search
        # terms/location modes/hiring paths -- OR the per-query flags
        # rather than keeping whichever copy was seen first, so e.g. a job
        # seen once under HiringPath=GRADUATES stays Pathways-tagged even
        # if also seen under HiringPath=PUBLIC.
        existing.is_pathways = existing.is_pathways or raw.is_pathways
        existing.remote = existing.remote or raw.remote
        existing.location_prefiltered = existing.location_prefiltered or raw.location_prefiltered

    @staticmethod
    def _to_raw_job(item: dict, *, remote: bool, is_pathways: bool) -> RawJob | None:
        descriptor = item.get("MatchedObjectDescriptor", {})
        external_id = item.get("MatchedObjectId")
        url = descriptor.get("PositionURI")
        if not external_id or not url:
            return None
        details = descriptor.get("UserArea", {}).get("Details", {})
        description_parts = [
            descriptor.get("QualificationSummary") or "",
            details.get("JobSummary") or "",
            details.get("MajorDuties") or "",
            details.get("Requirements") or "",
        ]
        return RawJob(
            external_id=str(external_id),
            ats_type=ATSType.USAJOBS,
            company=descriptor.get("OrganizationName") or "Unknown Agency",
            title=descriptor.get("PositionTitle", ""),
            url=url,
            location=descriptor.get("PositionLocationDisplay"),
            remote=remote,
            description_raw=strip_html(" ".join(p for p in description_parts if p)),
            # A remote-pass result's eligibility was already decided by
            # construction (we asked for RemoteIndicator=True); the
            # generic location text check doesn't apply to it. A
            # location-mode result's PositionLocationDisplay is normal
            # "City, ST" free text, so the generic check still runs.
            location_prefiltered=remote,
            is_pathways=is_pathways,
        )
