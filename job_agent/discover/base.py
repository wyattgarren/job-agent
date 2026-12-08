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


class SourceFetcher(ABC):
    @abstractmethod
    def fetch_jobs(self, source_cfg: dict) -> list[RawJob]:
        """Fetch all open jobs for one source config entry from config/sources.yaml."""
