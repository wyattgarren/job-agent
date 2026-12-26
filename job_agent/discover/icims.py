"""iCIMS career portals (e.g. careers-piedmont.icims.com).

iCIMS has no public anonymous JSON API, so this reads two public pages
that robots.txt allows (checked live 2026-12-17 on careers-piedmont;
it only disallows login, referral, candidate, reminder and /connect
paths). Every portal's robots.txt is also read at runtime, once per
portal per few hours, and a path it disallows is never requested (see
``robots_allows``):

1. ``/sitemap.xml`` -- one request lists every open posting as
   ``/jobs/<id>/<title-slug>/job`` with a lastmod. It matched the search
   page's own count (about 1,780 postings, 36 pages of 50) when checked,
   so it is the full listing, at 1 request instead of 36.
2. ``/jobs/<id>/<slug>/job?in_iframe=1`` -- the posting page iCIMS
   loads inside its iframe. It carries a schema.org JobPosting JSON-LD
   block (title, description, datePosted, jobLocation, jobLocationType).
   Only postings whose title slug matches a keyword get this call, one
   at a time with a pause. A closed posting returns HTTP 410.

Applying needs an iCIMS candidate login, so every iCIMS source is
apply_mode: manual. Nothing here logs in, submits a form or touches a
CAPTCHA.
"""

from __future__ import annotations

import json
import logging
import re
import time
from urllib.parse import unquote, urlparse
from urllib.robotparser import RobotFileParser
from xml.etree import ElementTree

import httpx

from job_agent.discover.base import REMOTE, RawJob, SourceFetcher
from job_agent.discover.filters import matches_ai_title
from job_agent.discover.ghost import parse_posted_at
from job_agent.discover.greenhouse import USER_AGENT, strip_html
from job_agent.models import ATSType

logger = logging.getLogger(__name__)

_SITEMAP_NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
_JOB_PATH_RE = re.compile(r"^/jobs/(\d+)/([^/]+)/job/?$")
_LD_JSON_RE = re.compile(
    r"<script[^>]*type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", re.IGNORECASE | re.DOTALL
)
_DETAIL_PAUSE_SECONDS = 1.0
# Safety cap on detail calls per run. A normal Piedmont run matches a
# handful of titles; hitting this means the keywords got far too broad.
MAX_DETAIL_FETCHES = 60
# How long a portal's parsed robots.txt is reused. Scheduled runs are a
# fresh process each time, so this mostly matters for the dashboard's
# long-running liveness checks.
ROBOTS_CACHE_SECONDS = 6 * 60 * 60
_robots_cache: dict[str, tuple[float, RobotFileParser]] = {}


class RobotsDisallowedError(Exception):
    """robots.txt disallows a path the fetcher needs (e.g. the sitemap)."""


def reset_robots_cache() -> None:
    _robots_cache.clear()


def _load_robots(client: httpx.Client, origin: str) -> RobotFileParser:
    """Fetch and parse <origin>/robots.txt, following the usual crawler
    convention: 401/403 means "disallow everything", any other 4xx (no
    robots.txt at all) means "allow everything", and a 5xx or network
    error raises -- the site is struggling, so better to skip the run
    than to guess."""
    parser = RobotFileParser(f"{origin}/robots.txt")
    response = client.get(f"{origin}/robots.txt")
    if response.status_code in (401, 403):
        parser.disallow_all = True
    elif 400 <= response.status_code < 500:
        parser.allow_all = True
    else:
        response.raise_for_status()
        parser.parse(response.text.splitlines())
    return parser


def robots_allows(client: httpx.Client, url: str) -> bool:
    """True if the portal's robots.txt lets our User-Agent fetch ``url``.
    The parsed file is cached per portal for ROBOTS_CACHE_SECONDS.

    Note: Python's robotparser matches paths by prefix and doesn't
    understand ``*`` wildcards inside a path, so a wildcard rule is read
    literally. iCIMS's rules were plain prefixes when checked."""
    parts = urlparse(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    cached = _robots_cache.get(origin)
    if cached is None or time.monotonic() - cached[0] > ROBOTS_CACHE_SECONDS:
        cached = (time.monotonic(), _load_robots(client, origin))
        _robots_cache[origin] = cached
    return cached[1].can_fetch(USER_AGENT, url)


def icims_job_id(url: str) -> str | None:
    """The numeric posting id from an iCIMS job URL, or None."""
    match = _JOB_PATH_RE.match(urlparse(url).path)
    return match.group(1) if match else None


def title_from_slug(slug: str) -> str:
    """Best-effort title from a sitemap slug, for keyword matching only:
    "is-technician-i%2c-nights" -> "is technician i, nights". The real
    title comes from the posting's JSON-LD."""
    return re.sub(r"\s+", " ", unquote(slug).replace("-", " ")).strip().lower()


def display_title(slug: str) -> str:
    """The same slug as a readable title, for postings that are only listed
    (the real title needs the posting page): "It Technician Ii" with the
    short words put back in capitals."""
    return re.sub(
        r"\b(It|Is|Ii|Iii|Iv|Hr|Ai)\b", lambda m: m.group().upper(), title_from_slug(slug).title()
    )


def _title_matches_keywords(title: str, keywords: list[str]) -> bool:
    title_lower = title.lower()
    return any(re.search(rf"\b{re.escape(kw.lower())}\b", title_lower) for kw in keywords)


def parse_sitemap(xml_text: str) -> list[dict]:
    """[{id, url, slug, lastmod}] for every /jobs/<id>/<slug>/job entry.
    Other entries (the /jobs/search page) are skipped."""
    root = ElementTree.fromstring(xml_text)
    postings: list[dict] = []
    for url_el in root.findall("sm:url", _SITEMAP_NS):
        loc = (url_el.findtext("sm:loc", default="", namespaces=_SITEMAP_NS) or "").strip()
        match = _JOB_PATH_RE.match(urlparse(loc).path)
        if not match:
            continue
        postings.append(
            {
                "id": match.group(1),
                "url": loc,
                "slug": match.group(2),
                "lastmod": url_el.findtext("sm:lastmod", default=None, namespaces=_SITEMAP_NS),
            }
        )
    return postings


def extract_job_posting(html: str) -> dict | None:
    """The schema.org JobPosting object from a posting page, or None."""
    for block in _LD_JSON_RE.findall(html):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        candidates = data.get("@graph", [data]) if isinstance(data, dict) else data
        for item in candidates if isinstance(candidates, list) else []:
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                return item
    return None


def format_locations(posting: dict) -> str | None:
    """"Atlanta, GA" (or several joined with "; ") from jobLocation."""
    places = posting.get("jobLocation") or []
    if isinstance(places, dict):
        places = [places]
    parts: list[str] = []
    for place in places:
        address = (place or {}).get("address") or {}
        city = (address.get("addressLocality") or "").strip()
        region = (address.get("addressRegion") or "").strip()
        text = ", ".join(p for p in (city, region) if p)
        if text and text not in parts:
            parts.append(text)
    return "; ".join(parts) or None


def iframe_url(job_url: str) -> str:
    return job_url.split("?", 1)[0] + "?in_iframe=1"


class IcimsFetcher(SourceFetcher):
    def __init__(self, client: httpx.Client | None = None):
        self._client = client or httpx.Client(
            headers={"User-Agent": USER_AGENT}, timeout=20, follow_redirects=True
        )
        # Every posting id in the sitemap, before title filtering. Like
        # Workday's listed_paths, fetch_jobs() returns only keyword matches,
        # so this is the "everything currently listed" signal used for
        # expiry and for the fetched count on the /sources page.
        self.listed_ids: set[str] = set()
        self.listing: list[RawJob] = []

    def fetch_jobs(self, source_cfg: dict) -> list[RawJob]:
        base_url = source_cfg["board_token"].rstrip("/")
        company = source_cfg.get("name", base_url)
        keywords = source_cfg.get("keywords", []) + source_cfg.get("sales_keywords", [])
        ai_keywords = source_cfg.get("ai_keywords", [])

        sitemap_url = f"{base_url}/sitemap.xml"
        if not robots_allows(self._client, sitemap_url):
            # Raise rather than return [] so the run is recorded as an
            # error and no stored job is expired as "gone".
            raise RobotsDisallowedError(f"{company}: robots.txt disallows {sitemap_url}")
        response = self._client.get(sitemap_url)
        response.raise_for_status()
        postings = parse_sitemap(response.text)
        if not postings:
            # A real board always lists jobs. An empty sitemap is far more
            # likely a maintenance page or a format change, and treating it
            # as "everything closed" would expire every stored job.
            raise ValueError(f"{company}: iCIMS sitemap listed no jobs")
        self.listed_ids.update(p["id"] for p in postings)

        # Titles only: the sitemap has no reliable location or posted date.
        self.listing = [
            RawJob(
                external_id=p["id"],
                ats_type=ATSType.ICIMS,
                company=company,
                title=display_title(p["slug"]),
                url=p["url"],
                location=None,
                remote=False,
                description_raw="",
            )
            for p in postings
        ]
        wanted = set(source_cfg.get("wanted_keys", ()))
        candidates = [
            p
            for p in postings
            if p["id"] in wanted
            or _title_matches_keywords(title_from_slug(p["slug"]), keywords)
            or matches_ai_title(title_from_slug(p["slug"]), ai_keywords)
        ]
        candidates.sort(key=lambda p: p["id"] not in wanted)  # never cut by the cap below
        if len(candidates) > MAX_DETAIL_FETCHES:
            logger.warning(
                "%s: %d iCIMS title matches, only fetching the first %d", company, len(candidates), MAX_DETAIL_FETCHES
            )
            candidates = candidates[:MAX_DETAIL_FETCHES]

        raw_jobs: list[RawJob] = []
        for index, posting in enumerate(candidates):
            if index:
                time.sleep(_DETAIL_PAUSE_SECONDS)
            job = self._fetch_detail(posting, company)
            if job is not None:
                raw_jobs.append(job)
        return raw_jobs

    def _fetch_detail(self, posting: dict, company: str) -> RawJob | None:
        detail_url = iframe_url(posting["url"])
        try:
            if not robots_allows(self._client, detail_url):
                logger.warning("robots.txt disallows %s, skipping", detail_url)
                return None
            response = self._client.get(detail_url)
            if response.status_code in (404, 410):
                return None  # closed since the sitemap was built
            response.raise_for_status()
        except Exception as exc:  # noqa: BLE001 -- one bad posting must not block the rest
            logger.warning("iCIMS detail fetch failed for %s: %s", posting["url"], exc)
            return None
        data = extract_job_posting(response.text)
        if data is None:
            logger.warning("No JobPosting JSON-LD on %s", posting["url"])
            return None
        location = format_locations(data)
        remote = str(data.get("jobLocationType", "")).upper() == "TELECOMMUTE"
        return RawJob(
            external_id=posting["id"],
            ats_type=ATSType.ICIMS,
            company=company,
            title=(data.get("title") or title_from_slug(posting["slug"])).strip(),
            # Always the sitemap URL: URL is the dedupe key, and the JSON-LD
            # url can be spelled differently for the same posting.
            url=posting["url"],
            location=location,
            remote=remote,
            workplace=REMOTE if remote else None,
            description_raw=strip_html(data.get("description", "")),
            posted_at=parse_posted_at(data.get("datePosted")),
        )
