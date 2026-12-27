"""The sales track (Dec 2026): keyword gate, territory/title filters,
sales-only scam checks, sales scoring rubric, tailoring emphasis, the
skill-gaps split, the DB migration and the dashboard's track toggle."""
from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

import job_agent.score as score_module
import job_agent.tailor.pipeline as tailor_pipeline
from job_agent.config import GhostFilterSettings, LocationFilterSettings, Settings, load_sources
from job_agent.dashboard import routes_gaps
from job_agent.dashboard.app import create_app
from job_agent.dashboard.deps import session_dependency
from job_agent.db import get_session, init_db
from job_agent.discover.base import RawJob
from job_agent.discover.filters import classify_track, filter_jobs
from job_agent.discover.ghost import check_red_flags
from job_agent.gaps import build_gap_report
from job_agent.llm.base import LLMResponse
from job_agent.llm.prompts import SALES_SCORE_RESPONSE_SCHEMA, SCORE_RESPONSE_SCHEMA
from job_agent.models import (
    ATSType,
    FitTier,
    Job,
    JobState,
    JobTrack,
    ScoreDetail,
    StateTransition,
)
from job_agent.runner.summary import build_scheduled_run_summary
from job_agent.tailor.tailor import SALES_EMPHASIS

IT_KW = ["help desk", "IT support", "technical support"]
SALES_KW = ["Sales Development", "Account Executive", "SDR", "Sales Representative", "Inside Sales"]
AMBIGUOUS = ["Representative", "Specialist", "Analyst"]
LOCATION = LocationFilterSettings(georgia_cities={"metro": ["Atlanta", "Marietta"]})
SETTINGS = Settings()


def _raw(title, location="Atlanta, GA", description="", ats=ATSType.GREENHOUSE, remote=False, track=JobTrack.IT):
    return RawJob(
        external_id=title,
        ats_type=ats,
        company="Acme",
        title=title,
        url=f"https://example.com/{title}",
        location=location,
        remote=remote,
        description_raw=description,
        track=track,
    )


def _filter(jobs, sales_keywords=SALES_KW):
    return filter_jobs(
        jobs,
        keywords=IT_KW,
        location_filter=LOCATION,
        ambiguous_titles=AMBIGUOUS,
        title_exclude=SETTINGS.filters.title_exclude,
        title_exclude_override=SETTINGS.filters.title_exclude_override,
        sales_keywords=sales_keywords,
        sales_title_exclude=SETTINGS.filters.sales_title_exclude,
    )


# --- Track gate --------------------------------------------------------------


def test_it_title_stays_it_track():
    assert classify_track(_raw("Help Desk Technician"), IT_KW, AMBIGUOUS, SALES_KW) == JobTrack.IT


def test_sales_title_is_sales_track():
    job = _raw("Sales Development Representative")
    assert classify_track(job, IT_KW, AMBIGUOUS, SALES_KW) == JobTrack.SALES


def test_sales_title_beats_the_it_description_fallback():
    # "Representative" is an ambiguous IT title; without the sales gate
    # running first, "technical support" in the body would make it IT.
    job = _raw("Sales Representative", description="Partner with our technical support team.")
    assert classify_track(job, IT_KW, AMBIGUOUS, SALES_KW) == JobTrack.SALES


def test_source_without_sales_keywords_never_yields_sales():
    job = _raw("Account Executive")
    assert classify_track(job, IT_KW, AMBIGUOUS, []) is None


def test_sales_only_board_drops_everything_else():
    assert classify_track(_raw("Marketing Analyst"), [], AMBIGUOUS, SALES_KW) is None
    assert classify_track(_raw("Help Desk Technician"), [], AMBIGUOUS, SALES_KW) is None


def test_sales_keywords_match_whole_words_only():
    assert classify_track(_raw("SDRAM Test Analyst"), [], AMBIGUOUS, SALES_KW) is None
    assert classify_track(_raw("SDR - Remote"), [], AMBIGUOUS, SALES_KW) == JobTrack.SALES


def test_usajobs_is_never_sales():
    job = _raw("Contract Sales Representative", ats=ATSType.USAJOBS)
    assert classify_track(job, IT_KW, AMBIGUOUS, SALES_KW) is None


# --- filter_jobs: tags, excludes, territories --------------------------------


def test_filter_jobs_tags_each_kept_job_with_its_track():
    kept = _filter([_raw("Help Desk Technician"), _raw("Account Executive, SMB")])
    assert [(j.title, j.track) for j in kept] == [
        ("Help Desk Technician", JobTrack.IT),
        ("Account Executive, SMB", JobTrack.SALES),
    ]


@pytest.mark.parametrize(
    "title",
    [
        "Retail Sales Associate",
        "Enterprise Account Executive",
        "Account Executive, Strategic",
        "Senior Account Executive",
        "Inside Sales Manager",
    ],
)
def test_filter_jobs_drops_retail_and_senior_sales_titles(title):
    assert _filter([_raw(title)]) == []


def test_filter_jobs_drops_other_state_sales_territories():
    jobs = [
        _raw("Account Executive", location="Remote - Ohio, USA", remote=True),
        _raw("Account Executive - Florida", location="Remote US", remote=True),
        _raw("Account Executive", location="Dallas, TX", remote=False),
    ]
    assert _filter(jobs) == []


def test_filter_jobs_keeps_georgia_and_plain_remote_us_sales():
    jobs = [
        _raw("Account Executive", location="Atlanta, Georgia, United States; Remote - SC"),
        _raw("Sales Development Representative", location="Remote - US", remote=True),
    ]
    assert [j.title for j in _filter(jobs)] == ["Account Executive", "Sales Development Representative"]


def test_it_jobs_ignore_the_sales_territory_rule():
    # Existing IT behavior is unchanged: "Remote - Ohio, USA" still counts
    # as remote US for an IT role.
    job = _raw("IT Support Specialist", location="Remote - Ohio, USA", remote=True)
    assert [j.title for j in _filter([job])] == ["IT Support Specialist"]


# Hospitals, schools, government and USAJobs never yield sales jobs.
_IT_ONLY_BOARDS = {
    "Wellstar Health System",
    "Mercer University",
    "Northeast Georgia Health System",
    "Grady Health System",
    "Houston Healthcare",
    "Atrium Health Navicent",
    "Piedmont Healthcare",
    "State of Georgia (Team Georgia Careers)",
    "USAJobs",
}


def test_sources_yaml_sales_boards_have_no_it_keywords():
    sources = load_sources()["sources"]
    sales_only = [s for s in sources if s.get("sales_keywords") and not s.get("keywords")]
    assert sales_only, "expected some sales-only boards"
    # Sales-only boards are tech companies on public job-board APIs.
    assert all(s["ats"] in ("greenhouse", "lever", "ashby", "workday") for s in sales_only)
    by_name = {s["name"]: s for s in sources}
    for name in _IT_ONLY_BOARDS:
        assert name in by_name, name
        assert not by_name[name].get("sales_keywords"), name
    for s in sources:
        if s["ats"] == "usajobs":
            assert not s.get("sales_keywords"), s["name"]


# --- Sales scam checks -------------------------------------------------------

CFG = GhostFilterSettings()
REAL_OTE = (
    "Base salary of $55,000 plus uncapped commission, OTE $90,000. "
    "You'll prospect into mid-market accounts for our cloud security platform. " * 4
)


def test_mlm_phrase_drops_a_sales_posting():
    job = _raw("Sales Representative", description="Join our network marketing team! " + REAL_OTE, track=JobTrack.SALES)
    assert "network marketing" in check_red_flags(job, CFG).hard


def test_sales_phrases_do_not_touch_it_postings():
    job = _raw("IT Support", description="Help our network marketing team with laptops. " + REAL_OTE)
    assert check_red_flags(job, CFG).hard is None


def test_commission_only_with_get_rich_pitch_is_dropped():
    job = _raw(
        "Sales Representative",
        description="100% commission. Be your own boss and set your own hours! " + REAL_OTE,
        track=JobTrack.SALES,
    )
    assert "commission-only" in check_red_flags(job, CFG).hard


def test_commission_only_alone_is_a_warning_not_a_drop():
    job = _raw("Sales Representative", description="Commission only, 1099. " + REAL_OTE, track=JobTrack.SALES)
    result = check_red_flags(job, CFG)
    assert result.hard is None
    assert "phrase: commission only" in result.soft
    assert "phrase: 1099" in result.soft


def test_real_ote_role_passes_clean():
    job = _raw("Account Executive", description=REAL_OTE, track=JobTrack.SALES)
    result = check_red_flags(job, CFG)
    assert result.hard is None and result.soft == []


def test_1099_inside_a_longer_number_is_not_flagged():
    job = _raw("Account Executive", description="Requisition 610993. " + REAL_OTE, track=JobTrack.SALES)
    assert check_red_flags(job, CFG).soft == []


# --- Scoring -----------------------------------------------------------------


class CapturingLLM:
    def __init__(self, parsed):
        self.parsed = parsed
        self.calls = []

    def complete(self, prompt, *, system=None, response_schema=None, timeout_s=120):
        self.calls.append({"prompt": prompt, "system": system, "schema": response_schema})
        return LLMResponse(text="", parsed=self.parsed, raw={}, model="test", cost_info=None)


def _parsed(**overrides):
    parsed = {
        "score": 75,
        "reason": "customer-facing help desk work transfers well",
        "requires_clearance": False,
        "required_min_years_experience": None,
        "required_certifications": [],
        "missing_required_skills": [],
        "gap_note": "",
        "is_internship": False,
        "requires_current_enrollment": False,
        "pay_structure": "base_plus_commission",
        "is_tech_sales": True,
    }
    parsed.update(overrides)
    return parsed


def _db_job(session, track, title="Sales Development Representative"):
    job = Job(
        ats_type=ATSType.GREENHOUSE,
        company="Acme",
        title=title,
        url=f"https://example.com/{title}",
        description_raw="Prospect into SMB accounts.",
        track=track,
    )
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def test_sales_job_uses_the_sales_rubric_in_one_call(session, monkeypatch):
    llm = CapturingLLM(_parsed())
    monkeypatch.setattr(score_module, "get_llm_client", lambda s: llm)
    job = _db_job(session, JobTrack.SALES)

    score_module.score_job(session, Settings(), job, "resume", {})

    assert len(llm.calls) == 1
    assert llm.calls[0]["schema"] is SALES_SCORE_RESPONSE_SCHEMA
    assert "SALES" in llm.calls[0]["prompt"]
    assert job.state == JobState.SCORED
    assert job.pay_structure == "base_plus_commission"


def test_it_job_still_uses_the_it_rubric(session, monkeypatch):
    llm = CapturingLLM(_parsed())
    monkeypatch.setattr(score_module, "get_llm_client", lambda s: llm)
    job = _db_job(session, JobTrack.IT, title="Help Desk Technician")

    score_module.score_job(session, Settings(), job, "resume", {})

    assert llm.calls[0]["schema"] is SCORE_RESPONSE_SCHEMA
    assert job.pay_structure is None


def test_commission_only_sales_job_gets_a_check_posting_flag(session, monkeypatch):
    monkeypatch.setattr(
        score_module, "get_llm_client", lambda s: CapturingLLM(_parsed(pay_structure="commission_only"))
    )
    job = _db_job(session, JobTrack.SALES)

    score_module.score_job(session, Settings(), job, "resume", {})

    assert "commission only, no base pay" in job.ghost_flag_list


def test_sales_schema_extends_the_it_schema():
    assert set(SCORE_RESPONSE_SCHEMA["required"]) < set(SALES_SCORE_RESPONSE_SCHEMA["required"])
    assert "pay_structure" not in SCORE_RESPONSE_SCHEMA["properties"]


# --- One-year stretch rule ---------------------------------------------------

ONE_YEAR = {
    "score": 35,
    "required_min_years_experience": 1,
    "missing_required_skills": ["1+ year of SDR/BDR sales experience"],
    "gap_note": "The role requires 1 year of SDR experience, which the resume does not show.",
}


def _score_sales(session, monkeypatch, title="Business Development Representative",
                 track=JobTrack.SALES, settings=None, **overrides):
    parsed = _parsed(**{**ONE_YEAR, **overrides})
    monkeypatch.setattr(score_module, "get_llm_client", lambda s: CapturingLLM(parsed))
    job = _db_job(session, track, title=title)
    return score_module.score_job(session, settings or Settings(), job, "resume", {})


@pytest.mark.parametrize(
    "missing",
    [
        ["1+ year of SDR/BDR sales experience"],
        [],
        ["high-volume outbound cold calling", "CRM experience (Salesforce, HubSpot, or similar)"],
        ["B2B sales experience", "valid driver's license"],
    ],
)
def test_one_year_tech_sdr_job_is_kept_as_stretch(session, monkeypatch, missing):
    job = _score_sales(session, monkeypatch, missing_required_skills=missing)

    assert job.state == JobState.SCORED
    assert job.fit_tier == FitTier.STRETCH
    assert job.score == 35  # the honest score is kept
    assert job.fit_gap_note == ONE_YEAR["gap_note"]
    reason = session.exec(select(StateTransition).where(StateTransition.job_id == job.id)).one().reason
    assert "only gap is 1 year of sales experience" in reason


def test_one_year_stretch_always_states_the_gap(session, monkeypatch):
    job = _score_sales(session, monkeypatch, gap_note="")
    assert "1 year of sales experience" in job.fit_gap_note


@pytest.mark.parametrize(
    "overrides",
    [
        {"required_min_years_experience": 2},
        {"required_min_years_experience": None},
        {"is_tech_sales": False},
        {"title": "Account Executive, SMB"},
        {"title": "Help Desk Technician", "track": JobTrack.IT},
        {"missing_required_skills": ["B2B sales experience", "Fluent Spanish"]},
        {"missing_required_skills": ["Bilingual Spanish sales calls"]},
        {"required_certifications": ["State insurance license"]},
        {"settings": Settings(sales_stretch={"max_required_years": 0})},
    ],
)
def test_other_low_scoring_jobs_are_still_rejected(session, monkeypatch, overrides):
    assert _score_sales(session, monkeypatch, **overrides).state == JobState.REJECTED


def test_one_year_rule_never_lowers_a_good_fit(session, monkeypatch):
    job = _score_sales(session, monkeypatch, score=75)
    assert job.fit_tier == FitTier.GOOD_FIT


def test_pagerduty_is_a_sales_board_with_no_it_keywords():
    source = next(s for s in load_sources()["sources"] if s["name"] == "PagerDuty")
    assert source["ats"] == "greenhouse" and source["board_token"] == "pagerduty"
    assert source["sales_keywords"] and not source.get("keywords")


# --- Tailoring ---------------------------------------------------------------


@pytest.mark.parametrize("track,expected", [(JobTrack.SALES, SALES_EMPHASIS), (JobTrack.IT, "")])
def test_tailoring_passes_sales_emphasis_only_for_sales(session, monkeypatch, tmp_path, track, expected):
    seen = {}

    def fake_tailor(*args, **kwargs):
        seen["emphasis"] = kwargs.get("emphasis")
        from types import SimpleNamespace

        return SimpleNamespace(content=None, report=None, attempts=1)

    monkeypatch.setattr(tailor_pipeline, "tailor_with_retry", fake_tailor)
    monkeypatch.setattr(tailor_pipeline, "expire_if_dead", lambda *a, **k: False)
    monkeypatch.setattr(tailor_pipeline, "get_llm_client", lambda s: object())
    job = _db_job(session, track)

    tailor_pipeline.tailor_job(session, Settings(), job, master_resume={})

    assert seen["emphasis"] == expected


def test_sales_emphasis_forbids_inventing_sales_experience():
    assert "do NOT imply any" in SALES_EMPHASIS


# --- Skill gaps --------------------------------------------------------------


def _rejected_with_skill(session, track, skill, n):
    job = Job(
        ats_type=ATSType.GREENHOUSE,
        company=f"Co {n}",
        title="Role",
        url=f"https://example.com/gap/{n}",
        state=JobState.REJECTED,
        score_reason="Rejected: score 20 below stretch threshold 40",
        track=track,
    )
    session.add(job)
    session.commit()
    session.add(ScoreDetail(job_id=job.id, details_json=json.dumps({"missing_required_skills": [skill]})))
    session.commit()


def test_gaps_report_never_counts_sales_jobs(session):
    _rejected_with_skill(session, JobTrack.SALES, "Salesforce", 1)
    _rejected_with_skill(session, JobTrack.IT, "Active Directory", 2)

    report = build_gap_report(session, {})

    assert report.total_jobs == 1
    assert [r.name for r in report.rows] == ["Active Directory"]


# --- DB migration ------------------------------------------------------------


def test_init_db_adds_track_to_an_old_database(tmp_path):
    db_path = tmp_path / "old.db"
    init_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO job (ats_type, company, title, url, remote, location_verified, is_pathways, "
        "description_raw, keywords_matched, state, apply_mode, discovered_at, updated_at, "
        "track, ghost_flags, degenerate_score_count) VALUES ('GREENHOUSE','A','T','u',0,1,0,'','[]',"
        "'DISCOVERED','AUTOMATED','2026-01-01','2026-01-01','IT','[]',0)"
    )
    conn.commit()
    # Simulate a database from before this change: rebuild job without
    # the two new columns.
    cols = [r[1] for r in conn.execute("PRAGMA table_info(job)") if r[1] not in ("track", "pay_structure")]
    conn.execute("DROP INDEX IF EXISTS ix_job_track")
    conn.execute(f"CREATE TABLE job_old AS SELECT {', '.join(cols)} FROM job")
    conn.execute("DROP TABLE job")
    conn.execute("ALTER TABLE job_old RENAME TO job")
    conn.commit()
    conn.close()

    init_db(db_path)

    with get_session(db_path) as session:
        job = session.exec(select(Job)).one()
        assert job.track == JobTrack.IT
        assert job.pay_structure is None


# --- Run summary -------------------------------------------------------------


def test_scheduled_summary_notes_sales_jobs_ready(session):
    for i, track in enumerate([JobTrack.IT, JobTrack.SALES]):
        session.add(
            Job(ats_type=ATSType.GREENHOUSE, company="A", title="T", url=f"s{i}",
                state=JobState.TAILORED, track=track)
        )
    session.commit()
    assert build_scheduled_run_summary(session).startswith("2 new jobs ready (1 sales),")


# --- Dashboard ---------------------------------------------------------------


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "dash.db"
    init_db(db_path)

    def override_session():
        with get_session(db_path) as session:
            yield session

    monkeypatch.setattr(routes_gaps, "load_master_resume", lambda: {})
    app = create_app()
    app.dependency_overrides[session_dependency] = override_session
    with TestClient(app) as test_client:
        yield test_client, db_path


def _seed_queue(db_path):
    with get_session(db_path) as session:
        session.add(Job(ats_type=ATSType.GREENHOUSE, company="ITCo", title="Help Desk Tech",
                        url="q1", state=JobState.PENDING_APPROVAL, score=80, track=JobTrack.IT))
        session.add(Job(ats_type=ATSType.GREENHOUSE, company="SalesCo", title="SDR",
                        url="q2", state=JobState.PENDING_APPROVAL, score=70, track=JobTrack.SALES,
                        pay_structure="base_plus_commission"))
        session.add(Job(ats_type=ATSType.GREENHOUSE, company="SalesCo", title="AE",
                        url="q3", state=JobState.APPLIED, score=70, track=JobTrack.SALES))
        session.commit()


def test_track_toggle_sets_cookie_and_redirects_back(client):
    test_client, _db = client
    response = test_client.get("/track/sales?next=/applications", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/applications"
    assert "track=sales" in response.headers["set-cookie"]


def test_track_toggle_never_redirects_off_site(client):
    test_client, _db = client
    response = test_client.get("/track/it?next=//evil.example", follow_redirects=False)
    assert response.headers["location"] == "/queue"
    assert test_client.get("/track/bogus", follow_redirects=False).status_code == 404


def test_queue_shows_both_tracks_by_default_with_badges_and_counts(client):
    test_client, db_path = client
    _seed_queue(db_path)
    html = test_client.get("/queue").text
    assert "Help Desk Tech" in html and "SDR" in html
    assert "BASE + COMMISSION" in html
    assert 'class="track-strip"' in html


def test_queue_filters_to_the_chosen_track(client):
    test_client, db_path = client
    _seed_queue(db_path)
    test_client.cookies.set("track", "sales")
    html = test_client.get("/queue").text
    assert "/jobs/" in html and "Help Desk Tech" not in html
    test_client.cookies.set("track", "it")
    html = test_client.get("/queue/partial").text
    assert "Help Desk Tech" in html and ">SDR<" not in html


def test_applications_filter_by_track(client):
    test_client, db_path = client
    _seed_queue(db_path)
    test_client.cookies.set("track", "it")
    assert "No applications yet." in test_client.get("/applications").text
    test_client.cookies.set("track", "sales")
    assert "SalesCo" in test_client.get("/applications").text


def test_gaps_page_skips_sales_and_is_hidden_under_sales(client):
    test_client, _db = client
    test_client.cookies.set("track", "sales")
    html = test_client.get("/gaps").text
    assert "Skill gaps cover IT support and AI jobs only." in html
    assert 'href="/gaps"' not in html  # nav link hidden under Sales
    test_client.cookies.set("track", "all")
    html = test_client.get("/gaps").text
    assert "sales jobs are never counted" in html
    assert 'href="/gaps"' in html


def test_mark_applied_button_follows_the_track_toggle(client):
    test_client, db_path = client
    _seed_queue(db_path)
    with get_session(db_path) as session:
        ids = {j.title: j.id for j in session.exec(select(Job)).all()}
    for track, shown, hidden in (("sales", "SDR", "Help Desk Tech"), ("it", "Help Desk Tech", "SDR")):
        test_client.cookies.set("track", track)
        html = test_client.get("/queue").text
        assert f'action="/jobs/{ids[shown]}/mark_applied"' in html
        assert f'action="/jobs/{ids[hidden]}/mark_applied"' not in html
    test_client.cookies.set("track", "sales")
    response = test_client.post(
        f"/jobs/{ids['SDR']}/mark_applied", data={"next": "/queue"}, follow_redirects=False
    )
    assert response.headers["location"] == "/queue"
    with get_session(db_path) as session:
        assert session.get(Job, ids["SDR"]).state == JobState.APPLIED
