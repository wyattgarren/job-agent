from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from job_agent.dashboard import routes_gaps
from job_agent.dashboard.app import create_app
from job_agent.dashboard.deps import session_dependency
from job_agent.db import get_session, init_db
from job_agent.models import ATSType, Job, JobState, ScoreDetail

MASTER = {
    "skills": [],
    "experience": [],
    "certifications": [{"name": "CompTIA A+", "status": "earned"}],
}


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    init_db(db_path)

    def override_session():
        with get_session(db_path) as session:
            yield session

    monkeypatch.setattr(routes_gaps, "load_master_resume", lambda: MASTER)
    app = create_app()
    app.dependency_overrides[session_dependency] = override_session
    with TestClient(app) as test_client:
        yield test_client, db_path


def _seed_rejected(db_path, n: int, certs: list[str], title: str = "Network Admin") -> None:
    with get_session(db_path) as session:
        job = Job(
            ats_type=ATSType.LEVER,
            company=f"Co {n}",
            title=title,
            url=f"https://example.com/{n}",
            state=JobState.REJECTED,
            score_reason="Rejected: score 20 below stretch threshold 40",
        )
        session.add(job)
        session.commit()
        session.add(
            ScoreDetail(job_id=job.id, details_json=json.dumps({"required_certifications": certs}))
        )
        session.commit()


def test_gaps_page_empty_state(client):
    test_client, _ = client
    response = test_client.get("/gaps")
    assert response.status_code == 200
    assert "nothing to rank" in response.text


def test_gaps_page_ranks_folded_requirements_and_links_jobs(client):
    test_client, db_path = client
    _seed_rejected(db_path, 1, ["AWS cert", "CompTIA A+"])
    _seed_rejected(
        db_path, 2, ["AWS Certified Cloud Practitioner"], title="Cloud Support Associate"
    )
    _seed_rejected(db_path, 3, ["CCNA"])

    response = test_client.get("/gaps")
    html = response.text

    assert response.status_code == 200
    assert html.index("AWS certification") < html.index("Cisco CCNA")  # 2 jobs ranks above 1
    assert "also written as: AWS cert, AWS Certified Cloud Practitioner" in html
    assert "CompTIA A+" not in html.split("<h1>Skill gaps</h1>")[1]  # earned, so not a gap
    assert 'href="/jobs/' in html and "Cloud Support Associate" in html
    assert "67%" in html


def test_gaps_page_days_filter_and_nav_link(client):
    test_client, db_path = client
    _seed_rejected(db_path, 1, ["CCNA"])
    response = test_client.get("/gaps?days=30")
    assert response.status_code == 200
    assert "<strong>Last 30 days</strong>" in response.text
    assert 'href="/gaps"' in response.text  # nav + "All time" link


def test_gaps_page_lists_non_tech_requirements_separately(client):
    test_client, db_path = client
    _seed_rejected(db_path, 1, ["CCNA", "CDL Class A"])
    html = test_client.get("/gaps").text
    ranked, left_out = html.split('id="left-out"')
    assert "Cisco CCNA" in ranked and "CDL Class A" not in ranked
    assert "Left out as not technology-related (1)" in left_out
    assert "CDL Class A" in left_out
