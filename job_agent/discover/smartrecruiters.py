from __future__ import annotations

import time

import httpx

from job_agent.discover.base import RawJob, SourceFetcher
from job_agent.discover.greenhouse import USER_AGENT, strip_html
from job_agent.models import ATSType

# SmartRecruiters' public Posting API. Public postings need no key or
# login; only internal postings do, and we never ask for those.
# https://developers.smartrecruiters.com/docs/posting-api
API_BASE = "https://api.smartrecruiters.com/v1/companies/{company}/postings"
PAGE_SIZE = 100  # the API's maximum
DEFAULT_MAX_POSTINGS = 1000
# A short pause between detail calls, on top of the pipeline's own
# per-source rate limit, so a board with many matches isn't hammered.
_DETAIL_DELAY_SECONDS = 0.5

_JOB_AD_SECTIONS = ("jobDescription", "qualifications", "additionalInformation")


def smartrecruiters_location(location: dict) -> str | None:
    """'City, Region' from the posting's structured location, e.g.
    'Atlanta, GA'. Region is what the pipeline's Georgia check reads."""
    if location.get("fullLocation"):
        return location["fullLocation"]
    parts = [location.get("city"), location.get("region")]
    text = ", ".join(p for p in parts if p)
    if location.get("remote"):
        # Lead with "Remote, <COUNTRY>" so the pipeline's remote-US check
        # recognizes it; the office city, if any, goes in parentheses.
        remote_text = f"Remote, {(location.get('country') or 'us').upper()}"
        return f"{remote_text} ({text})" if text else remote_text
    return text or None


def title_matches_keywords(title: str, keywords: list[str]) -> bool:
    if not keywords:
        return True
    title_lower = title.lower()
    return any(kw.lower() in title_lower for kw in keywords)


class SmartRecruitersFetcher(SourceFetcher):
    """The list endpoint has no job descriptions, so this lists every
    posting (cheap, 100 per page) and fetches the detail for title matches
    only. Non-matching postings are still returned, with an empty
    description, so the pipeline's expiry check sees the full listing;
    the keyword filter drops them right after."""

    def __init__(self, client: httpx.Client | None = None, detail_delay: float = _DETAIL_DELAY_SECONDS):
        self._client = client or httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=20)
        self._detail_delay = detail_delay
        # True when max_postings cut the listing short, so the pipeline
        # must not treat unseen postings as gone (same rule as Workday).
        self.truncated = False

    def fetch_jobs(self, source_cfg: dict) -> list[RawJob]:
        company_id = source_cfg["board_token"]
        company = source_cfg.get("name", company_id)
        keywords = source_cfg.get("keywords", [])
        max_postings = source_cfg.get("max_postings", DEFAULT_MAX_POSTINGS)
        # Optional API filters, e.g. {"country": "us"}, for very large
        # boards. They narrow the listing itself, so expiry stays correct.
        search_params = source_cfg.get("search_params", {})
        list_url = API_BASE.format(company=company_id)

        postings = self._list_postings(list_url, search_params, max_postings)

        raw_jobs = []
        for posting in postings:
            description = ""
            posting_url = None
            if title_matches_keywords(posting.get("name", ""), keywords):
                detail = self._fetch_detail(f"{list_url}/{posting['id']}")
                if detail is not None:
                    description = _detail_description(detail)
                    posting_url = detail.get("postingUrl")
            raw = self._to_raw_job(posting, company, company_id, description, posting_url)
            if raw is not None:
                raw_jobs.append(raw)
        return raw_jobs

    def _list_postings(self, list_url: str, search_params: dict, max_postings: int) -> list[dict]:
        postings: list[dict] = []
        offset = 0
        while True:
            params = {**search_params, "limit": str(PAGE_SIZE), "offset": str(offset)}
            response = self._client.get(list_url, params=params)
            response.raise_for_status()
            data = response.json()
            page = data.get("content") or []
            postings.extend(page)
            total = data.get("totalFound", 0)
            offset += len(page)
            if not page or offset >= total:
                return postings
            if len(postings) >= max_postings:
                self.truncated = True
                return postings[:max_postings]

    def _fetch_detail(self, url: str) -> dict | None:
        time.sleep(self._detail_delay)
        try:
            response = self._client.get(url)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError):
            # One bad detail call shouldn't sink the whole board; the job
            # just goes through the filter on its title alone.
            return None

    @staticmethod
    def _to_raw_job(
        posting: dict, company: str, company_id: str, description: str, posting_url: str | None
    ) -> RawJob | None:
        posting_id = posting.get("id")
        title = posting.get("name")
        if not posting_id or not title:
            return None
        location = posting.get("location") or {}
        return RawJob(
            external_id=str(posting_id),
            ats_type=ATSType.SMARTRECRUITERS,
            company=company,
            title=title,
            url=posting_url or f"https://jobs.smartrecruiters.com/{company_id}/{posting_id}",
            location=smartrecruiters_location(location),
            remote=bool(location.get("remote")),
            description_raw=description,
        )


def _detail_description(detail: dict) -> str:
    sections = (detail.get("jobAd") or {}).get("sections") or {}
    texts = [(sections.get(key) or {}).get("text", "") for key in _JOB_AD_SECTIONS]
    return strip_html(" ".join(t for t in texts if t))
