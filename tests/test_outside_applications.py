"""Applications made without job-agent, added by hand (outside.py)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from job_agent.config import Settings
from job_agent.dashboard.app import create_app
from job_agent.dashboard.deps import session_dependency, settings_dependency
from job_agent.db import get_session, init_db
from job_agent.models import (
    Application,
    ApplicationEvent,
    ATSType,
    Job,
    JobState,
    JobTrack,
    StateTransition,
)
from job_agent.outside import applied_datetime, clean_url


@pytest.fixture
def client(tmp_path):
    db_path = tmp_path / "test.db"
    init_db(db_path)
    settings = Settings()
    settings.paths.database = str(db_path)

    def override_session():
        with get_session(db_path) as session:
            yield session

    app = create_app()
    app.dependency_overrides[session_dependency] = override_session
    app.dependency_overrides[settings_dependency] = lambda: settings
    with TestClient(app) as test_client:
        yield test_client, db_path


def _add(test_client, **fields):
    data = {"company": "Acme", "title": "Help Desk", "applied_on": date.today().isoformat(), **fields}
    return test_client.post("/applications/add", data=data, follow_redirects=False)


def _jobs(db_path) -> list[Job]:
    with get_session(db_path) as session:
        return list(session.exec(select(Job).order_by(Job.id)).all())


def _seed_found_job(db_path, state=JobState.TAILORED, url="https://boards.example.com/acme/1") -> int:
    with get_session(db_path) as session:
        job = Job(
            ats_type=ATSType.GREENHOUSE, company="Acme, Inc.", title="Help  desk", url=url,
            state=state, score=80,
        )
        session.add(job)
        session.commit()
        session.add(Application(job_id=job.id, resume_pdf_path="r.pdf"))
        session.commit()
        return job.id


def test_added_application_is_listed_and_counted(client):
    test_client, db_path = client
    response = _add(test_client, url="acme.com/jobs/1?utm_source=x&id=7", location="Macon, GA")
    assert response.status_code == 303

    [job] = _jobs(db_path)
    assert response.headers["location"] == f"/applications?added={job.id}"
    assert job.state == JobState.APPLIED and job.ats_type == ATSType.OUTSIDE
    assert job.url == "https://acme.com/jobs/1?id=7"

    text = test_client.get(response.headers["location"]).text
    assert "<strong>1</strong> total applied (1 added by hand)" in text
    assert "Applied: 1" in text
    assert "Added <a" in text and "Macon, GA" in text
    assert 'href="https://acme.com/jobs/1?id=7"' in text


def test_no_link_shows_no_posting_link_and_page_escapes_input(client):
    test_client, db_path = client
    _add(test_client, title="<script>x</script>")
    [job] = _jobs(db_path)
    for path in ("/applications", f"/jobs/{job.id}"):
        text = test_client.get(path).text
        assert "outside:" not in text and "None/100" not in text
        assert "<script>x" not in text


def test_past_date_is_kept_and_gets_follow_up_badge(client):
    test_client, db_path = client
    applied_on = date.today() - timedelta(days=30)
    _add(test_client, applied_on=applied_on.isoformat())
    text = test_client.get("/applications").text
    assert applied_on.strftime("%b %d, %Y") in text
    assert "1 to follow up" in text

    [job] = _jobs(db_path)
    test_client.post(f"/jobs/{job.id}/outcome", data={"kind": "INTERVIEW"})
    assert "Interview</span>" in test_client.get("/applications").text


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"company": "  "}, "both needed"),
        ({"applied_on": ""}, "Pick the date"),
        ({"applied_on": (date.today() + timedelta(days=2)).isoformat()}, "in the future"),
        ({"url": "javascript:alert(1)"}, "look like a web address"),
    ],
)
def test_bad_input_is_explained_and_keeps_what_was_typed(client, fields, message):
    test_client, db_path = client
    response = _add(test_client, title="Typed Title", **fields)
    assert response.status_code == 422
    assert message in response.text and 'value="Typed Title"' in response.text
    assert _jobs(db_path) == []


def test_link_of_a_found_job_marks_that_job_applied(client):
    test_client, db_path = client
    job_id = _seed_found_job(db_path)
    applied_on = date.today() - timedelta(days=5)
    response = _add(
        test_client, company="Other Name", url="https://boards.example.com/acme/1/",
        applied_on=applied_on.isoformat(),
    )
    assert response.headers["location"] == f"/applications?added={job_id}"
    [job] = _jobs(db_path)
    assert job.state == JobState.APPLIED and job.ats_type == ATSType.GREENHOUSE
    with get_session(db_path) as session:
        assert session.exec(select(Application)).one().submitted_at.date() == applied_on
        assert session.exec(select(StateTransition)).one().timestamp.date() == applied_on

    # Adding it again doesn't count it twice.
    again = _add(test_client, url="https://boards.example.com/acme/1")
    assert again.status_code == 409 and "Already on your list" in again.text
    assert len(_jobs(db_path)) == 1


def test_same_company_and_title_asks_first(client):
    test_client, db_path = client
    job_id = _seed_found_job(db_path)
    response = _add(test_client)
    assert response.status_code == 409 and "Is it one of these?" in response.text
    assert _jobs(db_path)[0].state == JobState.TAILORED

    assert _add(test_client, same_as=str(job_id)).status_code == 303
    assert [j.state for j in _jobs(db_path)] == [JobState.APPLIED]

    # A second opening with the same title is allowed once confirmed.
    assert _add(test_client).status_code == 409
    assert _add(test_client, same_as="new").status_code == 303
    assert len(_jobs(db_path)) == 2


def test_same_as_ignores_a_job_that_does_not_match(client):
    test_client, db_path = client
    job_id = _seed_found_job(db_path)
    _add(test_client, company="Different Co", same_as=str(job_id))
    found, added = _jobs(db_path)
    assert found.state == JobState.TAILORED
    assert added.company == "Different Co"


def test_sales_application_shows_under_sales_only(client):
    test_client, db_path = client
    _add(test_client, track="SALES")
    assert _jobs(db_path)[0].track == JobTrack.SALES
    test_client.cookies.set("track", "it")
    assert "<strong>0</strong> total applied" in test_client.get("/applications").text


def test_remove_deletes_hand_added_only(client):
    test_client, db_path = client
    found_id = _seed_found_job(db_path, state=JobState.APPLIED)
    _add(test_client, company="Typo Co")
    added = _jobs(db_path)[-1]
    test_client.post(f"/jobs/{added.id}/outcome", data={"kind": "OFFER"})
    assert "Remove from list" in test_client.get(f"/jobs/{added.id}").text
    assert "Remove from list" not in test_client.get(f"/jobs/{found_id}").text

    assert test_client.post(f"/jobs/{found_id}/remove").status_code == 409
    assert test_client.post("/jobs/9999/remove").status_code == 404
    assert test_client.post(f"/jobs/{added.id}/remove", follow_redirects=False).status_code == 303
    assert [j.id for j in _jobs(db_path)] == [found_id]
    with get_session(db_path) as session:
        assert session.exec(select(ApplicationEvent)).all() == []


def test_clean_url_and_applied_datetime():
    assert clean_url(" https://X.com/a?gh_jid=1#top ") == "https://x.com/a?gh_jid=1#top"
    with pytest.raises(ValueError):
        clean_url("not a link")
    now = datetime(2026, 12, 24, 9, tzinfo=UTC)
    assert applied_datetime(date(2026, 12, 24), now) == now
    assert applied_datetime(date(2026, 12, 20), now) == datetime(2026, 12, 20, 12, tzinfo=UTC)
