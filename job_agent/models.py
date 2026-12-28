import json
from datetime import UTC, date, datetime
from enum import Enum

from sqlmodel import Field, Relationship, SQLModel


def utcnow() -> datetime:
    return datetime.now(UTC)


class JobState(str, Enum):
    DISCOVERED = "DISCOVERED"
    SCORED = "SCORED"
    TAILORED = "TAILORED"
    PENDING_APPROVAL = "PENDING_APPROVAL"
    APPROVED = "APPROVED"
    APPLIED = "APPLIED"
    REJECTED = "REJECTED"
    NEEDS_HUMAN = "NEEDS_HUMAN"
    FAILED = "FAILED"
    EXPIRED = "EXPIRED"


class ATSType(str, Enum):
    GREENHOUSE = "greenhouse"
    LEVER = "lever"
    ASHBY = "ashby"
    WORKDAY = "workday"
    USAJOBS = "usajobs"
    SMARTRECRUITERS = "smartrecruiters"
    ICIMS = "icims"
    RSS = "rss"
    SUCCESSFACTORS = "successfactors"
    ONEUSG = "oneusg"
    HIMALAYAS = "himalayas"
    PAYLOCITY = "paylocity"
    JAZZHR = "jazzhr"
    # Not a job board: Wyatt applied without job-agent and typed it in (outside.py).
    OUTSIDE = "outside"


class JobTrack(str, Enum):
    """Which search a job came from. IT support is the original track;
    sales (preferably IT/tech sales) was added Dec 2026 with its own
    keywords, scoring rubric and dashboard view. AI (entry-level AI,
    automation and AI-assisted engineering roles) followed the same way.

    OT (building controls, SCADA, OT security, and hands-on network
    jobs like fiber and data center technician) is a trial
    started Dec 2026: title keywords on a few boards and its own scoring
    rubric, to count how many jobs fit before building a full track."""

    IT = "IT"
    SALES = "SALES"
    AI = "AI"
    OT = "OT"


class FitTier(str, Enum):
    GOOD_FIT = "good_fit"
    STRETCH = "stretch"


class ApplyMode(str, Enum):
    AUTOMATED = "automated"
    MANUAL = "manual"


class Job(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    external_id: str | None = None
    ats_type: ATSType
    company: str
    title: str
    url: str = Field(unique=True, index=True)
    location: str | None = None
    remote: bool = False
    # The source's own label when it has one: "remote", "hybrid" or "onsite"
    # (discover/base.py). None on jobs stored before Dec 2026.
    workplace: str | None = None
    location_verified: bool = True
    is_pathways: bool = False
    low_grade: str | None = None
    high_grade: str | None = None
    pay_plan: str | None = None
    # Consecutive scoring runs (each already including its own one retry)
    # that came back with a degenerate reason/gap_note. Reset to 0 on any
    # run that succeeds; hitting 3 moves the job to FAILED instead of
    # leaving it DISCOVERED forever.
    degenerate_score_count: int = 0
    description_raw: str = ""
    # When the source says the posting was first published (UTC), or None.
    posted_at: datetime | None = None
    # When discovery last confirmed or asked if the posting is still open
    # (Himalayas only), so the longest-unchecked jobs are asked about first.
    liveness_checked_at: datetime | None = None
    # JSON list of soft ghost/scam warnings from discover/ghost.py, shown
    # as a badge on the dashboard (e.g. "obfuscated recruiter email").
    ghost_flags: str = "[]"
    keywords_matched: str = "[]"
    # IT support, sales, AI or controls/networks -- decided at discovery by which keyword list
    # the title matched (discover/filters.py).
    track: JobTrack = Field(default=JobTrack.IT, index=True)
    # Sales track only: how the role pays, from the scoring call
    # ("base_plus_commission", "commission_only", "salary", "unknown").
    pay_structure: str | None = None
    state: JobState = Field(default=JobState.DISCOVERED, index=True)
    score: int | None = None
    score_reason: str | None = None
    fit_tier: FitTier | None = None
    fit_gap_note: str | None = None
    apply_mode: ApplyMode = ApplyMode.AUTOMATED
    manual_apply_reason: str | None = None
    discovered_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)

    applications: list["Application"] = Relationship(back_populates="job")
    transitions: list["StateTransition"] = Relationship(back_populates="job")

    @property
    def has_posting_link(self) -> bool:
        # False for an outside application that was added without a link.
        return self.url.startswith(("http://", "https://"))

    @property
    def ghost_flag_list(self) -> list[str]:
        try:
            flags = json.loads(self.ghost_flags or "[]")
        except ValueError:
            return []
        return flags if isinstance(flags, list) else []


class Application(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    job_id: int = Field(foreign_key="job.id", index=True)

    resume_pdf_path: str | None = None
    cover_letter_pdf_path: str | None = None
    tailored_content_json: str | None = None
    validator_passed: bool | None = None
    validator_report: str | None = None
    screening_answers_json: str | None = None
    screenshots_dir: str | None = None
    submitted_at: datetime | None = None
    confirmation_screenshot_path: str | None = None
    created_at: datetime = Field(default_factory=utcnow)

    job: Job = Relationship(back_populates="applications")


class StateTransition(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    job_id: int = Field(foreign_key="job.id", index=True)
    from_state: JobState | None = None
    to_state: JobState
    reason: str | None = None
    timestamp: datetime = Field(default_factory=utcnow)

    job: Job = Relationship(back_populates="transitions")


class ScoreDetail(SQLModel, table=True):
    """The full structured output of a job's scoring LLM call, kept so the
    skill-gaps report (gaps.py) can reuse it later without a second LLM
    call. A separate table (rather than new Job columns) because
    init_db's create_all adds new tables to an existing database but
    never adds columns to an existing one."""

    id: int | None = Field(default=None, primary_key=True)
    job_id: int = Field(foreign_key="job.id", unique=True, index=True)
    details_json: str = "{}"
    created_at: datetime = Field(default_factory=utcnow)


class RunLog(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    started_at: datetime = Field(default_factory=utcnow)
    ended_at: datetime | None = None
    hours_requested: float = 0.0
    jobs_discovered: int = 0
    jobs_ready_for_approval: int = 0
    jobs_needs_human: int = 0
    jobs_failed: int = 0
    summary_text: str = ""


class ScheduledRunStatus(str, Enum):
    RUNNING = "running"
    SUCCESS = "success"
    # Finished, but at least one stage raised -- the other stages still ran.
    PARTIAL = "partial"
    FAILED = "failed"
    # Didn't run on purpose: offline, or another run held the lock.
    SKIPPED = "skipped"


class ScheduledRun(SQLModel, table=True):
    """One row per launchd-triggered `scheduled-run`, so the dashboard can
    show whether each one actually happened and worked. Separate from
    RunLog (which is the manual `run --hours` loop) so neither has to grow
    columns the other never uses."""

    id: int | None = Field(default=None, primary_key=True)
    started_at: datetime = Field(default_factory=utcnow, index=True)
    ended_at: datetime | None = None
    status: ScheduledRunStatus = ScheduledRunStatus.RUNNING
    # Short human reason for skipped/failed/partial, e.g. "no internet".
    detail: str = ""
    discovered: int = 0
    scored: int = 0
    tailored: int = 0
    summary_text: str = ""


class SourceRunStatus(str, Enum):
    OK = "ok"
    # The fetch raised (after its one retry): 404, timeout, bad JSON...
    ERROR = "error"
    # Fetched fine, but the newest posting is too old (ghost filter).
    STALE = "stale"
    # Not fetched: still backing off after earlier failures.
    BACKOFF = "backoff"


class SourceRun(SQLModel, table=True):
    """One row per board per discover run, so a dead board (errors, or
    nothing fetched run after run) shows on the /sources page and in
    `python -m job_agent sources` instead of only in logs/scheduled.log.
    Rows from the same discover run share `run_started_at`."""

    id: int | None = Field(default=None, primary_key=True)
    run_started_at: datetime = Field(default_factory=utcnow, index=True)
    source: str = Field(index=True)
    ats: str = ""
    status: SourceRunStatus = SourceRunStatus.OK
    fetched: int = 0
    matched: int = 0
    new: int = 0
    error: str = ""


class NearMiss(SQLModel, table=True):
    """A posting one filter rule kept from being scored, shown on the
    Screened out page (see discover/near_miss.py). Rows go away when the
    posting closes. After "Bring back", `requested_at` marks it for the
    next run and `job_id` records the Job it became, so the same posting
    isn't listed as a near miss again."""

    id: int | None = Field(default=None, primary_key=True)
    source: str = Field(index=True)
    # RawJob.key: the posting's id in this source's listing.
    key: str = Field(index=True)
    ats: str = ""
    company: str = ""
    title: str = ""
    url: str = ""
    location: str | None = None
    track: JobTrack = JobTrack.IT
    # Which rule dropped it ("title keywords", "location", "title word").
    rule: str = ""
    detail: str = ""
    posted_at: datetime | None = None
    first_seen: datetime = Field(default_factory=utcnow)
    requested_at: datetime | None = None
    job_id: int | None = None


class Connection(SQLModel, table=True):
    """One LinkedIn connection, imported from the Connections.csv that
    LinkedIn's own "Get a copy of your data" export produces (see
    job_agent/network.py). `owner` says whose network it came from ("Me",
    "Dad"...), since a key person can share their own export too.

    Only what matching and the dashboard need is kept: no email address.
    This lives in the local, gitignored SQLite database and never leaves
    the machine."""

    id: int | None = Field(default=None, primary_key=True)
    owner: str = Field(index=True)
    first_name: str = ""
    last_name: str = ""
    company: str = ""
    # normalize_company(company): what jobs are matched on.
    company_key: str = Field(default="", index=True)
    position: str = ""
    profile_url: str = ""
    connected_on: str = ""
    imported_at: datetime = Field(default_factory=utcnow)

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()


class OutreachStatus(str, Enum):
    """Where things stand with someone you're reaching out to."""

    TO_CONTACT = "TO_CONTACT"
    MESSAGED = "MESSAGED"
    REPLIED = "REPLIED"
    REFERRED = "REFERRED"
    NO_REPLY = "NO_REPLY"


class Outreach(SQLModel, table=True):
    """One person on the Network page's outreach tracker (see
    job_agent/outreach.py). Separate from Connection, which is wiped and
    refilled by every import. A new table, so create_all adds it to an
    existing database by itself."""

    id: int | None = Field(default=None, primary_key=True)
    # outreach.contact_key(connection): their profile link.
    contact_key: str = Field(index=True, unique=True)
    name: str = ""
    position: str = ""
    company: str = ""
    profile_url: str = ""
    status: OutreachStatus = OutreachStatus.TO_CONTACT
    note: str = ""
    follow_up_on: date | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class OutcomeKind(str, Enum):
    """What happened after Wyatt applied, recorded by hand on the
    dashboard. EMPLOYER_REJECTED is kept apart from JobState.REJECTED,
    which means the agent (or Wyatt) screened the job out before applying."""

    INTERVIEW = "INTERVIEW"
    OFFER = "OFFER"
    EMPLOYER_REJECTED = "EMPLOYER_REJECTED"
    NO_RESPONSE = "NO_RESPONSE"
    # Not an outcome: Wyatt followed up, which restarts the follow-up clock.
    FOLLOWED_UP = "FOLLOWED_UP"


class ApplicationEvent(SQLModel, table=True):
    """One row per thing that happened to an applied job after Mark
    applied (see job_agent/outcomes.py). A log rather than one status
    column, so a job that went Interview -> Rejected still counts as
    "reached interview" on the funnel. A new table, not new Job columns,
    because init_db's create_all adds it to an existing database by
    itself."""

    id: int | None = Field(default=None, primary_key=True)
    job_id: int = Field(foreign_key="job.id", index=True)
    kind: OutcomeKind
    created_at: datetime = Field(default_factory=utcnow)
