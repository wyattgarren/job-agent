from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from job_agent.dashboard import routes_network
from job_agent.dashboard.app import create_app
from job_agent.dashboard.deps import session_dependency
from job_agent.db import get_session, init_db
from job_agent.models import ATSType, Connection, Job, JobState, Outreach, OutreachStatus
from job_agent.network import import_connections
from job_agent.outreach import (
    contact_key,
    get_outreach,
    outreach_rows,
    start_tracking,
    stop_tracking,
    update_outreach,
)

HEADER = "First Name,Last Name,URL,Email Address,Company,Position,Connected On\n"
JANE = "Jane,Doe,https://www.linkedin.com/in/janedoe,,Acme,IT Manager,01 Dec 2026\n"
BOB = "Bob,Ray,https://www.linkedin.com/in/bobray,,Acme,Recruiter,02 Dec 2026\n"
JANE_KEY = "https://www.linkedin.com/in/janedoe"
TODAY = date(2026, 12, 26)


def _import(session, tmp_path, rows, owner="Me"):
    path = tmp_path / "c.csv"
    path.write_text(HEADER + rows)
    import_connections(session, path, owner, aliases={})


def _update(session, row, status, follow_up_on=None, note=""):
    return update_outreach(session, row, status, note, follow_up_on, TODAY, 7)


def test_contact_key_ignores_link_noise_and_falls_back_to_name():
    link = Connection(owner="Me", profile_url="https://www.LinkedIn.com/in/JaneDoe/?trk=x")
    assert contact_key(link) == JANE_KEY
    no_link = Connection(owner="Me", first_name="Al", last_name="Fox", company_key="acme")
    assert contact_key(no_link) == "al fox|acme"


def test_tracking_survives_a_reimport_that_reuses_ids(session, tmp_path):
    _import(session, tmp_path, JANE + BOB)
    row = start_tracking(session, JANE_KEY)
    _update(session, row, OutreachStatus.REPLIED, note="call Tuesday")
    # Bob now gets the id Jane had; the note must stay Jane's.
    _import(session, tmp_path, BOB + JANE)
    kept = get_outreach(session, JANE_KEY)
    assert (kept.name, kept.note, kept.status) == ("Jane Doe", "call Tuesday", OutreachStatus.REPLIED)
    # Gone from the export entirely: the row still stands on its own.
    _import(session, tmp_path, BOB)
    assert [r.outreach.name for r in outreach_rows(session, TODAY)] == ["Jane Doe"]


def test_start_tracking_twice_keeps_the_first_row(session, tmp_path):
    _import(session, tmp_path, JANE)
    _import(session, tmp_path, JANE, owner="Dad")
    row = start_tracking(session, JANE_KEY)
    _update(session, row, OutreachStatus.MESSAGED)
    assert start_tracking(session, JANE_KEY).status == OutreachStatus.MESSAGED
    assert len(session.exec(select(Outreach)).all()) == 1
    assert start_tracking(session, "nobody") is None


def test_follow_up_date_rules(session, tmp_path):
    _import(session, tmp_path, JANE)
    row = start_tracking(session, JANE_KEY)
    # Messaged sets a reminder a week out.
    _update(session, row, OutreachStatus.MESSAGED)
    assert row.follow_up_on == date(2027, 1, 2)
    # Clearing it while still Messaged sticks.
    _update(session, row, OutreachStatus.MESSAGED, None)
    assert row.follow_up_on is None
    # A date picked by hand wins, even with a status change.
    _update(session, row, OutreachStatus.REPLIED, date(2027, 2, 1))
    assert row.follow_up_on == date(2027, 2, 1)
    # Moving on without touching the date clears the old reminder.
    _update(session, row, OutreachStatus.REFERRED, date(2027, 2, 1))
    assert row.follow_up_on is None


def test_rows_sort_due_first_then_undated(session):
    for name, on in [("Zed", None), ("Later", date(2027, 1, 5)), ("Due", TODAY), ("Old", date(2026, 12, 1))]:
        session.add(Outreach(contact_key=name, name=name, follow_up_on=on))
    session.commit()
    rows = outreach_rows(session, TODAY)
    assert [(r.outreach.name, r.due) for r in rows] == [
        ("Old", True), ("Due", True), ("Later", False), ("Zed", False),
    ]
    stop_tracking(session, rows[0].outreach)
    assert len(outreach_rows(session, TODAY)) == 3


# --- Dashboard ---------------------------------------------------------------


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    init_db(db_path)

    def override_session():
        with get_session(db_path) as session:
            yield session

    monkeypatch.setattr(routes_network, "load_sources", lambda: {"sources": []})
    app = create_app()
    app.dependency_overrides[session_dependency] = override_session
    with get_session(db_path) as session:
        _import(session, tmp_path, JANE + BOB)
        session.add(
            Job(ats_type=ATSType.LEVER, company="Acme", title="IT Tech", url="https://e.com/1",
                state=JobState.TAILORED, score=70)
        )
        session.commit()
    with TestClient(app, follow_redirects=False) as test_client:
        yield test_client


def test_track_update_remove_from_the_page(client):
    assert "Your outreach" not in client.get("/network").text
    response = client.post("/network/outreach/track", data={"key": JANE_KEY})
    assert (response.status_code, response.headers["location"]) == (303, "/network#outreach")

    data = {"key": JANE_KEY, "status": "MESSAGED", "note": "<b>hi</b>", "follow_up_on": "2020-01-01"}
    assert client.post("/network/outreach/update", data=data).status_code == 303
    text = client.get("/network").text
    assert "Your outreach (1)" in text and "1 to follow up" in text
    assert "&lt;b&gt;hi&lt;/b&gt;" in text
    # Jane shows her status instead of a Track button; Bob can still be tracked.
    assert "Track Jane Doe" not in text and "Track Bob Ray" in text

    assert client.post("/network/outreach/remove", data={"key": JANE_KEY}).status_code == 303
    assert "Your outreach" not in client.get("/network").text


def test_track_from_job_page_returns_there(client):
    assert "Track Jane Doe" in client.get("/jobs/1").text
    response = client.post("/network/outreach/track", data={"key": JANE_KEY, "job_id": 1})
    assert response.headers["location"] == "/jobs/1"
    text = client.get("/jobs/1").text
    assert "Track Jane Doe" not in text and "To contact" in text


def test_bad_requests(client):
    assert client.post("/network/outreach/track", data={"key": "x"}).status_code == 404
    ok = {"key": JANE_KEY, "status": "MESSAGED"}
    assert client.post("/network/outreach/update", data=ok).status_code == 404
    client.post("/network/outreach/track", data={"key": JANE_KEY})
    assert client.post("/network/outreach/update", data={**ok, "follow_up_on": "soon"}).status_code == 422
    assert client.post("/network/outreach/update", data={**ok, "status": "NOPE"}).status_code == 422
