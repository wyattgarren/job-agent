from __future__ import annotations

from job_agent.models import ATSType, Job, JobState, StateTransition


def test_job_roundtrip_and_state_transition(session):
    job = Job(
        ats_type=ATSType.GREENHOUSE,
        company="GitLab",
        title="IT Support Specialist",
        url="https://boards.greenhouse.io/gitlab/jobs/123",
        location="Remote",
        remote=True,
        description_raw="Help desk and network support role.",
    )
    session.add(job)
    session.commit()
    session.refresh(job)

    assert job.id is not None
    assert job.state == JobState.DISCOVERED

    transition = StateTransition(
        job_id=job.id,
        from_state=JobState.DISCOVERED,
        to_state=JobState.SCORED,
        reason="scored 80/100",
    )
    session.add(transition)
    job.state = JobState.SCORED
    job.score = 80
    session.add(job)
    session.commit()

    fetched = session.get(Job, job.id)
    assert fetched.state == JobState.SCORED
    assert fetched.score == 80
    assert len(fetched.transitions) == 1
    assert fetched.transitions[0].to_state == JobState.SCORED


def test_job_url_is_unique(session):
    url = "https://boards.greenhouse.io/gitlab/jobs/999"
    session.add(Job(ats_type=ATSType.GREENHOUSE, company="GitLab", title="A", url=url))
    session.commit()

    session.add(Job(ats_type=ATSType.GREENHOUSE, company="GitLab", title="B", url=url))
    try:
        session.commit()
        assert False, "expected a unique-constraint violation"
    except Exception:
        session.rollback()
