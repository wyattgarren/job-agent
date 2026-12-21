"""Job openings announced on a plain RSS 2.0 news feed.

Some employers have no job board we can read, but announce each opening
as a news post. Georgia College & State University is the first: its
OneUSG (Oracle) careers site needs an account, but its IT department posts
"Position posting: Technology Support Specialist II" on its public news
site, whose Information Technology category has an RSS feed
(frontpage.gcsu.edu/taxonomy/term/383/feed, checked live 2026-12-21;
robots.txt allows it). One request per run reads the whole feed.

The feed mixes openings with ordinary news ("IT Service Desk holiday
hours"), so a source lists a ``title_prefix``: only items whose title
starts with it are openings, and the prefix is cut off to leave the job
title. The normal keyword, title and location filters then run as usual.

A news feed has no location field, so every item gets the source's fixed
``location``. Each job links to the news post, which links on to the
real posting; applying needs an account there, so RSS sources are
apply_mode: manual.

Two things differ from a job board:
- The feed only shows the newest ~10 posts, so a job dropping off it says
  nothing about whether it closed. The fetcher marks every fetch
  ``truncated``, which tells the pipeline never to expire on absence. The
  ghost filter's age limit still retires old postings.
- A news post stays up after the job closes, so there is no liveness
  check for these jobs (see discover/liveness.py).
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree

import httpx

from job_agent.discover.base import RawJob, SourceFetcher
from job_agent.discover.greenhouse import USER_AGENT, strip_html
from job_agent.models import ATSType

logger = logging.getLogger(__name__)

_NODE_ID_RE = re.compile(r"/node/(\d+)")


def parse_rss_date(value: str | None) -> datetime | None:
    """An RSS pubDate ("Mon, 12 Oct 2026 14:07:38 +0000") as aware UTC,
    or None when it's missing or unreadable."""
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value.strip())
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def parse_feed(xml_text: str) -> list[dict]:
    """[{title, link, guid, description, pub_date}] for every <item>."""
    root = ElementTree.fromstring(xml_text)
    items: list[dict] = []
    for item in root.iter("item"):
        items.append(
            {
                "title": (item.findtext("title") or "").strip(),
                "link": (item.findtext("link") or "").strip(),
                "guid": (item.findtext("guid") or "").strip(),
                "description": item.findtext("description") or "",
                "pub_date": item.findtext("pubDate"),
            }
        )
    return items


def job_title_from_item(title: str, prefix: str) -> str | None:
    """The job title from an item title that starts with `prefix`
    (case-insensitive), or None for a news item without it.
    "Position posting: Technology Support Specialist II" ->
    "Technology Support Specialist II"."""
    if not title.lower().startswith(prefix.lower()):
        return None
    job_title = title[len(prefix):].strip(" :-")
    return job_title or None


def item_external_id(item: dict) -> str:
    """A stable id for a feed item: the Drupal node number when the link
    has one (GCSU's guid reads "25513 at https://frontpage.gcsu.edu"),
    otherwise the guid or link itself."""
    match = _NODE_ID_RE.search(item["link"])
    if match:
        return match.group(1)
    return item["guid"] or item["link"]


class RssFetcher(SourceFetcher):
    def __init__(self, client: httpx.Client | None = None):
        self._client = client or httpx.Client(
            headers={"User-Agent": USER_AGENT}, timeout=20, follow_redirects=True
        )
        # Always True: the feed is a rolling window of recent posts, never
        # the full list of open jobs. See the module docstring.
        self.truncated = True
        # Every feed item's id, news included. The pipeline reports this
        # as the source's "fetched" count, so a month with no openings
        # still shows a live feed on the /sources page instead of a dead
        # board (0 fetched).
        self.listed_ids: set[str] = set()

    def fetch_jobs(self, source_cfg: dict) -> list[RawJob]:
        feed_url = source_cfg["board_token"]
        company = source_cfg.get("name", feed_url)
        prefix = source_cfg["title_prefix"]
        location = source_cfg.get("location")

        response = self._client.get(feed_url)
        response.raise_for_status()
        items = parse_feed(response.text)
        if not items:
            # The IT feed always has recent news; an empty one is more
            # likely an error page or a format change than a quiet month.
            raise ValueError(f"{company}: RSS feed had no items")
        self.listed_ids.update(item_external_id(item) for item in items)

        raw_jobs: list[RawJob] = []
        for item in items:
            title = job_title_from_item(item["title"], prefix)
            if title is None or not item["link"]:
                continue  # ordinary news, not an opening
            raw_jobs.append(
                RawJob(
                    external_id=item_external_id(item),
                    ats_type=ATSType.RSS,
                    company=company,
                    title=title,
                    url=item["link"],
                    location=location,
                    remote=False,
                    description_raw=strip_html(item["description"]),
                    posted_at=parse_rss_date(item["pub_date"]),
                )
            )
        logger.info("%s: %d of %d feed items are job postings", company, len(raw_jobs), len(items))
        return raw_jobs
