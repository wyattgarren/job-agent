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
    # False drops fully remote jobs everywhere and skips sources marked
    # remote_only in sources.yaml. Hybrid jobs always count as office jobs.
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
    # Hospital support roles that end in "Support Tech(nician)" (e.g.
    # "Patient Support Technician") would otherwise match the IT keyword
    # "Support Technician". Real hospital IT titles that name a clinical
    # area ("Clinical Systems Analyst") are re-admitted by the override list.
    "Patient",
    "Clinical",
    "Pharmacy",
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


class GhostFilterSettings(BaseModel):
    # Rule-based ghost/scam checks run at discovery, before scoring (see
    # discover/ghost.py). A posting with no readable posted date is never
    # dropped for age.
    enabled: bool = True
    # Drop postings first published more than this many days ago.
    max_posting_age_days: int = 60
    # Skip a whole board (and flag it in the run summary) when even its
    # newest posting is older than this.
    stale_board_days: int = 90
    # Keep only the newest of several postings from one company with the
    # same title and description.
    collapse_reposts: bool = True
    # Any of these in the title/description drops the posting outright.
    # Kept narrow on purpose: a hard hit drops the posting with no human
    # look, so a bare word like "WhatsApp" (real support desks use it as a
    # ticket channel) or "wire transfer" (bank ops roles) only warns.
    scam_phrases: list[str] = [
        "interview via telegram",
        "interview on telegram",
        "interview via whatsapp",
        "interview on whatsapp",
        "contact us on telegram",
        "contact us on whatsapp",
        "text us on whatsapp",
        "google hangouts interview",
        "purchase your own equipment",
        "purchase equipment with a check",
        "pay for training",
        "training fee",
        "registration fee",
        "application fee",
        "deposit a check",
        "deposit the check",
        "send you a check",
        "cashier's check",
    ]
    # A personal webmail contact (gmail, yahoo, ...) gets a CHECK POSTING
    # badge; set true to drop those postings outright instead.
    reject_freemail_contact: bool = False
    # These only add a warning badge on the dashboard.
    warning_phrases: list[str] = [
        "telegram",
        "whatsapp",
        "gift card",
        "money order",
        "immediate start no experience",
        "no interview",
        "hiring immediately",
        "unlimited earning",
        "work from your phone",
        "text me at",
    ]
    min_description_chars: int = 400
    # Sales track only. Commission sales is where MLM and pay-to-join
    # schemes hide, but real OTE/uncapped-commission roles are common, so
    # "commission" and "uncapped" alone never flag anything.
    # Any of these drops a sales posting outright:
    sales_scam_phrases: list[str] = [
        "starter kit",
        "pay to join",
        "joining fee",
        "membership fee",
        "network marketing",
        "multi-level marketing",
        "multi level marketing",
        "build your downline",
        "your downline",
        "initial investment",
        "investment required",
        "purchase inventory",
        "buy your own inventory",
    ]
    # These only add a CHECK POSTING badge to a sales posting:
    sales_warning_phrases: list[str] = [
        "commission only",
        "commission-only",
        "100% commission",
        "straight commission",
        "1099",
        "independent contractor",
        "be your own boss",
        "financial freedom",
        "unlimited income",
        "set your own hours",
    ]
    # A sales posting with a commission-only phrase AND one of these
    # get-rich phrases is dropped: that pairing is the classic MLM /
    # insurance-recruiter pitch, not a real sales job.
    sales_pitch_phrases: list[str] = [
        "be your own boss",
        "financial freedom",
        "unlimited income",
        "work from your phone",
        "recruit your own team",
    ]


# Sales-track-only title excludes (on top of title_exclude, whose
# seniority terms apply to both tracks): store-floor and route jobs that
# say "sales" but aren't a career sales role.
DEFAULT_SALES_TITLE_EXCLUDE = [
    "Retail",
    "Store",
    "Cashier",
    "Merchandiser",
    "Route Sales",
    "Driver",
    "Seasonal",
    # Senior-in-all-but-name AE tiers that want years of closing history.
    "Enterprise Account",
    "Account Executive, Enterprise",
    "Account Executive - Enterprise",
    "Enterprise Sales Executive",
    "Large Enterprise",
    "Strategic",
    "Upmarket",
    "Major Account",
    "Named Account",
]


# AI-track-only title excludes (on top of title_exclude), matched as whole
# words: automation that isn't AI or office automation (factory, lab,
# building), academic, student and research posts, and selling AI rather
# than building or running it.
DEFAULT_AI_TITLE_EXCLUDE = [
    "Marketing",
    "Building Automation",
    "Controls",
    "PLC",
    "Industrial",
    "Manufacturing",
    "Instrumentation",
    "Electrical",
    "Mechanical",
    "Laboratory",
    "Lab",
    "Clinical",
    "Test",
    "QA",
    "Professor",
    "Instructor",
    "Lecturer",
    "Faculty",
    "Teaching Assistant",
    "Graduate Assistant",
    "Student",
    "Research",
    "Scientist",
    "Postdoctoral",
    "PhD",
    "Advanced Degree",
    "Experienced",
    "Sales",
    "Seller",
]


# Controls-and-networks-trial-only title excludes (on top of title_exclude), matched
# as whole words: teaching the trade, selling it, upper pay grades, and
# occupational therapy, which is also "OT". A bare number only counts as a
# grade ("Technician 3"), not as a shift ("Shift 3").
DEFAULT_OT_TITLE_EXCLUDE = [
    "Occupational",
    "Therapy",
    "Therapist",
    "Rehab",
    "Instructor",
    "Professor",
    "Faculty",
    "Teacher",
    "Sales",
    "III",
    "IV",
    "3",
    "4",
]


class FilterSettings(BaseModel):
    title_exclude: list[str] = list(DEFAULT_TITLE_EXCLUDE)
    sales_title_exclude: list[str] = list(DEFAULT_SALES_TITLE_EXCLUDE)
    ai_title_exclude: list[str] = list(DEFAULT_AI_TITLE_EXCLUDE)
    ot_title_exclude: list[str] = list(DEFAULT_OT_TITLE_EXCLUDE)
    title_exclude_override: list[str] = list(DEFAULT_TITLE_EXCLUDE_OVERRIDE)
    ambiguous_titles: list[str] = list(DEFAULT_AMBIGUOUS_TITLES)
    location: LocationFilterSettings = LocationFilterSettings()
    ghost: GhostFilterSettings = GhostFilterSettings()


class HardBlockerSettings(BaseModel):
    reject_if_clearance_required: bool = True
    max_required_years_experience: int = 4
    require_held_certifications: bool = True
    reject_internship_requiring_enrollment: bool = True


class SalesStretchSettings(BaseModel):
    # An entry-level tech sales job whose only gap is this many years of
    # sales experience (or fewer) is kept as STRETCH even when it scores
    # below stretch_threshold. 0 turns the rule off.
    max_required_years: int = 1
    # Only these titles qualify, matched as whole words.
    titles: list[str] = [
        "SDR",
        "BDR",
        "Sales Development",
        "Business Development Representative",
        "Business Development Rep",
        "Business Development Associate",
    ]
    # What a posting that wants a year of sales experience also lists. A
    # missing skill that names none of these (a language, a license) is a
    # separate gap, so the job stays rejected.
    experience_terms: list[str] = [
        "sales",
        "SDR",
        "BDR",
        "business development",
        "sales development",
        "prospecting",
        "outbound",
        "outreach",
        "cold calling",
        "cold calls",
        "cold call",
        "lead generation",
        "lead qualification",
        "pipeline",
        "quota",
        "telemarketing",
        "CRM",
        "Salesforce",
        "HubSpot",
        "Salesloft",
        "ZoomInfo",
        "Gong",
    ]


class ApplicationCapSettings(BaseModel):
    max_per_company: int = 2
    # Source name -> its own limit, for one source that is really many
    # employers (a state's job board).
    max_per_company_overrides: dict[str, int] = {}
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


class ScheduleSettings(BaseModel):
    # Twice-daily launchd run times, "HH:MM" 24-hour.
    morning_time: str = "07:30"
    evening_time: str = "18:00"
    dashboard_port: int = 8000
    # How long a scheduled run waits for internet before giving up and
    # skipping (never touching job state) for this run.
    internet_wait_minutes: float = 10.0
    internet_check_interval_seconds: float = 30.0


class ApplicationTrackingSettings(BaseModel):
    # An applied job with no outcome yet gets a "Follow up?" badge once
    # this many days have passed since applying (or since the last
    # follow-up Wyatt recorded).
    follow_up_days: int = 10


class NetworkSettings(BaseModel):
    # Added to the company name in the "Find someone" links, so LinkedIn's
    # people search favors fellow alumni. Blank searches the company only.
    school: str = ""
    # Marking someone "Messaged" sets a reminder this many days out.
    follow_up_days: int = 7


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
    sales_stretch: SalesStretchSettings = SalesStretchSettings()
    application_cap: ApplicationCapSettings = ApplicationCapSettings()
    expiry: ExpirySettings = ExpirySettings()
    schedule: ScheduleSettings = ScheduleSettings()
    applications: ApplicationTrackingSettings = ApplicationTrackingSettings()
    network: NetworkSettings = NetworkSettings()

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
    config = yaml.safe_load(path.read_text()) or {"sources": []}
    # A source can add its own phrases to a shared list: YAML can't join
    # lists, so [*it_keywords, "Its Title"] arrives as a list in a list.
    for source in config.get("sources") or []:
        for name in ("keywords", "sales_keywords", "ai_keywords", "ot_keywords"):
            if source.get(name):
                source[name] = [
                    phrase
                    for item in source[name]
                    for phrase in (item if isinstance(item, list) else [item])
                ]
    return config


@lru_cache
def get_settings() -> Settings:
    return load_settings()
