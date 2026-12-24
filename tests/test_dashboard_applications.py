from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from job_agent.config import Settings
from job_agent.dashboard import routes_actions, routes_queue
from job_agent.dashboard.app import create_app
from job_agent.dashboard.deps import session_dependency, settings_dependency
from job_agent.db import get_session, init_db
from job_agent.models import Application, ATSType, FitTier, Job, JobState, JobTrack, StateTransition

MASTER = {
    "contact": {"name": "Wyatt Garren", "email": "w@example.com", "phone": "555", "location": "GA"},
    "summary": "MIS graduate.",
    "skills": [],
    "education": [],
    "experience": [],
    "certifications": [],
    "projects": [],
}


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    init_db(db_path)

    test_settings = Settings()
    test_settings.paths.database = str(db_path)
    test_settings.paths.output_dir = str(tmp_path / "output")

    def override_session():
        with get_session(db_path) as session:
            yield session

    monkeypatch.setattr(routes_queue, "load_master_resume", lambda: MASTER)
    monkeypatch.setattr(routes_actions, "load_master_resume", lambda: MASTER)

    app = create_app()
    app.dependency_overrides[session_dependency] = override_session
    app.dependency_overrides[settings_dependency] = lambda: test_settings

    with TestClient(app) as test_client:
        yield test_client, db_path


def _seed_applied_job(
    db_path,
    company: str,
    title: str,
    url: str,
    applied_at: datetime,
    via_mark_applied: bool = False,
    fit_tier: FitTier | None = None,
    resume_pdf_path: str | None = "r.pdf",
    cover_letter_pdf_path: str | None = "c.pdf",
) -> int:
    with get_session(db_path) as session:
        job = Job(
            ats_type=ATSType.GREENHOUSE,
            company=company,
            title=title,
            url=url,
            location="Atlanta, GA",
            state=JobState.APPLIED,
            score=80,
            fit_tier=fit_tier,
        )
        session.add(job)
        session.commit()
        session.refresh(job)

        application = Application(
            job_id=job.id, resume_pdf_path=resume_pdf_path, cover_letter_pdf_path=cover_letter_pdf_path
        )
        session.add(application)

        from_state = JobState.NEEDS_HUMAN if via_mark_applied else JobState.APPROVED
        session.add(
            StateTransition(
                job_id=job.id,
                from_state=from_state,
                to_state=JobState.APPLIED,
                reason="marked applied manually via dashboard" if via_mark_applied else "submitted",
                timestamp=applied_at,
            )
        )
        session.commit()
        return job.id


def _seed_non_applied_job(db_path, state: JobState) -> int:
    with get_session(db_path) as session:
        job = Job(
            ats_type=ATSType.GREENHOUSE, company="Other Co", title="Other Role",
            url=f"https://boards.greenhouse.io/other/{state.value}", state=state, score=70,
        )
        session.add(job)
        session.commit()
        session.refresh(job)
        return job.id


def test_applications_page_lists_newest_first_with_order_numbers(client):
    test_client, db_path = client
    now = datetime.now(UTC)
    oldest_id = _seed_applied_job(
        db_path, "Acme", "IT Support Intern", "https://x/1", now - timedelta(days=10)
    )
    newest_id = _seed_applied_job(
        db_path, "GitLab", "IT Support Technician", "https://x/2", now - timedelta(days=1)
    )

    response = test_client.get("/applications")
    assert response.status_code == 200
    text = response.text

    # Newest first for display (in the applications table, below the funnel).
    table = text[text.index("<th>Date applied</th>"):]
    assert table.index("GitLab") < table.index("Acme")


def test_applications_tally_counts_auto_submit_and_manual_mark_applied(client):
    test_client, db_path = client
    now = datetime.now(UTC)
    _seed_applied_job(db_path, "Acme", "Role A", "https://x/1", now, via_mark_applied=False)
    _seed_applied_job(db_path, "GitLab", "Role B", "https://x/2", now, via_mark_applied=True)
    _seed_non_applied_job(db_path, JobState.PENDING_APPROVAL)
    _seed_non_applied_job(db_path, JobState.NEEDS_HUMAN)
    _seed_non_applied_job(db_path, JobState.EXPIRED)

    response = test_client.get("/applications")
    assert response.status_code == 200
    text = response.text

    assert "<strong>2</strong> total applied" in text
    assert "PENDING_APPROVAL: 1" in text
    assert "NEEDS_HUMAN: 1" in text
    assert "EXPIRED: 1" in text


def test_applications_this_week_and_this_month_counts(client):
    test_client, db_path = client
    now = datetime.now(UTC)
    _seed_applied_job(db_path, "RecentCo", "Role", "https://x/1", now)
    _seed_applied_job(db_path, "OldCo", "Role", "https://x/2", now - timedelta(days=200))

    response = test_client.get("/applications")
    assert response.status_code == 200
    text = response.text

    assert "<strong>2</strong> total applied" in text
    # Only the recent one falls within this week/month.
    assert "<strong>1</strong> this week" in text
    assert "<strong>1</strong> this month" in text


def test_applications_links_to_posting_and_pdfs(client):
    test_client, db_path = client
    now = datetime.now(UTC)
    job_id = _seed_applied_job(
        db_path, "Acme", "IT Support Intern", "https://boards.greenhouse.io/acme/jobs/1", now
    )

    response = test_client.get("/applications")
    assert response.status_code == 200
    text = response.text

    assert "https://boards.greenhouse.io/acme/jobs/1" in text
    assert f"/jobs/{job_id}/resume.pdf" in text
    assert f"/jobs/{job_id}/cover_letter.pdf" in text


def test_applied_badge_appears_on_other_pages(client):
    test_client, db_path = client
    now = datetime.now(UTC)
    _seed_applied_job(db_path, "Acme", "Role", "https://x/1", now)

    response = test_client.get("/queue")
    assert response.status_code == 200
    assert "Applied: 1" in response.text


def test_applications_empty_state(client):
    test_client, _ = client
    response = test_client.get("/applications")
    assert response.status_code == 200
    assert "No applications yet" in response.text


def test_applications_total_rejected_counter(client):
    test_client, db_path = client
    _seed_applied_job(db_path, "Acme", "Role A", "https://x/1", datetime.now(UTC))
    _seed_non_applied_job(db_path, JobState.REJECTED)
    _seed_non_applied_job(db_path, JobState.EXPIRED)

    response = test_client.get("/applications")
    assert response.status_code == 200
    text = response.text

    assert "<strong>1</strong> total applied" in text
    assert "<strong>1</strong> total rejected" in text
    # Not repeated in the other-status line.
    assert "REJECTED: 1" not in text


def test_old_application_with_no_outcome_gets_follow_up_badge(client):
    test_client, db_path = client
    now = datetime.now(UTC)
    _seed_applied_job(db_path, "OldCo", "Role", "https://x/1", now - timedelta(days=12))
    _seed_applied_job(db_path, "NewCo", "Role", "https://x/2", now - timedelta(days=2))

    text = test_client.get("/applications").text
    assert "1 to follow up" in text
    assert text.count(">Follow up?</span>") == 1

    only = test_client.get("/applications?follow_up=true").text
    table = only[only.index("<th>Date applied</th>"):]
    assert "OldCo" in table and "NewCo" not in table


def test_recording_an_outcome_updates_badge_and_funnel(client):
    test_client, db_path = client
    now = datetime.now(UTC)
    job_id = _seed_applied_job(db_path, "Emory", "Help Desk", "https://x/1", now - timedelta(days=12))
    _seed_applied_job(db_path, "Acme", "Help Desk", "https://x/2", now - timedelta(days=3))

    response = test_client.post(
        f"/jobs/{job_id}/outcome",
        data={"kind": "INTERVIEW", "next": "/applications"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/applications"

    text = test_client.get("/applications").text
    assert 'class="badge outcome-interview">Interview</span>' in text
    assert "to follow up" not in text
    # Emory leads the by-company funnel with 1 of 1 applications reaching an interview.
    funnel = text[text.index("By company"):text.index("<th>Date applied</th>")]
    assert funnel.index("Emory") < funnel.index("Acme")
    assert "100%" in funnel


def test_undo_removes_the_last_outcome(client):
    test_client, db_path = client
    job_id = _seed_applied_job(db_path, "Emory", "Help Desk", "https://x/1", datetime.now(UTC))
    test_client.post(f"/jobs/{job_id}/outcome", data={"kind": "EMPLOYER_REJECTED"})
    assert "Rejected by employer</span>" in test_client.get(f"/jobs/{job_id}").text

    response = test_client.post(f"/jobs/{job_id}/outcome/undo", follow_redirects=False)
    assert response.headers["location"] == f"/jobs/{job_id}"
    assert "Rejected by employer</span>" not in test_client.get(f"/jobs/{job_id}").text


def test_outcome_refused_for_job_not_applied_and_bad_redirect_ignored(client):
    test_client, db_path = client
    other_id = _seed_non_applied_job(db_path, JobState.APPROVED)
    assert test_client.post(f"/jobs/{other_id}/outcome", data={"kind": "OFFER"}).status_code == 409
    assert test_client.post("/jobs/9999/outcome", data={"kind": "OFFER"}).status_code == 404

    job_id = _seed_applied_job(db_path, "Acme", "Role", "https://x/1", datetime.now(UTC))
    response = test_client.post(
        f"/jobs/{job_id}/outcome",
        data={"kind": "OFFER", "next": "https://evil.example"},
        follow_redirects=False,
    )
    assert response.headers["location"] == f"/jobs/{job_id}"


def test_track_funnel_shows_only_when_both_tracks_have_applications(client):
    test_client, db_path = client
    now = datetime.now(UTC)
    _seed_applied_job(db_path, "Acme", "Role", "https://x/1", now)
    assert "<th>Track</th>" not in test_client.get("/applications").text

    sales_id = _seed_applied_job(db_path, "SalesCo", "SDR", "https://x/2", now)
    with get_session(db_path) as session:
        job = session.get(Job, sales_id)
        job.track = JobTrack.SALES
        session.add(job)
        session.commit()
    text = test_client.get("/applications").text
    assert "<th>Track</th>" in text
    assert "IT support" in text
