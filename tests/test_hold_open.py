from __future__ import annotations

import json

import pytest
from playwright.sync_api import sync_playwright
from sqlmodel import select

from job_agent.apply.base import FormFiller, PrefillResult, ScreeningQuestion
from job_agent.apply.hold_open import (
    highlight_unanswered,
    open_and_hold,
    scroll_to_first_unanswered,
)
from job_agent.db import get_session, init_db
from job_agent.models import Application, ATSType, Job, JobState

FIXTURE_HTML = """
<html><body>
<input id="first_name" style="margin-top: 2000px;">
<input id="q1" style="margin-top: 2000px;">
<input id="q2" style="margin-top: 2000px;">
</body></html>
"""


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        yield b
        b.close()


@pytest.fixture
def page(browser):
    pg = browser.new_page()
    pg.set_content(FIXTURE_HTML)
    yield pg
    pg.close()


def _outline(page, field_id):
    return page.locator(f"#{field_id}").evaluate("el => el.style.outline")


def test_highlight_unanswered_outlines_only_unanswered_fields(page):
    questions = [
        ScreeningQuestion(field_id="q1", question_text="Q1", answer="filled", answered_by="llm"),
        ScreeningQuestion(field_id="q2", question_text="Q2", requires_human=True),
    ]
    highlight_unanswered(page, questions)
    assert _outline(page, "q1") == ""
    # Chromium normalizes the hex color to rgb(...) -- check for the
    # solid-outline style rather than the exact hex string.
    assert "solid" in _outline(page, "q2")
    assert _outline(page, "q2") != ""


def test_scroll_to_first_unanswered_targets_the_first_one(page):
    questions = [
        ScreeningQuestion(field_id="q1", question_text="Q1", answer="filled", answered_by="llm"),
        ScreeningQuestion(field_id="q2", question_text="Q2", requires_human=True),
    ]
    # Starts scrolled to the top.
    page.evaluate("window.scrollTo(0, 0)")
    scroll_to_first_unanswered(page, questions)
    in_view = page.locator("#q2").evaluate(
        "el => { const r = el.getBoundingClientRect(); return r.top >= 0 && r.top <= window.innerHeight; }"
    )
    assert in_view is True


class FakeFormFiller(FormFiller):
    def __init__(self):
        self.refill_called_with = None

    def prefill(self, page, job, master_resume, resume_pdf_path, cover_letter_pdf_path, llm, standard_answers=None):
        return PrefillResult()

    def refill_from_saved(
        self, page, job, master_resume, resume_pdf_path, cover_letter_pdf_path, screening_questions
    ):
        self.refill_called_with = screening_questions

    def submit(self, page, job):
        raise AssertionError("open_and_hold must never auto-submit")


def _seed_job_with_application(db_path, url: str) -> int:
    with get_session(db_path) as session:
        job = Job(
            ats_type=ATSType.GREENHOUSE, company="Acme", title="IT Support",
            url=url, state=JobState.NEEDS_HUMAN,
        )
        session.add(job)
        session.commit()
        session.refresh(job)
        application = Application(
            job_id=job.id,
            screening_answers_json=json.dumps(
                [{"field_id": "q1", "question_text": "Q1", "answer": None, "requires_human": True}]
            ),
        )
        session.add(application)
        session.commit()
        return job.id


def test_open_and_hold_returns_immediately_and_never_submits(tmp_path):
    db_path = tmp_path / "test.db"
    init_db(db_path)
    fixture_path = tmp_path / "form.html"
    fixture_path.write_text(FIXTURE_HTML)
    url = f"file://{fixture_path}"
    job_id = _seed_job_with_application(db_path, url)
    filler = FakeFormFiller()

    questions = [ScreeningQuestion(field_id="q1", question_text="Q1", requires_human=True)]

    import time

    start = time.monotonic()
    open_and_hold(
        job_id, url, filler, {}, None, None, questions,
        session_factory=lambda: get_session(db_path),
        timeout_seconds=0.3,
        # Test seam: the worker's own self-contained launch path, just
        # not visible -- Playwright's sync API ties a browser/page to
        # the thread that created it, so there's no safe way to inject
        # an already-launched page from a different thread's fixture.
        headless=True,
    )
    elapsed = time.monotonic() - start

    # Hands off to a background thread and returns right away -- this
    # must not block for anywhere close to the hold's own timeout, which
    # is exactly what keeps a held-open tab from stalling the autonomous
    # loop's processing of other jobs.
    assert elapsed < 0.2

    from job_agent.apply.hold_open import _held

    held = _held.get(job_id)
    assert held is not None
    held.thread.join(timeout=5)
    assert not held.thread.is_alive()
    assert filler.refill_called_with == questions


def test_open_and_hold_persists_live_field_values_on_close(tmp_path):
    db_path = tmp_path / "test.db"
    init_db(db_path)
    fixture_path = tmp_path / "form.html"
    fixture_path.write_text(FIXTURE_HTML)
    url = f"file://{fixture_path}"
    job_id = _seed_job_with_application(db_path, url)

    class FillerThatTypesAnAnswer(FakeFormFiller):
        def refill_from_saved(self, page, job, master_resume, resume_pdf_path, cover_letter_pdf_path, screening_questions):
            page.fill("#q1", "Yes")

    filler = FillerThatTypesAnAnswer()
    questions = [ScreeningQuestion(field_id="q1", question_text="Q1", requires_human=True)]

    open_and_hold(
        job_id, url, filler, {}, None, None, questions,
        session_factory=lambda: get_session(db_path),
        timeout_seconds=0.2,
        headless=True,
    )

    from job_agent.apply.hold_open import _held

    held = _held.get(job_id)
    assert held is not None
    held.thread.join(timeout=5)

    with get_session(db_path) as session:
        application = session.exec(
            select(Application).where(Application.job_id == job_id)
        ).all()[0]
        saved = json.loads(application.screening_answers_json)
        assert saved[0]["answer"] == "Yes"
        assert saved[0]["answered_by"] == "human_partial"
        assert saved[0]["requires_human"] is False


def test_open_and_hold_replaces_existing_session_for_same_job(tmp_path):
    db_path = tmp_path / "test.db"
    init_db(db_path)
    fixture_path = tmp_path / "form.html"
    fixture_path.write_text(FIXTURE_HTML)
    url = f"file://{fixture_path}"
    job_id = _seed_job_with_application(db_path, url)
    filler = FakeFormFiller()
    questions = [ScreeningQuestion(field_id="q1", question_text="Q1", requires_human=True)]

    open_and_hold(
        job_id, url, filler, {}, None, None, questions,
        session_factory=lambda: get_session(db_path), timeout_seconds=30,
        headless=True,
    )
    from job_agent.apply.hold_open import _held

    first_thread = _held[job_id].thread

    open_and_hold(
        job_id, url, filler, {}, None, None, questions,
        session_factory=lambda: get_session(db_path), timeout_seconds=0.2,
        headless=True,
    )
    second_thread = _held[job_id].thread
    assert second_thread is not first_thread
    assert not first_thread.is_alive()

    second_thread.join(timeout=5)
