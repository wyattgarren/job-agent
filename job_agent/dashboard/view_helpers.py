from __future__ import annotations

from fastapi import Request
from sqlmodel import Session, func, select

from job_agent.models import ATSType, Job, JobState, JobTrack
from job_agent.tailor.render_pdf import projects_from_content, skill_groups_from_content

# The dashboard's IT support / AI / Sales / Controls & networks toggle. The choice lives in a cookie
# so every page (and the queue's 10s refresh) shows the same view.
TRACK_COOKIE = "track"
TRACK_CHOICES = [
    ("all", "All"), ("it", "IT support"), ("ai", "AI & automation"), ("sales", "Sales"),
    ("ot", "Controls & networks (trial)"),
]
_TRACK_BY_KEY = {"it": JobTrack.IT, "ai": JobTrack.AI, "sales": JobTrack.SALES, "ot": JobTrack.OT}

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


def ot_trial_results(session: Session) -> dict:
    """How the controls and networks trial is going: jobs its title search found,
    how many scored good enough to review, and how many were screened out."""
    found = session.exec(
        select(Job).where(Job.track == JobTrack.OT, Job.ats_type != ATSType.OUTSIDE)
    ).all()
    return {
        "since": min((j.discovered_at for j in found), default=None),
        "found": len(found),
        "worth_a_look": sum(1 for j in found if j.fit_tier is not None),
        "screened_out": sum(1 for j in found if j.state == JobState.REJECTED and j.fit_tier is None),
    }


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
    master_skill_names = [s.get("name") for s in master_resume.get("skills", []) or [] if s.get("name")]
    tailored_skill_names = {
        skill
        for group in skill_groups_from_content(tailored_content)
        for skill in group.get("skills", []) or []
    }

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

    master_projects_by_name = {p.get("name"): p for p in master_resume.get("projects", []) or []}
    project_diff = [
        {
            "name": p.get("name"),
            "master_bullets": master_projects_by_name.get(p.get("name"), {}).get("bullets", []) or [],
            "tailored_bullets": p.get("bullets", []) or [],
        }
        for p in projects_from_content(tailored_content, master_resume)
    ]

    return {
        "summary": tailored_content.get("summary", ""),
        "skill_groups": skill_groups_from_content(tailored_content),
        "skills_included": [s for s in master_skill_names if s in tailored_skill_names],
        "skills_excluded": [s for s in master_skill_names if s not in tailored_skill_names],
        "experience": experience_diff,
        "projects": project_diff,
        "cover_letter": tailored_content.get("cover_letter", ""),
    }
