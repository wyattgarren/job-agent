from __future__ import annotations

import json
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from sqlmodel import Session, select

from job_agent.config import Settings
from job_agent.dashboard.deps import session_dependency, settings_dependency
from job_agent.dashboard.templating import templates
from job_agent.dashboard.view_helpers import (
    TRACK_CHOICES,
    TRACK_COOKIE,
    applied_count,
    build_resume_diff,
    current_track,
    for_track,
    ot_trial_results,
    ready_to_apply_count,
    track_counts,
)
from job_agent.models import Application, Job, JobState, JobTrack, StateTransition
from job_agent.network import connections_for_job, linkedin_people_search_url, network_hits
from job_agent.outcomes import OUTCOME_LABELS, application_status, events_by_job
from job_agent.outreach import OUTREACH_LABELS, contact_key, outreach_by_key
from job_agent.resume import load_master_resume
from job_agent.tailor.render_pdf import projects_from_content, skill_groups_from_content

router = APIRouter()

# Jobs show up for review once they're tailored. PENDING_APPROVAL is the
# old post-prefill state; jobs left there still show here.
QUEUE_STATES = (JobState.TAILORED, JobState.PENDING_APPROVAL)


def _jobs_in(session: Session, states, track=None) -> list[Job]:
    return session.exec(
        for_track(select(Job).where(Job.state.in_(states)), track).order_by(Job.score.desc())
    ).all()


def _queue_jobs(session: Session, track=None) -> list[Job]:
    return _jobs_in(session, QUEUE_STATES, track)


def _approved_jobs(session: Session, track=None) -> list[Job]:
    return _jobs_in(session, (JobState.APPROVED,), track)


@router.get("/track/{key}")
def set_track(key: str, next: str = "/queue"):
    """The nav's All / track toggle. Remembers the choice in
    a cookie and goes back to the page it was clicked on."""
    if key not in dict(TRACK_CHOICES):
        raise HTTPException(status_code=404, detail="Unknown track")
    # Only same-site paths -- never bounce to another host.
    if not next.startswith("/") or next.startswith("//"):
        next = "/queue"
    response = RedirectResponse(next, status_code=303)
    response.set_cookie(TRACK_COOKIE, key, max_age=60 * 60 * 24 * 365, samesite="lax")
    return response


def _queue_live_context(session: Session, request: Request) -> dict:
    # Shared by the full page and the 10s-polled partial.
    track = current_track(request)
    jobs = _queue_jobs(session, track)
    approved_jobs = _approved_jobs(session, track)
    # Who you know at each job's company (imported LinkedIn exports).
    # It never changes the score or order; ?network=1 just hides the rest.
    hits = network_hits(session, jobs + approved_jobs)
    network_only = request.query_params.get("network") == "1"
    if network_only:
        jobs = [j for j in jobs if j.id in hits]
        approved_jobs = [j for j in approved_jobs if j.id in hits]
    return {
        "jobs": jobs,
        "approved_jobs": approved_jobs,
        "network_hits": hits,
        "network_only": network_only,
    }


@router.get("/", response_class=HTMLResponse)
def index(request: Request, session: Session = Depends(session_dependency)):
    return queue(request, session)


@router.get("/queue", response_class=HTMLResponse)
def queue(request: Request, session: Session = Depends(session_dependency)):
    return templates.TemplateResponse(
        request,
        "queue.html.jinja",
        {
            **_queue_live_context(session, request),
            "track_counts": track_counts(session),
            "ot_trial": ot_trial_results(session) if current_track(request) == JobTrack.OT else None,
            "needs_human_count": _needs_human_count(session),
            "needs_human_entries": _needs_human_entries(session, current_track(request)),
            "applied_count": applied_count(session),
            "ready_to_apply_count": ready_to_apply_count(session),
        },
    )


@router.get("/queue/partial", response_class=HTMLResponse)
def queue_partial(request: Request, session: Session = Depends(session_dependency)):
    return templates.TemplateResponse(request, "_queue_rows.html.jinja", _queue_live_context(session, request))


def _needs_human_count(session: Session) -> int:
    return len(session.exec(select(Job).where(Job.state == JobState.NEEDS_HUMAN)).all())


def _last_transition(session: Session, job_id: int) -> StateTransition | None:
    # Order by id, not timestamp: timestamp is stored as a string and a
    # naive vs timezone-aware datetime mix (or any clock skew) can sort
    # incorrectly as text, while id is a reliable monotonic insertion order.
    return session.exec(
        select(StateTransition)
        .where(StateTransition.job_id == job_id)
        .order_by(StateTransition.id.desc())
    ).first()


def _needs_human_jobs(session: Session, track=None) -> list[Job]:
    return session.exec(
        for_track(select(Job).where(Job.state == JobState.NEEDS_HUMAN), track).order_by(
            Job.score.desc()
        )
    ).all()


def _needs_human_entries(session: Session, track=None) -> list[dict]:
    entries = []
    for job in _needs_human_jobs(session, track):
        last_transition = _last_transition(session, job.id)
        entries.append({"job": job, "reason": last_transition.reason if last_transition else None})
    return entries


def _latest_application(session: Session, job_id: int) -> Application | None:
    apps = session.exec(
        select(Application).where(Application.job_id == job_id).order_by(Application.created_at.desc())
    ).all()
    return apps[0] if apps else None


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_detail(
    request: Request,
    job_id: int,
    session: Session = Depends(session_dependency),
    settings: Settings = Depends(settings_dependency),
):
    job = session.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    application = _latest_application(session, job_id)
    diff = None
    tailored_content = None
    if application and application.tailored_content_json:
        master_resume = load_master_resume()
        tailored_content = json.loads(application.tailored_content_json)
        diff = build_resume_diff(tailored_content, master_resume)
        # Normalize an old-shape job (flat "skills", no "projects" key) so
        # the template and edit form only ever see the new shape; saving
        # an edit then persists the upgraded shape (see render_pdf.py's
        # skill_groups_from_content / projects_from_content).
        tailored_content["skill_groups"] = skill_groups_from_content(tailored_content)
        tailored_content["projects"] = projects_from_content(tailored_content, master_resume)

    validator_report = (
        json.loads(application.validator_report) if application and application.validator_report else None
    )
    last_transition = _last_transition(session, job_id)

    # What happened after applying (outcomes.py). Outcomes don't add state
    # transitions, so for an APPLIED job the last transition is the apply.
    outcome_status = None
    if job.state == JobState.APPLIED:
        outcome_status = application_status(
            events_by_job(session, [job_id])[job_id],
            last_transition.timestamp if last_transition else None,
            datetime.now(UTC),
            settings.applications.follow_up_days,
        )

    return templates.TemplateResponse(
        request,
        "job_detail.html.jinja",
        {
            "job": job,
            "application": application,
            "diff": diff,
            "tailored_content": tailored_content,
            "validator_report": validator_report,
            "needs_human_count": _needs_human_count(session),
            # cover_letter_pdf_path (not resume_pdf_path) marks a fully
            # completed application -- a resume can be saved without one
            # when a job is flagged NEEDS_HUMAN for not fitting one page
            # even after full trimming, and that case should stay retryable.
            "can_retailor": job.state == JobState.NEEDS_HUMAN
            and not (application and application.cover_letter_pdf_path),
            "last_transition_reason": last_transition.reason if last_transition else None,
            "last_transition_at": last_transition.timestamp if last_transition else None,
            "connections": connections_for_job(session, job),
            "tracked": outreach_by_key(session),
            "contact_key": contact_key,
            "outreach_labels": OUTREACH_LABELS,
            "find_url": linkedin_people_search_url(job.company, settings.network.school),
            "status": outcome_status,
            "outcome_labels": OUTCOME_LABELS,
            "applied_count": applied_count(session),
            "ready_to_apply_count": ready_to_apply_count(session),
        },
    )


@router.get("/jobs/{job_id}/resume.pdf")
def download_resume(job_id: int, session: Session = Depends(session_dependency)):
    application = _latest_application(session, job_id)
    if not application or not application.resume_pdf_path:
        raise HTTPException(status_code=404, detail="No resume PDF for this job")
    return FileResponse(application.resume_pdf_path, media_type="application/pdf")


@router.get("/jobs/{job_id}/cover_letter.pdf")
def download_cover_letter(job_id: int, session: Session = Depends(session_dependency)):
    application = _latest_application(session, job_id)
    if not application or not application.cover_letter_pdf_path:
        raise HTTPException(status_code=404, detail="No cover letter PDF for this job")
    return FileResponse(application.cover_letter_pdf_path, media_type="application/pdf")
