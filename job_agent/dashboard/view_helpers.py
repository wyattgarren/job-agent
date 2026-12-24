from __future__ import annotations

from fastapi import Request
from sqlmodel import Session, func, select

from job_agent.models import Job, JobState, JobTrack

# The dashboard's IT support / AI / Sales toggle. The choice lives in a cookie
# so every page (and the queue's 10s refresh) shows the same view.
TRACK_COOKIE = "track"
TRACK_CHOICES = [("all", "All"), ("it", "IT support"), ("ai", "AI & automation"), ("sales", "Sales")]
_TRACK_BY_KEY = {"it": JobTrack.IT, "ai": JobTrack.AI, "sales": JobTrack.SALES}

# The per-track counts strip at the top of the queue page.
_STRIP_STATES = [
    ("To score", [JobState.DISCOVERED]),
    ("To review", [JobState.TAILORED, JobState.PENDING_APPROVAL]),
    ("To apply", [JobState.APPROVED]),
    ("Needs you", [JobState.NEEDS_HUMAN]),
    ("Applied", [JobState.APPLIED]),
]


def current_track(request: Request) -> JobTrack | None:
    """The track picked on the toggle, or None for "All"."""
    return _TRACK_BY_KEY.get(request.cookies.get(TRACK_COOKIE, "all"))


def for_track(query, track: JobTrack | None):
    """Narrow a select(Job) query to one track; None leaves it alone."""
    return query if track is None else query.where(Job.track == track)


def track_counts(session: Session) -> dict:
    """{"columns": [...], "rows": [{"key", "label", "counts": [...]}]} for
    every track, from one GROUP BY query."""
    rows = session.exec(
        select(Job.track, Job.state, func.count()).group_by(Job.track, Job.state)
    ).all()
    by_key = {(track, state): n for track, state, n in rows}
    out = []
    for key, label in TRACK_CHOICES[1:]:
        track = _TRACK_BY_KEY[key]
        counts = [sum(by_key.get((track, s), 0) for s in states) for _label, states in _STRIP_STATES]
        out.append({"key": key, "label": label, "counts": counts})
    return {"columns": [label for label, _states in _STRIP_STATES], "rows": out}


def applied_count(session: Session) -> int:
    return session.exec(
        select(func.count()).select_from(Job).where(Job.state == JobState.APPLIED)
    ).one()


def ready_to_apply_count(session: Session) -> int:
    """Approved jobs waiting for Wyatt to apply on the posting."""
    return session.exec(
        select(func.count()).select_from(Job).where(Job.state == JobState.APPROVED)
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
