from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SETTINGS_PATH = PROJECT_ROOT / "config" / "settings.yaml"
DEFAULT_SOURCES_PATH = PROJECT_ROOT / "config" / "sources.yaml"
DEFAULT_MASTER_RESUME_PATH = PROJECT_ROOT / "data" / "master_resume.yaml"


class LLMSettings(BaseModel):
    model: str | None = None


class PathSettings(BaseModel):
    database: str = "job_agent.db"
    output_dir: str = "output"


class LocationFilterSettings(BaseModel):
    accept_remote_us: bool = True
    accept_bare_georgia: bool = True
    # region label -> list of city names, purely organizational -- matching
    # flattens all regions together. Edit this to add/remove cities.
    georgia_cities: dict[str, list[str]] = {}


# Titles containing any of these are never a fit regardless of keyword
# match -- seniority tiers, legal/credentialed roles, and specialized
# engineering/dev roles this candidate's resume can't honestly support.
DEFAULT_TITLE_EXCLUDE = [
    "Senior",
    "Sr.",
    "Staff",
    "Lead",
    "Principal",
    "Manager",
    "Director",
    "VP",
    "Head of",
    "Architect",
    "Attorney",
    "Counsel",
    "Legal",
    "Paralegal",
    "SME",
    "Developer",
    "Engineer III",
    "Engineer IV",
    "Front Desk",
    "Chief",
    "Supervisor",
    "Nursing",
    "Nurse",
    "Patient Care",
    "Clinical Technician",
    "Surgical",
    "Pharmacy Technician",
    "Pharmacy Tech",
    "Pharmacist",
    "Sterile",
    "Front Office",
    "Patient Access",
    "Environmental Services",
    "Medical Lab",
    "Emergency Medical Technician",
    "Peer Specialist",
    "Mental Health",
    "Sr",
]

# Generic titles that don't by themselves say whether the role is IT
# support -- these fall back to checking the job description before being
# rejected outright.
DEFAULT_AMBIGUOUS_TITLES = [
    "Analyst",
    "Specialist",
    "Associate",
    "Coordinator",
    "Representative",
    "Intern",
]

# A title containing one of these unambiguous IT-role phrases skips the
# *clinical/role* entries in DEFAULT_TITLE_EXCLUDE above (but never the
# seniority ones -- see _SENIORITY_EXCLUDE_TERMS in discover/filters.py).
# Hospital IT postings routinely combine a real IT title with a clinical
# department name, e.g. "Application Analyst - Patient Access" or
# "Nursing Informatics Analyst" -- without this, the clinical excludes
# would hide real IT roles.
DEFAULT_TITLE_EXCLUDE_OVERRIDE = [
    "Application Analyst",
    "Informatics",
    "Systems Analyst",
    "HRIS Analyst",
    "IT Specialist",
    "Service Desk",
    "Desktop Support",
]


class FilterSettings(BaseModel):
    title_exclude: list[str] = list(DEFAULT_TITLE_EXCLUDE)
    title_exclude_override: list[str] = list(DEFAULT_TITLE_EXCLUDE_OVERRIDE)
    ambiguous_titles: list[str] = list(DEFAULT_AMBIGUOUS_TITLES)
    location: LocationFilterSettings = LocationFilterSettings()


class HardBlockerSettings(BaseModel):
    reject_if_clearance_required: bool = True
    max_required_years_experience: int = 4
    require_held_certifications: bool = True
    reject_internship_requiring_enrollment: bool = True


class ApplicationCapSettings(BaseModel):
    max_per_company: int = 2
    window_days: int = 30


class ExpirySettings(BaseModel):
    # Safety brake on discovery-time expiration: if a single source's
    # fetch would expire at least `safety_brake_min_count` jobs AND more
    # than `safety_brake_fraction` of that source's currently-expirable
    # jobs, expire none of them for that source this run -- almost
    # certainly a source outage or a bad filter change, not a real mass
    # posting-removal event.
    safety_brake_fraction: float = 0.5
    safety_brake_min_count: int = 3


class HeldSessionSettings(BaseModel):
    # How many NEEDS_HUMAN browser sessions (held open for you to finish
    # by hand) can be open at once -- opening one more than this closes
    # the oldest, saving whatever was typed into it first.
    max_concurrent: int = 2
    # How long a held session waits with nothing happening before it
    # closes itself (saving whatever was typed first).
    idle_timeout_minutes: float = 30.0


class ScheduleSettings(BaseModel):
    # Twice-daily launchd run times, "HH:MM" 24-hour.
    morning_time: str = "07:30"
    evening_time: str = "18:00"
    dashboard_port: int = 8000
    # How long a scheduled run waits for internet before giving up and
    # skipping (never touching job state) for this run.
    internet_wait_minutes: float = 10.0
    internet_check_interval_seconds: float = 30.0


class Settings(BaseSettings):
    # Absolute, not ".env": pydantic-settings resolves a relative env_file
    # against the process's current working directory, not this file's
    # location -- under launchd (default WorkingDirectory "/" unless a
    # plist sets one) a relative path would silently fail to load,
    # leaving NTFY_TOPIC/etc. unset with no error.
    # .env.local, if present, is loaded second and wins on conflict --
    # same convention as Vite/Next.js's ".local" override files, for
    # secrets you want on this machine without touching the shared .env.
    model_config = SettingsConfigDict(
        env_file=(str(PROJECT_ROOT / ".env"), str(PROJECT_ROOT / ".env.local")), extra="ignore"
    )

    score_threshold: int = 65
    stretch_threshold: int = 40
    rate_limit_seconds: float = 1.0
    llm: LLMSettings = LLMSettings()
    paths: PathSettings = PathSettings()
    filters: FilterSettings = FilterSettings()
    hard_blockers: HardBlockerSettings = HardBlockerSettings()
    application_cap: ApplicationCapSettings = ApplicationCapSettings()
    held_sessions: HeldSessionSettings = HeldSessionSettings()
    expiry: ExpirySettings = ExpirySettings()
    schedule: ScheduleSettings = ScheduleSettings()

    ntfy_topic: str | None = None
    usajobs_api_key: str | None = None
    usajobs_email: str | None = None

    @property
    def database_path(self) -> Path:
        return PROJECT_ROOT / self.paths.database

    @property
    def output_dir(self) -> Path:
        return PROJECT_ROOT / self.paths.output_dir


def load_settings(path: Path = DEFAULT_SETTINGS_PATH) -> Settings:
    raw: dict = {}
    if path.exists():
        raw = yaml.safe_load(path.read_text()) or {}
    return Settings(**raw)


def load_sources(path: Path = DEFAULT_SOURCES_PATH) -> dict:
    if not path.exists():
        return {"sources": []}
    return yaml.safe_load(path.read_text()) or {"sources": []}


@lru_cache
def get_settings() -> Settings:
    return load_settings()
