"""The controls and networks trial (Dec 2026): title gate, boards, honesty note, its
own skill-gap view and the dashboard count. Titles marked "live" were read
from the real boards on 2026-12-27 and 28."""
from __future__ import annotations

import json
from datetime import date

import httpx
import pytest
from fastapi.testclient import TestClient

import job_agent.discover.workday as workday_module
import job_agent.score as score_module
from job_agent.config import LocationFilterSettings, Settings, load_sources
from job_agent.dashboard import routes_gaps
from job_agent.dashboard.app import create_app
from job_agent.dashboard.deps import session_dependency
from job_agent.db import get_session, init_db
from job_agent.discover.base import RawJob
from job_agent.discover.filters import filter_jobs
from job_agent.discover.near_miss import find_miss
from job_agent.discover.workday import WorkdayFetcher, _resolve_any_location
from job_agent.gaps import build_gap_report
from job_agent.llm.base import LLMResponse
from job_agent.llm.prompts import (
    FIELD_SCORE_SYSTEM_PROMPT,
    OT_SCORE_SYSTEM_PROMPT,
    SCORE_RESPONSE_SCHEMA,
    SCORE_SYSTEM_PROMPT,
    build_field_score_prompt,
    build_ot_score_prompt,
    is_field_network_title,
)
from job_agent.models import ATSType, FitTier, Job, JobState, JobTrack, ScoreDetail
from job_agent.outside import add_outside_application
from job_agent.runner.summary import build_scheduled_run_summary
from job_agent.tailor.tailor import OT_EMPHASIS, track_emphasis

SETTINGS = Settings()
CONFIG = load_sources()
BY_NAME = {s["name"]: s for s in CONFIG["sources"]}
OT_KW = CONFIG["ot_keywords"]
NEW_BOARDS = ("Johnson Controls", "Trane Technologies", "Carrier (Automated Logic)", "Convergint")
LOCATION = LocationFilterSettings(
    accept_remote_us=False, georgia_cities={"metro": ["Atlanta", "Roswell", "Kennesaw"]}
)


def _raw(title, description=""):
    return RawJob(
        external_id=title, ats_type=ATSType.WORKDAY, company="Acme", title=title,
        url=f"https://example.com/{title}", location="Atlanta, GA", remote=False,
        description_raw=description,
    )


def _track(title, description="", ot_keywords=OT_KW, all_tracks=True):
    filters = SETTINGS.filters
    kept = filter_jobs(
        [_raw(title, description)],
        keywords=CONFIG["keywords"] if all_tracks else [],
        location_filter=LOCATION,
        ambiguous_titles=filters.ambiguous_titles,
        title_exclude=filters.title_exclude,
        title_exclude_override=filters.title_exclude_override,
        sales_keywords=CONFIG["sales_keywords"] if all_tracks else [],
        sales_title_exclude=filters.sales_title_exclude,
        ai_keywords=CONFIG["ai_keywords"] if all_tracks else [],
        ai_title_exclude=filters.ai_title_exclude,
        ot_keywords=ot_keywords,
        ot_title_exclude=filters.ot_title_exclude,
    )
    return kept[0].track if kept else None


@pytest.mark.parametrize("all_tracks", [True, False])
@pytest.mark.parametrize(
    "title",
    [
        "Controls Systems Technician",  # live, Johnson Controls
        "Controls Install Technician",  # live, Trane
        "Controls Configuration Technician II",  # live, McKenney's
        "Controls Technician Apprentice - Atlanta, GA",
        "HVAC Controls Technician I",
        "Building Automation Specialist",  # contains the AI phrase "Automation Specialist"
        "SCADA Analyst",
        "Operational Technology Cyber Security Analyst",
        "OT Security Analyst",
    ],
)
def test_controls_and_ot_titles_are_kept(title, all_tracks):
    assert _track(title, all_tracks=all_tracks) == JobTrack.OT


@pytest.mark.parametrize(
    "title",
    [
        # Live titles on the trial's boards.
        "GBA - Building Automation Spec 3",
        "Automation Technology Instructor",
        "Loss Control Specialist",
        "Quality Control Specialist - Offense",
        "Senior Controls Engineer",
        "Lead PLC/SCADA Controls Engineer",
        "HVAC Truck Based Controls Service Technician",
        "HVAC Controls Pre-Sales Engineer",
        # Accounting and occupational therapy.
        "Internal Controls Analyst",
        "Assistant Controller",
        "OT Assistant",
        "Occupational Therapist (OT)",
        "OT Support Aide, Occupational Therapy",
        "OT Analyst - Rehab Services",
        "Senior OT Security Analyst",
    ],
)
def test_other_titles_are_dropped(title):
    assert _track(title, description="SCADA and building automation.") is None


FIELD_TITLES = [
    "Data Center Critical Operations Technicians - TX, GA, OH, IA, VA",  # live, QTS
    "Data Center Operations Technician II",
    "Security Project Specialist 1",  # live, Convergint
    "Broadband Fiber Documentation Technician",
    "Splicing Technician 1",
    "Low-Voltage Technician",
    "Structured Cabling Technician",
    "Telecommunications Technician I",
    # A 3 or 4 that isn't a job level.
    "Data Center Technician, Shift 3",
    "Data Center Technician - 3 openings",
    "Critical Operations Technician (4x10)",
    "Critical Operations Technician 4 days on, 3 off",
]


@pytest.mark.parametrize("title", FIELD_TITLES)
def test_hands_on_network_titles_join_the_trial(title):
    assert _track(title) == JobTrack.OT
    assert is_field_network_title(title)


@pytest.mark.parametrize(
    "title",
    [
        # Live titles at QTS, Convergint and Zayo.
        "Security Project Specialist 3 (Data Centers) - Dallas, TX",
        "Lead Fiber Technician - Atlanta, GA",
        "Supervisor, Critical Operations",
        "Fire Alarm Project Technician 2",
        "Electrical Installer 3",
        "Data Center Technician 3, Shift 1",
        "Fiber Technician (Level 4)",
        "Cable Technician - 3",
        "Network Engineer III",
        "Senior Network Operations Center Analyst",
        "Card Network Compliance Analyst",  # Global Payments
    ],
)
def test_senior_and_unrelated_network_titles_are_dropped(title):
    assert _track(title) is None


@pytest.mark.parametrize(
    "title",
    [
        "NOC Analyst I", "Network Operations Center Technician", "Junior Network Engineer",
        "IT Network Analyst",
        "Enterprise IT Support Engineer I",  # live, QTS
    ],
)
def test_junior_network_titles_are_it_jobs(title):
    assert _track(title) == JobTrack.IT


@pytest.mark.parametrize(
    "title",
    [
        # Health insurance contracting, not computer networks.
        "Provider Network Analyst", "Provider Network Analyst II", "Network Analyst - Managed Care",
        # Call centers everywhere but QTS.
        "Technical Customer Service Representative", "Bilingual Technical Customer Service Representative",
    ],
)
def test_network_keywords_do_not_loosen_the_it_boards(title):
    assert _track(title) is None


def test_qts_adds_its_own_title_to_the_shared_it_keywords():
    phrase = "Technical Customer Service Representative"
    assert BY_NAME["QTS Data Centers"]["keywords"] == [*CONFIG["keywords"], phrase]
    others = [s for name, s in BY_NAME.items() if name != "QTS Data Centers"]
    assert not any(phrase in s.get("keywords", []) for s in others)


def test_every_added_network_phrase_gets_the_field_rubric():
    added = OT_KW[OT_KW.index("Fiber Technician"):]
    assert all(is_field_network_title(phrase) for phrase in added)
    assert not any(is_field_network_title(phrase) for phrase in OT_KW[:OT_KW.index("Fiber Technician")])


def test_qts_locations():
    rejects = BY_NAME["QTS Data Centers"]["location_rejects"]

    def keep(primary, additional=()):
        return _resolve_any_location(primary, list(additional), LOCATION, {}, rejects)[:2]

    assert keep("US GA Atlanta Suwanee 1 DC1") == (True, True)
    # Live: the Critical Operations job is listed under Texas first.
    assert keep("US TX Turkey 1 DC1", ["US VA Ashburn 1 DC1", "Atlanta, GA"]) == (True, True)
    for elsewhere in ("US TX Dallas 1 DC1", "US VA Richmond 1 DC1", "EUR NL Eemshaven 1 DC1", "Groningen, NL", "US GA Remote"):
        assert keep(elsewhere) == (False, False)


def test_other_tracks_keep_their_titles():
    assert _track("Desktop Support Technician") == JobTrack.IT
    assert _track("AI Automation Specialist") == JobTrack.AI
    assert _track("Inside Sales Representative, Controls") == JobTrack.SALES


def test_board_without_ot_keywords_never_yields_ot():
    assert _track("Controls Install Technician", ot_keywords=[]) is None


def test_sources_yaml_trial_boards():
    listed = {name for name, s in BY_NAME.items() if s.get("ot_keywords")}
    assert listed == {
        *NEW_BOARDS, "State of Georgia (Team Georgia Careers)",
        "QTS Data Centers", "Georgia Institute of Technology", "Kennesaw State University", "McKenney's",
    }
    for name in NEW_BOARDS:
        assert not any(BY_NAME[name].get(k) for k in ("keywords", "sales_keywords", "ai_keywords"))
        assert BY_NAME[name]["applied_facets"]


def test_excluded_ot_title_is_not_a_near_miss():
    source = {"ot_keywords": OT_KW}
    assert find_miss(_raw("Building Automation Spec 3"), source, SETTINGS) is None


def test_shift_number_does_not_hide_a_near_miss():
    def miss(title):
        job = _raw(title)
        job.location = "Savannah, GA"  # in Georgia, but not on the list
        return find_miss(job, {"ot_keywords": OT_KW}, SETTINGS)

    assert miss("Data Center Technician, Shift 3") is not None
    assert miss("Data Center Technician 3") is None


def test_workday_board_fetches_only_matching_titles(monkeypatch):
    monkeypatch.setattr(workday_module.time, "sleep", lambda s: None)
    roswell = "Roswell-Georgia-United States of America"
    titles = {
        "/job/a_1": ("Controls Systems Technician", roswell),
        "/job/b_2": ("Fire Sprinkler Inspector", roswell),
        "/job/c_3": ("Controls Technician", "Doraville-Georgia-United States of America"),
    }
    seen = []

    def handler(request):
        if request.method == "POST":
            seen.append(json.loads(request.content)["appliedFacets"])
            page = [{"title": t, "externalPath": p, "locationsText": loc} for p, (t, loc) in titles.items()]
            return httpx.Response(200, json={"total": len(page), "jobPostings": page})
        path = "/job/" + request.url.path.split("/job/")[1]
        seen.append(path)
        return httpx.Response(200, json={"jobPostingInfo": {"title": titles[path][0], "location": titles[path][1]}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    source = BY_NAME["Johnson Controls"]
    jobs = WorkdayFetcher(client=client, location_filter=LOCATION).fetch_jobs(source)

    assert [j.title for j in jobs] == ["Controls Systems Technician", "Controls Technician"]
    assert all(j.location_verified for j in jobs)
    assert seen == [source["applied_facets"], "/job/a_1", "/job/c_3"]


def test_tailoring_says_not_to_imply_controls_experience():
    assert track_emphasis(JobTrack.OT, {}) == OT_EMPHASIS
    assert "Do NOT imply hands-on experience with electrical work" in OT_EMPHASIS


def _db_job(session, track, title, **fields):
    job = Job(ats_type=ATSType.WORKDAY, company="Acme", title=title,
              url=f"https://example.com/{title}", track=track, **fields)
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def _score(session, monkeypatch, track, score, title="Controls Technician"):
    """Score one job with a fake model; returns the job and what it was sent."""
    calls = []

    class LLM:
        def complete(self, prompt, *, system=None, response_schema=None, timeout_s=120):
            calls.append((prompt, system, response_schema))
            parsed = {
                "score": score, "reason": "Accepts computer science or equivalent",
                "requires_clearance": False, "required_min_years_experience": 1,
                "required_certifications": [], "missing_required_skills": ["Wiring diagrams"],
                "gap_note": "No wiring or electronics experience.", "is_internship": False,
                "requires_current_enrollment": False,
            }
            return LLMResponse(text="", parsed=parsed, raw={}, model="test", cost_info=None)

    monkeypatch.setattr(score_module, "get_llm_client", lambda s: LLM())
    job = _db_job(session, track, title, description_raw="Computer science OR equivalent")
    score_module.score_job(session, Settings(), job, "resume", {})
    return job, calls


def test_ot_job_uses_the_controls_rubric_in_one_call(session, monkeypatch):
    job, calls = _score(session, monkeypatch, JobTrack.OT, 45)

    [(prompt, system, schema)] = calls
    assert prompt.startswith("This is a CONTROLS/OPERATIONAL TECHNOLOGY role.")
    assert "JOB: Controls Technician at Acme" in prompt and "Computer science OR equivalent" in prompt
    assert system is OT_SCORE_SYSTEM_PROMPT and schema is SCORE_RESPONSE_SCHEMA
    assert (job.state, job.fit_tier) == (JobState.SCORED, FitTier.STRETCH)
    assert job.fit_gap_note == "No wiring or electronics experience."


def test_hands_on_network_job_uses_the_field_rubric(session, monkeypatch):
    _job, [(prompt, system, _schema)] = _score(session, monkeypatch, JobTrack.OT, 45, "Fiber Technician")
    assert prompt.startswith("This is a HANDS-ON NETWORK role.") and "CONTROLS/OPERATIONAL" not in prompt
    assert system is FIELD_SCORE_SYSTEM_PROMPT


def test_ot_job_that_scores_low_is_still_rejected(session, monkeypatch):
    # The rubric is the only change: there is no rule that lifts a low score.
    job, _calls = _score(session, monkeypatch, JobTrack.OT, 15)
    assert job.state == JobState.REJECTED


def test_it_jobs_keep_the_it_rubric(session, monkeypatch):
    _job, [(prompt, system, _schema)] = _score(session, monkeypatch, JobTrack.IT, 45)
    assert system is SCORE_SYSTEM_PROMPT and "CONTROLS/OPERATIONAL" not in prompt


@pytest.mark.parametrize("build", [build_ot_score_prompt, build_field_score_prompt])
def test_trial_rubric_bands_match_the_cutoffs(build):
    prompt = build("resume", "SCADA Analyst", "Acme", "description")
    assert f"Score {SETTINGS.stretch_threshold}-{SETTINGS.score_threshold - 1}, a reach" in prompt
    assert f"Score {SETTINGS.score_threshold} or more only when" in prompt
    assert "never treat IT work, labs or class projects as if they were electrical" in OT_SCORE_SYSTEM_PROMPT


def _rejected(session, track, skill):
    job = _db_job(session, track, f"Needs {skill}", state=JobState.REJECTED,
                  score_reason="Rejected: score 20 below stretch threshold 40")
    session.add(ScoreDetail(job_id=job.id, details_json=json.dumps({"missing_required_skills": [skill]})))
    session.commit()


def test_ot_gaps_stay_out_of_the_combined_report(session):
    _rejected(session, JobTrack.IT, "Active Directory")
    _rejected(session, JobTrack.OT, "PLC ladder logic")

    assert [r.name for r in build_gap_report(session, {}).rows] == ["Active Directory"]
    assert [r.name for r in build_gap_report(session, {}, track=JobTrack.OT).rows] == ["PLC programming"]


def test_run_summary_counts_ot_jobs(session):
    _db_job(session, JobTrack.OT, "SCADA Analyst", state=JobState.TAILORED)
    assert build_scheduled_run_summary(session).startswith("1 new jobs ready (1 controls/networks),")


def test_dashboard_ot_view(tmp_path, monkeypatch):
    db_path = tmp_path / "dash.db"
    init_db(db_path)

    def override_session():
        with get_session(db_path) as session:
            yield session

    monkeypatch.setattr(routes_gaps, "load_master_resume", lambda: {})
    app = create_app()
    app.dependency_overrides[session_dependency] = override_session

    with TestClient(app) as client:
        client.cookies.set("track", "ot")
        assert "trial hasn't found a job yet" in client.get("/queue").text.replace("&#39;", "'")

        with get_session(db_path) as session:
            ot_id = _db_job(session, JobTrack.OT, "SCADA Analyst", state=JobState.TAILORED,
                            score=50, fit_tier=FitTier.STRETCH).id
            _rejected(session, JobTrack.OT, "Modbus")
            _db_job(session, JobTrack.IT, "Help Desk Tech", state=JobState.TAILORED, score=70)
            # Added by hand, so it isn't something the title search found.
            add_outside_application(session, "Beta", "BAS Technician", date.today(), track=JobTrack.OT)

        html = client.get("/queue").text
        assert 'href="/track/ot?next=/queue" class="on"' in html
        assert "SCADA Analyst" in html and "Help Desk Tech" not in html
        assert "<strong>2</strong> found by title" in html
        assert "<strong>1</strong> scored worth a look, <strong>1</strong> screened out" in html
        assert "What controls and hands-on network jobs rejected" in client.get("/gaps").text
        assert "Industrial protocols (BACnet, Modbus)" in client.get("/gaps").text
        assert "CONTROLS/NETWORK</span>" in client.get(f"/jobs/{ot_id}").text
        assert "Controls &amp; networks" in client.get("/applications").text

        client.cookies.set("track", "all")
        html = client.get("/queue").text
        assert 'badge-ot">CONTROLS/NETWORK</span>' in html and "found by title" not in html
        assert "their own view" in client.get("/gaps").text
