from __future__ import annotations

from datetime import UTC, datetime, timedelta

from job_agent.config import Settings, load_settings, load_sources
from job_agent.models import ATSType, FitTier, Job, JobState, StateTransition
from job_agent.score_rules import check_hard_blockers, classify_tier, enforce_company_caps

MASTER = {
    "certifications": [
        {"name": "CompTIA A+", "status": "coursework"},
        {"name": "CompTIA Security+", "status": "earned"},
    ],
}

SETTINGS = Settings(score_threshold=65, stretch_threshold=40)


def _parsed(**overrides) -> dict:
    base = {
        "requires_clearance": False,
        "required_min_years_experience": None,
        "required_certifications": [],
        "is_internship": False,
        "requires_current_enrollment": False,
    }
    base.update(overrides)
    return base


# --- check_hard_blockers ---------------------------------------------------


def test_clearance_required_blocks():
    reason = check_hard_blockers(_parsed(requires_clearance=True), SETTINGS, MASTER)
    assert reason is not None
    assert "clearance" in reason


def test_clearance_not_required_does_not_block():
    assert check_hard_blockers(_parsed(requires_clearance=False), SETTINGS, MASTER) is None


def test_years_over_threshold_blocks():
    reason = check_hard_blockers(
        _parsed(required_min_years_experience=5), SETTINGS, MASTER
    )
    assert reason is not None
    assert "5" in reason


def test_years_at_or_under_threshold_does_not_block():
    assert check_hard_blockers(_parsed(required_min_years_experience=4), SETTINGS, MASTER) is None
    assert check_hard_blockers(_parsed(required_min_years_experience=2), SETTINGS, MASTER) is None


def test_preferred_years_not_extracted_as_required_does_not_block():
    # The LLM is instructed to only populate required_min_years_experience
    # for REQUIRED language; "preferred" years should arrive as None.
    assert check_hard_blockers(_parsed(required_min_years_experience=None), SETTINGS, MASTER) is None


def test_required_cert_held_as_earned_does_not_block():
    reason = check_hard_blockers(
        _parsed(required_certifications=["CompTIA Security+"]), SETTINGS, MASTER
    )
    assert reason is None


def test_required_cert_only_coursework_status_blocks():
    # Regression: the real master resume lists CompTIA A+ as coursework
    # (CertMaster Learn completed, exam not taken) -- it must NOT count as
    # held just because the name matches exactly.
    reason = check_hard_blockers(
        _parsed(required_certifications=["CompTIA A+"]), SETTINGS, MASTER
    )
    assert reason is not None
    assert "CompTIA A+" in reason


def test_required_cert_not_in_resume_at_all_blocks():
    reason = check_hard_blockers(
        _parsed(required_certifications=["CISSP"]), SETTINGS, MASTER
    )
    assert reason is not None
    assert "CISSP" in reason


def test_no_required_certifications_does_not_block():
    assert check_hard_blockers(_parsed(required_certifications=[]), SETTINGS, MASTER) is None


def test_internship_requiring_enrollment_blocks():
    reason = check_hard_blockers(
        _parsed(is_internship=True, requires_current_enrollment=True), SETTINGS, MASTER
    )
    assert reason is not None
    assert "enrollment" in reason


def test_internship_not_requiring_enrollment_does_not_block():
    # Real case: DLH's posting accepts "current enrollment in, OR
    # demonstrated interest in pursuing" a degree -- not an absolute
    # enrollment requirement, so this must not block.
    reason = check_hard_blockers(
        _parsed(is_internship=True, requires_current_enrollment=False), SETTINGS, MASTER
    )
    assert reason is None


def test_non_internship_requiring_enrollment_does_not_block():
    # The rule is specifically about internships -- a non-internship
    # posting that happened to get requires_current_enrollment=True
    # (shouldn't normally happen, but guard it) must not block.
    reason = check_hard_blockers(
        _parsed(is_internship=False, requires_current_enrollment=True), SETTINGS, MASTER
    )
    assert reason is None


def test_enrollment_blocker_disabled_in_settings_never_blocks():
    settings = Settings(
        score_threshold=65,
        stretch_threshold=40,
        hard_blockers={"reject_internship_requiring_enrollment": False},
    )
    reason = check_hard_blockers(
        _parsed(is_internship=True, requires_current_enrollment=True), settings, MASTER
    )
    assert reason is None


def test_cert_blocker_disabled_in_settings_never_blocks():
    settings = Settings(
        score_threshold=65, stretch_threshold=40, hard_blockers={"require_held_certifications": False}
    )
    reason = check_hard_blockers(_parsed(required_certifications=["CISSP"]), settings, MASTER)
    assert reason is None


# --- classify_tier -----------------------------------------------------------


def test_classify_tier_good_fit_at_and_above_threshold():
    assert classify_tier(65, SETTINGS) == FitTier.GOOD_FIT
    assert classify_tier(100, SETTINGS) == FitTier.GOOD_FIT


def test_classify_tier_stretch_between_thresholds():
    assert classify_tier(40, SETTINGS) == FitTier.STRETCH
    assert classify_tier(64, SETTINGS) == FitTier.STRETCH


def test_classify_tier_reject_below_stretch_threshold():
    assert classify_tier(39, SETTINGS) is None
    assert classify_tier(0, SETTINGS) is None


# --- enforce_company_caps ----------------------------------------------------


def _make_scored_job(
    session, company: str, score: int, state: JobState = JobState.SCORED, scored_days_ago: float = 0
) -> Job:
    job = Job(
        ats_type=ATSType.GREENHOUSE,
        company=company,
        title=f"Job {company} {score}",
        url=f"https://example.com/{company}/{score}/{state}/{scored_days_ago}",
        description_raw="",
        state=state,
        score=score,
        fit_tier=FitTier.GOOD_FIT,
    )
    session.add(job)
    session.commit()
    session.refresh(job)

    scored_at = datetime.now(UTC) - timedelta(days=scored_days_ago)
    session.add(
        StateTransition(
            job_id=job.id, from_state=JobState.DISCOVERED, to_state=JobState.SCORED, timestamp=scored_at
        )
    )
    session.commit()
    return job


def test_cap_keeps_highest_scores_when_more_qualify_than_cap(session):
    settings = Settings(application_cap={"max_per_company": 2, "window_days": 30})
    j90 = _make_scored_job(session, "Acme", score=90)
    j50 = _make_scored_job(session, "Acme", score=50)
    j70 = _make_scored_job(session, "Acme", score=70)
    j30 = _make_scored_job(session, "Acme", score=30)
    j60 = _make_scored_job(session, "Acme", score=60)

    demoted = enforce_company_caps(session, settings)

    assert {j.id for j in demoted} == {j50.id, j30.id, j60.id}
    for job in (j90, j70):
        session.refresh(job)
        assert job.state == JobState.SCORED
    for job in (j50, j30, j60):
        session.refresh(job)
        assert job.state == JobState.REJECTED


def test_a_source_can_have_its_own_cap(session):
    settings = Settings(
        application_cap={"max_per_company": 1, "max_per_company_overrides": {"State of Georgia": 3}}
    )
    for score in (90, 80, 70, 60):
        _make_scored_job(session, "State of Georgia", score=score)
        _make_scored_job(session, "Acme", score=score)

    demoted = enforce_company_caps(session, settings)

    assert sorted((j.company, j.score) for j in demoted) == [
        ("Acme", 60), ("Acme", 70), ("Acme", 80), ("State of Georgia", 60),
    ]


def test_configured_cap_overrides_name_real_sources():
    names = {s["name"] for s in load_sources()["sources"]}
    overrides = load_settings().application_cap.max_per_company_overrides
    assert overrides == {"State of Georgia (Team Georgia Careers)": 6}
    assert set(overrides) <= names


def test_cap_ignores_jobs_outside_the_window(session):
    settings = Settings(application_cap={"max_per_company": 2, "window_days": 30})
    recent_1 = _make_scored_job(session, "Beta", score=90, scored_days_ago=1)
    recent_2 = _make_scored_job(session, "Beta", score=80, scored_days_ago=2)
    old = _make_scored_job(session, "Beta", score=99, scored_days_ago=45)

    demoted = enforce_company_caps(session, settings)

    demoted_ids = {j.id for j in demoted}
    assert old.id not in demoted_ids  # outside the window -- never even considered
    assert recent_1.id not in demoted_ids
    assert recent_2.id not in demoted_ids
    session.refresh(old)
    assert old.state == JobState.SCORED  # untouched


def test_cap_never_demotes_jobs_already_past_scored(session):
    settings = Settings(application_cap={"max_per_company": 2, "window_days": 30})
    tailored = _make_scored_job(session, "Gamma", score=40, state=JobState.TAILORED)
    high_scorer = _make_scored_job(session, "Gamma", score=95)
    mid_scorer = _make_scored_job(session, "Gamma", score=70)

    demoted = enforce_company_caps(session, settings)

    demoted_ids = {j.id for j in demoted}
    # tailored already passed SCORED and must never be undone, even though
    # it has the lowest score of the three and would otherwise be cut
    assert tailored.id not in demoted_ids
    session.refresh(tailored)
    assert tailored.state == JobState.TAILORED
    # with tailored protected, only one of the two remaining SCORED jobs
    # gets cut to stay within a cap of 2 total company-qualifying jobs
    assert len(demoted_ids) == 1
    assert mid_scorer.id in demoted_ids
    assert high_scorer.id not in demoted_ids


def test_cap_does_nothing_when_under_cap(session):
    settings = Settings(application_cap={"max_per_company": 2, "window_days": 30})
    _make_scored_job(session, "Delta", score=50)

    demoted = enforce_company_caps(session, settings)

    assert demoted == []


def test_cap_never_counts_expired_jobs(session):
    # EXPIRED isn't in _CAP_COUNTED_STATES -- an expired job for a company
    # already at its cap must never occupy a slot, the same way a
    # REJECTED/NEEDS_HUMAN/FAILED job already doesn't.
    settings = Settings(application_cap={"max_per_company": 2, "window_days": 30})
    expired = _make_scored_job(session, "Echo", score=99, state=JobState.EXPIRED)
    scored_1 = _make_scored_job(session, "Echo", score=80)
    scored_2 = _make_scored_job(session, "Echo", score=70)

    demoted = enforce_company_caps(session, settings)

    demoted_ids = {j.id for j in demoted}
    assert expired.id not in demoted_ids
    assert scored_1.id not in demoted_ids  # both still fit under the cap of 2
    assert scored_2.id not in demoted_ids
    session.refresh(expired)
    assert expired.state == JobState.EXPIRED  # untouched


def test_ordinary_drivers_license_is_not_a_missing_certification():
    for name in ("Valid driver's license", "Valid driver\u2019s license", "Full driving license"):
        assert check_hard_blockers(_parsed(required_certifications=[name]), SETTINGS, MASTER) is None


def test_commercial_drivers_license_still_blocks():
    parsed = _parsed(required_certifications=["Commercial Driver's License (CDL)"])
    assert check_hard_blockers(parsed, SETTINGS, MASTER) is not None
