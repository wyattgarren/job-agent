from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from job_agent.config import Settings
from job_agent.dashboard import routes_actions, routes_queue
from job_agent.dashboard.app import create_app
from job_agent.dashboard.deps import session_dependency, settings_dependency
from job_agent.db import get_session, init_db
from job_agent.models import Application, ATSType, FitTier, Job, JobState, StateTransition

MASTER = {
    "contact": {"name": "Wyatt Garren", "email": "w@example.com", "phone": "555", "location": "GA"},
    "summary": "MIS graduate.",
    "skills": [
        {"name": "Active Directory", "category": "Systems"},
        {"name": "Windows Server", "category": "Systems"},
        {"name": "Python", "category": "Scripting and tools"},
    ],
    "education": [],
    "experience": [
        {
            "company": "Acme Corp",
            "title": "IT Support Intern",
            "location": "GA",
            "start_date": "2025-05",
            "end_date": "2025-08",
            "bullets": ["Managed network of 200+ devices using Active Directory."],
        }
    ],
    "certifications": [],
    "projects": [],
}

GOOD_CONTENT = {
    "summary": "MIS graduate with IT support background.",
    "skills": ["Active Directory", "Windows Server"],
    "experience": [
        {
            "company": "Acme Corp",
            "title": "IT Support Intern",
            "bullets": ["Administered a 200+ device network leveraging Active Directory."],
        }
    ],
    "cover_letter": "I managed Active Directory for 200+ devices at Acme Corp.",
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


def _seed_job(
    db_path: Path,
    state: JobState = JobState.PENDING_APPROVAL,
    with_application: bool = True,
    score: int = 80,
    fit_tier: FitTier | None = None,
    fit_gap_note: str | None = None,
    location_verified: bool = True,
    is_pathways: bool = False,
    low_grade: str | None = None,
    high_grade: str | None = None,
    pay_plan: str | None = None,
) -> int:
    with get_session(db_path) as session:
        job = Job(
            ats_type=ATSType.GREENHOUSE,
            company="GitLab",
            title="IT Support Technician",
            url="https://boards.greenhouse.io/gitlab/jobs/1",
            description_raw="Help desk and networking support.",
            state=state,
            score=score,
            score_reason="Good fit.",
            fit_tier=fit_tier,
            fit_gap_note=fit_gap_note,
            location_verified=location_verified,
            is_pathways=is_pathways,
            low_grade=low_grade,
            high_grade=high_grade,
            pay_plan=pay_plan,
        )
        session.add(job)
        session.commit()
        session.refresh(job)

        if with_application:
            app = Application(
                job_id=job.id,
                tailored_content_json=json.dumps(GOOD_CONTENT),
                validator_passed=True,
                validator_report=json.dumps({"passed": True, "flags": []}),
            )
            session.add(app)
            session.commit()

        return job.id


def test_queue_lists_pending_approval_jobs(client):
    test_client, db_path = client
    _seed_job(db_path, state=JobState.PENDING_APPROVAL)

    response = test_client.get("/queue")

    assert response.status_code == 200
    assert "IT Support Technician" in response.text


def test_queue_excludes_non_tailored_jobs(client):
    test_client, db_path = client
    _seed_job(db_path, state=JobState.DISCOVERED, with_application=False)

    response = test_client.get("/queue")

    assert response.status_code == 200
    assert "IT Support Technician" not in response.text
    assert "No jobs waiting" in response.text


def test_queue_shows_needs_human_section(client):
    test_client, db_path = client
    job_id = _seed_job(db_path, state=JobState.NEEDS_HUMAN, score=55)
    with get_session(db_path) as session:
        session.add(
            StateTransition(
                job_id=job_id,
                from_state=JobState.TAILORED,
                to_state=JobState.NEEDS_HUMAN,
                reason="CAPTCHA detected (recaptcha)",
            )
        )
        session.commit()

    response = test_client.get("/queue")

    assert response.status_code == 200
    assert "Needs you (1)" in response.text
    assert "IT Support Technician" in response.text
    assert "GitLab" in response.text
    assert "55" in response.text
    assert "CAPTCHA detected (recaptcha)" in response.text
    assert f'href="/jobs/{job_id}"' in response.text


def test_queue_needs_human_section_empty_state(client):
    test_client, _ = client

    response = test_client.get("/queue")

    assert response.status_code == 200
    assert "Needs you (0)" in response.text
    assert "Nothing needs you right now." in response.text


def test_needs_human_badge_links_to_queue_section(client):
    test_client, db_path = client
    _seed_job(db_path, state=JobState.NEEDS_HUMAN)

    response = test_client.get("/queue")

    assert response.status_code == 200
    assert 'href="/queue#needs-human"' in response.text


def test_job_detail_shows_score_and_diff(client):
    test_client, db_path = client
    job_id = _seed_job(db_path)

    response = test_client.get(f"/jobs/{job_id}")

    assert response.status_code == 200
    assert "80/100" in response.text
    assert "Active Directory" in response.text
    assert "Windows Server" in response.text  # excluded skill still shown (struck through)


def test_queue_shows_stretch_badge(client):
    test_client, db_path = client
    _seed_job(db_path, score=50, fit_tier=FitTier.STRETCH, fit_gap_note="wants 2 yrs, you have 0 in IT")

    response = test_client.get("/queue")

    assert response.status_code == 200
    assert "STRETCH" in response.text


def test_queue_shows_location_unverified_badge(client):
    test_client, db_path = client
    _seed_job(db_path, location_verified=False)

    response = test_client.get("/queue")

    assert response.status_code == 200
    assert "LOCATION UNVERIFIED" in response.text


def test_queue_omits_location_unverified_badge_when_verified(client):
    test_client, db_path = client
    _seed_job(db_path, location_verified=True)

    response = test_client.get("/queue")

    assert response.status_code == 200
    assert "LOCATION UNVERIFIED" not in response.text


def test_job_detail_shows_location_unverified_badge(client):
    test_client, db_path = client
    job_id = _seed_job(db_path, location_verified=False)

    response = test_client.get(f"/jobs/{job_id}")

    assert response.status_code == 200
    assert "LOCATION UNVERIFIED" in response.text


def test_queue_shows_pathways_badge(client):
    test_client, db_path = client
    _seed_job(db_path, is_pathways=True)

    response = test_client.get("/queue")

    assert response.status_code == 200
    assert "PATHWAYS" in response.text


def test_queue_omits_pathways_badge_when_not_pathways(client):
    test_client, db_path = client
    _seed_job(db_path, is_pathways=False)

    response = test_client.get("/queue")

    assert response.status_code == 200
    assert "PATHWAYS" not in response.text


def test_job_detail_shows_pathways_badge(client):
    test_client, db_path = client
    job_id = _seed_job(db_path, is_pathways=True)

    response = test_client.get(f"/jobs/{job_id}")

    assert response.status_code == 200
    assert "PATHWAYS" in response.text


def test_queue_shows_grade_range_badge(client):
    test_client, db_path = client
    _seed_job(db_path, low_grade="05", high_grade="09")

    response = test_client.get("/queue")

    assert response.status_code == 200
    assert "GS-05-09" in response.text


def test_queue_shows_single_grade_without_range(client):
    test_client, db_path = client
    _seed_job(db_path, low_grade="07", high_grade="07")

    response = test_client.get("/queue")

    assert response.status_code == 200
    assert "GS-07" in response.text
    assert "GS-07-07" not in response.text


def test_queue_omits_grade_badge_when_no_grade(client):
    test_client, db_path = client
    _seed_job(db_path, low_grade=None, high_grade=None)

    response = test_client.get("/queue")

    assert response.status_code == 200
    assert 'class="badge badge-grade"' not in response.text


def test_job_detail_shows_grade_range_badge(client):
    test_client, db_path = client
    job_id = _seed_job(db_path, low_grade="05", high_grade="09")

    response = test_client.get(f"/jobs/{job_id}")

    assert response.status_code == 200
    assert "GS-05-09" in response.text


def test_queue_shows_non_gs_pay_plan_in_grade_badge(client):
    test_client, db_path = client
    _seed_job(db_path, low_grade="25", high_grade="25", pay_plan="CL")

    response = test_client.get("/queue")

    assert response.status_code == 200
    assert "CL-25" in response.text
    assert "GS-25" not in response.text


def test_queue_omits_stretch_badge_for_good_fit(client):
    test_client, db_path = client
    _seed_job(db_path, score=80, fit_tier=FitTier.GOOD_FIT)

    response = test_client.get("/queue")

    assert response.status_code == 200
    assert "STRETCH" not in response.text


def test_job_detail_shows_stretch_badge_and_gap_note(client):
    test_client, db_path = client
    job_id = _seed_job(
        db_path, score=50, fit_tier=FitTier.STRETCH, fit_gap_note="wants 2 yrs, you have 0 in IT"
    )

    response = test_client.get(f"/jobs/{job_id}")

    assert response.status_code == 200
    assert "STRETCH" in response.text
    assert "wants 2 yrs, you have 0 in IT" in response.text


def test_job_detail_404_for_missing_job(client):
    test_client, _ = client
    response = test_client.get("/jobs/999")
    assert response.status_code == 404


@pytest.mark.parametrize("state", [JobState.TAILORED, JobState.PENDING_APPROVAL])
def test_approve_moves_job_to_approved_without_submitting(client, state):
    # Approve no longer opens a browser or submits anything: it only marks
    # the job as worth applying to, so it shows under Ready to apply.
    test_client, db_path = client
    job_id = _seed_job(db_path, state=state)

    response = test_client.post(f"/jobs/{job_id}/approve", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == f"/jobs/{job_id}"
    with get_session(db_path) as session:
        job = session.get(Job, job_id)
        assert job.state == JobState.APPROVED
        transitions = session.exec(select(StateTransition).where(StateTransition.job_id == job_id)).all()
        assert transitions[-1].to_state == JobState.APPROVED


def test_reject_transitions_job_to_rejected(client):
    test_client, db_path = client
    job_id = _seed_job(db_path)

    response = test_client.post(
        f"/jobs/{job_id}/reject", data={"reason": "not interested"}, follow_redirects=False
    )

    assert response.status_code == 303
    with get_session(db_path) as session:
        job = session.get(Job, job_id)
        assert job.state == JobState.REJECTED
        transitions = session.exec(select(StateTransition).where(StateTransition.job_id == job_id)).all()
        assert transitions[-1].reason == "not interested"


def test_job_detail_shows_needs_human_reason_and_manual_apply_link(client):
    test_client, db_path = client
    job_id = _seed_job(db_path, state=JobState.NEEDS_HUMAN)
    with get_session(db_path) as session:
        session.add(
            StateTransition(
                job_id=job_id,
                from_state=JobState.TAILORED,
                to_state=JobState.NEEDS_HUMAN,
                reason="CAPTCHA detected (recaptcha)",
            )
        )
        session.commit()

    response = test_client.get(f"/jobs/{job_id}")

    assert response.status_code == 200
    assert "CAPTCHA detected (recaptcha)" in response.text
    assert "https://boards.greenhouse.io/gitlab/jobs/1" in response.text
    assert "Mark applied" in response.text


def test_job_detail_picks_most_recently_inserted_transition_over_stale_timestamp(client):
    # job.state only ever reflects the most recently *inserted*
    # StateTransition row -- so job_detail must look up that same row by
    # insertion order (id), not by comparing timestamp values. A clock
    # correction or retried write could otherwise leave an older row with
    # a nominally later timestamp than the row that actually set the
    # job's current state.
    from datetime import UTC, datetime, timedelta

    test_client, db_path = client
    job_id = _seed_job(db_path, state=JobState.NEEDS_HUMAN)
    now = datetime.now(UTC)
    with get_session(db_path) as session:
        session.add(
            StateTransition(
                job_id=job_id,
                from_state=JobState.TAILORED,
                to_state=JobState.SCORED,
                reason="stale row with a nominally later timestamp value",
                timestamp=now + timedelta(hours=1),
            )
        )
        session.commit()
        session.add(
            StateTransition(
                job_id=job_id,
                from_state=JobState.SCORED,
                to_state=JobState.NEEDS_HUMAN,
                reason="truly latest transition",
                timestamp=now,
            )
        )
        session.commit()

    response = test_client.get(f"/jobs/{job_id}")

    assert response.status_code == 200
    assert "truly latest transition" in response.text
    assert "stale row with a nominally later timestamp value" not in response.text


def test_mark_applied_transitions_job_to_applied(client):
    test_client, db_path = client
    job_id = _seed_job(db_path, state=JobState.NEEDS_HUMAN)

    response = test_client.post(f"/jobs/{job_id}/mark_applied", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == f"/jobs/{job_id}"
    with get_session(db_path) as session:
        job = session.get(Job, job_id)
        assert job.state == JobState.APPLIED
        transitions = session.exec(select(StateTransition).where(StateTransition.job_id == job_id)).all()
        assert transitions[-1].to_state == JobState.APPLIED
        app = session.exec(select(Application).where(Application.job_id == job_id)).all()[0]
        assert app.submitted_at is not None


def test_mark_applied_rejects_already_applied(client):
    test_client, db_path = client
    job_id = _seed_job(db_path, state=JobState.APPLIED, with_application=False)

    response = test_client.post(f"/jobs/{job_id}/mark_applied", follow_redirects=False)

    assert response.status_code == 409


@pytest.mark.parametrize(
    "state",
    [s for s in JobState if s not in (JobState.APPLIED,)],
)
def test_mark_applied_works_from_any_unapplied_state(client, state):
    # Wyatt applies to every job by hand, so jobs can be
    # leave jobs in all sorts of states; the button must work from each.
    test_client, db_path = client
    job_id = _seed_job(db_path, state=state, with_application=False)

    page = test_client.get(f"/jobs/{job_id}").text
    assert page.count(f'action="/jobs/{job_id}/mark_applied"') == 1

    response = test_client.post(f"/jobs/{job_id}/mark_applied", follow_redirects=False)

    assert response.status_code == 303
    with get_session(db_path) as session:
        assert session.get(Job, job_id).state == JobState.APPLIED


def test_job_detail_hides_mark_applied_once_applied(client):
    test_client, db_path = client
    job_id = _seed_job(db_path, state=JobState.APPLIED, with_application=False)

    assert "/mark_applied" not in test_client.get(f"/jobs/{job_id}").text


@pytest.mark.parametrize(
    "state", [JobState.PENDING_APPROVAL, JobState.TAILORED, JobState.NEEDS_HUMAN]
)
def test_queue_shows_mark_applied_in_every_section(client, state):
    test_client, db_path = client
    job_id = _seed_job(db_path, state=state)

    html = test_client.get("/queue").text

    assert f'action="/jobs/{job_id}/mark_applied"' in html
    assert 'name="next" value="/queue"' in html


def test_mark_applied_from_queue_returns_to_queue(client):
    test_client, db_path = client
    job_id = _seed_job(db_path, state=JobState.TAILORED)

    response = test_client.post(
        f"/jobs/{job_id}/mark_applied", data={"next": "/queue"}, follow_redirects=False
    )

    assert response.headers["location"] == "/queue"


def test_mark_applied_never_redirects_off_site(client):
    test_client, db_path = client
    job_id = _seed_job(db_path, state=JobState.TAILORED)

    response = test_client.post(
        f"/jobs/{job_id}/mark_applied", data={"next": "//evil.example"}, follow_redirects=False
    )

    assert response.headers["location"] == f"/jobs/{job_id}"


def test_mark_applied_without_application_still_succeeds(client):
    test_client, db_path = client
    job_id = _seed_job(db_path, state=JobState.NEEDS_HUMAN, with_application=False)

    response = test_client.post(f"/jobs/{job_id}/mark_applied", follow_redirects=False)

    assert response.status_code == 303
    with get_session(db_path) as session:
        job = session.get(Job, job_id)
        assert job.state == JobState.APPLIED

    detail_response = test_client.get(f"/jobs/{job_id}")
    assert detail_response.status_code == 200
    assert "Applied manually" in detail_response.text


def test_mark_expired_transitions_job_to_expired(client):
    test_client, db_path = client
    job_id = _seed_job(db_path, state=JobState.PENDING_APPROVAL)

    response = test_client.post(f"/jobs/{job_id}/mark_expired", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == f"/jobs/{job_id}"
    with get_session(db_path) as session:
        job = session.get(Job, job_id)
        assert job.state == JobState.EXPIRED
        transitions = session.exec(select(StateTransition).where(StateTransition.job_id == job_id)).all()
        assert transitions[-1].to_state == JobState.EXPIRED
        assert transitions[-1].reason == "marked expired manually via dashboard"


@pytest.mark.parametrize("state", [JobState.APPLIED, JobState.EXPIRED])
def test_mark_expired_rejects_applied_and_already_expired(client, state):
    test_client, db_path = client
    job_id = _seed_job(db_path, state=state, with_application=False)

    response = test_client.post(f"/jobs/{job_id}/mark_expired", follow_redirects=False)

    assert response.status_code == 409
    with get_session(db_path) as session:
        job = session.get(Job, job_id)
        assert job.state == state


def test_restore_puts_job_back_in_its_pre_expiry_state(client):
    test_client, db_path = client
    job_id = _seed_job(db_path, state=JobState.NEEDS_HUMAN)
    with get_session(db_path) as session:
        job = session.get(Job, job_id)
        job.state = JobState.EXPIRED
        session.add(job)
        session.add(
            StateTransition(
                job_id=job_id, from_state=JobState.NEEDS_HUMAN, to_state=JobState.EXPIRED,
                reason="no longer listed on GitLab",
            )
        )
        session.commit()

    response = test_client.post(f"/jobs/{job_id}/restore", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == f"/jobs/{job_id}"
    with get_session(db_path) as session:
        job = session.get(Job, job_id)
        assert job.state == JobState.NEEDS_HUMAN
        transitions = session.exec(
            select(StateTransition).where(StateTransition.job_id == job_id).order_by(StateTransition.id)
        ).all()
        assert transitions[-1].from_state == JobState.EXPIRED
        assert transitions[-1].to_state == JobState.NEEDS_HUMAN
        assert transitions[-1].reason == "restored: false expiry"


def test_restore_uses_the_state_immediately_before_the_most_recent_expiry(client):
    # A job can cycle: expired, restored, expired again -- restore must
    # use the state before the LATEST expiry, not an earlier one.
    test_client, db_path = client
    job_id = _seed_job(db_path, state=JobState.PENDING_APPROVAL)
    with get_session(db_path) as session:
        job = session.get(Job, job_id)
        job.state = JobState.EXPIRED
        session.add(job)
        session.add_all(
            [
                StateTransition(
                    job_id=job_id, from_state=JobState.PENDING_APPROVAL, to_state=JobState.EXPIRED,
                    reason="no longer listed on GitLab",
                ),
                StateTransition(
                    job_id=job_id, from_state=JobState.EXPIRED, to_state=JobState.NEEDS_HUMAN,
                    reason="restored: false expiry",
                ),
                StateTransition(
                    job_id=job_id, from_state=JobState.NEEDS_HUMAN, to_state=JobState.EXPIRED,
                    reason="no longer listed on GitLab",
                ),
            ]
        )
        session.commit()

    response = test_client.post(f"/jobs/{job_id}/restore", follow_redirects=False)

    assert response.status_code == 303
    with get_session(db_path) as session:
        job = session.get(Job, job_id)
        assert job.state == JobState.NEEDS_HUMAN  # the state before the SECOND expiry, not the first


def test_restore_rejects_non_expired_job(client):
    test_client, db_path = client
    job_id = _seed_job(db_path, state=JobState.PENDING_APPROVAL)

    response = test_client.post(f"/jobs/{job_id}/restore", follow_redirects=False)

    assert response.status_code == 409
    with get_session(db_path) as session:
        job = session.get(Job, job_id)
        assert job.state == JobState.PENDING_APPROVAL


@pytest.mark.parametrize("state", [JobState.APPLIED, JobState.REJECTED, JobState.NEEDS_HUMAN, JobState.APPROVED])
def test_approve_rejects_jobs_not_waiting_for_review(client, state):
    test_client, db_path = client
    job_id = _seed_job(db_path, state=state)

    response = test_client.post(f"/jobs/{job_id}/approve", follow_redirects=False)

    assert response.status_code == 409
    with get_session(db_path) as session:
        assert session.get(Job, job_id).state == state


def test_queue_lists_tailored_jobs_for_review(client):
    test_client, db_path = client
    job_id = _seed_job(db_path, state=JobState.TAILORED, score=70)

    response = test_client.get("/queue")

    assert response.status_code == 200
    assert "IT Support Technician" in response.text
    assert f'action="/jobs/{job_id}/approve"' in response.text
    assert f'action="/jobs/{job_id}/reject"' in response.text
    assert "prefill" not in response.text.lower()


def test_queue_shows_ready_to_apply_section(client):
    test_client, db_path = client
    job_id = _seed_job(db_path, state=JobState.APPROVED, score=70)

    response = test_client.get("/queue")

    assert response.status_code == 200
    assert "Ready to apply (1)" in response.text
    assert 'href="https://boards.greenhouse.io/gitlab/jobs/1"' in response.text
    assert f'href="/jobs/{job_id}/resume.pdf"' in response.text
    assert f'action="/jobs/{job_id}/mark_applied"' in response.text
    assert f'action="/jobs/{job_id}/approve"' not in response.text
    assert "1 ready to apply" in response.text  # nav badge


def test_queue_ready_to_apply_empty_state(client):
    test_client, _ = client
    response = test_client.get("/queue")
    assert "Ready to apply (0)" in response.text
    assert "Nothing approved and waiting to be applied to." in response.text


def test_job_detail_for_approved_job_links_to_posting(client):
    test_client, db_path = client
    job_id = _seed_job(db_path, state=JobState.APPROVED)

    page = test_client.get(f"/jobs/{job_id}").text

    assert "Open the posting to apply" in page
    assert f'action="/jobs/{job_id}/mark_applied"' in page
    assert f'action="/jobs/{job_id}/approve"' not in page


def test_nav_has_no_standard_answers_link(client):
    test_client, _ = client
    page = test_client.get("/queue").text
    assert "Standard Answers" not in page
    assert "/settings/standard-answers" not in page


def test_queue_never_shows_expired_jobs(client):
    test_client, db_path = client
    _seed_job(db_path, state=JobState.EXPIRED, with_application=False)

    response = test_client.get("/queue")

    assert response.status_code == 200
    assert "IT Support Technician" not in response.text
    assert "Needs you (0)" in response.text


def test_needs_human_section_never_shows_expired_jobs(client):
    test_client, db_path = client
    _seed_job(db_path, state=JobState.NEEDS_HUMAN, score=55)
    with get_session(db_path) as session:
        session.add(
            Job(
                ats_type=ATSType.GREENHOUSE, company="OtherCo", title="Other Role",
                url="https://boards.greenhouse.io/otherco/jobs/2", state=JobState.EXPIRED, score=50,
            )
        )
        session.commit()

    response = test_client.get("/queue")

    assert response.status_code == 200
    assert "Needs you (1)" in response.text


def test_edit_updates_tailored_content_and_regenerates_pdfs(client):
    test_client, db_path = client
    job_id = _seed_job(db_path)

    bullets_json = json.dumps({"Acme Corp|IT Support Intern": ["Edited bullet about Active Directory."]})
    skill_groups_json = json.dumps([{"label": None, "skills": ["Active Directory", "Python"]}])
    response = test_client.post(
        f"/jobs/{job_id}/edit",
        data={
            "summary": "Edited summary.",
            "skill_groups_json": skill_groups_json,
            "cover_letter": "Edited cover letter mentioning Active Directory.",
            "bullets_json": bullets_json,
            "projects_json": "{}",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    with get_session(db_path) as session:
        app = session.exec(select(Application).where(Application.job_id == job_id)).all()[0]
        content = json.loads(app.tailored_content_json)
        assert content["summary"] == "Edited summary."
        assert content["skill_groups"] == [{"label": None, "skills": ["Active Directory", "Python"]}]
        assert content["experience"][0]["bullets"] == ["Edited bullet about Active Directory."]
        assert Path(app.resume_pdf_path).exists()
        assert Path(app.cover_letter_pdf_path).exists()


def test_edit_form_lists_one_skill_per_line(client):
    # Skill names can contain commas, so a comma-separated box would split
    # them into pieces on save.
    test_client, db_path = client
    job_id = _seed_job(db_path)
    groups = [{"label": "Systems", "skills": ["Microsoft Azure (VMs, virtual networks)", "Windows"]}]
    with get_session(db_path) as session:
        app = session.exec(select(Application).where(Application.job_id == job_id)).first()
        app.tailored_content_json = json.dumps({**GOOD_CONTENT, "skill_groups": groups})
        session.add(app)
        session.commit()

    page = test_client.get(f"/jobs/{job_id}").text

    assert ">Microsoft Azure (VMs, virtual networks)\nWindows</textarea>" in page


def test_edit_saves_only_what_fits_on_one_page(client):
    test_client, db_path = client
    job_id = _seed_job(db_path)
    long_bullets = [
        f"Handled Active Directory account access and password resets for staff, item {i}."
        for i in range(60)
    ]

    test_client.post(
        f"/jobs/{job_id}/edit",
        data={
            "summary": "Edited summary.",
            "skill_groups_json": json.dumps([{"label": None, "skills": ["Active Directory"]}]),
            "cover_letter": "Edited cover letter.",
            "bullets_json": json.dumps({"Acme Corp|IT Support Intern": long_bullets}),
            "projects_json": "{}",
        },
        follow_redirects=False,
    )

    with get_session(db_path) as session:
        app = session.exec(select(Application).where(Application.job_id == job_id)).all()[0]
        content = json.loads(app.tailored_content_json)
    saved = content["experience"][0]["bullets"]
    assert 0 < len(saved) < len(long_bullets)
    assert saved == long_bullets[: len(saved)]  # the first (most relevant) ones are kept
    assert content["trimmed_to_fit"]


def test_old_shape_job_detail_and_edit_upgrade_to_new_shape(client):
    # A job tailored before skill_groups/projects existed: flat "skills",
    # no "projects" key at all. Viewing and editing it must not error, and
    # editing it should persist the upgraded (new) shape.
    test_client, db_path = client
    job_id = _seed_job(db_path)
    old_shape = {
        "summary": "MIS graduate with IT support background.",
        "skills": ["Active Directory", "Windows Server"],
        "experience": [
            {
                "company": "Acme Corp",
                "title": "IT Support Intern",
                "bullets": ["Administered a 200+ device network leveraging Active Directory."],
            }
        ],
        "cover_letter": "I managed Active Directory for 200+ devices at Acme Corp.",
    }
    with get_session(db_path) as session:
        app = session.exec(select(Application).where(Application.job_id == job_id)).first()
        app.tailored_content_json = json.dumps(old_shape)
        session.add(app)
        session.commit()

    detail = test_client.get(f"/jobs/{job_id}")
    assert detail.status_code == 200
    assert "Active Directory" in detail.text

    response = test_client.post(
        f"/jobs/{job_id}/edit",
        data={
            "summary": "Edited summary.",
            "skill_groups_json": json.dumps([{"label": None, "skills": ["Active Directory"]}]),
            "cover_letter": "Edited cover letter.",
            "bullets_json": "{}",
            "projects_json": "{}",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    with get_session(db_path) as session:
        app = session.exec(select(Application).where(Application.job_id == job_id)).all()[0]
        content = json.loads(app.tailored_content_json)
        assert content["skill_groups"] == [{"label": None, "skills": ["Active Directory"]}]
        assert "skills" not in content
        assert "projects" in content


def test_job_page_lists_what_was_cut_to_fit_one_page(client):
    test_client, db_path = client
    job_id = _seed_job(db_path)
    with get_session(db_path) as session:
        app = session.exec(select(Application).where(Application.job_id == job_id)).all()[0]
        app.tailored_content_json = json.dumps(
            {**GOOD_CONTENT, "trimmed_to_fit": ["a bullet from IT Support Intern, Acme Corp"]}
        )
        session.add(app)
        session.commit()

    response = test_client.get(f"/jobs/{job_id}")

    assert "Cut to fit one page: a bullet from IT Support Intern, Acme Corp." in response.text


def test_job_page_has_no_cut_note_when_nothing_was_cut(client):
    test_client, db_path = client
    job_id = _seed_job(db_path)

    response = test_client.get(f"/jobs/{job_id}")

    assert "Cut to fit one page" not in response.text


def test_retry_tailoring_shown_only_when_no_resume(client):
    test_client, db_path = client
    job_id = _seed_job(db_path, state=JobState.NEEDS_HUMAN)

    assert f"/jobs/{job_id}/retailor" in test_client.get(f"/jobs/{job_id}").text

    with get_session(db_path) as session:
        app = session.exec(select(Application).where(Application.job_id == job_id)).first()
        # cover_letter_pdf_path (not resume_pdf_path) marks a fully
        # completed application -- a resume alone can be saved for a job
        # flagged NEEDS_HUMAN for not fitting one page, and that case
        # should stay retryable (see routes_queue.py / routes_actions.py).
        app.cover_letter_pdf_path = "/tmp/cover_letter.pdf"
        session.add(app)
        session.commit()

    assert f"/jobs/{job_id}/retailor" not in test_client.get(f"/jobs/{job_id}").text


def test_retry_tailoring_still_shown_when_only_resume_saved(client):
    # The overflow case: a resume PDF was rendered and saved but the job
    # was still flagged NEEDS_HUMAN for not fitting one page, so no cover
    # letter was generated. Retry must stay available here.
    test_client, db_path = client
    job_id = _seed_job(db_path, state=JobState.NEEDS_HUMAN)

    with get_session(db_path) as session:
        app = session.exec(select(Application).where(Application.job_id == job_id)).first()
        app.resume_pdf_path = "/tmp/resume.pdf"
        session.add(app)
        session.commit()

    assert f"/jobs/{job_id}/retailor" in test_client.get(f"/jobs/{job_id}").text


def test_retailor_runs_tailor_job(client, monkeypatch):
    test_client, db_path = client
    job_id = _seed_job(db_path, state=JobState.NEEDS_HUMAN)
    calls = []

    def fake_tailor(session, settings, job, master_resume):
        calls.append((job.id, master_resume))
        return job

    monkeypatch.setattr(routes_actions, "tailor_job", fake_tailor)

    response = test_client.post(f"/jobs/{job_id}/retailor", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == f"/jobs/{job_id}"
    assert calls == [(job_id, MASTER)]


def test_retailor_refuses_when_resume_exists(client, monkeypatch):
    test_client, db_path = client
    job_id = _seed_job(db_path, state=JobState.NEEDS_HUMAN)
    with get_session(db_path) as session:
        app = session.exec(select(Application).where(Application.job_id == job_id)).first()
        app.cover_letter_pdf_path = "/tmp/cover_letter.pdf"
        session.add(app)
        session.commit()
    monkeypatch.setattr(
        routes_actions, "tailor_job",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not re-tailor")),
    )

    response = test_client.post(f"/jobs/{job_id}/retailor", follow_redirects=False)

    assert response.status_code == 409


def test_retailor_refuses_outside_needs_human(client):
    test_client, db_path = client
    job_id = _seed_job(db_path, state=JobState.TAILORED)

    response = test_client.post(f"/jobs/{job_id}/retailor", follow_redirects=False)

    assert response.status_code == 409
