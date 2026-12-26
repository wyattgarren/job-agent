from __future__ import annotations

from pathlib import Path

from sqlmodel import select

import job_agent.tailor.pipeline as pipeline_module
from job_agent.config import Settings
from job_agent.models import ApplyMode, Application, ATSType, Job, JobState, JobTrack, StateTransition
from job_agent.tailor.render_pdf import ResumeRender

_SKILL_GROUP_LABELS = ["Systems", "Networking", "Scripting and tools", "Support"]


def _skill_groups(**by_label: list[str]) -> list[dict]:
    return [{"label": label, "skills": by_label.get(label, [])} for label in _SKILL_GROUP_LABELS]


MASTER = {
    "contact": {"name": "Wyatt Garren", "email": "w@example.com", "phone": "555", "location": "GA"},
    "summary": "MIS graduate with hands-on IT support experience.",
    "skills": [
        {"name": "Active Directory", "category": "Systems"},
        {"name": "Windows Server", "category": "Systems"},
        {"name": "DNS", "category": "Networking"},
        {"name": "Python", "category": "Scripting and tools"},
        {"name": "Ticketing", "category": "Support"},
    ],
    "education": [],
    "experience": [
        {
            "company": "Acme Corp",
            "title": "IT Support Intern",
            "location": "GA",
            "start_date": "2025-05",
            "end_date": "2025-08",
            "bullets": ["Managed network of 200+ devices using Active Directory."],
        }
    ],
    "certifications": [],
    "projects": [],
}

GOOD_CONTENT = {
    "summary": "MIS graduate with IT support background.",
    "skill_groups": _skill_groups(Systems=["Active Directory"]),
    "experience": [
        {
            "company": "Acme Corp",
            "title": "IT Support Intern",
            "bullets": ["Administered a 200+ device network leveraging Active Directory."],
        }
    ],
    "projects": [],
    "cover_letter": "I managed Active Directory for 200+ devices at Acme Corp.",
}

BAD_CONTENT = {
    "summary": "MIS graduate skilled in Kubernetes.",
    "skill_groups": _skill_groups(Systems=["Kubernetes"]),
    "experience": [{"company": "Acme Corp", "title": "IT Support Intern", "bullets": []}],
    "projects": [],
    "cover_letter": "",
}


class FakeTailorResult:
    def __init__(self, content, report, attempts=1):
        self.content = content
        self.report = report
        self.attempts = attempts


def _make_job(
    session, track: JobTrack = JobTrack.IT, url: str = "https://boards.greenhouse.io/gitlab/jobs/1"
) -> Job:
    job = Job(
        ats_type=ATSType.GREENHOUSE,
        company="GitLab",
        title="IT Support Technician",
        url=url,
        description_raw="Help desk and networking support.",
        state=JobState.SCORED,
        score=80,
        track=track,
    )
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def test_tailor_job_short_circuits_when_posting_confirmed_dead(session, monkeypatch, tmp_path):
    # expire_if_dead's own transition-to-EXPIRED behavior is covered in
    # tests/test_discover_liveness.py -- this only checks that tailor_job
    # respects its return value and never spends an LLM call once it's
    # confirmed gone.
    job = _make_job(session)
    monkeypatch.setattr(pipeline_module, "expire_if_dead", lambda session, settings, j: True)

    called = {"llm": False}
    monkeypatch.setattr(pipeline_module, "get_llm_client", lambda settings: called.update(llm=True))

    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    result = pipeline_module.tailor_job(session, settings, job)

    assert result is job
    assert called["llm"] is False


def test_tailor_job_success_writes_pdfs_and_moves_to_tailored(session, monkeypatch, tmp_path):
    job = _make_job(session)
    from job_agent.tailor.validator import validate_tailored_content

    report = validate_tailored_content(GOOD_CONTENT, MASTER)
    monkeypatch.setattr(
        pipeline_module, "tailor_with_retry", lambda *a, **k: FakeTailorResult(GOOD_CONTENT, report)
    )
    monkeypatch.setattr(pipeline_module, "get_llm_client", lambda settings: object())
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    result = pipeline_module.tailor_job(session, settings, job, master_resume=MASTER)

    assert result.state == JobState.TAILORED
    applications = session.exec(select(Application).where(Application.job_id == job.id)).all()
    assert len(applications) == 1
    app = applications[0]
    assert app.validator_passed is True
    assert app.resume_pdf_path and Path(app.resume_pdf_path).exists()
    assert app.cover_letter_pdf_path and Path(app.cover_letter_pdf_path).exists()

    transitions = session.exec(select(StateTransition).where(StateTransition.job_id == job.id)).all()
    assert transitions[-1].to_state == JobState.TAILORED


def test_tailor_job_validation_failure_moves_to_needs_human(session, monkeypatch, tmp_path):
    job = _make_job(session)
    from job_agent.tailor.validator import validate_tailored_content

    report = validate_tailored_content(BAD_CONTENT, MASTER)
    monkeypatch.setattr(
        pipeline_module, "tailor_with_retry", lambda *a, **k: FakeTailorResult(BAD_CONTENT, report)
    )
    monkeypatch.setattr(pipeline_module, "get_llm_client", lambda settings: object())
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    result = pipeline_module.tailor_job(session, settings, job, master_resume=MASTER)

    assert result.state == JobState.NEEDS_HUMAN
    app = session.exec(select(Application).where(Application.job_id == job.id)).all()[0]
    assert app.validator_passed is False
    assert app.resume_pdf_path is None


def test_tailor_job_manual_apply_success_goes_to_review_queue_with_account_note(
    session, monkeypatch, tmp_path
):
    job = _make_job(session)
    job.ats_type = ATSType.WORKDAY
    job.apply_mode = ApplyMode.MANUAL
    session.add(job)
    session.commit()

    from job_agent.tailor.validator import validate_tailored_content

    report = validate_tailored_content(GOOD_CONTENT, MASTER)
    monkeypatch.setattr(
        pipeline_module, "tailor_with_retry", lambda *a, **k: FakeTailorResult(GOOD_CONTENT, report)
    )
    monkeypatch.setattr(pipeline_module, "get_llm_client", lambda settings: object())
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    result = pipeline_module.tailor_job(session, settings, job, master_resume=MASTER)

    # Every job is applied to by hand now, so manual-apply sources land in
    # the same review queue as everything else.
    assert result.state == JobState.TAILORED
    transitions = session.exec(select(StateTransition).where(StateTransition.job_id == job.id)).all()
    assert transitions[-1].reason == "tailored in 1 attempt(s); Workday requires an account"
    app = session.exec(select(Application).where(Application.job_id == job.id)).all()[0]
    assert app.resume_pdf_path and Path(app.resume_pdf_path).exists()


def test_tailor_job_manual_apply_uses_explicit_per_source_reason(session, monkeypatch, tmp_path):
    job = _make_job(session)
    job.ats_type = ATSType.WORKDAY
    job.apply_mode = ApplyMode.MANUAL
    job.manual_apply_reason = "Some custom reason"
    session.add(job)
    session.commit()

    from job_agent.tailor.validator import validate_tailored_content

    report = validate_tailored_content(GOOD_CONTENT, MASTER)
    monkeypatch.setattr(
        pipeline_module, "tailor_with_retry", lambda *a, **k: FakeTailorResult(GOOD_CONTENT, report)
    )
    monkeypatch.setattr(pipeline_module, "get_llm_client", lambda settings: object())
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    result = pipeline_module.tailor_job(session, settings, job, master_resume=MASTER)

    assert result.state == JobState.TAILORED
    transitions = session.exec(select(StateTransition).where(StateTransition.job_id == job.id)).all()
    assert transitions[-1].reason == "tailored in 1 attempt(s); Some custom reason"


def test_tailor_job_manual_apply_validation_failure_keeps_validation_reason(
    session, monkeypatch, tmp_path
):
    job = _make_job(session)
    job.ats_type = ATSType.WORKDAY
    job.apply_mode = ApplyMode.MANUAL
    session.add(job)
    session.commit()

    from job_agent.tailor.validator import validate_tailored_content

    report = validate_tailored_content(BAD_CONTENT, MASTER)
    monkeypatch.setattr(
        pipeline_module, "tailor_with_retry", lambda *a, **k: FakeTailorResult(BAD_CONTENT, report)
    )
    monkeypatch.setattr(pipeline_module, "get_llm_client", lambda settings: object())
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    result = pipeline_module.tailor_job(session, settings, job, master_resume=MASTER)

    assert result.state == JobState.NEEDS_HUMAN
    transitions = session.exec(select(StateTransition).where(StateTransition.job_id == job.id)).all()
    assert transitions[-1].reason.startswith("tailored content failed no-fabrication validation twice")
    assert "Kubernetes" in transitions[-1].reason  # names what was flagged


def test_tailor_job_llm_failure_moves_to_needs_human(session, monkeypatch, tmp_path):
    job = _make_job(session)
    monkeypatch.setattr(
        pipeline_module, "tailor_with_retry", lambda *a, **k: FakeTailorResult(None, None)
    )
    monkeypatch.setattr(pipeline_module, "get_llm_client", lambda settings: object())
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    result = pipeline_module.tailor_job(session, settings, job, master_resume=MASTER)

    assert result.state == JobState.NEEDS_HUMAN


def test_tailor_job_passes_projects_first_for_it_and_ai_tracks_and_not_for_sales(session, monkeypatch, tmp_path):
    from job_agent.tailor.validator import validate_tailored_content

    seen_kwargs = {}
    real_render = pipeline_module.render_resume_pdf_one_page

    def spy_render(content, master, path, projects_first=False, featured=None):
        seen_kwargs["projects_first"] = projects_first
        return real_render(content, master, path, projects_first=projects_first)

    monkeypatch.setattr(pipeline_module, "render_resume_pdf_one_page", spy_render)
    monkeypatch.setattr(pipeline_module, "get_llm_client", lambda settings: object())
    report = validate_tailored_content(GOOD_CONTENT, MASTER)
    monkeypatch.setattr(
        pipeline_module, "tailor_with_retry", lambda *a, **k: FakeTailorResult(GOOD_CONTENT, report)
    )
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    it_job = _make_job(session, track=JobTrack.IT)
    pipeline_module.tailor_job(session, settings, it_job, master_resume=MASTER)
    assert seen_kwargs["projects_first"] is True

    sales_job = _make_job(
        session, track=JobTrack.SALES, url="https://boards.greenhouse.io/gitlab/jobs/2"
    )
    pipeline_module.tailor_job(session, settings, sales_job, master_resume=MASTER)
    assert seen_kwargs["projects_first"] is False

    ai_job = _make_job(session, track=JobTrack.AI, url="https://boards.greenhouse.io/gitlab/jobs/3")
    pipeline_module.tailor_job(session, settings, ai_job, master_resume=MASTER)
    assert seen_kwargs["projects_first"] is True


def test_tailor_job_makes_no_llm_call_when_master_skills_lack_categories(session, monkeypatch):
    class NeverCalledLLM:
        calls = 0

        def complete(self, *args, **kwargs):
            NeverCalledLLM.calls += 1
            raise AssertionError("the LLM must not be called")

    monkeypatch.setattr(pipeline_module, "get_llm_client", lambda settings: NeverCalledLLM())
    master = {**MASTER, "skills": [*MASTER["skills"], {"name": "Windows", "category": None}]}

    job = pipeline_module.tailor_job(session, Settings(), _make_job(session), master_resume=master)

    assert NeverCalledLLM.calls == 0
    assert job.state == JobState.NEEDS_HUMAN
    last = session.exec(select(StateTransition).where(StateTransition.job_id == job.id)).all()[-1]
    assert last.reason == "master_resume.yaml skills need categories (see README)"


def test_tailor_job_flags_needs_human_when_resume_overflows_one_page(session, monkeypatch, tmp_path):
    from job_agent.tailor.validator import validate_tailored_content

    job = _make_job(session)
    report = validate_tailored_content(GOOD_CONTENT, MASTER)
    monkeypatch.setattr(
        pipeline_module, "tailor_with_retry", lambda *a, **k: FakeTailorResult(GOOD_CONTENT, report)
    )
    monkeypatch.setattr(pipeline_module, "get_llm_client", lambda settings: object())

    def fake_render(content, master, path, projects_first=False, featured=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-fake")
        return ResumeRender(path=path, pages=2, layout="tight", trimmed=["everything possible"], content=content)

    monkeypatch.setattr(pipeline_module, "render_resume_pdf_one_page", fake_render)
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    result = pipeline_module.tailor_job(session, settings, job, master_resume=MASTER)

    assert result.state == JobState.NEEDS_HUMAN
    app = session.exec(select(Application).where(Application.job_id == job.id)).all()[0]
    assert app.validator_passed is True
    assert app.resume_pdf_path and Path(app.resume_pdf_path).exists()
    assert app.cover_letter_pdf_path is None
    transitions = session.exec(select(StateTransition).where(StateTransition.job_id == job.id)).all()
    assert "even after trimming" in transitions[-1].reason
