from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from job_agent.dashboard.app import create_app
from job_agent.dashboard.deps import session_dependency
from job_agent.db import get_session, init_db
from job_agent.models import ScheduledRun, ScheduledRunStatus


@pytest.fixture
def client(tmp_path):
    db_path = tmp_path / "test.db"
    init_db(db_path)

    def override_session():
        with get_session(db_path) as session:
            yield session

    app = create_app()
    app.dependency_overrides[session_dependency] = override_session
    with TestClient(app) as test_client:
        yield test_client, db_path


def _add_run(db_path, **fields) -> None:
    with get_session(db_path) as session:
        session.add(ScheduledRun(**fields))
        session.commit()


def test_status_card_with_no_runs(client):
    test_client, _ = client
    response = test_client.get("/runs/status-card")
    assert response.status_code == 200
    assert "No scheduled runs recorded yet" in response.text
    assert 'data-key="none"' in response.text


def test_status_card_shows_latest_run(client):
    test_client, db_path = client
    # Just now, so it can't be reported as a missed slot.
    _add_run(
        db_path, started_at=datetime.now(UTC) - timedelta(minutes=1),
        ended_at=datetime.now(UTC), status=ScheduledRunStatus.FAILED,
        detail="claude CLI not working (check login)",
    )
    response = test_client.get("/runs/status-card")
    assert "Scheduled run failed" in response.text
    assert "claude CLI not working" in response.text
    assert "run-bad" in response.text


def test_runs_page_lists_history(client):
    test_client, db_path = client
    _add_run(
        db_path, started_at=datetime.now(UTC) - timedelta(minutes=1),
        status=ScheduledRunStatus.SUCCESS, discovered=12, scored=8, tailored=3,
        summary_text="3 new jobs ready, 0 need you, 0 expired, 0 sources failed.",
    )
    response = test_client.get("/runs")
    assert response.status_code == 200
    assert "Scheduled runs" in response.text
    assert "run-pill-success" in response.text
    assert "3 new jobs ready" in response.text


def test_every_page_loads_the_status_card(client):
    test_client, _ = client
    response = test_client.get("/queue")
    assert 'id="run-status"' in response.text
    assert "/runs/status-card" in response.text
