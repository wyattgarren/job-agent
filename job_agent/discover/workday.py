from __future__ import annotations

import logging
import re
import time
from urllib.parse import urlparse

import httpx

from job_agent.config import LocationFilterSettings, get_settings
from job_agent.discover.base import RawJob, SourceFetcher
from job_agent.discover.filters import matches_location
from job_agent.discover.greenhouse import USER_AGENT, strip_html
from job_agent.models import ATSType

logger = logging.getLogger(__name__)

# Verified live: Workday's CXS API rejects limit > 20 with a 400 (tried
# 50, 100 -- both rejected; 20 is accepted).
# List-endpoint paging cap only -- doesn't affect detail-call cost,
# since only postings that already pass the title + location pre-filter
# ever get a detail call.
LIST_PAGE_SIZE = 20
MAX_POSTINGS = 1500
_PAGE_PAUSE_SECONDS = 0.3
_DETAIL_PAUSE_SECONDS = 0.3

_MULTI_LOCATION_RE = re.compile(r"^\d+\s+Locations?$", re.IGNORECASE)


def _parse_workday_base_url(url: str) -> tuple[str, str, str]:
    """Returns (host, site, cxs_base_url). host is e.g.
    "wellstar.wd1.myworkdayjobs.com", site is e.g. "wellstarcareers". The
    tenant (first host label) and site together build the /wday/cxs/
    path Workday's CXS API expects -- verified live against a real board
    (wellstar.wd1.myworkdayjobs.com/wellstarcareers)."""
    parsed = urlparse(url)
    host = parsed.netloc
    tenant = host.split(".")[0]
    site = parsed.path.strip("/").split("/")[-1]
    cxs_base = f"https://{host}/wday/cxs/{tenant}/{site}"
    return host, site, cxs_base


def _title_matches_keywords(title: str, keywords: list[str]) -> bool:
    """Whole-word match, not substring -- a bare "IT" keyword must not
    match "Unit" or "Security". Workday's own searchText is fuzzy/
    stemmed and unusable for this (verified live: "help desk" -> 0
    results on a board with real IT roles; "support" -> 1108/1108,
    effectively everything), so this is a plain local word-boundary
    check against the same keyword list every other source uses."""
    title_lower = title.lower()
    return any(re.search(rf"\b{re.escape(kw.lower())}\b", title_lower) for kw in keywords)


def _is_location_placeholder(locations_text: str) -> bool:
    return bool(_MULTI_LOCATION_RE.match((locations_text or "").strip()))


def _is_remote_text(location_text: str) -> bool:
    return bool(location_text) and "remote" in location_text.lower()


def _location_job_stub(location_text: str | None) -> RawJob:
    return RawJob(
        external_id="",
        ats_type=ATSType.WORKDAY,
        company="",
        title="",
        url="",
        location=location_text,
        remote=_is_remote_text(location_text or ""),
        description_raw="",
    )


class WorkdayFetcher(SourceFetcher):
    def __init__(
        self,
        client: httpx.Client | None = None,
        location_filter: LocationFilterSettings | None = None,
    ):
        self._client = client or httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=20)
        # Constructor-injectable for tests, same pattern as `client` --
        # fetch_jobs(source_cfg) itself can't take new params without
        # breaking the shared SourceFetcher interface, so this is read
        # from global settings by default instead of being passed in.
        self._location_filter = location_filter or get_settings().filters.location

    def fetch_jobs(self, source_cfg: dict) -> list[RawJob]:
        base_url = source_cfg["board_token"]
        company = source_cfg.get("name", base_url)
        keywords = source_cfg.get("keywords", [])
        host, site, cxs_base = _parse_workday_base_url(base_url)

        listings = self._list_postings(cxs_base)

        candidates: list[dict] = []
        for posting in listings:
            if not _title_matches_keywords(posting["title"], keywords):
                continue
            locations_text = posting.get("locationsText", "")
            if _is_location_placeholder(locations_text):
                candidates.append(posting)
                continue
            if matches_location(_location_job_stub(locations_text), self._location_filter):
                candidates.append(posting)

        raw_jobs: list[RawJob] = []
        for posting in candidates:
            detail = self._fetch_detail(cxs_base, posting["externalPath"])
            if detail is None:
                continue
            info = detail.get("jobPostingInfo", {})
            location_text = info.get("location") or posting.get("locationsText")
            if _is_location_placeholder(posting.get("locationsText", "")):
                if not matches_location(_location_job_stub(location_text), self._location_filter):
                    continue
            raw_jobs.append(
                RawJob(
                    external_id=info.get("jobReqId") or posting["externalPath"],
                    ats_type=ATSType.WORKDAY,
                    company=company,
                    title=posting["title"],
                    url=info.get("externalUrl") or f"https://{host}{posting['externalPath']}",
                    location=location_text,
                    remote=_is_remote_text(location_text or ""),
                    description_raw=strip_html(info.get("jobDescription", "")),
                )
            )
            time.sleep(_DETAIL_PAUSE_SECONDS)

        return raw_jobs

    def list_candidates(self, source_cfg: dict) -> list[dict]:
        """List-endpoint-only scan: title + locationsText pre-filter,
        no detail calls. A multi-location placeholder (e.g. "2
        Locations") is reported as-is ("multi-location") rather than
        resolved via a detail fetch -- for diagnostic/dry-run use where
        the real description isn't needed and the detail-call cost
        isn't worth paying."""
        base_url = source_cfg["board_token"]
        company = source_cfg.get("name", base_url)
        keywords = source_cfg.get("keywords", [])
        host, _site, cxs_base = _parse_workday_base_url(base_url)

        candidates: list[dict] = []
        for posting in self._list_postings(cxs_base):
            if not _title_matches_keywords(posting["title"], keywords):
                continue
            locations_text = posting.get("locationsText", "")
            if _is_location_placeholder(locations_text):
                location_display = "multi-location"
            else:
                if not matches_location(_location_job_stub(locations_text), self._location_filter):
                    continue
                location_display = locations_text
            candidates.append(
                {
                    "title": posting["title"],
                    "company": company,
                    "location": location_display,
                    "url": f"https://{host}{posting['externalPath']}",
                }
            )
        return candidates

    def _list_postings(self, cxs_base: str) -> list[dict]:
        postings: list[dict] = []
        offset = 0
        total: int | None = None
        while offset < MAX_POSTINGS:
            payload = {"appliedFacets": {}, "limit": LIST_PAGE_SIZE, "offset": offset, "searchText": ""}
            response = self._client.post(f"{cxs_base}/jobs", json=payload)
            response.raise_for_status()
            data = response.json()
            page = data.get("jobPostings", [])
            if not page:
                break
            postings.extend(page)
            if total is None:
                # Workday only populates "total" on the first page --
                # verified live: every later page returns total=0 even
                # though real postings keep coming back. Capture it once;
                # re-reading it from every page breaks pagination after
                # page 2 regardless of the real total.
                total = data.get("total", 0)
            offset += LIST_PAGE_SIZE
            if offset >= total:
                break
            time.sleep(_PAGE_PAUSE_SECONDS)
        else:
            logger.warning(
                "Workday board %s has more than MAX_POSTINGS=%d postings; stopped paging early "
                "(default order is newest-first, so the newest postings are still kept)",
                cxs_base,
                MAX_POSTINGS,
            )
        return postings

    def _fetch_detail(self, cxs_base: str, external_path: str) -> dict | None:
        try:
            response = self._client.get(f"{cxs_base}{external_path}")
            response.raise_for_status()
            return response.json()
        except Exception as exc:  # noqa: BLE001 -- one bad posting must not block the rest
            logger.warning("Workday detail fetch failed for %s: %s", external_path, exc)
            return None
