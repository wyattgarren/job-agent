from __future__ import annotations

from job_agent.config import (
    DEFAULT_AMBIGUOUS_TITLES,
    DEFAULT_TITLE_EXCLUDE,
    DEFAULT_TITLE_EXCLUDE_OVERRIDE,
)
from job_agent.discover.base import RawJob
from job_agent.config import LocationFilterSettings
from job_agent.discover.filters import filter_jobs, matches_keywords, matches_title_exclude
from job_agent.models import ATSType

IT_KEYWORDS = [
    "IT support",
    "help desk",
    "helpdesk",
    "desktop support",
    "IT technician",
    "network administrator",
    "systems administrator",
    "technical support",
]


def _job(title: str, description: str = "") -> RawJob:
    return RawJob(
        external_id="1",
        ats_type=ATSType.GREENHOUSE,
        company="Acme",
        title=title,
        url="https://example.com/1",
        location="Atlanta, GA",
        remote=False,
        description_raw=description,
    )


def test_keyword_in_title_matches_without_checking_description():
    job = _job("IT Support Technician", description="Completely unrelated text.")
    assert matches_keywords(job, IT_KEYWORDS, DEFAULT_AMBIGUOUS_TITLES)


def test_non_ambiguous_title_rejected_even_if_description_mentions_keyword():
    # Regression: this is the exact real-world case that wasted an LLM
    # scoring call -- "Drupal Developer" isn't IT support just because its
    # JD happens to mention "technical support" once.
    job = _job("Drupal Developer", description="Occasional technical support for the CMS team.")
    assert not matches_keywords(job, IT_KEYWORDS, DEFAULT_AMBIGUOUS_TITLES)


def test_ambiguous_title_falls_back_to_description():
    job = _job("IT Specialist", description="Provide help desk support to staff.")
    assert matches_keywords(job, IT_KEYWORDS, DEFAULT_AMBIGUOUS_TITLES)


def test_ambiguous_title_with_no_keyword_in_description_is_rejected():
    job = _job("Marketing Specialist", description="Manage social media campaigns.")
    assert not matches_keywords(job, IT_KEYWORDS, DEFAULT_AMBIGUOUS_TITLES)


def test_no_keywords_configured_matches_everything():
    job = _job("Anything")
    assert matches_keywords(job, [], DEFAULT_AMBIGUOUS_TITLES)


def test_title_exclude_rejects_senior_and_legal_and_developer_titles():
    for title in [
        "Senior Help Desk Technician",
        "Sr. IT Support Specialist",
        "IT Support Manager",
        "Help Desk Attorney",  # nonsensical but proves the term alone fires
        "ServiceNow Developer",
        "Systems Engineer III",
    ]:
        assert not matches_title_exclude(_job(title), DEFAULT_TITLE_EXCLUDE), title


def test_title_exclude_allows_entry_level_titles():
    for title in ["IT Support Technician", "Help Desk Technician II", "Desktop Support Analyst"]:
        assert matches_title_exclude(_job(title), DEFAULT_TITLE_EXCLUDE), title


def test_todays_cgs_federal_titles_rerun_through_tightened_filter():
    # Real titles discovered from Contact Government Services today --
    # none of these are genuine entry-level IT support roles, they only
    # matched because the discover-stage keyword check used to search the
    # whole description body. Most are rejected outright by title alone
    # now. "SQL DBA / Systems Analyst" is the one exception: "Analyst" is
    # deliberately ambiguous (per Wyatt's own example), and its real JD's
    # boilerplate accommodation text happens to contain "technical
    # support" -- so it still falls through to a scoring call, same as
    # before. That's an accepted tradeoff of the ambiguous-title design,
    # not a bug.
    rejected_titles = [
        "Drupal Developer",
        "eDiscovery Litigation Technologist (Top Secret Clearance Required)",
        "eDiscovery Technical Advisor (Top Secret Clearance Required)",
        "Legal Assistant",
        "Litigation Graphics Consultant",
        "Power BI Developer",
        "Relativity SME",
        "ServiceNow Developer",
        "Share Point Developer",
    ]
    for title in rejected_titles:
        job = _job(title, description="mentions technical support somewhere in a long JD")
        passes = matches_keywords(job, IT_KEYWORDS, DEFAULT_AMBIGUOUS_TITLES) and matches_title_exclude(
            job, DEFAULT_TITLE_EXCLUDE
        )
        assert not passes, title

    still_passes = _job(
        "SQL DBA / Systems Analyst", description="boilerplate accommodation text mentions technical support"
    )
    assert matches_keywords(still_passes, IT_KEYWORDS, DEFAULT_AMBIGUOUS_TITLES)
    assert matches_title_exclude(still_passes, DEFAULT_TITLE_EXCLUDE)


def test_dlh_intern_still_passes_tightened_filter():
    job = _job(
        "AI & Technology Support Intern (Job 1552)",
        description="Perform project-based technical support for federal programs.",
    )
    assert matches_keywords(job, IT_KEYWORDS, DEFAULT_AMBIGUOUS_TITLES)
    assert matches_title_exclude(job, DEFAULT_TITLE_EXCLUDE)


def test_bare_sr_excludes_as_whole_word_only():
    assert not matches_title_exclude(_job("Sr Application Analyst"), DEFAULT_TITLE_EXCLUDE)


def test_bare_sr_does_not_false_positive_mid_word():
    # Regression target for the whole-word fix: "Application Analyst I"
    # contains no "sr" token at all, but a naive substring check on "sr"
    # would be the kind of mid-word false positive this guards against.
    assert matches_title_exclude(_job("Application Analyst I"), DEFAULT_TITLE_EXCLUDE)


def test_pharmacy_informatics_analyst_not_excluded_by_bare_pharmacy():
    # Plain "Pharmacy" is in DEFAULT_TITLE_EXCLUDE (Dec 2026, to drop
    # "Pharmacy Support Tech"), but the override list ("Informatics")
    # still keeps real hospital IT roles like this one.
    assert matches_title_exclude(
        _job("Pharmacy Informatics Analyst"), DEFAULT_TITLE_EXCLUDE, DEFAULT_TITLE_EXCLUDE_OVERRIDE
    )


def test_nursing_support_technician_excluded():
    # The real Grady Health System false positive that started this --
    # matched "Support Technician" in it_keywords despite being a nursing
    # role, not an IT one.
    assert not matches_title_exclude(_job("Nursing Support Technician"), DEFAULT_TITLE_EXCLUDE)


def test_title_exclude_override_lets_real_it_roles_through_clinical_terms():
    for title in ["Application Analyst - Patient Access", "Nursing Informatics Analyst"]:
        assert matches_title_exclude(
            _job(title), DEFAULT_TITLE_EXCLUDE, DEFAULT_TITLE_EXCLUDE_OVERRIDE
        ), title


def test_title_exclude_override_never_bypasses_seniority_terms():
    for title in ["Sr Application Analyst - Patient Access", "Principal Application Analyst"]:
        assert not matches_title_exclude(
            _job(title), DEFAULT_TITLE_EXCLUDE, DEFAULT_TITLE_EXCLUDE_OVERRIDE
        ), title


def test_title_exclude_override_requires_an_actual_override_phrase():
    # "Patient Access Specialist" contains no override phrase at all
    # ("IT Specialist" isn't literally present) -- the clinical exclude
    # still applies.
    assert not matches_title_exclude(
        _job("Patient Access Specialist"), DEFAULT_TITLE_EXCLUDE, DEFAULT_TITLE_EXCLUDE_OVERRIDE
    )


# --- Hospital IT keywords (added Dec 2026) -------------------------------
# AI automation titles moved to their own track: see test_ai_track.py.

def _configured_it_keywords() -> list[str]:
    import yaml
    from pathlib import Path

    sources = yaml.safe_load((Path(__file__).parent.parent / "config" / "sources.yaml").read_text())
    return sources["keywords"]


def _passes(title: str, description: str = "") -> bool:
    job = _job(title, description=description)
    return matches_keywords(
        job, _configured_it_keywords(), DEFAULT_AMBIGUOUS_TITLES
    ) and matches_title_exclude(job, DEFAULT_TITLE_EXCLUDE, DEFAULT_TITLE_EXCLUDE_OVERRIDE)


def test_new_hospital_it_titles_pass():
    for title in [
        "Service Center Technician",
        "IS Technician II",
        "NOC Technician",
        "IT Analyst",
        "IT Analyst I - Revenue Cycle",
    ]:
        assert _passes(title), title


def test_state_of_georgia_it_titles_pass():
    # Real Team Georgia Careers titles (Dec 2026) the older keywords missed.
    for title in [
        "Systems Support Tech 1",
        "Information Technology Specialist",
        "Junior Systems Analyst",
        "IT Support Tech II",
    ]:
        assert _passes(title), title


def test_state_of_georgia_keywords_still_drop_senior_and_clinical_titles():
    for title in [
        "Senior Information Technology Specialist",
        "Systems Support Tech Supervisor",
        "Sterile Processing Support Tech",
    ]:
        assert not _passes(title), title


def test_filter_jobs_drops_hospital_support_techs_but_keeps_systems_support_tech():
    titles = [
        "Clinical Support Tech",
        "Clinical Support Technician",
        "Patient Support Tech II",
        "Patient Support Technician II",
        "Pharmacy Support Tech",
        "Pharmacy Support Technician",
        "Systems Support Tech 1",
        "Clinical Application Analyst",
        "Application Analyst - Patient Access",
    ]
    kept = filter_jobs(
        [_job(t) for t in titles],
        keywords=_configured_it_keywords(),
        location_filter=LocationFilterSettings(georgia_cities={"metro_atlanta": ["Atlanta"]}),
        ambiguous_titles=[],
        title_exclude=_configured_title_exclude(),
        title_exclude_override=DEFAULT_TITLE_EXCLUDE_OVERRIDE,
    )
    assert [j.title for j in kept] == [
        "Systems Support Tech 1",
        "Clinical Application Analyst",
        "Application Analyst - Patient Access",
    ]


def _configured_title_exclude() -> list[str]:
    # The live list from settings.yaml, so this test fails if the config
    # and the code defaults drift apart.
    import yaml
    from pathlib import Path

    settings = yaml.safe_load((Path(__file__).parent.parent / "config" / "settings.yaml").read_text())
    return settings["filters"]["title_exclude"]


def test_new_keywords_still_drop_senior_titles():
    for title in [
        "Senior IT Analyst",
        "IS Technician Supervisor",
        "NOC Technician Lead",
    ]:
        assert not _passes(title), title


def test_short_keywords_do_not_match_inside_other_words():
    # "IT Analyst" / "IS Technician" are short enough to hide inside
    # unrelated titles if matched as plain substrings.
    for title in ["Credit Analyst", "Audit Analyst", "Analysis Technician", "Surpass Coordinator"]:
        assert not matches_keywords(_job(title), _configured_it_keywords(), []), title


def test_existing_keywords_still_match_with_word_start_anchor():
    keywords = _configured_it_keywords()
    for title in ["IT Support Technicians", "Helpdesk Analyst", "Tier 1 Help Desk", "(IT Technician)"]:
        assert matches_keywords(_job(title), keywords, DEFAULT_AMBIGUOUS_TITLES), title


def test_filter_jobs_drops_credit_and_audit_analyst_but_keeps_it_analyst():
    # Goes through the real discover path (filter_jobs -> classify_track),
    # which has its own title check before matches_keywords.
    jobs = [_job(t) for t in ["Credit Analyst", "Audit Analyst", "IT Analyst I", "IS Technician"]]
    kept = filter_jobs(
        jobs,
        keywords=_configured_it_keywords(),
        location_filter=LocationFilterSettings(georgia_cities={"metro_atlanta": ["Atlanta"]}),
        ambiguous_titles=[],
        title_exclude=DEFAULT_TITLE_EXCLUDE,
        title_exclude_override=DEFAULT_TITLE_EXCLUDE_OVERRIDE,
    )
    assert [j.title for j in kept] == ["IT Analyst I", "IS Technician"]


def test_smartrecruiters_title_match_uses_word_start():
    from job_agent.discover.smartrecruiters import title_matches_keywords

    assert not title_matches_keywords("Credit Analyst", ["IT Analyst"])
    assert title_matches_keywords("IT Analyst II", ["IT Analyst"])


def test_client_support_systems_analyst_and_apprenticeship_titles_match():
    # Real USG and Kennesaw State titles, all missed before 2026-12-24.
    keywords = _configured_it_keywords()
    for title in [
        "IT Client Support Specialist",
        "Business Systems Analyst, Entry Level",
        "Information Technology Apprenticeship, Cyber Security",
    ]:
        assert matches_keywords(_job(title), keywords, []), title
    for title in ["Budget Analyst", "Payroll Analyst I", "Academic Program Support Specialist"]:
        assert not matches_keywords(_job(title), keywords, []), title


def test_customer_service_client_support_titles_do_not_match():
    keywords = _configured_it_keywords()
    for title in ["Client Support Specialist", "Client Support Representative", "Client Support Associate"]:
        assert not matches_keywords(_job(title), keywords, []), title
    for title in ["IT Client Support Specialist", "Client Support Technician"]:
        assert matches_keywords(_job(title), keywords, []), title
