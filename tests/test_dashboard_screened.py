from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from job_agent.config import Settings
from job_agent.dashboard.app import create_app
from job_agent.dashboard.deps import session_dependency, settings_dependency
from job_agent.db import get_session, init_db
from job_agent.models import (
    ATSType,
    FitTier,
    Job,
    JobState,
    JobTrack,
    NearMiss,
    ScoreDetail,
    StateTransition,
)
from job_agent.score_rules import enforce_company_caps


@pytest.fixture
def client(tmp_path):
    db_path = tmp_path / "test.db"
    init_db(db_path)

    def override_session():
        with get_session(db_path) as session:
            yield session

    app = create_app()
    app.dependency_overrides[session_dependency] = override_session
    app.dependency_overrides[settings_dependency] = lambda: Settings()
    with TestClient(app) as test_client:
        yield test_client, db_path


def _rejected(db_path, title: str, reason: str, score: int = 35, **extra) -> int:
    with get_session(db_path) as session:
        job = Job(
            ats_type=ATSType.GREENHOUSE, company="Acme", title=title, url=f"https://example.com/{title}",
            location="Atlanta, GA", state=JobState.REJECTED, score=score, score_reason=f"Rejected: {reason}",
            **extra,
        )
        session.add(job)
        session.commit()
        session.add(StateTransition(job_id=job.id, from_state=JobState.DISCOVERED, to_state=JobState.REJECTED, reason=reason))
        session.add(ScoreDetail(job_id=job.id, details_json=json.dumps({"reason": "Wants <b>Linux</b>."})))
        session.commit()
        return job.id


def _near_miss(db_path, **extra) -> int:
    with get_session(db_path) as session:
        row = NearMiss(source="USG", key="1", company="USG", title="Asset Administrator", rule="title keywords",
                       detail="no title keyword matched", url="https://example.com/1", **extra)
        session.add(row)
        session.commit()
        return row.id


def test_page_is_empty_at_first(client):
    page = client[0].get("/screened-out")
    assert page.status_code == 200
    assert "No near misses yet" in page.text


def test_page_lists_each_scoring_rule_but_not_hand_rejections(client):
    test_client, db_path = client
    _rejected(db_path, "Low", "score 35 below stretch threshold 40")
    _rejected(db_path, "Years", "blocked: requires 6+ years of experience")
    _rejected(db_path, "Capped", "company application cap reached (2 per 30d) for Acme")
    _rejected(db_path, "ByHand", "rejected via dashboard")
    text = test_client.get("/screened-out").text
    for expected in ["Low score:", "Requirement:", "Company limit:", "requires 6+ years", "Wants &lt;b&gt;Linux"]:
        assert expected in text
    assert "ByHand" not in text


def test_track_toggle_filters_both_lists(client):
    test_client, db_path = client
    _rejected(db_path, "Seller", "score 20 below stretch threshold 40", track=JobTrack.SALES)
    _near_miss(db_path)
    test_client.cookies.set("track", "sales")
    text = test_client.get("/screened-out").text
    assert "Seller" in text and "Asset Administrator" not in text


def test_bring_back_scored_job_returns_it_to_the_pipeline(client):
    test_client, db_path = client
    job_id = _rejected(db_path, "Low", "score 35 below stretch threshold 40")
    response = test_client.post(f"/screened-out/jobs/{job_id}/bring-back", follow_redirects=False)
    assert response.headers["location"] == "/screened-out"
    with get_session(db_path) as session:
        job = session.get(Job, job_id)
        assert (job.state, job.score, job.fit_tier) == (JobState.SCORED, 35, FitTier.STRETCH)
        assert job.score_reason == "Wants <b>Linux</b>."
    assert "1 for low score." in test_client.get("/screened-out").text
    # Already back: a second press is refused.
    assert test_client.post(f"/screened-out/jobs/{job_id}/bring-back").status_code == 409


def test_hand_rejected_or_missing_job_cannot_be_brought_back(client):
    test_client, db_path = client
    job_id = _rejected(db_path, "ByHand", "rejected via dashboard")
    assert test_client.post(f"/screened-out/jobs/{job_id}/bring-back").status_code == 409
    assert test_client.post("/screened-out/jobs/999/bring-back").status_code == 404


def test_company_limit_leaves_a_brought_back_job_alone(client):
    test_client, db_path = client
    job_id = _rejected(db_path, "Capped", "company application cap reached (2 per 30d) for Acme", score=50)
    test_client.post(f"/screened-out/jobs/{job_id}/bring-back")
    with get_session(db_path) as session:
        for n in range(2):
            job = Job(ats_type=ATSType.GREENHOUSE, company="Acme", title=f"J{n}", url=f"https://example.com/j{n}",
                      state=JobState.SCORED, score=90)
            session.add(job)
            session.commit()
            session.add(StateTransition(job_id=job.id, to_state=JobState.SCORED, timestamp=datetime.now(UTC)))
        session.commit()
        enforce_company_caps(session, Settings(application_cap={"max_per_company": 2, "window_days": 30}))
        assert session.get(Job, job_id).state == JobState.SCORED


def test_bring_back_near_miss_waits_for_the_next_run(client):
    test_client, db_path = client
    row_id = _near_miss(db_path)
    test_client.post(f"/screened-out/near-misses/{row_id}/bring-back")
    text = test_client.get("/screened-out").text
    assert "Scored next run" in text and "1 for title keywords." in text
    with get_session(db_path) as session:
        assert session.get(NearMiss, row_id).requested_at is not None
        assert session.exec(select(Job)).all() == []
    assert test_client.post("/screened-out/near-misses/999/bring-back").status_code == 404


def test_remote_jobs_are_hidden_when_not_wanted(client):
    test_client, db_path = client
    settings = Settings()
    test_client.app.dependency_overrides[settings_dependency] = lambda: settings
    low = "score 35 below stretch threshold 40"
    _rejected(db_path, "Office", low)
    _rejected(db_path, "Flagged", low, remote=True)  # Atlanta, but the source's field says remote
    _rejected(db_path, "Helper (Remote)", low)
    _near_miss(db_path, location="Remote, OR")

    settings.filters.location.accept_remote_us = False
    text = test_client.get("/screened-out").text
    assert "Office" in text
    for hidden in ["Flagged", "Helper (Remote)", "Asset Administrator"]:
        assert hidden not in text

    settings.filters.location.accept_remote_us = True
    text = test_client.get("/screened-out").text
    for shown in ["Office", "Flagged", "Helper (Remote)", "Asset Administrator"]:
        assert shown in text
