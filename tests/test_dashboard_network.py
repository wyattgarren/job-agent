from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from job_agent.dashboard import routes_network
from job_agent.dashboard.app import create_app
from job_agent.dashboard.deps import session_dependency
from job_agent.db import get_session, init_db
from job_agent.models import ATSType, Job, JobState
from job_agent.network import import_connections

CSV = (
    "First Name,Last Name,URL,Email Address,Company,Position,Connected On\n"
    "Jane,Doe,https://www.linkedin.com/in/janedoe,jane@example.com,Global Payments Inc.,IT Manager,01 Dec 2026\n"
    "Ana,Lee,javascript:alert(1),,Acme Widgets LLC,Account Executive,03 Dec 2026\n"
)


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    init_db(db_path)

    def override_session():
        with get_session(db_path) as session:
            yield session

    monkeypatch.setattr(
        routes_network,
        "load_sources",
        lambda: {"sources": [{"name": "Global Payments", "ats": "workday"}]},
    )
    app = create_app()
    app.dependency_overrides[session_dependency] = override_session
    with TestClient(app) as test_client:
        yield test_client, db_path


def _seed(db_path, tmp_path, owner="Dad"):
    csv_path = tmp_path / "Connections.csv"
    csv_path.write_text(CSV)
    with get_session(db_path) as session:
        import_connections(session, csv_path, owner)
        for n, (company, title, score) in enumerate(
            [("Global Payments", "IT Support Analyst", 60), ("Other Co", "Help Desk Tech", 90)]
        ):
            session.add(
                Job(
                    ats_type=ATSType.WORKDAY,
                    company=company,
                    title=title,
                    url=f"https://example.com/{n}",
                    state=JobState.TAILORED,
                    score=score,
                )
            )
        session.commit()


def test_network_page_explains_export_when_empty(client):
    test_client, _ = client
    response = test_client.get("/network")
    assert response.status_code == 200
    assert "Get a copy of your data" in response.text


def test_queue_badges_network_jobs_without_reordering(client, tmp_path):
    test_client, db_path = client
    _seed(db_path, tmp_path)
    text = test_client.get("/queue").text
    assert "KNOW 1 HERE" in text
    assert "via Dad" in text
    # Score order is unchanged: the 90 (no connection) still comes first.
    assert text.index("Help Desk Tech") < text.index("IT Support Analyst")


def test_queue_network_filter_hides_other_jobs(client, tmp_path):
    test_client, db_path = client
    _seed(db_path, tmp_path)
    for url in ("/queue?network=1", "/queue/partial?network=1"):
        text = test_client.get(url).text
        assert "IT Support Analyst" in text
        assert "Help Desk Tech" not in text


def test_job_page_lists_who_you_know(client, tmp_path):
    test_client, db_path = client
    _seed(db_path, tmp_path)
    text = test_client.get("/jobs/1").text
    assert "You know someone here (1)" in text
    assert "Jane Doe" in text and "IT Manager" in text and "via Dad" in text
    assert "jane@example.com" not in text


def test_network_page_lists_open_jobs_and_source_ideas(client, tmp_path):
    test_client, db_path = client
    _seed(db_path, tmp_path)
    text = test_client.get("/network").text
    assert "Companies with open jobs (1)" in text
    assert "Not a job source yet (1)" in text
    assert "Acme Widgets LLC" in text


def test_profile_links_only_for_https(client, tmp_path):
    test_client, db_path = client
    csv_path = tmp_path / "Connections.csv"
    csv_path.write_text(CSV)
    with get_session(db_path) as session:
        import_connections(session, csv_path, "Me")
        session.add(
            Job(
                ats_type=ATSType.LEVER,
                company="Acme Widgets",
                title="SDR",
                url="https://example.com/a",
                state=JobState.TAILORED,
                score=50,
            )
        )
        session.commit()
    text = test_client.get("/jobs/1").text
    assert "Ana Lee" in text
    assert "javascript:alert" not in text


def _add_job(db_path, company, title, state):
    with get_session(db_path) as session:
        job = Job(
            ats_type=ATSType.LEVER,
            company=company,
            title=title,
            url=f"https://example.com/{company}/{title}",
            state=state,
            score=70,
        )
        session.add(job)
        session.commit()
        return job.id


def test_network_page_people_and_kind_filter(client, tmp_path):
    test_client, db_path = client
    _seed(db_path, tmp_path)
    text = test_client.get("/network").text
    assert "People to talk to (2)" in text
    people = text[text.index('id="people"') : text.index("Companies with open jobs")]
    # Jane's company has an open job, so she comes before Ana.
    assert people.index("Jane Doe") < people.index("Ana Lee")

    text = test_client.get("/network?show=sales").text
    people = text[text.index('id="people"') : text.index("Companies with open jobs")]
    assert "Ana Lee" in people and "Jane Doe" not in people
    # An unknown filter shows everyone.
    assert "Jane Doe" in test_client.get("/network?show=nope").text


def test_network_page_lists_applied_companies_with_find_link(client, tmp_path):
    test_client, db_path = client
    _seed(db_path, tmp_path)
    _add_job(db_path, "Global Payments", "Desk Analyst", JobState.APPLIED)
    _add_job(db_path, "Stranger Co", "Field Tech", JobState.APPLIED)
    text = test_client.get("/network").text
    assert "Companies you applied to (2)" in text
    assert "You applied here" in text
    assert text.count("https://www.linkedin.com/search/results/people/") == 1
    assert "keywords=Stranger+Co" in text


def test_job_page_find_link_only_without_connections(client, tmp_path):
    test_client, db_path = client
    _seed(db_path, tmp_path)
    known, unknown = test_client.get("/jobs/1").text, test_client.get("/jobs/2").text
    assert "Find someone on LinkedIn" not in known
    assert "Find someone on LinkedIn" in unknown and "keywords=Other+Co" in unknown
    rejected = _add_job(db_path, "Gone Co", "Tech", JobState.REJECTED)
    assert "Find someone on LinkedIn" not in test_client.get(f"/jobs/{rejected}").text
