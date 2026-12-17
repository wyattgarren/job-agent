from __future__ import annotations

import json
from dataclasses import asdict

import job_agent.apply.runner as runner_module
from job_agent.apply.base import FormFiller, PrefillResult, ScreeningQuestion
from job_agent.config import Settings
from job_agent.models import Application, ATSType, Job, JobState

MASTER = {"contact": {"name": "Wyatt Garren", "email": "w@example.com"}}


class FakePage:
    def __init__(self, blocked: bool = False):
        self.blocked = blocked
        self.screenshots = []
        self.goto_calls = []
        self.wait_for_load_state_calls = []

    def goto(self, url, wait_until=None, timeout=None):
        self.goto_calls.append(wait_until)

    def screenshot(self, path, full_page=True):
        self.screenshots.append(path)
        with open(path, "wb") as f:
            f.write(b"fake-png-bytes")

    def wait_for_load_state(self, state=None, timeout=None):
        self.wait_for_load_state_calls.append(state)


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

    def launch(self, headless=True, env=None):
        return FakeBrowser(self._page)


class FakePlaywrightContext:
    def __init__(self, page):
        self.chromium = FakeChromium(page)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeFormFiller(FormFiller):
    def __init__(self, questions=None, raise_error=False, raise_on_submit=False):
        self._questions = questions or []
        self._raise_error = raise_error
        self._raise_on_submit = raise_on_submit
        self.submit_called = False
        self.refill_called_with = None

    def prefill(
        self, page, job, master_resume, resume_pdf_path, cover_letter_pdf_path, llm,
        standard_answers=None,
    ):
        self.standard_answers_received = standard_answers
        if self._raise_error:
            raise RuntimeError("selector not found")
        return PrefillResult(screening_questions=self._questions)

    def refill_from_saved(
        self, page, job, master_resume, resume_pdf_path, cover_letter_pdf_path, screening_questions
    ):
        self.refill_called_with = screening_questions

    def submit(self, page, job):
        self.submit_called = True
        if self._raise_on_submit:
            raise RuntimeError("could not find submit button")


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


def test_prefill_job_short_circuits_when_posting_confirmed_dead(session, monkeypatch, tmp_path):
    job = _make_job(session)
    monkeypatch.setattr(runner_module, "expire_if_dead", lambda session, settings, j: True)
    monkeypatch.setattr(
        runner_module, "sync_playwright",
        lambda: (_ for _ in ()).throw(AssertionError("must not open a browser for a dead posting")),
    )
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    result = runner_module.prefill_job(session, settings, job, headless=True)

    assert result is job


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
    # Regression: "networkidle" never settles on boards with a persistent
    # background connection (chat widget, analytics beacon), which
    # misroutes real, submittable applications to NEEDS_HUMAN.
    assert page.goto_calls == ["load"]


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


def test_prefill_job_headless_captcha_does_not_hold_session_open(session, monkeypatch, tmp_path):
    # The normal autonomous loop always runs prefill headless -- there's
    # no visible window to hold open, so it must close immediately like
    # before and never spin up a held session.
    held_calls = []
    monkeypatch.setattr(runner_module, "open_and_hold", lambda *a, **k: held_calls.append((a, k)))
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
    assert held_calls == []


def test_prefill_job_headed_captcha_holds_session_open(session, monkeypatch, tmp_path):
    # A manual `--headed` prefill run (or a future headed single-job
    # action) genuinely has a visible window -- CAPTCHA/"any other
    # error" must hold it open rather than closing it.
    held_calls = []
    monkeypatch.setattr(runner_module, "open_and_hold", lambda *a, **k: held_calls.append((a, k)))
    job = _make_job(session)
    page = FakePage(blocked=True)
    monkeypatch.setattr(runner_module, "sync_playwright", lambda: FakePlaywrightContext(page))
    monkeypatch.setattr(runner_module, "detect_blocking_obstacle", lambda p: "CAPTCHA detected (recaptcha)")
    monkeypatch.setattr(runner_module, "load_master_resume", lambda: MASTER)
    monkeypatch.setattr(runner_module, "get_llm_client", lambda settings: object())
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    result = runner_module.prefill_job(session, settings, job, headless=False)

    assert result.state == JobState.NEEDS_HUMAN
    assert len(held_calls) == 1
    assert held_calls[0][0][0] == job.id


def test_prefill_job_headed_unexpected_error_holds_session_open(session, monkeypatch, tmp_path):
    held_calls = []
    monkeypatch.setattr(runner_module, "open_and_hold", lambda *a, **k: held_calls.append((a, k)))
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

    result = runner_module.prefill_job(session, settings, job, headless=False)

    assert result.state == JobState.NEEDS_HUMAN
    assert len(held_calls) == 1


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


def _make_approved_job(session, screening_questions=None) -> Job:
    job = Job(
        ats_type=ATSType.GREENHOUSE,
        company="GitLab",
        title="IT Support Technician",
        url="https://boards.greenhouse.io/gitlab/jobs/1",
        description_raw="desc",
        state=JobState.APPROVED,
        score=80,
    )
    session.add(job)
    session.commit()
    session.refresh(job)
    application = Application(
        job_id=job.id,
        resume_pdf_path="r.pdf",
        cover_letter_pdf_path="c.pdf",
        screening_answers_json=json.dumps([asdict(q) for q in (screening_questions or [])]),
    )
    session.add(application)
    session.commit()
    return job


def test_submit_job_short_circuits_when_posting_confirmed_dead(session, monkeypatch, tmp_path):
    job = _make_approved_job(session)
    monkeypatch.setattr(runner_module, "expire_if_dead", lambda session, settings, j: True)
    monkeypatch.setattr(
        runner_module, "sync_playwright",
        lambda: (_ for _ in ()).throw(AssertionError("must not open a browser for a dead posting")),
    )
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    result = runner_module.submit_job(session, settings, job)

    assert result is job


def test_submit_job_rejects_non_approved_job(session, monkeypatch, tmp_path):
    job = _make_approved_job(session)
    job.state = JobState.TAILORED
    session.add(job)
    session.commit()
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    result = runner_module.submit_job(session, settings, job)

    assert result.state == JobState.NEEDS_HUMAN


def test_submit_job_blocks_on_unanswered_required_question(session, monkeypatch, tmp_path):
    # Submit always runs headed, so the NEEDS_HUMAN branches here must
    # hold a fresh session open rather than just closing -- spy on
    # open_and_hold (never launch a real browser from the test suite).
    held_calls = []
    monkeypatch.setattr(
        runner_module, "open_and_hold", lambda *a, **k: held_calls.append((a, k))
    )
    questions = [ScreeningQuestion(field_id="q1", question_text="Visa sponsorship?", requires_human=True)]
    job = _make_approved_job(session, screening_questions=questions)
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    result = runner_module.submit_job(session, settings, job)

    assert result.state == JobState.NEEDS_HUMAN
    assert len(held_calls) == 1
    held_args = held_calls[0][0]
    assert held_args[0] == job.id
    assert held_args[1] == job.url


def test_submit_job_success_moves_to_applied(session, monkeypatch, tmp_path):
    job = _make_approved_job(session)
    page = FakePage()
    monkeypatch.setattr(runner_module, "sync_playwright", lambda: FakePlaywrightContext(page))
    monkeypatch.setattr(runner_module, "detect_blocking_obstacle", lambda p: None)
    monkeypatch.setattr(runner_module, "load_master_resume", lambda: MASTER)
    filler = FakeFormFiller()
    monkeypatch.setitem(runner_module.FORM_FILLERS, ATSType.GREENHOUSE, filler)
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    result = runner_module.submit_job(session, settings, job)

    assert result.state == JobState.APPLIED
    assert filler.submit_called

    from sqlmodel import select

    app = session.exec(select(Application).where(Application.job_id == job.id)).all()[0]
    assert app.submitted_at is not None
    assert app.confirmation_screenshot_path
    assert page.goto_calls == ["load"]
    assert page.wait_for_load_state_calls == ["load"]


def test_submit_job_captcha_blocks_submit(session, monkeypatch, tmp_path):
    held_calls = []
    monkeypatch.setattr(
        runner_module, "open_and_hold", lambda *a, **k: held_calls.append((a, k))
    )
    job = _make_approved_job(session)
    page = FakePage()
    monkeypatch.setattr(runner_module, "sync_playwright", lambda: FakePlaywrightContext(page))
    monkeypatch.setattr(runner_module, "detect_blocking_obstacle", lambda p: "CAPTCHA detected (recaptcha)")
    monkeypatch.setattr(runner_module, "load_master_resume", lambda: MASTER)
    filler = FakeFormFiller()
    monkeypatch.setitem(runner_module.FORM_FILLERS, ATSType.GREENHOUSE, filler)
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    result = runner_module.submit_job(session, settings, job)

    assert result.state == JobState.NEEDS_HUMAN
    assert not filler.submit_called
    assert len(held_calls) == 1


def test_submit_job_unexpected_error_moves_to_failed(session, monkeypatch, tmp_path):
    job = _make_approved_job(session)
    page = FakePage()
    monkeypatch.setattr(runner_module, "sync_playwright", lambda: FakePlaywrightContext(page))
    monkeypatch.setattr(runner_module, "detect_blocking_obstacle", lambda p: None)
    monkeypatch.setattr(runner_module, "load_master_resume", lambda: MASTER)
    filler = FakeFormFiller(raise_on_submit=True)
    monkeypatch.setitem(runner_module.FORM_FILLERS, ATSType.GREENHOUSE, filler)
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    result = runner_module.submit_job(session, settings, job)

    assert result.state == JobState.FAILED


def _mark_applied_elsewhere(session, job_id):
    # What the dashboard's Mark applied does from its own DB session while
    # prefill-all (background thread) or submit is still driving the browser.
    from sqlmodel import Session

    with Session(session.get_bind()) as other:
        other_job = other.get(Job, job_id)
        other_job.state = JobState.APPLIED
        other.add(other_job)
        other.commit()


def test_prefill_never_overwrites_a_job_marked_applied_mid_run(session, monkeypatch, tmp_path):
    job = _make_job(session)
    page = FakePage()
    monkeypatch.setattr(runner_module, "sync_playwright", lambda: FakePlaywrightContext(page))
    monkeypatch.setattr(runner_module, "detect_blocking_obstacle", lambda p: None)
    monkeypatch.setattr(runner_module, "load_master_resume", lambda: MASTER)
    monkeypatch.setattr(runner_module, "get_llm_client", lambda settings: object())
    filler = FakeFormFiller()
    original_prefill = filler.prefill

    def prefill_then_user_marks_applied(*args, **kwargs):
        _mark_applied_elsewhere(session, job.id)
        return original_prefill(*args, **kwargs)

    filler.prefill = prefill_then_user_marks_applied
    monkeypatch.setitem(runner_module.FORM_FILLERS, ATSType.GREENHOUSE, filler)
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    result = runner_module.prefill_job(session, settings, job, headless=True)

    assert result.state == JobState.APPLIED
    session.expire_all()
    assert session.get(Job, job.id).state == JobState.APPLIED


def test_submit_error_never_overwrites_a_job_marked_applied_mid_run(session, monkeypatch, tmp_path):
    job = _make_approved_job(session)
    page = FakePage()
    monkeypatch.setattr(runner_module, "sync_playwright", lambda: FakePlaywrightContext(page))
    monkeypatch.setattr(runner_module, "detect_blocking_obstacle", lambda p: None)
    monkeypatch.setattr(runner_module, "load_master_resume", lambda: MASTER)
    filler = FakeFormFiller(raise_on_submit=True)
    original_submit = filler.submit

    def user_marks_applied_then_submit_fails(page_, job_):
        _mark_applied_elsewhere(session, job.id)
        original_submit(page_, job_)

    filler.submit = user_marks_applied_then_submit_fails
    monkeypatch.setitem(runner_module.FORM_FILLERS, ATSType.GREENHOUSE, filler)
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    result = runner_module.submit_job(session, settings, job)

    assert result.state == JobState.APPLIED
