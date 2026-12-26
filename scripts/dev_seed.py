"""Seed a throwaway demo database with made-up jobs, applications,
connections and runs, for dashboard development and the README demo.

Everything goes under output/demo/ (gitignored) and uses the example
resume (data/master_resume.example.yaml). The real job_agent.db and
data/master_resume.yaml are never opened, so this is safe to run in a
checkout that's in daily use. Each run starts over from an empty demo
database.

Every person and company here is invented. Not part of the installed
package -- a standalone dev utility.
"""

from __future__ import annotations

import json
import shutil
from datetime import UTC, date, datetime, timedelta

from sqlmodel import Session, select

from job_agent.config import PROJECT_ROOT, PathSettings, Settings, load_settings
from job_agent.db import get_session, init_db
from job_agent.models import (
    Application,
    ApplicationEvent,
    ATSType,
    Connection,
    FitTier,
    Job,
    JobState,
    JobTrack,
    NearMiss,
    OutcomeKind,
    Outreach,
    OutreachStatus,
    ScheduledRun,
    ScheduledRunStatus,
    ScoreDetail,
    StateTransition,
)
from job_agent.network import company_key
from job_agent.outreach import contact_key
from job_agent.outside import add_outside_application
from job_agent.resume import load_master_resume
from job_agent.runner.run_history import last_expected_slot
from job_agent.tailor.render_pdf import render_cover_letter_pdf, render_resume_pdf

DEMO_DIR = PROJECT_ROOT / "output" / "demo"
EXAMPLE_RESUME_PATH = PROJECT_ROOT / "data" / "master_resume.example.yaml"

# (company, title, location, score, reason, extra Job fields)
REVIEW_JOBS = [
    (
        "BrightPath Networks", "Network Administrator I", "Atlanta, GA", 76,
        "Good fit on networking fundamentals; the posting prefers Cisco cert experience the candidate doesn't list.",
        {},
    ),
    (
        "Cedarline Software", "Sales Development Representative", "Alpharetta, GA", 72,
        "IT background suits a tech sales role; no direct sales experience.",
        {"track": JobTrack.SALES, "pay_structure": "base_plus_commission"},
    ),
    (
        "Larkspur Consulting", "AI Automation Analyst", "Atlanta, GA", 70,
        "Python and scripting fit an entry-level automation role; no AI project on the resume yet.",
        {"track": JobTrack.AI},
    ),
    (
        "Tallpine Credit Union", "Junior Systems Administrator", "Macon, GA", 58,
        "Windows Server and Active Directory match; the role also wants PowerShell and Azure.",
        {"fit_tier": FitTier.STRETCH},
    ),
]
APPROVED_JOB = (
    "Copperleaf Insurance", "Desktop Support Technician", "Marietta, GA", 84,
    "Strong match on ticketing, account support and device management.",
)
NEEDS_HUMAN_JOB = (
    "Meridian Health Group", "Desktop Support Specialist", "Remote, United States", 81,
    "Strong fit on desktop support and ticketing experience.",
)
# The job the demo's Run now press finds.
NEW_JOB = (
    "Nimbus Cloud Systems", "IT Support Technician", "Remote, United States", 88,
    "Strong match: help desk experience, Active Directory, and networking fundamentals all line up directly with the posting.",
)

# (company, title, location, score, track, days since applying, [(outcome, days ago)])
APPLIED_JOBS = [
    ("Lakeside Financial", "Help Desk Analyst", "Remote, United States", 82, JobTrack.IT, 1, []),
    ("Lakeside Financial", "IT Support Associate", "Atlanta, GA", 79, JobTrack.IT, 6, []),
    ("Orchard Street Labs", "Technical Support Specialist", "Atlanta, GA", 77, JobTrack.IT, 13, []),
    (
        "Quillfeather Media", "Service Desk Technician", "Decatur, GA", 80, JobTrack.IT, 19,
        [(OutcomeKind.INTERVIEW, 9)],
    ),
    (
        "Cedarline Software", "Inside Sales Associate", "Alpharetta, GA", 70, JobTrack.SALES, 23,
        [(OutcomeKind.INTERVIEW, 15), (OutcomeKind.EMPLOYER_REJECTED, 8)],
    ),
    (
        "Vantage Robotics", "IT Operations Technician", "Norcross, GA", 74, JobTrack.IT, 31,
        [(OutcomeKind.NO_RESPONSE, 4)],
    ),
]

# Applied without job-agent and added by hand: (company, title, location, days ago)
OUTSIDE_APPLICATION = ("Pinecrest Parcel", "IT Help Desk Technician", "Savannah, GA", 3)

# Out-of-reach rejections for the Skill gaps page:
# (company, title, required certs, missing skills, years)
REJECTED_JOBS = [
    ("Ironbark Security", "SOC Analyst", ["CompTIA Security+"], ["SIEM tools"], None),
    ("Blue Heron Telecom", "Network Technician II", ["Cisco CCNA"], ["Cisco routing and switching"], 3),
    ("Stonebridge Freight", "Cloud Support Associate", ["AZ-900"], ["Microsoft Azure", "PowerShell"], None),
    ("Marigold Health", "Systems Administrator", ["CompTIA Security+"], ["PowerShell", "VMware"], 5),
    ("Kestrel Analytics", "Endpoint Administrator", [], ["Microsoft Intune", "PowerShell"], 3),
]

# One filter rule away, for the Screened out page:
# (company, title, location, rule, detail)
NEAR_MISSES = [
    ("Larkspur Consulting", "Software Asset Administrator", "Atlanta, GA",
     "title keywords", "no title keyword matched"),
    ("Pinecrest Parcel", "IT Support Technician", "Savannah, GA", "location", "location is Savannah, GA"),
    ("Marigold Health", "Junior Systems Developer", "Macon, GA", "title word", 'title has "Developer"'),
]

# (owner, first, last, company, position)
CONNECTIONS = [
    ("Me", "Priya", "Sample", "Nimbus Cloud Systems", "Support Team Lead"),
    ("Mentor", "Marcus", "Example", "Nimbus Cloud Systems, Inc.", "IT Director"),
    ("Me", "Dana", "Placeholder", "BrightPath Networks", "Network Engineer"),
    ("Mentor", "Elena", "Demo", "Copperleaf Insurance", "Service Desk Manager"),
    ("Me", "Theo", "Sample", "Oakline Fabrication", "Systems Administrator"),
    ("Mentor", "Ruth", "Example", "Oakline Fabrication", "Operations Manager"),
    ("Me", "Sam", "Placeholder", "Pinecrest Parcel", "Help Desk Technician"),
]


# Already on the outreach tracker: (first name, status, note, follow up in days)
OUTREACH = [
    ("Sam", OutreachStatus.MESSAGED, "Asked what the help desk team is like", -1),
    ("Dana", OutreachStatus.REPLIED, "Happy to talk after the holidays", 5),
]


def demo_settings() -> Settings:
    """config/settings.yaml, but with the database and PDFs under
    output/demo/ and notifications off."""
    settings = load_settings()
    demo_dir = DEMO_DIR.relative_to(PROJECT_ROOT)
    settings.paths = PathSettings(
        database=str(demo_dir / "demo.db"), output_dir=str(demo_dir / "documents")
    )
    settings.ntfy_topic = None
    return settings


def demo_resume() -> dict:
    return load_master_resume(EXAMPLE_RESUME_PATH)


def demo_sources() -> dict:
    """A sources.yaml listing the made-up companies as the job boards."""
    jobs = [*REVIEW_JOBS, APPROVED_JOB, NEEDS_HUMAN_JOB, NEW_JOB, *APPLIED_JOBS, *REJECTED_JOBS]
    names = dict.fromkeys(job[0] for job in jobs)
    return {"sources": [{"name": name, "ats": "greenhouse"} for name in names]}


def tailored_content(company: str, title: str) -> dict:
    """What the tailoring step would save. Every fact is in the example
    resume, as the real validator requires."""
    return {
        "summary": (
            "College graduate with a BBA in Management Information Systems (Georgia College, "
            f"May 2026) seeking the {title} role at {company}, with hands-on help desk and "
            "network administration experience."
        ),
        "skill_groups": [
            {"label": "Systems", "skills": ["Active Directory", "Windows Server"]},
            {"label": "Support", "skills": ["Ticketing systems (Zendesk, Jira)"]},
            {"label": "Networking", "skills": ["Networking (TCP/IP, DNS, DHCP)"]},
            {"label": "Scripting and tools", "skills": ["Python"]},
        ],
        "experience": [
            {
                "company": "Lakeview University IT Services",
                "title": "Help Desk Technician",
                "bullets": [
                    "Resolved 50+ help desk tickets per week across account access, printer, and connectivity issues.",
                    "Used Active Directory group policy to manage a network of 300+ devices.",
                    "Wrote 20+ internal knowledge-base articles documenting recurring issues.",
                ],
            },
            {
                "company": "Campus Networking Lab",
                "title": "Student IT Assistant",
                "bullets": [
                    "Configured DHCP and DNS for a 40-node lab network under faculty supervision.",
                ],
            },
        ],
        "cover_letter": (
            "Dear Hiring Team,\n\n"
            f"I'm excited to apply for the {title} role at {company}. At Lakeview University IT "
            "Services I resolved 50+ help desk tickets per week and managed a network of 300+ "
            "devices with Active Directory, and I'd love to bring that same reliability to your "
            "team.\n\nSincerely,\nJordan Ellis"
        ),
    }


def _add_job(session: Session, company: str, title: str, location: str, score: int, reason: str,
             state: JobState, found_at: datetime, **extra) -> Job:
    slug = "".join(ch for ch in company.lower() if ch.isalnum())
    role = "-".join(title.lower().split())
    job = Job(
        # example.com, so a click in the demo can never open a real posting.
        ats_type=ATSType.GREENHOUSE, url=f"https://jobs.example.com/{slug}/{role}",
        company=company, title=title, location=location, remote=location.startswith("Remote"),
        score=score, score_reason=reason, state=state,
        posted_at=found_at - timedelta(days=2), discovered_at=found_at, updated_at=found_at,
        **{"fit_tier": FitTier.GOOD_FIT, **extra},
    )
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def _add_history(session: Session, job: Job, *steps: tuple[JobState, str, datetime]) -> None:
    previous = None
    for state, reason, at in steps:
        session.add(
            StateTransition(
                job_id=job.id, from_state=previous, to_state=state, reason=reason, timestamp=at
            )
        )
        previous = state
    session.commit()


def _pipeline_steps(job: Job, at: datetime) -> list[tuple[JobState, str, datetime]]:
    return [
        (JobState.DISCOVERED, "discovered", at),
        (JobState.SCORED, f"score {job.score}", at),
        (JobState.TAILORED, "tailored in 1 attempt(s)", at),
    ]


def _add_documents(session: Session, settings: Settings, job: Job,
                   submitted_at: datetime | None = None) -> None:
    resume = demo_resume()
    content = tailored_content(job.company, job.title)
    folder = settings.output_dir / str(job.id)
    render_resume_pdf(content, resume, folder / "resume.pdf")
    render_cover_letter_pdf(content, resume, job.title, job.company, folder / "cover_letter.pdf")
    session.add(
        Application(
            job_id=job.id,
            resume_pdf_path=str(folder / "resume.pdf"),
            cover_letter_pdf_path=str(folder / "cover_letter.pdf"),
            tailored_content_json=json.dumps(content),
            validator_passed=True,
            validator_report=json.dumps({"passed": True, "flags": []}),
            submitted_at=submitted_at,
        )
    )
    session.commit()


def add_new_job(session: Session, settings: Settings) -> Job:
    """The posting a demo run "finds": tailored and waiting for review."""
    now = datetime.now(UTC)
    job = _add_job(session, *NEW_JOB, JobState.TAILORED, now)
    _add_documents(session, settings, job)
    _add_history(session, job, *_pipeline_steps(job, now))
    return job


def _seed_jobs(session: Session, settings: Settings, now: datetime) -> None:
    for i, (*fields, extra) in enumerate(REVIEW_JOBS, start=1):
        found = now - timedelta(days=i)
        job = _add_job(session, *fields, JobState.TAILORED, found, **extra)
        _add_documents(session, settings, job)
        _add_history(session, job, *_pipeline_steps(job, found))

    found = now - timedelta(days=2)
    job = _add_job(session, *APPROVED_JOB, JobState.APPROVED, found)
    _add_documents(session, settings, job)
    _add_history(
        session, job, *_pipeline_steps(job, found),
        (JobState.APPROVED, "approved via dashboard", now - timedelta(days=1)),
    )

    job = _add_job(session, *NEEDS_HUMAN_JOB, JobState.NEEDS_HUMAN, found)
    session.add(Application(job_id=job.id, validator_passed=False))
    _add_history(
        session, job,
        (JobState.DISCOVERED, "discovered", found),
        (JobState.SCORED, f"score {job.score}", found),
        (
            JobState.NEEDS_HUMAN,
            "tailored content failed no-fabrication validation twice (flagged: 'SCCM')",
            found,
        ),
    )


def _seed_applied(session: Session, settings: Settings, now: datetime) -> None:
    for company, title, location, score, track, days_ago, events in APPLIED_JOBS:
        applied_at = now - timedelta(days=days_ago)
        found = applied_at - timedelta(days=1)
        job = _add_job(
            session, company, title, location, score, "Direct match on support experience.",
            JobState.APPLIED, found, track=track,
        )
        _add_documents(session, settings, job, submitted_at=applied_at)
        _add_history(
            session, job, *_pipeline_steps(job, found),
            (JobState.APPROVED, "approved via dashboard", applied_at),
            (JobState.APPLIED, "marked applied manually via dashboard", applied_at),
        )
        for kind, event_days_ago in events:
            session.add(
                ApplicationEvent(
                    job_id=job.id, kind=kind, created_at=now - timedelta(days=event_days_ago)
                )
            )
        session.commit()

    company, title, location, days_ago = OUTSIDE_APPLICATION
    add_outside_application(
        session, company, title, (now - timedelta(days=days_ago)).date(), location=location
    )


def _seed_rejected(session: Session, now: datetime) -> None:
    for i, (company, title, certs, skills, years) in enumerate(REJECTED_JOBS, start=1):
        found = now - timedelta(days=2 * i)
        reason = "score 30 below stretch threshold 40"
        job = _add_job(session, company, title, "Atlanta, GA", 30, f"Rejected: {reason}", JobState.REJECTED, found)
        session.add(
            ScoreDetail(
                job_id=job.id,
                details_json=json.dumps(
                    {
                        "reason": f"The role needs {skills[0]}, which the resume doesn't show.",
                        "required_certifications": certs,
                        "missing_required_skills": skills,
                        "required_min_years_experience": years,
                    }
                ),
            )
        )
        _add_history(
            session, job,
            (JobState.DISCOVERED, "discovered", found),
            (JobState.REJECTED, reason, found),
        )


def _seed_near_misses(session: Session) -> None:
    for i, (company, title, location, rule, detail) in enumerate(NEAR_MISSES):
        session.add(
            NearMiss(
                source=company, key=str(i), company=company, title=title, location=location,
                url=f"https://jobs.example.com/near-miss/{i}", rule=rule, detail=detail,
            )
        )
    session.commit()


def _seed_connections(session: Session) -> None:
    for owner, first, last, company, position in CONNECTIONS:
        session.add(
            Connection(
                owner=owner, first_name=first, last_name=last, company=company,
                company_key=company_key(company), position=position,
            )
        )
    session.commit()

    by_first_name = {c.first_name: c for c in session.exec(select(Connection)).all()}
    for first, status, note, follow_up_in in OUTREACH:
        conn = by_first_name[first]
        session.add(
            Outreach(
                contact_key=contact_key(conn), name=conn.full_name, position=conn.position,
                company=conn.company, status=status, note=note,
                follow_up_on=date.today() + timedelta(days=follow_up_in),
            )
        )
    session.commit()


def _seed_runs(session: Session, settings: Settings) -> None:
    # Fill the most recent schedule slots, so the status card says the
    # last run succeeded instead of "missed" whatever time this is run.
    slot = datetime.now(UTC).astimezone()
    for discovered, scored, tailored in [(6, 6, 1), (4, 4, 2), (9, 8, 1), (3, 3, 0), (7, 7, 2)]:
        slot = last_expected_slot(slot - timedelta(minutes=1), settings)
        started = slot.astimezone(UTC)
        session.add(
            ScheduledRun(
                started_at=started, ended_at=started + timedelta(minutes=6),
                status=ScheduledRunStatus.SUCCESS,
                discovered=discovered, scored=scored, tailored=tailored,
            )
        )
    session.commit()


def seed() -> Settings:
    shutil.rmtree(DEMO_DIR, ignore_errors=True)
    DEMO_DIR.mkdir(parents=True)
    settings = demo_settings()
    init_db(settings.database_path)
    now = datetime.now(UTC)
    with get_session(settings.database_path) as session:
        _seed_jobs(session, settings, now)
        _seed_applied(session, settings, now)
        _seed_rejected(session, now)
        _seed_near_misses(session)
        _seed_connections(session)
        _seed_runs(session, settings)
    print(f"Seeded demo database at {settings.database_path}")
    return settings


if __name__ == "__main__":
    seed()
