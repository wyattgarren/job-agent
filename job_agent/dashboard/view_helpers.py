from __future__ import annotations

from sqlmodel import Session, func, select

from job_agent.models import Job, JobState


def applied_count(session: Session) -> int:
    return session.exec(
        select(func.count()).select_from(Job).where(Job.state == JobState.APPLIED)
    ).one()


def ready_to_prefill_count(session: Session) -> int:
    return session.exec(
        select(func.count()).select_from(Job).where(Job.state == JobState.TAILORED)
    ).one()


def build_resume_diff(tailored_content: dict, master_resume: dict) -> dict:
    master_skills = master_resume.get("skills", []) or []
    tailored_skills = set(tailored_content.get("skills", []) or [])

    master_experience_by_key = {
        (e.get("company"), e.get("title")): e for e in master_resume.get("experience", []) or []
    }

    experience_diff = []
    for exp in tailored_content.get("experience", []) or []:
        master_entry = master_experience_by_key.get((exp.get("company"), exp.get("title")), {})
        experience_diff.append(
            {
                "company": exp.get("company"),
                "title": exp.get("title"),
                "master_bullets": master_entry.get("bullets", []) or [],
                "tailored_bullets": exp.get("bullets", []) or [],
            }
        )

    return {
        "summary": tailored_content.get("summary", ""),
        "skills_included": [s for s in master_skills if s in tailored_skills],
        "skills_excluded": [s for s in master_skills if s not in tailored_skills],
        "experience": experience_diff,
        "cover_letter": tailored_content.get("cover_letter", ""),
    }
