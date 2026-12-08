from __future__ import annotations

from job_agent.config import DEFAULT_AMBIGUOUS_TITLES, DEFAULT_TITLE_EXCLUDE
from job_agent.discover.base import RawJob
from job_agent.discover.filters import matches_keywords, matches_title_exclude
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
