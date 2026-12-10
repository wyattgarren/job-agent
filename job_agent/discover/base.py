from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from job_agent.models import ApplyMode, ATSType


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


class SourceFetcher(ABC):
    @abstractmethod
    def fetch_jobs(self, source_cfg: dict) -> list[RawJob]:
        """Fetch all open jobs for one source config entry from config/sources.yaml."""
