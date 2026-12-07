"""Seed the configured database with realistic sample jobs/applications
for dashboard development and portfolio demo screenshots.

Not part of the installed package -- a standalone dev utility.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from PIL import Image, ImageDraw

from job_agent.apply.base import ScreeningQuestion
from job_agent.config import get_settings
from job_agent.db import get_session, init_db
from job_agent.models import Application, ATSType, Job, JobState, StateTransition
from job_agent.resume import load_master_resume
from job_agent.tailor.render_pdf import render_cover_letter_pdf, render_resume_pdf

TAILORED_CONTENT = {
    "summary": (
        "BBA in MIS with hands-on help desk and network administration "
        "experience, seeking an entry-level IT Technician role at Nimbus "
        "Cloud Systems."
    ),
    "skills": ["Windows Server", "Active Directory", "Networking (TCP/IP, DNS, DHCP)", "Python"],
    "experience": [
        {
            "company": "Lakeview University IT Services",
            "title": "Help Desk Technician",
            "bullets": [
                "Resolved 50+ help desk tickets per week covering account access, printer, and connectivity issues.",
                "Managed network of 300+ devices using Active Directory group policy.",
            ],
        },
    ],
    "cover_letter": (
        "Dear Hiring Team,\n\n"
        "I'm excited to apply for the IT Technician role at Nimbus Cloud "
        "Systems. At Lakeview University IT Services I resolved 50+ help "
        "desk tickets a week and managed Active Directory for a 300+ "
        "device network, and I'd love to bring that same reliability to "
        "your team.\n\nSincerely,\nJordan Ellis"
    ),
}


def _placeholder_screenshot(path: Path, label: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (1000, 260), color=(245, 245, 245))
    draw = ImageDraw.Draw(img)
    draw.rectangle([20, 20, 980, 240], outline=(180, 180, 180), width=2)
    draw.text((40, 40), label, fill=(60, 60, 60))
    draw.text((40, 70), "(placeholder image for demo purposes)", fill=(140, 140, 140))
    img.save(path)


def _add_transition(session, job: Job, from_state, to_state, reason: str) -> None:
    session.add(StateTransition(job_id=job.id, from_state=from_state, to_state=to_state, reason=reason))


def seed() -> None:
    settings = get_settings()
    init_db(settings.database_path)
    master_resume = load_master_resume()

    with get_session(settings.database_path) as session:
        # 1 & 2: PENDING_APPROVAL, ready for review
        job1 = Job(
            ats_type=ATSType.GREENHOUSE, company="Nimbus Cloud Systems", title="IT Support Technician",
            url="https://job-boards.greenhouse.io/nimbuscloud/jobs/1001",
            location="Remote, United States", remote=True,
            description_raw="Entry-level IT support role: help desk tickets, Windows Server, networking basics.",
            state=JobState.PENDING_APPROVAL, score=88,
            score_reason="Strong match: help desk experience, Active Directory, and networking fundamentals all line up directly with the posting.",
        )
        session.add(job1)
        session.commit()
        session.refresh(job1)

        resume_path = settings.output_dir / str(job1.id) / "resume.pdf"
        cover_path = settings.output_dir / str(job1.id) / "cover_letter.pdf"
        render_resume_pdf(TAILORED_CONTENT, master_resume, resume_path)
        render_cover_letter_pdf(TAILORED_CONTENT, master_resume, job1.title, job1.company, cover_path)
        screenshots_dir = settings.output_dir / str(job1.id) / "screenshots"
        _placeholder_screenshot(screenshots_dir / "prefilled.png", "Prefilled application form")

        questions = [
            ScreeningQuestion(
                field_id="question_1", question_text="LinkedIn Profile",
                answer="linkedin.com/in/jordanellis", answered_by="profile",
            ),
            ScreeningQuestion(
                field_id="question_2", question_text="Why are you interested in this role?",
                answer="I enjoy troubleshooting network issues and want to grow into a full-time IT role after graduating.",
                answered_by="llm",
            ),
            ScreeningQuestion(
                field_id="question_3", question_text="Will you now or in the future require visa sponsorship?",
                requires_human=True,
            ),
        ]
        app1 = Application(
            job_id=job1.id,
            resume_pdf_path=str(resume_path),
            cover_letter_pdf_path=str(cover_path),
            tailored_content_json=json.dumps(TAILORED_CONTENT),
            validator_passed=True,
            validator_report=json.dumps({"passed": True, "flags": []}),
            screening_answers_json=json.dumps([vars(q) for q in questions]),
            screenshots_dir=str(screenshots_dir),
        )
        session.add(app1)
        _add_transition(session, job1, None, JobState.DISCOVERED, "discovered")
        _add_transition(session, job1, JobState.DISCOVERED, JobState.SCORED, "score 88")
        _add_transition(session, job1, JobState.SCORED, JobState.TAILORED, "tailored in 1 attempt(s)")
        _add_transition(session, job1, JobState.TAILORED, JobState.PENDING_APPROVAL, "prefilled, awaiting approval")
        session.commit()

        job2 = Job(
            ats_type=ATSType.GREENHOUSE, company="BrightPath Networks", title="Network Administrator I",
            url="https://job-boards.greenhouse.io/brightpath/jobs/2002",
            location="Atlanta, GA", remote=False,
            description_raw="Junior network administrator, DNS/DHCP, Cisco switches, on-site in Atlanta.",
            state=JobState.PENDING_APPROVAL, score=76,
            score_reason="Good fit on networking fundamentals; posting prefers Cisco cert experience the candidate doesn't list.",
        )
        session.add(job2)
        session.commit()
        session.refresh(job2)
        app2 = Application(job_id=job2.id, validator_passed=True, validator_report=json.dumps({"passed": True, "flags": []}))
        session.add(app2)
        _add_transition(session, job2, None, JobState.PENDING_APPROVAL, "seeded for demo")
        session.commit()

        # 3: NEEDS_HUMAN (CAPTCHA)
        job3 = Job(
            ats_type=ATSType.GREENHOUSE, company="Meridian Health Group", title="Desktop Support Specialist",
            url="https://job-boards.greenhouse.io/meridianhealth/jobs/3003",
            location="Remote, United States", remote=True,
            description_raw="Desktop support specialist, Windows imaging, ticketing systems.",
            state=JobState.NEEDS_HUMAN, score=81,
            score_reason="Strong fit on desktop support and ticketing experience.",
        )
        session.add(job3)
        session.commit()
        session.refresh(job3)
        blocked_dir = settings.output_dir / str(job3.id) / "screenshots"
        _placeholder_screenshot(blocked_dir / "blocked.png", "CAPTCHA detected -- stopped before filling")
        app3 = Application(job_id=job3.id, screenshots_dir=str(blocked_dir))
        session.add(app3)
        _add_transition(session, job3, JobState.TAILORED, JobState.NEEDS_HUMAN, "CAPTCHA detected (recaptcha)")
        session.commit()

        # 4: APPLIED
        job4 = Job(
            ats_type=ATSType.GREENHOUSE, company="Lakeside Financial", title="Help Desk Analyst",
            url="https://job-boards.greenhouse.io/lakesidefinancial/jobs/4004",
            location="Remote, United States", remote=True,
            description_raw="Help desk analyst, ticketing systems, account provisioning.",
            state=JobState.APPLIED, score=82, score_reason="Direct match on help desk and ticketing experience.",
        )
        session.add(job4)
        session.commit()
        session.refresh(job4)
        confirm_dir = settings.output_dir / str(job4.id) / "screenshots"
        confirm_path = confirm_dir / "confirmation.png"
        _placeholder_screenshot(confirm_path, "Application submitted -- confirmation page")
        app4 = Application(
            job_id=job4.id,
            submitted_at=datetime.now(UTC) - timedelta(hours=2),
            confirmation_screenshot_path=str(confirm_path),
            screenshots_dir=str(confirm_dir),
        )
        session.add(app4)
        _add_transition(session, job4, JobState.APPROVED, JobState.APPLIED, "submitted")
        session.commit()

        # 5: FAILED
        job5 = Job(
            ats_type=ATSType.GREENHOUSE, company="Vantage Robotics", title="IT Operations Intern",
            url="https://job-boards.greenhouse.io/vantagerobotics/jobs/5005",
            location="Remote, United States", remote=True,
            description_raw="IT operations intern.",
            state=JobState.FAILED, score=70, score_reason="Reasonable fit for an internship-level role.",
        )
        session.add(job5)
        session.commit()
        session.refresh(job5)
        _add_transition(session, job5, JobState.SCORED, JobState.FAILED, "LLM tailoring error: request timed out")
        session.commit()

    print(f"Seeded demo database at {settings.database_path}")


if __name__ == "__main__":
    seed()
