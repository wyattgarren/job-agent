from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime

from job_agent.models import ApplyMode, ATSType, JobTrack

# Values for RawJob.workplace.
REMOTE = "remote"
HYBRID = "hybrid"
ONSITE = "onsite"

_WORKPLACES = {
    "remote": REMOTE, "fully remote": REMOTE, "100% remote": REMOTE,
    "virtual": REMOTE, "fully virtual": REMOTE,
    "hybrid": HYBRID, "hybrid remote": HYBRID,
    "onsite": ONSITE, "on-site": ONSITE, "on site": ONSITE,
}


def parse_workplace(value: object) -> str | None:
    """A source's own workplace label ("Remote", "On-site"...). Anything
    unfamiliar ("Remote Eligible", "unspecified") is None, not a guess."""
    return _WORKPLACES.get(value.strip().lower()) if isinstance(value, str) else None


@dataclass
class RawJob:
    external_id: str
    ats_type: ATSType
    company: str
    title: str
    url: str
    location: str | None
    remote: bool
    description_raw: str
    apply_mode: ApplyMode = ApplyMode.AUTOMATED
    manual_apply_reason: str | None = None
    location_verified: bool = True
    # True when the fetcher itself already made an authoritative location
    # keep/reject decision for this job (e.g. Workday's alias-resolved
    # _resolve_location) -- the pipeline's generic location filter must not
    # re-check raw/unresolved location text in that case, or it silently
    # re-drops jobs the fetcher already decided to keep.
    location_prefiltered: bool = False
    # True for a USAJOBS "Recent graduates" (Pathways) hiring-path posting.
    is_pathways: bool = False
    # USAJOBS occupational series codes (e.g. "2210"), from
    # MatchedObjectDescriptor.JobCategory -- always empty for non-USAJOBS
    # fetchers, which don't carry this concept.
    job_series: list[str] = field(default_factory=list)
    # USAJOBS grade range (e.g. "05"/"09"), from
    # MatchedObjectDescriptor.UserArea.Details.LowGrade/HighGrade.
    grade_low: str | None = None
    grade_high: str | None = None
    # USAJOBS pay plan code for that grade range, from
    # MatchedObjectDescriptor.JobGrade[0].Code -- usually "GS", but not
    # always (confirmed live: a U.S. Courts 2210 posting came back "CL",
    # the judicial branch's own Court Personnel System, not General
    # Schedule at all -- labeling that "GS-25" would be wrong, since
    # grade 25 doesn't even exist on the GS scale).
    pay_plan: str | None = None
    # When the posting was first published (aware UTC), from the source's
    # own date field via discover.ghost.parse_posted_at. None = unknown.
    posted_at: datetime | None = None
    # Soft ghost/scam warnings set by the pipeline (discover/ghost.py).
    ghost_flags: list[str] = field(default_factory=list)
    # IT support, sales or AI, set by discover/filters.py's keyword gate.
    track: JobTrack = JobTrack.IT
    # The posting's id on the listing page, when that differs from
    # external_id (Workday lists a path, its detail page a requisition id).
    listing_key: str | None = None
    # REMOTE, HYBRID or ONSITE when the source has a field that says so,
    # else None and filters.is_fully_remote goes by the wording.
    workplace: str | None = None

    @property
    def key(self) -> str:
        return self.listing_key or self.external_id


class SourceFetcher(ABC):
    @abstractmethod
    def fetch_jobs(self, source_cfg: dict) -> list[RawJob]:
        """Fetch all open jobs for one source config entry from config/sources.yaml.

        A fetcher that returns only title matches also sets `self.listing`
        to every posting it saw (no description, location None if the
        listing doesn't say), and always fetches the postings whose keys
        are in source_cfg["wanted_keys"] (brought back on the Screened out
        page), whatever their title or location."""
