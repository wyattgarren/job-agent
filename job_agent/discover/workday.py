from __future__ import annotations

import logging
import re
import time
from urllib.parse import urlparse

import httpx

from job_agent.config import LocationFilterSettings, get_settings
from job_agent.discover.base import RawJob, SourceFetcher, parse_workplace
from job_agent.discover.filters import (
    matches_ai_title,
    matches_location,
    mentions_remote,
    names_place_outside_georgia,
)
from job_agent.discover.ghost import parse_posted_at
from job_agent.discover.greenhouse import USER_AGENT, strip_html
from job_agent.models import ATSType

logger = logging.getLogger(__name__)

# Verified live: Workday's CXS API rejects limit > 20 with a 400 (tried
# 50, 100 -- both rejected; 20 is accepted).
# List-endpoint paging cap only -- doesn't affect detail-call cost,
# since only postings that already pass the title + location pre-filter
# ever get a detail call.
LIST_PAGE_SIZE = 20
# Safety cap on how many postings one board's list is paged through.
# Raised from 1500 in Dec 2026: Team Georgia Careers had ~1,670 postings,
# so the old cap cut off its oldest ~170. A source can override it with
# `max_postings` in sources.yaml. At 20 per page and 0.3s apart, 3000 is
# 150 list calls (under a minute) -- still polite.
DEFAULT_MAX_POSTINGS = 3000
_PAGE_PAUSE_SECONDS = 0.3
_DETAIL_PAUSE_SECONDS = 0.3
# A big board takes dozens of list calls, and one timeout or 429 used to
# throw all of them away (Wellstar failed 10 of 21 runs in Dec 2026). So a
# failed page waits and tries again, waiting longer the second time.
_PAGE_RETRY_WAITS_SECONDS = (5.0, 20.0)
_MAX_RETRY_AFTER_SECONDS = 60.0
_RETRYABLE_STATUSES = {429, 500, 502, 503, 504}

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


def workday_path_suffix(path: str) -> str | None:
    """The text after the LAST underscore in a Workday posting path's
    final segment, lowercased -- e.g. "/job/Marietta-GA/IT-Support_JR-1001"
    -> "jr-1001". Not hardcoded to "JR-": different Workday tenants use
    different req-id formats, but every one seen in this project's real
    and test fixtures keeps that id as the trailing `_<id>` suffix on the
    last path segment, even when the human-readable slug before it
    differs between the list endpoint's externalPath and the detail
    endpoint's externalUrl (verified in tests/fixtures/
    workday_detail_it_support.json: externalPath ".../IT-Support_JR-1001"
    vs externalUrl ".../IT-Support-Technician_JR-1001" -- same suffix,
    different slug). Returns None if the last segment has no underscore
    at all -- callers must treat that as "can't tell", not as a
    mismatch.
    """
    last_segment = path.rstrip("/").rsplit("/", 1)[-1]
    if "_" not in last_segment:
        return None
    return last_segment.rsplit("_", 1)[-1].lower()


def _title_matches_keywords(title: str, keywords: list[str]) -> bool:
    """Whole-word match, not substring -- a bare "IT" keyword must not
    match "Unit" or "Security". Workday's own searchText is fuzzy/
    stemmed and unusable for this (verified live: "help desk" -> 0
    results on a board with real IT roles; "support" -> 1108/1108,
    effectively everything), so this is a plain local word-boundary
    check against the same keyword list every other source uses."""
    title_lower = title.lower()
    return any(re.search(rf"\b{re.escape(kw.lower())}\b", title_lower) for kw in keywords)


def _usable_postings(postings: list[dict], cxs_base: str) -> list[dict]:
    """Drops list entries with no title or no externalPath. Workday's
    list endpoint has been seen returning a posting without "title"
    (State of Georgia's TGC board, 2026-12-17 discover run: KeyError
    'title' failed the whole source). One malformed entry must cost that
    one posting, not every job on the board."""
    usable = [p for p in postings if p.get("title") and p.get("externalPath")]
    skipped = len(postings) - len(usable)
    if skipped:
        logger.warning(
            "Workday board %s: skipped %d posting(s) missing a title or externalPath", cxs_base, skipped
        )
    return usable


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


def _apply_location_alias(location_text: str, aliases: dict[str, str]) -> str:
    """Substring, case-insensitive. Returns the mapped city, or the
    original text unchanged if no alias matches."""
    if not location_text:
        return location_text
    lowered = location_text.lower()
    for substring, city in aliases.items():
        if substring.lower() in lowered:
            return city
    return location_text


def _resolve_location(
    location_text: str, location_filter: LocationFilterSettings, aliases: dict[str, str], rejects: list[str]
) -> tuple[bool, bool]:
    """Returns (keep, location_verified).

    - A known, explicitly out-of-area facility name (location_rejects)
      is dropped outright -- never tagged unverified.
    - Otherwise resolve through location_aliases, then the normal
      matches_location check -- pass means keep, verified.
    - Otherwise, if the (alias-resolved) text names another
      state or country, drop (confidently a different place, not
      ambiguous).
    - Otherwise keep anyway, unverified -- a genuinely unresolvable
      facility name/blank should be visible, not silently dropped or
      silently trusted."""
    lowered = (location_text or "").lower()
    if any(substr.lower() in lowered for substr in rejects):
        return False, False
    resolved = _apply_location_alias(location_text, aliases)
    if matches_location(_location_job_stub(resolved), location_filter):
        return True, True
    if names_place_outside_georgia(resolved):
        return False, False
    if not location_filter.accept_remote_us and mentions_remote(resolved or ""):
        return False, False  # "Remote - USA" isn't an unknown place, it's a remote job
    return True, False


def _resolve_any_location(
    primary: str,
    additional: list[str],
    location_filter: LocationFilterSettings,
    aliases: dict[str, str],
    rejects: list[str],
) -> tuple[bool, bool, str]:
    """_resolve_location for a posting open in several places: returns
    (keep, location_verified, location text to show).

    A posting often lists Atlanta only as an additional location (verified
    live: Accenture's "AI Native Analyst" is "IL - Chicago" plus 14 more,
    Atlanta among them), so any verified match keeps it, and that place is
    the one shown. With no match, the primary location decides."""
    for place in [primary, *additional]:
        if not place:
            continue
        keep, verified = _resolve_location(place, location_filter, aliases, rejects)
        if keep and verified:
            others = len(additional)
            suffix = f" (+{others} more location{'s' if others != 1 else ''})" if others else ""
            return True, True, f"{place}{suffix}"
    keep, verified = _resolve_location(primary, location_filter, aliases, rejects)
    return keep, verified, primary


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
        # Set by _list_postings -- True if the board has >= max_postings
        # postings and paging stopped early. A truncated fetch must never
        # be treated as "the complete current listing" (e.g. for
        # discovery-time expiration), since postings beyond the cap are
        # still live but simply weren't seen this run.
        self.truncated = False
        # Every externalPath seen on the list endpoint, *before* the
        # title/location pre-filtering that fetch_jobs() does below --
        # unlike Greenhouse/Lever, fetch_jobs()'s own return value here is
        # already filtered, so it can't be used as "everything currently
        # listed" for expiration-diffing. This is the actual unfiltered
        # signal.
        self.listed_paths: set[str] = set()
        self.listing: list[RawJob] = []

    def fetch_jobs(self, source_cfg: dict) -> list[RawJob]:
        base_url = source_cfg["board_token"]
        company = source_cfg.get("name", base_url)
        # Sales and AI titles too, so those postings reach the track gate
        # in discover/filters.py (which decides IT, sales or AI).
        keywords = source_cfg.get("keywords", []) + source_cfg.get("sales_keywords", [])
        ai_keywords = source_cfg.get("ai_keywords", [])
        aliases = source_cfg.get("location_aliases", {})
        rejects = source_cfg.get("location_rejects", [])
        host, site, cxs_base = _parse_workday_base_url(base_url)
        applied_facets = source_cfg.get("applied_facets") or {}
        max_postings = source_cfg.get("max_postings", DEFAULT_MAX_POSTINGS)

        # bool | None: None means "multi-location placeholder or no
        # location at all (Accenture's list has none), can't decide until
        # the detail call resolves a real location text".
        candidates: list[tuple[dict, bool | None]] = []
        wanted = set(source_cfg.get("wanted_keys", ()))
        self.listing = []
        for posting in _usable_postings(self._list_postings(cxs_base, applied_facets, max_postings), cxs_base):
            title = posting["title"]
            if posting["externalPath"] in wanted:
                candidates.append((posting, True))
                continue
            if not (_title_matches_keywords(title, keywords) or matches_ai_title(title, ai_keywords)):
                self._list_non_match(posting, company, f"https://{host}/{site}", aliases, rejects)
                continue
            locations_text = posting.get("locationsText", "")
            if not locations_text or _is_location_placeholder(locations_text):
                candidates.append((posting, None))
                continue
            keep, verified = _resolve_location(locations_text, self._location_filter, aliases, rejects)
            if keep:
                candidates.append((posting, verified))

        raw_jobs: list[RawJob] = []
        for posting, verified in candidates:
            detail = self._fetch_detail(cxs_base, posting["externalPath"])
            if detail is None:
                continue
            info = detail.get("jobPostingInfo", {})
            location_text = info.get("location") or posting.get("locationsText")
            if verified is None:
                keep, verified, location_text = _resolve_any_location(
                    location_text or "", info.get("additionalLocations") or [], self._location_filter, aliases, rejects
                )
                if not keep:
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
                    # Only on boards that show a "Remote Type" field.
                    workplace=parse_workplace(info.get("remoteType") or posting.get("remoteType")),
                    description_raw=strip_html(info.get("jobDescription", "")),
                    location_verified=verified,
                    location_prefiltered=True,
                    listing_key=posting["externalPath"],
                    # startDate is the exact posting date; the list's
                    # postedOn ("Posted 5 Days Ago") is the fallback, and its
                    # "Posted 30+ Days Ago" reads as unknown.
                    posted_at=parse_posted_at(info.get("startDate"))
                    or parse_posted_at(info.get("postedOn") or posting.get("postedOn")),
                )
            )
            time.sleep(_DETAIL_PAUSE_SECONDS)

        return raw_jobs

    def _list_non_match(
        self, posting: dict, company: str, site_url: str, aliases: dict, rejects: list[str]
    ) -> None:
        """Add a posting whose title didn't match to self.listing, unless
        its location already rules it out."""
        location = posting.get("locationsText") or ""
        unknown = not location or _is_location_placeholder(location)
        if not unknown and not _resolve_location(location, self._location_filter, aliases, rejects)[0]:
            return
        self.listing.append(
            RawJob(
                external_id=posting["externalPath"],
                ats_type=ATSType.WORKDAY,
                company=company,
                title=posting["title"],
                url=f"{site_url}{posting['externalPath']}",
                location=location or None,
                remote=_is_remote_text(location),
                description_raw="",
                location_prefiltered=True,
                posted_at=parse_posted_at(posting.get("postedOn")),
            )
        )

    def list_candidates(self, source_cfg: dict) -> list[dict]:
        """List-endpoint-only scan: title + locationsText pre-filter,
        no detail calls. A multi-location placeholder (e.g. "2
        Locations") is reported as-is ("multi-location") rather than
        resolved via a detail fetch -- for diagnostic/dry-run use where
        the real description isn't needed and the detail-call cost
        isn't worth paying."""
        base_url = source_cfg["board_token"]
        company = source_cfg.get("name", base_url)
        # Sales and AI titles too, so those postings reach the track gate
        # in discover/filters.py (which decides IT, sales or AI).
        keywords = source_cfg.get("keywords", []) + source_cfg.get("sales_keywords", [])
        ai_keywords = source_cfg.get("ai_keywords", [])
        aliases = source_cfg.get("location_aliases", {})
        host, _site, cxs_base = _parse_workday_base_url(base_url)
        applied_facets = source_cfg.get("applied_facets") or {}
        max_postings = source_cfg.get("max_postings", DEFAULT_MAX_POSTINGS)

        candidates: list[dict] = []
        for posting in _usable_postings(self._list_postings(cxs_base, applied_facets, max_postings), cxs_base):
            title = posting["title"]
            if not (_title_matches_keywords(title, keywords) or matches_ai_title(title, ai_keywords)):
                continue
            locations_text = posting.get("locationsText", "")
            if _is_location_placeholder(locations_text):
                location_display = "multi-location"
            else:
                resolved = _apply_location_alias(locations_text, aliases)
                if not matches_location(_location_job_stub(resolved), self._location_filter):
                    continue
                location_display = resolved
            candidates.append(
                {
                    "title": posting["title"],
                    "company": company,
                    "location": location_display,
                    "url": f"https://{host}{posting['externalPath']}",
                }
            )
        return candidates

    def _list_postings(
        self, cxs_base: str, applied_facets: dict | None = None, max_postings: int = DEFAULT_MAX_POSTINGS
    ) -> list[dict]:
        """applied_facets narrows the list server-side, same as ticking a
        filter on the career site (e.g. {"locationRegionStateProvince":
        ["<Georgia id>"]}). Needed for multi-state boards whose full
        listing is far past max_postings -- without it, newest-first
        paging would stop long before reaching the Georgia postings.
        Facet ids come from the "facets" block of an unfiltered
        /jobs response and are tenant-specific."""
        postings: list[dict] = []
        offset = 0
        total: int | None = None
        while offset < max_postings:
            payload = {"appliedFacets": applied_facets or {}, "limit": LIST_PAGE_SIZE, "offset": offset, "searchText": ""}
            data = self._post_page(f"{cxs_base}/jobs", payload)
            page = data.get("jobPostings", [])
            if not page:
                break
            postings.extend(page)
            self.listed_paths.update(p["externalPath"] for p in page if p.get("externalPath"))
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
            self.truncated = True
            logger.warning(
                "Workday board %s has more than max_postings=%d postings; stopped paging early "
                "(default order is newest-first, so the newest postings are still kept)",
                cxs_base,
                max_postings,
            )
        return postings

    def _post_page(self, url: str, payload: dict) -> dict:
        """One list page, retried on a timeout, dropped connection, 429 or
        server error. When the retries run out the error is raised, never
        skipped: a missing page would make its postings look delisted."""
        for wait in (*_PAGE_RETRY_WAITS_SECONDS, None):
            try:
                response = self._client.post(url, json=payload)
                response.raise_for_status()
                return response.json()
            except (httpx.TimeoutException, httpx.NetworkError, httpx.HTTPStatusError) as exc:
                status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                if wait is None or (status is not None and status not in _RETRYABLE_STATUSES):
                    raise
                if status is not None:
                    # The site may say how long to wait. Never wait less.
                    retry_after = exc.response.headers.get("Retry-After", "")
                    if retry_after.isdigit():
                        if int(retry_after) > _MAX_RETRY_AFTER_SECONDS:
                            raise
                        wait = max(wait, float(retry_after))
                logger.warning("Workday page failed (%s) -- retrying in %.0fs", exc, wait)
                time.sleep(wait)
        raise AssertionError("unreachable")

    def _fetch_detail(self, cxs_base: str, external_path: str) -> dict | None:
        try:
            response = self._client.get(f"{cxs_base}{external_path}")
            response.raise_for_status()
            return response.json()
        except Exception as exc:  # noqa: BLE001 -- one bad posting must not block the rest
            logger.warning("Workday detail fetch failed for %s: %s", external_path, exc)
            return None
