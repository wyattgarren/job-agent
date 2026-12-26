from __future__ import annotations

import logging
import time

import httpx

from job_agent.config import LocationFilterSettings, get_settings
from job_agent.discover.base import REMOTE, RawJob, SourceFetcher
from job_agent.discover.filters import _flatten_cities, _mentions_city
from job_agent.discover.ghost import parse_posted_at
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

# Confirmed live (2026-12): UserArea.Details.HiringPath IS present in the
# response (public docs text didn't show it) -- a list of lowercase codes,
# e.g. ["fed-competitive", "fed-excepted", "public"]. So one combined
# query covers both hiring paths; is_pathways is read back from this field
# per result instead of needing a second, separate GRADUATES-only query.
_HIRING_PATH_PARAM = "PUBLIC;GRADUATES"


def _coerce_text(value) -> str:
    # Confirmed live: some Details fields (e.g. MajorDuties) can be a list
    # of strings instead of a single string, depending on the posting.
    if isinstance(value, list):
        return " ".join(str(v) for v in value if v)
    return str(value) if value else ""


def _is_pathways(details: dict) -> bool:
    hiring_paths = details.get("HiringPath") or []
    return any(str(code).lower() == "graduates" for code in hiring_paths)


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
        if self._location_filter.accept_remote_us:
            location_modes.append(({"RemoteIndicator": "True"}, True))

        merged: dict[str, RawJob] = {}
        for term in search_terms:
            for location_params, is_remote in location_modes:
                params = {
                    **term,
                    **location_params,
                    "PayGradeLow": pay_grade_low,
                    "PayGradeHigh": pay_grade_high,
                    "HiringPath": _HIRING_PATH_PARAM,
                    "ResultsPerPage": str(_RESULTS_PER_PAGE),
                }
                for item in self._run_paged_query(headers, params):
                    raw = self._to_raw_job(item, remote=is_remote, location_filter=self._location_filter)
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
        # terms/location modes -- OR the per-query flags rather than
        # keeping whichever copy was seen first. is_pathways is read from
        # the response itself now (same value regardless of which query
        # matched), but OR-merging it too is harmless and stays correct
        # if that ever changes; remote/location_prefiltered genuinely do
        # vary by which location-mode query matched.
        existing.is_pathways = existing.is_pathways or raw.is_pathways
        existing.remote = existing.remote or raw.remote
        existing.location_prefiltered = existing.location_prefiltered or raw.location_prefiltered
        existing.location_verified = existing.location_verified or raw.location_verified

    @staticmethod
    def _resolve_location(
        remote: bool, descriptor: dict, details: dict, location_filter: LocationFilterSettings
    ) -> tuple[bool, bool]:
        """(location_prefiltered, location_verified) for one non-remote-pass
        result. PositionLocationDisplay is often a useless summary string
        ("Multiple Locations", "Location Negotiable After Selection") for a
        posting that's actually open at dozens of specific sites -- the
        generic text-based matches_location() can't see past that. The real
        per-site breakdown is PositionLocation (a list of {CityName,
        CountrySubDivisionCode, ...}), confirmed live to be populated even
        for those summary-text postings. Pass if any site is in a
        configured Georgia city, or (when remote jobs are wanted) the
        posting is telework/remote eligible regardless of site (confirmed live via UserArea.Details on real
        DISA/NOAA 2210 postings). If the array is empty/missing, there's
        nothing to check either way -- pass it through unverified rather
        than silently drop a posting we simply can't evaluate."""
        if remote:
            return True, True
        locations = descriptor.get("PositionLocation") or []
        if not locations:
            return True, False
        cities = _flatten_cities(location_filter.georgia_cities)
        ga_city_match = any(
            (loc.get("CountrySubDivisionCode") or "").strip().lower() == "georgia"
            and _mentions_city((loc.get("CityName") or loc.get("LocationName") or "").lower(), cities)
            for loc in locations
        )
        telework_or_remote = bool(details.get("TeleworkEligible")) or bool(details.get("RemoteIndicator"))
        if ga_city_match or (telework_or_remote and location_filter.accept_remote_us):
            return True, True
        return False, True

    @staticmethod
    def _to_raw_job(
        item: dict, *, remote: bool, location_filter: LocationFilterSettings
    ) -> RawJob | None:
        descriptor = item.get("MatchedObjectDescriptor", {})
        external_id = item.get("MatchedObjectId")
        url = descriptor.get("PositionURI")
        if not external_id or not url:
            return None
        details = descriptor.get("UserArea", {}).get("Details", {})
        description_parts = [
            _coerce_text(descriptor.get("QualificationSummary")),
            _coerce_text(details.get("JobSummary")),
            _coerce_text(details.get("MajorDuties")),
            _coerce_text(details.get("Requirements")),
        ]
        location_prefiltered, location_verified = UsaJobsFetcher._resolve_location(
            remote, descriptor, details, location_filter
        )
        return RawJob(
            external_id=str(external_id),
            ats_type=ATSType.USAJOBS,
            company=descriptor.get("OrganizationName") or "Unknown Agency",
            title=descriptor.get("PositionTitle", ""),
            url=url,
            location=descriptor.get("PositionLocationDisplay"),
            remote=remote,
            # Telework is part-time from home, so only this flag means remote.
            workplace=REMOTE if remote or details.get("RemoteIndicator") else None,
            description_raw=strip_html(" ".join(p for p in description_parts if p)),
            location_prefiltered=location_prefiltered,
            location_verified=location_verified,
            is_pathways=_is_pathways(details),
            job_series=[
                str(cat.get("Code")) for cat in (descriptor.get("JobCategory") or []) if cat.get("Code")
            ],
            grade_low=details.get("LowGrade") or None,
            grade_high=details.get("HighGrade") or None,
            pay_plan=((descriptor.get("JobGrade") or [{}])[0].get("Code")) or None,
            posted_at=parse_posted_at(descriptor.get("PublicationStartDate")),
        )
