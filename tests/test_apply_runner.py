from __future__ import annotations

import json

import job_agent.apply.runner as runner_module
from job_agent.apply.base import FormFiller, PrefillResult, ScreeningQuestion
from job_agent.config import Settings
from job_agent.models import ATSType, Application, Job, JobState

MASTER = {"contact": {"name": "Wyatt Garren", "email": "w@example.com"}}


class FakePage:
    def __init__(self, blocked: bool = False):
        self.blocked = blocked
        self.screenshots = []

    def goto(self, url, wait_until=None, timeout=None):
        pass

    def screenshot(self, path, full_page=True):
        self.screenshots.append(path)
        with open(path, "wb") as f:
            f.write(b"fake-png-bytes")


class FakeBrowser:
    def __init__(self, page):
        self._page = page

    def new_page(self, user_agent=None):
        return self._page

    def close(self):
        pass


class FakeChromium:
    def __init__(self, page):
        self._page = page

    def launch(self, headless=True):
        return FakeBrowser(self._page)


class FakePlaywrightContext:
    def __init__(self, page):
        self.chromium = FakeChromium(page)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeFormFiller(FormFiller):
    def __init__(self, questions=None, raise_error=False):
        self._questions = questions or []
        self._raise_error = raise_error

    def prefill(self, page, job, master_resume, resume_pdf_path, cover_letter_pdf_path, llm):
        if self._raise_error:
            raise RuntimeError("selector not found")
        return PrefillResult(screening_questions=self._questions)

    def submit(self, page, job):
        raise NotImplementedError


def _make_job(session) -> Job:
    job = Job(
        ats_type=ATSType.GREENHOUSE,
        company="GitLab",
        title="IT Support Technician",
        url="https://boards.greenhouse.io/gitlab/jobs/1",
        description_raw="desc",
        state=JobState.TAILORED,
        score=80,
    )
    session.add(job)
    session.commit()
    session.refresh(job)
    application = Application(job_id=job.id, resume_pdf_path="r.pdf", cover_letter_pdf_path="c.pdf")
    session.add(application)
    session.commit()
    return job


def test_prefill_job_detects_captcha_and_moves_to_needs_human(session, monkeypatch, tmp_path):
    job = _make_job(session)
    page = FakePage(blocked=True)
    monkeypatch.setattr(runner_module, "sync_playwright", lambda: FakePlaywrightContext(page))
    monkeypatch.setattr(runner_module, "detect_blocking_obstacle", lambda p: "CAPTCHA detected (recaptcha)")
    monkeypatch.setattr(runner_module, "load_master_resume", lambda: MASTER)
    monkeypatch.setattr(runner_module, "get_llm_client", lambda settings: object())
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    result = runner_module.prefill_job(session, settings, job, headless=True)

    assert result.state == JobState.NEEDS_HUMAN


def test_prefill_job_success_moves_to_pending_approval(session, monkeypatch, tmp_path):
    job = _make_job(session)
    page = FakePage()
    monkeypatch.setattr(runner_module, "sync_playwright", lambda: FakePlaywrightContext(page))
    monkeypatch.setattr(runner_module, "detect_blocking_obstacle", lambda p: None)
    monkeypatch.setattr(runner_module, "load_master_resume", lambda: MASTER)
    monkeypatch.setattr(runner_module, "get_llm_client", lambda settings: object())
    questions = [ScreeningQuestion(field_id="q1", question_text="LinkedIn?", answer="x", answered_by="profile")]
    monkeypatch.setitem(runner_module.FORM_FILLERS, ATSType.GREENHOUSE, FakeFormFiller(questions=questions))
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    result = runner_module.prefill_job(session, settings, job, headless=True)

    assert result.state == JobState.PENDING_APPROVAL
    from sqlmodel import select

    app = session.exec(select(Application).where(Application.job_id == job.id)).all()[0]
    saved_questions = json.loads(app.screening_answers_json)
    assert saved_questions[0]["question_text"] == "LinkedIn?"
    assert app.screenshots_dir


def test_prefill_job_unexpected_error_moves_to_needs_human(session, monkeypatch, tmp_path):
    job = _make_job(session)
    page = FakePage()
    monkeypatch.setattr(runner_module, "sync_playwright", lambda: FakePlaywrightContext(page))
    monkeypatch.setattr(runner_module, "detect_blocking_obstacle", lambda p: None)
    monkeypatch.setattr(runner_module, "load_master_resume", lambda: MASTER)
    monkeypatch.setattr(runner_module, "get_llm_client", lambda settings: object())
    monkeypatch.setitem(
        runner_module.FORM_FILLERS, ATSType.GREENHOUSE, FakeFormFiller(raise_error=True)
    )
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    result = runner_module.prefill_job(session, settings, job, headless=True)

    assert result.state == JobState.NEEDS_HUMAN


def test_prefill_job_no_application_moves_to_needs_human(session, monkeypatch, tmp_path):
    job = Job(
        ats_type=ATSType.GREENHOUSE,
        company="GitLab",
        title="IT Support Technician",
        url="https://boards.greenhouse.io/gitlab/jobs/2",
        description_raw="desc",
        state=JobState.TAILORED,
        score=80,
    )
    session.add(job)
    session.commit()
    session.refresh(job)
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    result = runner_module.prefill_job(session, settings, job, headless=True)

    assert result.state == JobState.NEEDS_HUMAN
