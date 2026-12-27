"""SAP SuccessFactors Career Site Builder boards (e.g. careers.aflac.com,
jobs.fultonschools.org).

Career Site Builder ("CSB") sites have no public JSON API, and their RSS
feeds live under ``/services/``, which robots.txt disallows (checked live
2026-12-21 on both sites above). What robots.txt does allow is the same
two-step read the iCIMS fetcher uses:

1. ``/sitemap.xml`` -- one request lists every open posting as
   ``/job/<slug>/<id>/`` (it matched each site's own search count when
   checked: Aflac 40, Fulton County Schools 157). The slug holds the
   title plus location words ("Atlanta-Technical-Support-Specialist-II-
   GA-30339"), which is enough for keyword matching.
2. ``/job/<slug>/<id>/`` -- the posting page. It carries schema.org
   JobPosting microdata: ``itemprop="title"``, ``datePosted`` ("Thu Dec
   17 00:00:00 UTC 2026"), an address and the description. Only postings
   whose slug matches a keyword get this call, one at a time with a pause.

Some boards give only a street-address line instead of a city (Aflac
posts "GA, US, 31999", its Columbus headquarters ZIP). A source can map
such a raw location to a readable one with ``location_aliases``; the
normal location filter then decides whether it's in range.

Applying needs a SuccessFactors candidate account, so every source here
is apply_mode: manual. Nothing here logs in, submits a form or touches a
CAPTCHA, and robots.txt is checked at runtime before every path.
"""

from __future__ import annotations

import html
import logging
import re
import time
from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.parse import unquote, urlparse
from xml.etree import ElementTree

import httpx

from job_agent.discover.base import RawJob, SourceFetcher
from job_agent.discover.filters import matches_ai_title, title_phrases
from job_agent.discover.greenhouse import USER_AGENT, strip_html
from job_agent.discover.icims import RobotsDisallowedError, robots_allows
from job_agent.models import ATSType

logger = logging.getLogger(__name__)

_JOB_PATH_RE = re.compile(r"^/job/([^/]+)/(\d+)/?$")
_DETAIL_PAUSE_SECONDS = 1.0
# Safety cap on detail calls per run, as in the iCIMS fetcher.
MAX_DETAIL_FETCHES = 60

_META_RE = re.compile(
    r"<meta\s+itemprop=[\"'](?P<prop>\w+)[\"']\s+content=[\"'](?P<value>[^\"']*)[\"']", re.IGNORECASE
)
_TITLE_RE = re.compile(r"<span[^>]*itemprop=[\"']title[\"'][^>]*>(.*?)</span>", re.IGNORECASE | re.DOTALL)
_CSB_DATE_FORMAT = "%a %b %d %H:%M:%S UTC %Y"


class _ElementText(HTMLParser):
    """Collects the text inside the first element whose attribute ``attr``
    equals ``value``, tracking nesting depth so markup inside the
    description (nested spans and divs) can't end it early."""

    _VOID = {"br", "img", "meta", "input", "hr", "link", "wbr", "col", "source", "area", "base"}

    def __init__(self, attr: str, value: str):
        super().__init__(convert_charrefs=True)
        self._attr = attr
        self._value = value
        self._depth = 0  # >0 while inside the element
        self._done = False
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if self._done or tag in self._VOID:
            if self._depth and tag == "br":
                self.parts.append(" ")
            return
        if self._depth:
            self._depth += 1
        elif dict(attrs).get(self._attr) == self._value:
            self._depth = 1

    def handle_endtag(self, tag):
        if self._done or not self._depth or tag in self._VOID:
            return
        self._depth -= 1
        if self._depth == 0:
            self._done = True
        else:
            self.parts.append(" ")

    def handle_data(self, data):
        if self._depth and not self._done:
            self.parts.append(data)


def element_text(page: str, attr: str, value: str) -> str:
    """Plain text of the first element with attr="value", or ""."""
    parser = _ElementText(attr, value)
    parser.feed(page)
    parser.close()
    return re.sub(r"\s+", " ", "".join(parser.parts)).strip()


def itemprop_text(page: str, prop: str) -> str:
    return element_text(page, "itemprop", prop)


def csb_job_id(url: str) -> str | None:
    """The numeric posting id from a CSB job URL, or None."""
    match = _JOB_PATH_RE.match(urlparse(url).path)
    return match.group(2) if match else None


def title_from_slug(slug: str) -> str:
    """Slug text for keyword matching only:
    "Atlanta-Technical-Support-Specialist-II%2C-AV-Specialist-GA-30339" ->
    "atlanta technical support specialist ii, av specialist ga 30339".
    The real title comes from the posting page."""
    return re.sub(r"\s+", " ", unquote(slug).replace("-", " ").replace("_", " ")).strip().lower()


def display_title(slug: str) -> str:
    """The slug as readable text. It keeps the place words the site puts
    around the title ("Atlanta School Data Clerk GA 30339")."""
    return re.sub(r"\s+", " ", unquote(slug).replace("-", " ").replace("_", " ")).strip()


def _slug_in_other_state(slug: str) -> bool:
    """True for a slug ending in another state and ZIP ("...-SC-29217")."""
    match = re.search(r"-([A-Z]{2})-\d{5}$", slug)
    return bool(match) and match.group(1) != "GA"


def _title_matches_keywords(title: str, keywords: list[str]) -> bool:
    title_lower = title.lower()
    return any(re.search(rf"\b{re.escape(kw.lower())}\b", title_lower) for kw in keywords)


def parse_sitemap(xml_text: str) -> list[dict]:
    """[{id, url, slug, lastmod}] for every /job/<slug>/<id>/ entry.

    CSB sitemaps use the old Google namespace
    (``http://www.google.com/schemas/sitemap/0.9``), not sitemaps.org, so
    elements are matched by local name whatever the namespace."""
    root = ElementTree.fromstring(xml_text)
    postings: list[dict] = []
    seen: set[str] = set()
    for url_el in root:
        if not url_el.tag.endswith("url"):
            continue
        loc = lastmod = None
        for child in url_el:
            if child.tag.endswith("loc"):
                loc = (child.text or "").strip()
            elif child.tag.endswith("lastmod"):
                lastmod = (child.text or "").strip() or None
        if not loc:
            continue
        match = _JOB_PATH_RE.match(urlparse(loc).path)
        if not match or match.group(2) in seen:
            continue
        seen.add(match.group(2))
        postings.append({"id": match.group(2), "url": loc, "slug": match.group(1), "lastmod": lastmod})
    return postings


def parse_csb_date(value: str | None) -> datetime | None:
    """CSB's datePosted ("Thu Dec 17 00:00:00 UTC 2026") as aware UTC."""
    if not value:
        return None
    try:
        return datetime.strptime(value.strip(), _CSB_DATE_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return None


def extract_posting(page: str) -> dict | None:
    """Title, location parts, datePosted and description from a CSB posting
    page's JobPosting microdata, or None when the page has none (a closed
    posting redirects to a search page without it)."""
    if "schema.org/JobPosting" not in page:
        return None
    metas: dict[str, str] = {}
    for match in _META_RE.finditer(page):
        metas.setdefault(match.group("prop"), html.unescape(match.group("value")).strip())
    title_match = _TITLE_RE.search(page)
    return {
        "title": strip_html(title_match.group(1)) if title_match else "",
        "locality": metas.get("addressLocality", ""),
        "region": metas.get("addressRegion", ""),
        "street": metas.get("streetAddress", ""),
        "date_posted": metas.get("datePosted"),
        "description": itemprop_text(page, "description"),
    }


def format_location(posting: dict) -> str | None:
    """"Atlanta, GA", or the raw street-address line when there's no city."""
    city_region = ", ".join(p for p in (posting.get("locality"), posting.get("region")) if p)
    return city_region or posting.get("street") or None


class SuccessFactorsFetcher(SourceFetcher):
    def __init__(self, client: httpx.Client | None = None):
        self._client = client or httpx.Client(
            headers={"User-Agent": USER_AGENT}, timeout=20, follow_redirects=True
        )
        # Every posting id in the sitemap, before title filtering -- the
        # "everything currently listed" signal for expiry, as with iCIMS.
        self.listed_ids: set[str] = set()
        self.listing: list[RawJob] = []

    def fetch_jobs(self, source_cfg: dict) -> list[RawJob]:
        base_url = source_cfg["board_token"].rstrip("/")
        company = source_cfg.get("name", base_url)
        keywords = title_phrases(source_cfg)
        ai_keywords = source_cfg.get("ai_keywords", [])

        sitemap_url = f"{base_url}/sitemap.xml"
        if not robots_allows(self._client, sitemap_url):
            raise RobotsDisallowedError(f"{company}: robots.txt disallows {sitemap_url}")
        response = self._client.get(sitemap_url)
        response.raise_for_status()
        postings = parse_sitemap(response.text)
        if not postings:
            # An empty sitemap is far more likely an outage page or a
            # format change than "every job closed"; don't expire on it.
            raise ValueError(f"{company}: SuccessFactors sitemap listed no jobs")
        self.listed_ids.update(p["id"] for p in postings)

        # Titles only: the sitemap has no reliable location or posted date.
        self.listing = [
            RawJob(
                external_id=p["id"],
                ats_type=ATSType.SUCCESSFACTORS,
                company=company,
                title=display_title(p["slug"]),
                url=p["url"],
                location=None,
                remote=False,
                description_raw="",
            )
            for p in postings
            if not _slug_in_other_state(p["slug"])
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
                "%s: %d SuccessFactors title matches, only fetching the first %d",
                company, len(candidates), MAX_DETAIL_FETCHES,
            )
            candidates = candidates[:MAX_DETAIL_FETCHES]

        aliases = source_cfg.get("location_aliases") or {}
        raw_jobs: list[RawJob] = []
        for index, posting in enumerate(candidates):
            if index:
                time.sleep(_DETAIL_PAUSE_SECONDS)
            job = self._fetch_detail(posting, company, aliases)
            if job is not None:
                raw_jobs.append(job)
        return raw_jobs

    def _fetch_detail(self, posting: dict, company: str, aliases: dict) -> RawJob | None:
        url = posting["url"]
        try:
            if not robots_allows(self._client, url):
                logger.warning("robots.txt disallows %s, skipping", url)
                return None
            response = self._client.get(url)
            if response.status_code in (404, 410):
                return None
            response.raise_for_status()
        except Exception as exc:  # noqa: BLE001 -- one bad posting must not block the rest
            logger.warning("SuccessFactors detail fetch failed for %s: %s", url, exc)
            return None
        data = extract_posting(response.text)
        if data is None:
            logger.warning("No JobPosting microdata on %s", url)
            return None
        location = format_location(data)
        if location in aliases:
            location = aliases[location]
        remote = bool(location) and location.lower().startswith("remote")
        return RawJob(
            external_id=posting["id"],
            ats_type=ATSType.SUCCESSFACTORS,
            company=company,
            title=(data["title"] or title_from_slug(posting["slug"])).strip(),
            # Always the sitemap URL: URL is the dedupe key.
            url=url,
            location=location,
            remote=remote,
            description_raw=data["description"],
            posted_at=parse_csb_date(data["date_posted"]),
        )
