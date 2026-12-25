"""OneUSG Careers: the University System of Georgia's shared Oracle
PeopleSoft job site (careers.hprod.onehcm.usg.edu).

Every USG school (Georgia Tech, Kennesaw State, UNG, Georgia Gwinnett,
GCSU, Middle Georgia State...) posts its staff and student jobs here, one
"site" per school, picked by a numeric SiteId. Searching needs no
account: the page says so ("You can search and review job openings from
this page without creating an account"), and only applying asks for a
login. The host has no robots.txt (404, checked live 2026-12-21), so
nothing is disallowed.

PeopleSoft has no API. Its pages are stateful forms, so a read is the
same few requests a browser makes (checked live 2026-12-21):

1. GET the school's search page (``...HRS_CG_SEARCH_FL.GBL?FOCUS=Applicant
   &SiteId=<id>``). This sets the session cookies and returns the form
   with its hidden state fields (ICSID, ICStateNum...).
2. POST that form back with ``ICAction=NAV_PB$0`` ("View All Jobs"). The
   answer is the results page with the first 50 rows and "<b>N</b> jobs
   found".
3. While fewer than N rows are loaded, POST again with
   ``ICAction=HRS_AGNT_RSLT_I$hdown$0`` (the list's "more" button), which
   returns the page with the next rows added.

Each row gives title, Job ID, location, department and posted date. Only
rows whose title matches a keyword get a detail request (the posting's
own deep link, ``Page=HRS_APP_JBPST_FL&...&JobOpeningId=<id>&PostingSeq=1``)
for the description, one at a time with a pause.

Locations are campus or institution names ("MGA - Macon", "Georgia
Gwinnett College", "Atlanta, Georgia"). A source maps the ones that name
no city with ``location_aliases`` (exact text -> "City, GA"), or sets a
fixed ``location`` for a one-campus school. Anything else is passed
through, and the normal location filter decides.

Applying needs a OneUSG account, so every source here is apply_mode:
manual. Nothing here logs in, submits an application or touches a
CAPTCHA; the only form posted is the public job search.
"""

from __future__ import annotations

import html
import logging
import re
import time
from datetime import UTC, datetime

import httpx

from job_agent.discover.base import RawJob, SourceFetcher
from job_agent.discover.filters import matches_ai_title
from job_agent.discover.greenhouse import USER_AGENT, strip_html
from job_agent.models import ATSType

logger = logging.getLogger(__name__)

ONEUSG_BASE = "https://careers.hprod.onehcm.usg.edu"
SEARCH_PATH = "/psc/careers/CAREERS/HRMS/c/HRS_HRAM_FL.HRS_CG_SEARCH_FL.GBL"
VIEW_ALL_ACTION = "NAV_PB$0"
MORE_ACTION = "HRS_AGNT_RSLT_I$hdown$0"
# GT, the biggest site, had 239 jobs (5 pages of 50) when checked.
MAX_PAGES = 20
_PAGE_PAUSE_SECONDS = 1.0
_DETAIL_PAUSE_SECONDS = 1.0
MAX_DETAIL_FETCHES = 40

_FORM_RE = re.compile(r"<form[^>]*name=['\"]win0['\"][^>]*>(.*?)</form>", re.IGNORECASE | re.DOTALL)
_HIDDEN_RE = re.compile(r"<input[^>]*type=['\"]hidden['\"][^>]*>", re.IGNORECASE)
_ATTR_RE = re.compile(r"(\w+)=(?:'([^']*)'|\"([^\"]*)\")")
_FOUND_RE = re.compile(r"<b>\s*(\d+)\s*</b>\s*jobs? found", re.IGNORECASE)


def _field(name: str) -> re.Pattern:
    return re.compile(rf"id=['\"]{name}\$(\d+)['\"]\s*>(.*?)</span>", re.IGNORECASE | re.DOTALL)


_TITLE_FIELD = _field("SCH_JOB_TITLE")
_ID_FIELD = _field(r"HRS_APP_JBSCH_I_HRS_JOB_OPENING_ID")
_LOCATION_FIELD = _field("LOCATION")
_DEPT_FIELD = _field(r"HRS_APP_JBSCH_I_HRS_DEPT_DESCR")
_POSTED_FIELD = _field("SCH_OPENED")
_SCRIPT_RE = re.compile(r"<script[^>]*>.*?</script>", re.IGNORECASE | re.DOTALL)
_MAIN_RE = re.compile(r"<div[^>]*id=['\"]PT_MAIN['\"][^>]*>(.*)", re.IGNORECASE | re.DOTALL)


def search_url(site_id: str) -> str:
    return f"{ONEUSG_BASE}{SEARCH_PATH}?FOCUS=Applicant&SiteId={site_id}"


def posting_url(site_id: str, job_id: str) -> str:
    """The posting's public deep link (what the site's own "Email this
    Job" shares). PostingSeq is 1 for every posting seen live."""
    return (
        f"{ONEUSG_BASE}{SEARCH_PATH}?Page=HRS_APP_JBPST_FL&Action=U&FOCUS=Applicant"
        f"&SiteId={site_id}&JobOpeningId={job_id}&PostingSeq=1"
    )


def parse_form_state(page: str) -> dict[str, str]:
    """The hidden fields of the page's main form (win0)."""
    form = _FORM_RE.search(page)
    if form is None:
        raise ValueError("OneUSG page has no win0 form (layout change or error page)")
    fields: dict[str, str] = {}
    for tag in _HIDDEN_RE.findall(form.group(1)):
        attrs = {m.group(1).lower(): m.group(2) if m.group(2) is not None else m.group(3) for m in _ATTR_RE.finditer(tag)}
        name = attrs.get("name")
        if name:
            fields[name] = html.unescape(attrs.get("value", ""))
    if "ICSID" not in fields:
        raise ValueError("OneUSG form has no ICSID (layout change or error page)")
    return fields


def jobs_found(page: str) -> int | None:
    match = _FOUND_RE.search(page)
    return int(match.group(1)) if match else None


def _values(pattern: re.Pattern, page: str) -> dict[int, str]:
    return {int(m.group(1)): strip_html(m.group(2)) for m in pattern.finditer(page)}


def parse_results(page: str) -> list[dict]:
    """[{id, title, location, department, posted}] for every loaded row."""
    titles = _values(_TITLE_FIELD, page)
    ids = _values(_ID_FIELD, page)
    locations = _values(_LOCATION_FIELD, page)
    depts = _values(_DEPT_FIELD, page)
    posted = _values(_POSTED_FIELD, page)
    rows = []
    for index in sorted(titles):
        job_id = ids.get(index, "").strip()
        if not job_id:
            continue
        rows.append(
            {
                "id": job_id,
                "title": titles[index].strip(),
                "location": locations.get(index, "").strip(),
                "department": depts.get(index, "").strip(),
                "posted": posted.get(index, "").strip(),
            }
        )
    return rows


def parse_posted_date(value: str | None) -> datetime | None:
    """OneUSG's "12/21/2026" as aware UTC midnight."""
    if not value:
        return None
    try:
        return datetime.strptime(value.strip(), "%m/%d/%Y").replace(tzinfo=UTC)
    except ValueError:
        return None


def extract_description(page: str) -> str:
    """Readable text of a posting page's main area, scripts removed."""
    main = _MAIN_RE.search(page)
    body = main.group(1) if main else page
    return strip_html(_SCRIPT_RE.sub(" ", body))


def _title_matches_keywords(title: str, keywords: list[str]) -> bool:
    title_lower = title.lower()
    return any(re.search(rf"\b{re.escape(kw.lower())}\b", title_lower) for kw in keywords)


class OneUsgFetcher(SourceFetcher):
    def __init__(self, client: httpx.Client | None = None):
        # Cookies matter: the first GET redirects through a cookie check,
        # and every later request must carry the same session.
        self._client = client or httpx.Client(
            headers={"User-Agent": USER_AGENT}, timeout=30, follow_redirects=True
        )
        # Every Job ID in the full listing, before title filtering -- the
        # "everything currently listed" signal for expiry.
        self.listed_ids: set[str] = set()
        # True when the listing stopped short of "N jobs found" (MAX_PAGES
        # hit, or "more" added nothing). listed_ids is then incomplete, so
        # the pipeline must not expire stored jobs that just didn't load.
        self.truncated = False
        self.listing: list[RawJob] = []

    def _post(self, page: str, action: str) -> str:
        fields = parse_form_state(page)
        fields["ICAction"] = action
        response = self._client.post(f"{ONEUSG_BASE}{SEARCH_PATH}", data=fields)
        response.raise_for_status()
        return response.text

    def list_jobs(self, site_id: str) -> list[dict]:
        response = self._client.get(search_url(site_id))
        response.raise_for_status()
        page = self._post(response.text, VIEW_ALL_ACTION)
        total = jobs_found(page)
        if total is None:
            raise ValueError(f"OneUSG site {site_id}: results page has no job count")
        rows = parse_results(page)
        pages = 1
        while len(rows) < total and pages < MAX_PAGES:
            time.sleep(_PAGE_PAUSE_SECONDS)
            page = self._post(page, MORE_ACTION)
            more = parse_results(page)
            if len(more) <= len(rows):
                break  # "more" added nothing; don't loop forever
            rows = more
            pages += 1
        if len(rows) < total:
            logger.warning("OneUSG site %s: loaded %d of %d jobs; skipping expiry this run", site_id, len(rows), total)
            self.truncated = True
        return rows

    def fetch_jobs(self, source_cfg: dict) -> list[RawJob]:
        site_id = str(source_cfg["board_token"]).strip()
        company = source_cfg.get("name", f"OneUSG {site_id}")
        keywords = source_cfg.get("keywords", []) + source_cfg.get("sales_keywords", [])
        ai_keywords = source_cfg.get("ai_keywords", [])
        aliases = source_cfg.get("location_aliases") or {}
        fixed_location = source_cfg.get("location")

        rows = self.list_jobs(site_id)
        if not rows:
            # USG schools always have something posted (student jobs at
            # least); an empty list is likely an error page, and treating
            # it as "everything closed" would expire every stored job.
            raise ValueError(f"{company}: OneUSG listed no jobs")
        self.listed_ids.update(r["id"] for r in rows)

        def row_job(row: dict) -> RawJob:
            return RawJob(
                external_id=row["id"],
                ats_type=ATSType.ONEUSG,
                company=company,
                title=row["title"],
                url=posting_url(site_id, row["id"]),
                location=fixed_location or aliases.get(row["location"], row["location"]) or None,
                remote=False,
                description_raw="",
                posted_at=parse_posted_date(row["posted"]),
            )

        self.listing = [row_job(r) for r in rows]
        wanted = set(source_cfg.get("wanted_keys", ()))
        candidates = [
            r
            for r in rows
            if r["id"] in wanted
            or _title_matches_keywords(r["title"], keywords)
            or matches_ai_title(r["title"], ai_keywords)
        ]
        candidates.sort(key=lambda r: r["id"] not in wanted)  # never cut by the cap below
        if len(candidates) > MAX_DETAIL_FETCHES:
            logger.warning(
                "%s: %d OneUSG title matches, only fetching the first %d", company, len(candidates), MAX_DETAIL_FETCHES
            )
            candidates = candidates[:MAX_DETAIL_FETCHES]

        raw_jobs: list[RawJob] = []
        for index, row in enumerate(candidates):
            if index:
                time.sleep(_DETAIL_PAUSE_SECONDS)
            job = row_job(row)
            job.description_raw = self._fetch_description(job.url, row)
            raw_jobs.append(job)
        return raw_jobs

    def _fetch_description(self, url: str, row: dict) -> str:
        fallback = f"{row['title']}. Department: {row['department']}." if row["department"] else row["title"]
        try:
            response = self._client.get(url)
            response.raise_for_status()
        except Exception as exc:  # noqa: BLE001 -- the listing row is still worth keeping
            logger.warning("OneUSG detail fetch failed for %s: %s", url, exc)
            return fallback
        return extract_description(response.text) or fallback
