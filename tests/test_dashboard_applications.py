from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from job_agent.config import Settings
from job_agent.dashboard import routes_actions, routes_queue
from job_agent.dashboard.app import create_app
from job_agent.dashboard.deps import session_dependency, settings_dependency
from job_agent.db import get_session, init_db
from job_agent.models import Application, ATSType, FitTier, Job, JobState, StateTransition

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
    monkeypatch.setattr(routes_actions, "submit_job", lambda session, settings, job: job)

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

    # Newest first for display.
    assert text.index("GitLab") < text.index("Acme")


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
