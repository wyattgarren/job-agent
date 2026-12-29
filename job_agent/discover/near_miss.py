"""Near misses: postings one filter rule away from being scored, kept for
the dashboard's Screened out page so a rule that hides good jobs shows up.

Pure rules on listings the discover run already downloaded: no LLM calls
and no extra requests. A posting counts only when exactly one rule
dropped it (title keywords, location, or a title word like "Developer")
and its title or place looks relevant. Most of a hospital's or school's
listing is nowhere near, and is never stored.

"Bring back" marks a row as requested. The next discover run then fetches
that posting like any match and skips the filters for it, so it gets one
normal scoring call.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlmodel import Session, select

from job_agent.config import Settings
from job_agent.discover.base import RawJob
from job_agent.discover.filters import (
    classify_track,
    has_whole_word,
    is_excluded_ot_title,
    is_fully_remote,
    is_other_state_territory,
    matches_location,
    names_georgia,
    title_exclude_hit,
)
from job_agent.discover.ghost import is_too_old
from job_agent.models import JobTrack, NearMiss

logger = logging.getLogger(__name__)

RULE_KEYWORDS = "title keywords"
RULE_LOCATION = "location"
RULE_TITLE_WORD = "title word"

# Newest rows kept per source, so one huge board can't fill the page.
MAX_PER_SOURCE = 60

# Wider than sources.yaml's keywords on purpose. Job board slugs are
# lowercase, so "it" is matched in any case.
_IT_TITLE_RE = re.compile(
    r"\b(it|information (technology|systems?|security)|computers?|networks?|networking|systems?"
    r"|desktops?|help ?desk|service desk|tech support|technical|technology|software|applications?"
    r"|cyber\w*|data|crm|erp|support engineer|client support"
    r"|(business|operations|compliance|reporting) analyst)\b",
    re.IGNORECASE,
)
_AI_TITLE_RE = re.compile(
    r"\b(ai|genai|artificial intelligence|machine learning|llm|automation)\b", re.IGNORECASE
)
_SALES_TITLE_RE = re.compile(
    r"\b(sales|business development|market development|account (executive|representative|coordinator)"
    r"|customer success|partnerships?)\b",
    re.IGNORECASE,
)
# Teaching, student-only, clinical and trades titles that share words with
# IT ones ("Lecturer, Information Systems", "HVAC Systems Technician").
_NOT_NEAR_RE = re.compile(
    r"\b(professor|faculty|lecturer|instructor|teacher|tutor|postdoc\w*|tenure\w*|chair|dean|student"
    r"|work study|research|nurse|rn|lpn|physician|medical|imaging|radiolog\w*|patient|clinical"
    r"|surgical|therap\w*|laborator\w*|lab|hvac|maintenance|electrical|mechanical|police|counselor"
    r"|coach|paraprofessional|vice president|avp|mgr|head)\b",
    re.IGNORECASE,
)
_NUMBERED_SENIOR_RE = re.compile(r"\b(iii|iv|v)\b", re.IGNORECASE)
# Exclude words that sometimes hide an entry-level job. The seniority and
# clinical ones never do, so a posting they drop isn't a near miss.
_SHOWN_EXCLUDE_TERMS = {"developer", "legal", "front desk"}
_US_ONLY = {"us", "usa", "united states", "north america"}


@dataclass
class Miss:
    rule: str
    detail: str
    track: JobTrack


def _location_is_near(job: RawJob) -> bool:
    """A Georgia place we don't list, a remote job tied to some other
    place, or a bare "United States". An office in another state isn't."""
    location = (job.location or "").lower()
    if names_georgia(location) or location.strip() in _US_ONLY:
        return True
    remote = job.remote or "remote" in location
    return remote and bool(re.search(r"\b(us|usa|united states)\b|,\s*[a-z]{2}\b", location))


def _near_title_track(title: str, sells: bool) -> JobTrack | None:
    if _NOT_NEAR_RE.search(title) or _NUMBERED_SENIOR_RE.search(title):
        return None
    if _AI_TITLE_RE.search(title):
        return JobTrack.AI
    if sells and _SALES_TITLE_RE.search(title):
        return JobTrack.SALES
    return JobTrack.IT if _IT_TITLE_RE.search(title) else None


def find_miss(job: RawJob, source_cfg: dict, settings: Settings) -> Miss | None:
    """The one rule that dropped this posting, or None if it passed them
    all, failed more than one, or was never relevant."""
    filters = settings.filters
    if not filters.location.accept_remote_us and is_fully_remote(job):
        return None  # remote is a choice, not a rule that might be too strict
    sales_keywords = source_cfg.get("sales_keywords", [])
    track = classify_track(
        job, source_cfg.get("keywords", []), filters.ambiguous_titles,
        sales_keywords, source_cfg.get("ai_keywords", []), source_cfg.get("ot_keywords", []),
    )
    # A listing can lack the location (iCIMS sitemaps have only titles).
    location_ok = (
        job.location_prefiltered
        or (job.location is None and not job.remote)
        or matches_location(job, filters.location)
    )
    excluded_by = title_exclude_hit(job, filters.title_exclude, filters.title_exclude_override)

    if track is None:
        near = _near_title_track(job.title, bool(sales_keywords))
        if near is None or not location_ok or excluded_by:
            return None
        return Miss(RULE_KEYWORDS, "no title keyword matched", near)

    if track == JobTrack.SALES and (
        title_exclude_hit(job, filters.sales_title_exclude) or is_other_state_territory(job, filters.location)
    ):
        return None
    if track == JobTrack.AI and has_whole_word(job.title, filters.ai_title_exclude):
        return None
    if track == JobTrack.OT and is_excluded_ot_title(job.title, filters.ot_title_exclude):
        return None
    if location_ok and excluded_by:
        # "Lead Generation" is sales work, not a team lead.
        shown = excluded_by.lower() in _SHOWN_EXCLUDE_TERMS or "lead gen" in job.title.lower()
        return Miss(RULE_TITLE_WORD, f'title has "{excluded_by}"', track) if shown else None
    if not location_ok and not excluded_by and _location_is_near(job):
        return Miss(RULE_LOCATION, f"location is {job.location}", track)
    return None


def requested_keys(session: Session, source: str) -> dict[str, NearMiss]:
    """Rows waiting for this source's next fetch, by posting key."""
    rows = session.exec(
        select(NearMiss).where(
            NearMiss.source == source, NearMiss.requested_at.is_not(None), NearMiss.job_id.is_(None)
        )
    ).all()
    return {row.key: row for row in rows}


def sync_near_misses(
    session: Session,
    settings: Settings,
    source_cfg: dict,
    source: str,
    postings: list[RawJob],
    matched_keys: set[str],
    existing_urls: set[str],
    listed_keys: set[str],
    complete: bool,
    now: datetime | None = None,
) -> None:
    """Store this run's near misses for one source and drop the ones no
    longer listed (unless the listing was cut short). Best-effort, like
    source health: a failure here must never stop discovery."""
    now = now or datetime.now(UTC)
    max_age = settings.filters.ghost.max_posting_age_days
    try:
        rows = {r.key: r for r in session.exec(select(NearMiss).where(NearMiss.source == source)).all()}
        misses: dict[str, tuple[RawJob, Miss]] = {}
        for job in postings:
            if job.key in matched_keys or job.url in existing_urls or is_too_old(job, now, max_age):
                continue
            miss = find_miss(job, source_cfg, settings)
            if miss is not None:
                misses[job.key] = (job, miss)

        listed = listed_keys | {job.key for job in postings}
        for key, row in list(rows.items()):
            pinned = row.requested_at is not None or row.job_id is not None
            if key in misses or (pinned and key in listed) or (not complete and key not in listed):
                continue
            session.delete(row)
            del rows[key]

        def newest_first(item):
            posted = item[0].posted_at
            return posted.timestamp() if posted else 0.0

        room = max(0, MAX_PER_SOURCE - len(rows))
        for job, miss in sorted(misses.values(), key=newest_first, reverse=True):
            row = rows.get(job.key)
            if row is None:
                if room == 0:
                    continue
                room -= 1
                row = NearMiss(source=source, key=job.key, ats=job.ats_type.value, first_seen=now)
            row.company, row.title, row.url = job.company, job.title, job.url
            row.location, row.posted_at, row.track = job.location, job.posted_at, miss.track
            row.rule, row.detail = miss.rule, miss.detail
            session.add(row)
        session.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not record near misses for %s: %s", source, exc)
        session.rollback()
