from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from job_agent.gaps import (
    CERT,
    SKILL,
    YEARS,
    build_gap_report,
    canonicalize,
    format_gap_report,
    load_aliases,
    scan_description,
)
from job_agent.models import ATSType, Job, JobState, ScoreDetail

ALIASES = load_aliases()  # the real config/skill_aliases.yaml

MASTER = {
    "summary": "MIS graduate.",
    "skills": [
        {"name": "Active Directory", "category": "Systems"},
        {"name": "Python", "category": "Scripting and tools"},
    ],
    "experience": [
        {"title": "Help Desk Technician", "bullets": ["Resolved tickets in Zendesk."]},
    ],
    "certifications": [
        {"name": "CompTIA A+", "status": "earned"},
        {"name": "CompTIA Network+", "status": "coursework"},
    ],
}

_counter = 0


def _job(
    session,
    *,
    state=JobState.REJECTED,
    score_reason="Rejected: score 20 below stretch threshold 40",
    description="",
    details: dict | None = None,
    title="IT Specialist",
    discovered_at=None,
) -> Job:
    global _counter
    _counter += 1
    job = Job(
        ats_type=ATSType.GREENHOUSE,
        company=f"Co {_counter}",
        title=title,
        url=f"https://example.com/jobs/{_counter}",
        description_raw=description,
        state=state,
        score=20,
        score_reason=score_reason,
    )
    if discovered_at:
        job.discovered_at = discovered_at
    session.add(job)
    session.commit()
    session.refresh(job)
    if details is not None:
        session.add(ScoreDetail(job_id=job.id, details_json=json.dumps(details)))
        session.commit()
    return job


def _details(certs=(), skills=(), years=None) -> dict:
    return {
        "score": 20,
        "reason": "x",
        "required_certifications": list(certs),
        "missing_required_skills": list(skills),
        "required_min_years_experience": years,
    }


# --- canonicalize / scan ---------------------------------------------------


def test_aws_cert_variants_fold_into_one_name():
    assert canonicalize("AWS cert", CERT, ALIASES) == "AWS certification"
    assert canonicalize("AWS Certified Cloud Practitioner", CERT, ALIASES) == "AWS certification"


def test_comptia_variants_fold_but_stay_distinct_from_each_other():
    assert canonicalize("Security+", CERT, ALIASES) == "CompTIA Security+"
    assert canonicalize("CompTIA Security+ certification", CERT, ALIASES) == "CompTIA Security+"
    assert canonicalize("Network+", CERT, ALIASES) == "CompTIA Network+"
    assert canonicalize("A+", CERT, ALIASES) == "CompTIA A+"


def test_unknown_skill_drops_filler_words_so_duplicates_group():
    assert canonicalize("experience with Kubernetes", SKILL, ALIASES) == "Kubernetes"
    assert canonicalize("Kubernetes experience", SKILL, ALIASES) == "Kubernetes"
    assert canonicalize("working knowledge of Terraform", SKILL, ALIASES) == "Terraform"


def test_cert_keywords_are_not_used_when_scanning_a_description():
    # "AWS" in a description is not evidence an AWS *cert* is wanted.
    assert "AWS certification" not in scan_description("Experience with AWS EC2.", CERT, ALIASES)
    assert "AWS certification" in scan_description(
        "AWS Certified Cloud Practitioner required.", CERT, ALIASES
    )


def test_scan_does_not_mistake_cloud_plus_for_cloud_skills():
    assert "CompTIA Cloud+" in scan_description("Cloud+ required", CERT, ALIASES)
    assert "Cloud (AWS / Azure)" not in scan_description("Cloud+ required", SKILL, ALIASES)


# --- build_gap_report ------------------------------------------------------


def test_ranks_requirements_by_how_many_out_of_reach_jobs_name_them(session):
    _job(session, details=_details(certs=["Security+"], skills=["ServiceNow"]))
    _job(session, details=_details(certs=["CompTIA Security+ certification"]))
    _job(session, details=_details(certs=["AWS cert"], skills=["experience with ServiceNow"]))

    report = build_gap_report(session, MASTER, ALIASES)

    certs = report.by_kind(CERT)
    assert [(r.name, r.count) for r in certs] == [
        ("CompTIA Security+", 2),
        ("AWS certification", 1),
    ]
    assert certs[0].variants == {"Security+", "CompTIA Security+ certification"}
    assert certs[0].percent_of(report.total_jobs) == 67
    assert [(r.name, r.count) for r in report.by_kind(SKILL)] == [("ServiceNow", 2)]
    assert report.total_jobs == 3
    assert report.jobs_with_details == 3


def test_leaves_out_earned_certs_and_resume_skills_but_not_coursework_certs(session):
    _job(
        session,
        details=_details(
            certs=["CompTIA A+", "Network+"],
            skills=["Active Directory", "help desk experience", "Python scripting", "Intune"],
        ),
    )

    report = build_gap_report(session, MASTER, ALIASES)

    assert [r.name for r in report.by_kind(CERT)] == ["CompTIA Network+"]  # coursework != held
    assert [r.name for r in report.by_kind(SKILL)] == ["Microsoft Intune"]


def test_only_counts_out_of_reach_rejections(session):
    _job(session, details=_details(certs=["CCNA"]))  # low score: counted
    _job(
        session,
        score_reason="Blocked: requires 5+ years of experience (blocker threshold: 4)",
        details=_details(certs=["CCNA"], years=5),
    )  # blocker: counted
    # Company-cap demotion and a manual dashboard reject keep the plain LLM reason.
    _job(session, score_reason="Strong fit", details=_details(certs=["CCNA"]))
    # Not rejected at all.
    _job(
        session, state=JobState.SCORED, score_reason="Strong fit", details=_details(certs=["CCNA"])
    )

    report = build_gap_report(session, MASTER, ALIASES)

    assert report.total_jobs == 2
    assert [(r.name, r.count) for r in report.by_kind(CERT)] == [("Cisco CCNA", 2)]
    assert [(r.name, r.count) for r in report.by_kind(YEARS)] == [("5+ years required", 1)]


def test_older_jobs_without_details_use_blocker_text_and_description_scan(session):
    _job(
        session,
        score_reason="Blocked: requires certification(s) not held: CCNA, Security+",
        description="Must hold a CCNA. Experience with ServiceNow and Intune.",
    )
    _job(
        session,
        score_reason="Blocked: requires 6+ years of experience (blocker threshold: 4)",
        description="ITIL Foundation preferred.",
    )

    report = build_gap_report(session, MASTER, ALIASES)
    rows = {r.name: r for r in report.rows}

    # CCNA came from the blocker text AND the scan in the same job: one count, confirmed.
    assert rows["Cisco CCNA"].count == 1
    assert rows["Cisco CCNA"].scan_only_count == 0
    assert rows["CompTIA Security+"].count == 1
    # Scan-only finds are counted but flagged.
    assert rows["ITIL Foundation"].scan_only_count == 1
    assert rows["ServiceNow"].scan_only_count == 1
    assert rows["6+ years required"].count == 1
    assert report.jobs_with_details == 0


def test_days_window_skips_older_jobs(session):
    _job(
        session,
        details=_details(certs=["CCNA"]),
        discovered_at=datetime.now(UTC) - timedelta(days=60),
    )
    _job(session, details=_details(certs=["Security+"]))

    report = build_gap_report(session, MASTER, ALIASES, days=30)

    assert report.total_jobs == 1
    assert [r.name for r in report.rows] == ["CompTIA Security+"]


def test_format_gap_report_text(session):
    assert "nothing to rank" in format_gap_report(build_gap_report(session, MASTER, ALIASES))

    _job(session, details=_details(certs=["AWS cert", "Security+"], years=3))
    _job(session, details=_details(certs=["AWS Certified Cloud Practitioner"]))
    text = format_gap_report(build_gap_report(session, MASTER, ALIASES))

    assert "2 job(s) rejected as out of reach" in text
    assert "1. AWS certification -- 2 job(s), 100%" in text
    assert "also written as: AWS cert, AWS Certified Cloud Practitioner" in text
    assert "3+ years required -- 1 job(s), 50%" in text


def test_gpa_and_academic_honors_never_show_up_as_gaps(session):
    _job(
        session,
        details=_details(
            certs=["Dean's List"],
            skills=[
                "3.5+ GPA",
                "academic achievement / honors",
                "Minimum GPA of 3.0",
                "ServiceNow",
            ],
        ),
    )

    report = build_gap_report(session, MASTER, ALIASES)

    assert [r.name for r in report.rows] == ["ServiceNow"]


def test_non_technology_requirements_are_left_out_but_listed(session):
    _job(
        session,
        details=_details(
            certs=["CPR certification", "Secret clearance", "Security+"],
            skills=[
                "Valid driver's license",
                "Bachelor's degree in Computer Science",
                "Strong communication skills",
                "customer service experience",
                "Ability to lift 50 lbs",
                "retail management experience",
                "ServiceNow",
                "experience with Kubernetes",
                "SIEM tools",
            ],
        ),
    )
    _job(session, details=_details(skills=["Valid driver's license", "Jamf Pro"]))

    report = build_gap_report(session, MASTER, ALIASES)

    assert [r.name for r in report.by_kind(CERT)] == ["CompTIA Security+"]
    assert sorted(r.name for r in report.by_kind(SKILL)) == [
        "Jamf Pro",
        "Kubernetes",
        "SIEM tools",
        "ServiceNow",
    ]
    assert report.left_out["Valid driver's license"] == 2
    assert "Secret clearance" in report.left_out
    assert "Bachelor's degree in Computer Science" in report.left_out
    assert report.sorted_left_out[0] == ("Valid driver's license", 2)

    text = format_gap_report(report)
    assert "Left out as not technology-related: Valid driver's license (2)" in text


def test_alias_entries_count_as_technical_even_next_to_soft_skill_words():
    from job_agent.gaps import is_technical

    # "customer service" is a non_tech phrase, but the alias match wins.
    assert is_technical("help desk / customer service experience", SKILL, ALIASES)
    assert is_technical("CCNA", CERT, ALIASES)
    assert not is_technical("CDL Class A", CERT, ALIASES)
    # Unrecognized and not tech-sounding: left out.
    assert not is_technical("Experience in a healthcare setting", SKILL, ALIASES)


def test_on_site_and_customer_service_wording_does_not_drop_it_work():
    from job_agent.gaps import is_technical

    assert is_technical("on-site network support", SKILL, ALIASES)
    assert is_technical("customer service in an IT support environment", SKILL, ALIASES)
