"""The AI track (Dec 2026): title gate, AI-only excludes, Accenture's
multi-city Workday postings, scoring rubric, tailoring emphasis, skill
gaps and the dashboard toggle. Titles are real ones, seen live 2026-12-24."""
from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

import job_agent.discover.pipeline as pipeline_module
import job_agent.discover.workday as workday_module
import job_agent.score as score_module
import job_agent.tailor.pipeline as tailor_pipeline
from job_agent.config import LocationFilterSettings, Settings, load_sources
from job_agent.dashboard import routes_gaps
from job_agent.dashboard.app import create_app
from job_agent.dashboard.deps import session_dependency
from job_agent.db import get_session, init_db
from job_agent.discover.base import RawJob
from job_agent.discover.filters import classify_track, filter_jobs, matches_ai_title
from job_agent.discover.workday import WorkdayFetcher
from job_agent.gaps import build_gap_report
from job_agent.llm.base import LLMResponse
from job_agent.llm.prompts import AI_SCORE_SYSTEM_PROMPT, SCORE_RESPONSE_SCHEMA
from job_agent.models import ATSType, Job, JobState, JobTrack, ScoreDetail
from job_agent.outside import add_outside_application
from job_agent.runner.summary import build_scheduled_run_summary
from job_agent.tailor.tailor import AI_EMPHASIS

SETTINGS = Settings()
CONFIG = load_sources()
IT_KW, SALES_KW, AI_KW = CONFIG["keywords"], CONFIG["sales_keywords"], CONFIG["ai_keywords"]
AMBIGUOUS = SETTINGS.filters.ambiguous_titles
LOCATION = LocationFilterSettings(georgia_cities={"metro": ["Atlanta"]})
ACCENTURE_TITLE = "Entry Level Technology Development Program - Full-Time AI Native Analyst - NAELFY27"


def _raw(title, description="", ats=ATSType.GREENHOUSE):
    return RawJob(
        external_id=title, ats_type=ats, company="Acme", title=title,
        url=f"https://example.com/{title}", location="Atlanta, GA", remote=False,
        description_raw=description,
    )


def _kept_track(title, ai_keywords=AI_KW):
    kept = filter_jobs(
        [_raw(title)],
        keywords=IT_KW,
        location_filter=LOCATION,
        ambiguous_titles=AMBIGUOUS,
        title_exclude=SETTINGS.filters.title_exclude,
        title_exclude_override=SETTINGS.filters.title_exclude_override,
        sales_keywords=SALES_KW,
        sales_title_exclude=SETTINGS.filters.sales_title_exclude,
        ai_keywords=ai_keywords,
        ai_title_exclude=SETTINGS.filters.ai_title_exclude,
    )
    return kept[0].track if kept else None


# --- Title gate --------------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    [
        ACCENTURE_TITLE,
        "Associate AI Engineer",
        "People AI Operations Specialist",
        "AI Quality and Evals Analyst",
        "Campus AI & Automation Associate - ATL",
        "Forward Deployed Engineer, New Grad 2027",
        "AI Automation Specialist",
        "RPA Analyst",
        "Junior AI Developer",
        "Automation Specialist",
        "AI Automation Associate",
        "RPA Specialist I",
        "Automation Analyst",
        "AI Native Analyst",
        "RPA Analyst I",
        "Business Process Automation Associate",
        "Intelligent Automation Analyst",
    ],
)
def test_entry_level_ai_titles_are_kept_on_the_ai_track(title):
    assert _kept_track(title) == JobTrack.AI


@pytest.mark.parametrize(
    "title",
    [
        # No entry-level word: mid-level at these companies.
        "AI Platform Engineering Consultant",
        "Palantir Forward Deployed Engineer",
        "AI Native Software Engineer - Americas Market",
        # Seniority, still dropped by title_exclude.
        "Senior AI Automation Specialist",
        "Sr. Automation Analyst",
        "Lead RPA Analyst",
        "Automation Analyst Manager",
        "AI Automation Engineer III",
        "AI Architect - FDE Associate Director",
        "Salesforce Data Cloud & AI Associate Architect",
        "RPA Developer",
        # ai_title_exclude.
        "Marketing Automation Specialist",
        "Test Automation Analyst",
        "Associate Professor of Artificial Intelligence",
        "Graduate Research Assistant, Machine Learning",
        "AI Governance Experienced Associate",
        # "AI" and "RPA" only as whole words.
        "Email Campaign Associate",
        "Airport Operations Associate",
    ],
)
def test_other_ai_titles_are_dropped(title):
    assert _kept_track(title) is None


@pytest.mark.parametrize(
    "title",
    [
        "Automation Engineer I",
        "Controls Automation Engineer I",
        "Process Automation Engineer I",
        "PLC Automation Associate",
        "Industrial Automation Technician Apprentice",
        "Manufacturing Automation Analyst",
        "Laboratory Automation Associate",
        "Clinical Automation Analyst",
        "Graduate Teaching Assistant - Artificial Intelligence",
        "Student Assistant, AI Analyst",
    ],
)
def test_industrial_and_academic_titles_are_dropped(title):
    # Hospital, school and government boards list ai_keywords too.
    assert _kept_track(title) is None


def test_source_without_ai_keywords_never_yields_ai():
    assert not matches_ai_title(ACCENTURE_TITLE, [])
    assert _kept_track("Associate AI Engineer", ai_keywords=[]) is None


def test_it_and_sales_titles_keep_their_track():
    assert _kept_track("IT Support Specialist, AI Tools") == JobTrack.IT
    assert _kept_track("Help Desk Analyst - Automation") == JobTrack.IT
    assert _kept_track("Sales Development Associate, AI") == JobTrack.SALES


def test_ai_only_board_drops_everything_else():
    # An empty IT keyword list must not mean "keep all".
    job = _raw("Marketing Analyst", description="Help desk and AI automation experience.")
    assert classify_track(job, [], AMBIGUOUS, [], AI_KW) is None


def test_usajobs_is_never_ai():
    assert classify_track(_raw("AI Specialist", ats=ATSType.USAJOBS), IT_KW, AMBIGUOUS, [], AI_KW) is None


def test_sources_yaml_ai_boards():
    by_name = {s["name"]: s for s in CONFIG["sources"]}
    for name in ("Accenture", "Finastra", "Deepgram"):
        assert by_name[name]["ai_keywords"]
        assert not by_name[name].get("keywords")
    # Finastra also lists sales_keywords, for its Atlanta SDR roles.
    assert not by_name["Accenture"].get("sales_keywords")
    assert not by_name["Deepgram"].get("sales_keywords")
    assert len(by_name["Accenture"]["applied_facets"]["locations"]) == 5
    missing = [s["name"] for s in CONFIG["sources"] if not s.get("ai_keywords")]
    # The controls and networks trial boards are searched for that trial only.
    assert missing == ["Johnson Controls", "Trane Technologies", "Carrier (Automated Logic)", "Convergint", "McKenney's", "USAJobs"]


# --- Accenture-style Workday postings ----------------------------------------


class _Board(httpx.BaseTransport):
    """One-page Workday board. Accenture's list has no locationsText."""

    def __init__(self, postings: dict[str, dict], locations_text=None):
        self.postings = postings
        self.locations_text = locations_text
        self.detail_paths: list[str] = []

    def handle_request(self, request):
        if request.method == "POST":
            page = [
                {"title": i["title"], "externalPath": path}
                | ({"locationsText": self.locations_text} if self.locations_text else {})
                for path, i in self.postings.items()
            ]
            return httpx.Response(200, json={"total": len(page), "jobPostings": page})
        path = "/job/" + request.url.path.split("/job/")[1]
        self.detail_paths.append(path)
        return httpx.Response(200, json={"jobPostingInfo": self.postings[path]})


def _fetch(board, monkeypatch, **cfg):
    monkeypatch.setattr(workday_module.time, "sleep", lambda s: None)
    fetcher = WorkdayFetcher(client=httpx.Client(transport=board), location_filter=LOCATION)
    return fetcher.fetch_jobs(
        {
            "name": "Accenture",
            "board_token": "https://accenture.wd103.myworkdayjobs.com/AccentureCareers",
            "ai_keywords": AI_KW,
            **cfg,
        }
    )


def test_job_with_atlanta_as_an_additional_location_is_kept(monkeypatch):
    board = _Board({
        "/job/IL---Chicago/AI_R1": {
            "title": ACCENTURE_TITLE,
            "location": "IL - Chicago",
            "additionalLocations": ["Dallas, 5205 N OConnor, Corp", "Atlanta, 75 Fifth, Corp"],
        },
        "/job/Atlanta/Consultant_R2": {"title": "AI Value Engineering Consultant", "location": "GA - Atlanta"},
    })
    [job] = _fetch(board, monkeypatch)
    assert job.title == ACCENTURE_TITLE
    assert job.location == "Atlanta, 75 Fifth, Corp (+2 more locations)"
    assert job.location_verified
    # Only the matching title costs a detail request.
    assert board.detail_paths == ["/job/IL---Chicago/AI_R1"]


def test_multi_location_job_with_no_georgia_site_is_dropped(monkeypatch):
    board = _Board(
        {"/job/x_R3": {"title": "Associate AI Engineer", "location": "Dallas, TX",
                       "additionalLocations": ["Chicago, IL"]}},
        locations_text="2 Locations",
    )
    assert _fetch(board, monkeypatch) == []


def test_posting_with_no_location_anywhere_is_kept_unverified(monkeypatch):
    [job] = _fetch(_Board({"/job/x_R4": {"title": "Associate AI Engineer"}}), monkeypatch)
    assert not job.location_verified


def test_discovery_skips_an_ai_job_already_applied_to_by_hand(session, monkeypatch):
    monkeypatch.setattr(workday_module.time, "sleep", lambda s: None)
    board = _Board({
        "/job/IL---Chicago/AI_R1": {
            "title": ACCENTURE_TITLE, "location": "IL - Chicago", "additionalLocations": ["Atlanta, 75 Fifth, Corp"],
        },
        "/job/Atlanta/AI_R2": {"title": "Associate AI Engineer", "location": "GA - Atlanta"},
    })
    source = {
        "name": "Accenture", "ats": "workday", "ai_keywords": AI_KW,
        "board_token": "https://accenture.wd103.myworkdayjobs.com/AccentureCareers",
    }
    monkeypatch.setattr(pipeline_module, "load_sources", lambda: {"sources": [source]})
    monkeypatch.setattr(
        pipeline_module, "FETCHERS",
        {ATSType.WORKDAY: lambda: WorkdayFetcher(
            client=httpx.Client(transport=board), location_filter=LOCATION)},
    )
    pipeline_module.reset_backoff()
    add_outside_application(session, "Accenture", ACCENTURE_TITLE, date.today(), track=JobTrack.AI)

    found = pipeline_module.run_discovery(session, Settings(rate_limit_seconds=0))

    assert [(j.title, j.track) for j in found] == [("Associate AI Engineer", JobTrack.AI)]


# --- Scoring and tailoring ---------------------------------------------------


def _db_job(session, track=JobTrack.AI, title="Associate AI Engineer", **fields):
    job = Job(ats_type=ATSType.WORKDAY, company="Acme", title=title, url=f"https://example.com/{title}",
              description_raw="Build LLM apps.", track=track, **fields)
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def test_ai_job_uses_the_ai_rubric_in_one_call(session, monkeypatch):
    calls = []

    class LLM:
        def complete(self, prompt, *, system=None, response_schema=None, timeout_s=120):
            calls.append((prompt, system, response_schema))
            parsed = {
                "score": 75, "reason": "Python projects fit", "requires_clearance": False,
                "required_min_years_experience": None, "required_certifications": [],
                "missing_required_skills": ["LangChain"], "gap_note": "", "is_internship": False,
                "requires_current_enrollment": False,
            }
            return LLMResponse(text="", parsed=parsed, raw={}, model="test", cost_info=None)

    monkeypatch.setattr(score_module, "get_llm_client", lambda s: LLM())
    job = _db_job(session)

    score_module.score_job(session, Settings(), job, "resume", {})

    [(prompt, system, schema)] = calls
    assert prompt.startswith("This is an AI/AUTOMATION role.")
    assert "JOB: Associate AI Engineer at Acme" in prompt
    assert system is AI_SCORE_SYSTEM_PROMPT and schema is SCORE_RESPONSE_SCHEMA
    assert job.state == JobState.SCORED


def test_tailoring_passes_the_ai_emphasis(session, monkeypatch):
    seen = {}

    def fake_tailor(*args, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(content=None, report=None, attempts=1)

    monkeypatch.setattr(tailor_pipeline, "tailor_with_retry", fake_tailor)
    monkeypatch.setattr(tailor_pipeline, "expire_if_dead", lambda *a, **k: False)
    monkeypatch.setattr(tailor_pipeline, "get_llm_client", lambda s: object())

    tailor_pipeline.tailor_job(session, Settings(), _db_job(session), master_resume={})

    assert seen["emphasis"] == AI_EMPHASIS
    assert "Do NOT imply paid software engineering" in AI_EMPHASIS


# --- Skill gaps, summary, dashboard ------------------------------------------


def _rejected(session, track, skill):
    job = _db_job(session, track, title=skill, state=JobState.REJECTED,
                  score_reason="Rejected: score 20 below stretch threshold 40")
    session.add(ScoreDetail(job_id=job.id, details_json=json.dumps({"missing_required_skills": [skill]})))
    session.commit()


def test_gaps_cover_it_and_ai_and_narrow_to_one_track(session):
    _rejected(session, JobTrack.IT, "Active Directory")
    _rejected(session, JobTrack.AI, "Python")
    _rejected(session, JobTrack.SALES, "Salesforce")

    assert {r.name for r in build_gap_report(session, {}).rows} == {"Active Directory", "Python"}
    assert [r.name for r in build_gap_report(session, {}, track=JobTrack.AI).rows] == ["Python"]


def test_scheduled_summary_notes_ai_and_sales_jobs(session):
    for track in JobTrack:
        _db_job(session, track, title=track.value, state=JobState.TAILORED)
    assert build_scheduled_run_summary(session).startswith("4 new jobs ready (1 AI, 1 sales, 1 controls/networks),")


def test_dashboard_ai_toggle(tmp_path, monkeypatch):
    db_path = tmp_path / "dash.db"
    init_db(db_path)

    def override_session():
        with get_session(db_path) as session:
            yield session

    monkeypatch.setattr(routes_gaps, "load_master_resume", lambda: {})
    app = create_app()
    app.dependency_overrides[session_dependency] = override_session
    with get_session(db_path) as session:
        ai_id = _db_job(session, state=JobState.TAILORED, score=80).id
        _db_job(session, JobTrack.IT, title="Help Desk Tech", state=JobState.TAILORED, score=70)

    with TestClient(app) as client:
        html = client.get("/queue").text
        assert "Associate AI Engineer" in html and "Help Desk Tech" in html
        assert 'badge-ai">AI</span>' in html
        assert 'badge-ai">AI & AUTOMATION</span>' in client.get(f"/jobs/{ai_id}").text.replace("&amp;", "&")

        assert client.get("/track/ai", follow_redirects=False).status_code == 303
        client.cookies.set("track", "ai")
        assert '<option value="AI" selected>' in client.get("/applications").text
        html = client.get("/queue").text
        assert "Associate AI Engineer" in html and "Help Desk Tech" not in html
        assert "What AI and automation jobs rejected" in client.get("/gaps").text
