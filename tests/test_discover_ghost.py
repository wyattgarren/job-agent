from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import select

from job_agent.config import GhostFilterSettings, Settings
from job_agent.discover import pipeline as pipeline_module
from job_agent.discover.base import RawJob
from job_agent.discover.ghost import (
    check_red_flags,
    collapse_reposts,
    is_too_old,
    parse_posted_at,
    stale_board_reason,
)
from job_agent.models import ATSType, Job, JobState

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
LONG_DESCRIPTION = (
    "Provide desktop and help desk support for 300 staff across two Atlanta offices. "
    "Image laptops, manage Active Directory accounts, and resolve tickets in ServiceNow. "
) * 4


def _job(
    suffix: str = "1",
    *,
    title: str = "Help Desk Technician",
    description: str = LONG_DESCRIPTION,
    posted_at: datetime | None = NOW - timedelta(days=3),
    company: str = "Acme",
) -> RawJob:
    return RawJob(
        external_id=suffix,
        ats_type=ATSType.GREENHOUSE,
        company=company,
        title=title,
        url=f"https://boards.greenhouse.io/acme/jobs/{suffix}",
        location="Remote",
        remote=True,
        description_raw=description,
        posted_at=posted_at,
    )


# --- parse_posted_at -------------------------------------------------------


@pytest.mark.parametrize(
    "value, expected",
    [
        ("2015-11-09T23:22:54.000Z", datetime(2015, 11, 9, 23, 22, 54, tzinfo=UTC)),  # SmartRecruiters
        ("2026-12-01T12:23:50-05:00", datetime(2026, 12, 1, 17, 23, 50, tzinfo=UTC)),  # Greenhouse
        ("2026-12-01T15:00:00.000+00:00", datetime(2026, 12, 1, 15, 0, tzinfo=UTC)),  # Ashby
        ("2026-11-20T00:00:00.0000", datetime(2026, 11, 20, tzinfo=UTC)),  # USAJobs
        ("2025-11-20", datetime(2025, 11, 20, tzinfo=UTC)),  # Workday startDate
        (1764547200000, datetime(2025, 12, 1, tzinfo=UTC)),  # Lever epoch ms
    ],
)
def test_parse_posted_at_reads_each_source_format(value, expected):
    assert parse_posted_at(value) == expected


def test_parse_posted_at_reads_workday_relative_text():
    def days_ago(text):
        return round((datetime.now(UTC) - parse_posted_at(text)).total_seconds() / 86400)

    assert days_ago("Posted 5 Days Ago") == 5
    assert days_ago("Posted Today") == 0
    assert days_ago("Posted Yesterday") == 1


@pytest.mark.parametrize("value", [None, "", "Posted 30+ Days Ago", "not a date", True, {"x": 1}])
def test_parse_posted_at_unknown_is_none(value):
    assert parse_posted_at(value) is None


# --- age and stale boards --------------------------------------------------


def test_is_too_old_drops_only_dated_postings_past_the_cutoff():
    assert is_too_old(_job(posted_at=NOW - timedelta(days=61)), NOW, 60)
    assert not is_too_old(_job(posted_at=NOW - timedelta(days=60)), NOW, 60)
    assert not is_too_old(_job(posted_at=None), NOW, 60)


def test_stale_board_flags_a_board_whose_newest_posting_is_ancient():
    jobs = [
        _job("1", posted_at=datetime(2015, 11, 9, tzinfo=UTC)),
        _job("2", posted_at=datetime(2017, 9, 14, tzinfo=UTC)),
        _job("3", posted_at=None),
    ]
    reason = stale_board_reason(jobs, NOW, 90)
    assert reason is not None
    assert "2017-09-14" in reason
    assert "3 postings" in reason


def test_stale_board_not_flagged_with_one_recent_posting_or_no_dates():
    jobs = [_job("1", posted_at=datetime(2017, 1, 1, tzinfo=UTC)), _job("2", posted_at=NOW)]
    assert stale_board_reason(jobs, NOW, 90) is None
    assert stale_board_reason([_job(posted_at=None)], NOW, 90) is None
    assert stale_board_reason([], NOW, 90) is None


# --- repost collapse -------------------------------------------------------


def test_collapse_reposts_keeps_newest_copy_of_the_same_text():
    old = _job("1", posted_at=NOW - timedelta(days=20))
    new = _job("2", title="  HELP desk technician ", posted_at=NOW - timedelta(days=1))
    other = _job("3", title="Desktop Support")
    kept, dropped = collapse_reposts([old, new, other], set())
    assert [j.external_id for j in kept] == ["2", "3"]
    assert dropped == 1


def test_collapse_reposts_drops_a_repost_already_in_the_db():
    from job_agent.discover.ghost import repost_key

    job = _job("9")
    kept, dropped = collapse_reposts([job], {repost_key(job.company, job.title, job.description_raw)})
    assert kept == [] and dropped == 1


def test_collapse_reposts_never_merges_postings_without_a_description():
    kept, dropped = collapse_reposts([_job("1", description=""), _job("2", description="")], set())
    assert len(kept) == 2 and dropped == 0


# --- red flags --------------------------------------------------------------


def test_scam_phrase_is_a_hard_drop():
    job = _job(description=LONG_DESCRIPTION + " You will interview via Telegram with our HR team.")
    result = check_red_flags(job, GhostFilterSettings())
    assert result.hard == "scam phrase: 'interview via telegram'"


def test_freemail_contact_warns_by_default_and_drops_when_configured():
    job = _job(description=LONG_DESCRIPTION + " Send resumes to hiring.acme@gmail.com")
    default = check_red_flags(job, GhostFilterSettings())
    assert default.hard is None
    assert default.soft == ["personal email contact (gmail)", "no pay listed"]
    strict = check_red_flags(job, GhostFilterSettings(reject_freemail_contact=True))
    assert strict.hard == "personal email contact (gmail)"


def test_bare_whatsapp_mention_only_warns():
    job = _job(description=LONG_DESCRIPTION + " Support users over email, phone and WhatsApp. $22/hr.")
    result = check_red_flags(job, GhostFilterSettings())
    assert result.hard is None
    assert result.soft == ["phrase: whatsapp"]


def test_ask_it_style_posting_gets_soft_warnings():
    # Shape of jobs.smartrecruiters.com/AskITConsulting/87096258: short
    # text, recruiter email written as name<at>domain, no pay.
    job = _job(
        description="Provide technical assistance to computer users. "
        "please email me at ryan<at>askitc.com"
    )
    result = check_red_flags(job, GhostFilterSettings())
    assert result.hard is None
    assert result.soft == ["obfuscated recruiter email", "very short description", "no pay listed"]


def test_clean_posting_has_no_flags_even_without_pay():
    result = check_red_flags(_job(), GhostFilterSettings())
    assert result.hard is None and result.soft == []


# --- pipeline ----------------------------------------------------------------


class _FakeFetcher:
    def __init__(self, jobs):
        self._jobs = jobs

    def fetch_jobs(self, source_cfg):
        return self._jobs


def _run(session, monkeypatch, jobs, settings=None):
    pipeline_module.reset_backoff()
    monkeypatch.setattr(pipeline_module, "FETCHERS", {ATSType.GREENHOUSE: lambda: _FakeFetcher(jobs)})
    monkeypatch.setattr(
        pipeline_module,
        "load_sources",
        lambda: {"sources": [{"ats": "greenhouse", "name": "Acme", "keywords": ["help desk", "desktop"]}]},
    )
    return pipeline_module.run_discovery(session, settings or Settings(rate_limit_seconds=0))


def _fresh(days: int) -> datetime:
    return datetime.now(UTC) - timedelta(days=days)


def test_pipeline_drops_old_scam_and_repost_and_stores_flags(session, monkeypatch):
    jobs = [
        _job("old", posted_at=_fresh(400)),
        _job("new", posted_at=_fresh(2)),
        _job("repost", posted_at=_fresh(9)),
        _job("scam", title="Desktop Support", posted_at=_fresh(1),
             description=LONG_DESCRIPTION + " There is a $50 training fee."),
        _job("warn", title="Desktop Support Tech", posted_at=None,
             description="Fix PCs. Email bob(at)staffco.com"),
    ]
    discovered = _run(session, monkeypatch, jobs)

    assert sorted(j.external_id for j in discovered) == ["new", "warn"]
    stored = {j.external_id: j for j in session.exec(select(Job)).all()}
    assert stored["new"].posted_at is not None
    assert stored["new"].ghost_flag_list == []
    assert "obfuscated recruiter email" in stored["warn"].ghost_flag_list


def test_pipeline_skips_a_stale_board_and_reports_it(session, monkeypatch):
    jobs = [_job("1", posted_at=datetime(2017, 9, 14, tzinfo=UTC))]
    discovered = _run(session, monkeypatch, jobs)

    assert discovered == []
    stale = pipeline_module.get_stale_boards()
    assert len(stale) == 1 and stale[0].startswith("Acme looks abandoned")


@pytest.mark.parametrize(
    "state, expired",
    [
        (JobState.DISCOVERED, True),
        (JobState.SCORED, True),
        # Already has a tailored resume / prefilled form / your input:
        # kept until the posting is actually delisted.
        (JobState.TAILORED, False),
        (JobState.PENDING_APPROVAL, False),
        (JobState.APPROVED, False),
        (JobState.NEEDS_HUMAN, False),
    ],
)
def test_pipeline_age_expiry_only_touches_untailored_jobs(session, monkeypatch, state, expired):
    raw = _job("1", posted_at=_fresh(90))
    session.add(Job(external_id="1", ats_type=ATSType.GREENHOUSE, company="Acme", title=raw.title,
                    url=raw.url, state=state))
    session.commit()
    # One fresh posting keeps the board itself from counting as stale.
    _run(session, monkeypatch, [raw, _job("3", title="Desktop Support", posted_at=_fresh(1))])

    stored = session.exec(select(Job).where(Job.external_id == "1")).one()
    assert (stored.state == JobState.EXPIRED) is expired
    if not expired:
        assert stored.state == state


def test_pipeline_relisting_after_expiry_is_not_a_repost(session, monkeypatch):
    old = _job("old")
    session.add(Job(external_id="old", ats_type=ATSType.GREENHOUSE, company="Acme", title=old.title,
                    url="https://boards.greenhouse.io/acme/jobs/gone", description_raw=old.description_raw,
                    state=JobState.EXPIRED))
    session.add(Job(external_id="live", ats_type=ATSType.GREENHOUSE, company="Acme", title="Desktop Support",
                    url="https://boards.greenhouse.io/acme/jobs/live", description_raw=old.description_raw,
                    state=JobState.SCORED))
    session.commit()
    discovered = _run(session, monkeypatch, [
        _job("relist", posted_at=_fresh(1)),
        _job("dupe", title="Desktop Support", posted_at=_fresh(1)),
        _job("live", title="Desktop Support", posted_at=_fresh(1)),
    ])
    # "relist" matches only an EXPIRED job, so it's new; "dupe" repeats a
    # live one. ("live" is the same URL, deduped before the ghost check.)
    assert [j.external_id for j in discovered] == ["relist"]


def test_pipeline_repost_check_covers_every_company_in_the_batch(session, monkeypatch):
    # USAJobs-style batch: one fetch, many agencies as `company`.
    session.add(Job(external_id="x", ats_type=ATSType.GREENHOUSE, company="Agency B", title="Help Desk Technician",
                    url="https://boards.greenhouse.io/b/jobs/x", description_raw=LONG_DESCRIPTION,
                    state=JobState.SCORED))
    session.commit()
    discovered = _run(session, monkeypatch, [
        _job("a1", company="Agency A", posted_at=_fresh(1)),
        _job("b1", company="Agency B", posted_at=_fresh(1)),
    ])
    assert [j.external_id for j in discovered] == ["a1"]


def test_pipeline_ghost_filter_can_be_turned_off(session, monkeypatch):
    settings = Settings(rate_limit_seconds=0)
    settings.filters.ghost.enabled = False
    discovered = _run(session, monkeypatch, [_job("old", posted_at=datetime(2015, 1, 1, tzinfo=UTC))], settings)
    assert [j.external_id for j in discovered] == ["old"]


def test_retire_source_expires_only_unapplied_jobs(session):
    for i, state in enumerate([JobState.SCORED, JobState.APPLIED, JobState.REJECTED, JobState.NEEDS_HUMAN]):
        session.add(Job(external_id=str(i), ats_type=ATSType.SMARTRECRUITERS, company="Ask IT Consulting",
                        title="Help Desk", url=f"https://jobs.smartrecruiters.com/AskITConsulting/{i}",
                        state=state))
    session.add(Job(external_id="x", ats_type=ATSType.GREENHOUSE, company="Acme", title="Help Desk",
                    url="https://boards.greenhouse.io/acme/jobs/x", state=JobState.SCORED))
    session.commit()

    assert pipeline_module.retire_source(session, Settings(), "Ask IT Consulting") == 2
    states = {j.external_id: j.state for j in session.exec(select(Job)).all()}
    assert states == {
        "0": JobState.EXPIRED,
        "1": JobState.APPLIED,
        "2": JobState.REJECTED,
        "3": JobState.EXPIRED,
        "x": JobState.SCORED,
    }


# --- fetchers read the posted date --------------------------------------------


def test_fetchers_carry_the_posted_date():
    from job_agent.config import LocationFilterSettings
    from job_agent.discover.ashby import AshbyFetcher
    from job_agent.discover.greenhouse import GreenhouseFetcher
    from job_agent.discover.lever import LeverFetcher
    from job_agent.discover.smartrecruiters import SmartRecruitersFetcher
    from job_agent.discover.usajobs import UsaJobsFetcher

    gh = GreenhouseFetcher._to_raw_job(
        {"id": 1, "title": "IT", "absolute_url": "https://x/1", "content": "",
         "first_published": "2026-11-01T09:00:00-05:00", "updated_at": "2026-12-10T09:00:00-05:00"},
        "Acme",
    )
    assert gh.posted_at == datetime(2026, 11, 1, 14, 0, tzinfo=UTC)

    gh_fallback = GreenhouseFetcher._to_raw_job(
        {"id": 1, "title": "IT", "absolute_url": "https://x/1", "updated_at": "2026-12-10T09:00:00Z"}, "Acme"
    )
    assert gh_fallback.posted_at == datetime(2026, 12, 10, 9, 0, tzinfo=UTC)

    lever = LeverFetcher._to_raw_job(
        {"id": "a", "text": "IT", "hostedUrl": "https://x/a", "createdAt": 1764547200000}, "Acme"
    )
    assert lever.posted_at == datetime(2025, 12, 1, tzinfo=UTC)

    ashby = AshbyFetcher._to_raw_job(
        {"id": "b", "title": "IT", "jobUrl": "https://x/b", "publishedAt": "2026-12-01T15:00:00.000+00:00"},
        "Acme",
    )
    assert ashby.posted_at == datetime(2026, 12, 1, 15, 0, tzinfo=UTC)

    sr = SmartRecruitersFetcher._to_raw_job(
        {"id": "87096258", "name": "Helpdesk Technician", "releasedDate": "2015-11-09T23:22:54.000Z"},
        "Ask IT Consulting", "AskITConsulting", "",
    )
    assert sr.posted_at == datetime(2015, 11, 9, 23, 22, 54, tzinfo=UTC)

    usa = UsaJobsFetcher._to_raw_job(
        {"MatchedObjectId": "9", "MatchedObjectDescriptor": {
            "PositionURI": "https://usajobs.gov/9", "PositionTitle": "IT Specialist",
            "PublicationStartDate": "2026-11-20T00:00:00.0000"}},
        remote=True, location_filter=LocationFilterSettings(),
    )
    assert usa.posted_at == datetime(2026, 11, 20, tzinfo=UTC)
