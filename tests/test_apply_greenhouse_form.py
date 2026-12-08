from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from job_agent.apply.base import ScreeningQuestion
from job_agent.apply.detection import detect_blocking_obstacle
from job_agent.apply.greenhouse_form import (
    GreenhouseFormFiller,
    is_combobox,
    known_answer,
    label_text,
    question_field_ids,
    split_name,
)

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "greenhouse_application_form.html"

MASTER = {
    "contact": {
        "name": "Wyatt Garren",
        "email": "wyattgarren@proton.me",
        "phone": "555-0100",
        "location": "GA",
        "linkedin": "linkedin.com/in/wyattgarren",
        "github": "github.com/wyattgarren",
    },
    "summary": "MIS graduate.",
    "skills": [],
    "education": [],
    "experience": [],
    "certifications": [],
    "projects": [],
}


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        yield b
        b.close()


@pytest.fixture(scope="module")
def page(browser):
    pg = browser.new_page()
    pg.goto(f"file://{FIXTURE_PATH}")
    yield pg
    pg.close()


def test_split_name():
    assert split_name("Wyatt Garren") == ("Wyatt", "Garren")
    assert split_name("Madonna") == ("Madonna", "")
    assert split_name("") == ("", "")
    assert split_name("Mary Jane Watson") == ("Mary", "Jane Watson")


def test_detect_blocking_obstacle_finds_recaptcha(page):
    reason = detect_blocking_obstacle(page)
    assert reason is not None
    assert "recaptcha" in reason.lower() or "captcha" in reason.lower()


def test_detect_blocking_obstacle_none_when_clean(browser):
    pg = browser.new_page()
    pg.set_content("<html><body><form><input name='email'></form></body></html>")
    assert detect_blocking_obstacle(pg) is None
    pg.close()


def test_question_field_ids_excludes_eeo_fields(page):
    ids = question_field_ids(page)
    assert all(not i.startswith("gender") for i in ids)
    assert "question_39294397002" in ids  # LinkedIn Profile
    assert "gender" not in ids
    assert "hispanic_ethnicity" not in ids
    assert "veteran_status" not in ids


def test_question_field_ids_excludes_label_and_description_elements(page):
    # Regression: Greenhouse gives each question's <label> (and
    # sometimes a help-text element) an id with the same "question_<id>"
    # prefix (e.g. "question_39294397002-label") -- the real fixture has
    # one for every question. The old bare `[id^="question_"]` selector
    # matched those too, treating each as its own phantom question with
    # no real label text, wasting an LLM call per field in production.
    ids = question_field_ids(page)
    assert not any(i.endswith("-label") for i in ids)
    assert not any(i.endswith("-description") for i in ids)
    # The real fixture has exactly 10 distinct real question fields --
    # with the bug, this would be ~20 (each one doubled by its label).
    assert len(ids) == len(set(ids)) == 10


def test_label_text_known_fields(page):
    assert label_text(page, "question_39294397002") == "LinkedIn Profile"
    assert "visa" in label_text(page, "question_39294402002").lower()


def test_is_combobox_distinguishes_dropdown_from_text(page):
    # free-text question (LinkedIn Profile)
    assert is_combobox(page, "question_39294397002") is False
    # Yes/No eligibility dropdown question
    assert is_combobox(page, "question_39294400002") is True


def test_known_answer_maps_linkedin_and_preferred_name():
    contact = MASTER["contact"]
    assert known_answer("LinkedIn Profile", contact) == "linkedin.com/in/wyattgarren"
    assert known_answer("What's your preferred name?", contact) == "Wyatt"
    assert known_answer("Some unrelated question", contact) is None


def test_refill_from_saved_fills_profile_fields_and_saved_answers(browser):
    pg = browser.new_page()
    pg.goto(f"file://{FIXTURE_PATH}")
    filler = GreenhouseFormFiller()

    questions = [
        ScreeningQuestion(
            field_id="question_39294397002", question_text="LinkedIn Profile",
            answer="linkedin.com/in/wyattgarren", answered_by="profile",
        ),
        ScreeningQuestion(
            field_id="question_39294400002", question_text="Visa sponsorship?",
            requires_human=True, answer=None,
        ),
    ]

    filler.refill_from_saved(
        pg, job=None, master_resume=MASTER, resume_pdf_path=None,
        cover_letter_pdf_path=None, screening_questions=questions,
    )

    assert pg.input_value("#first_name") == "Wyatt"
    assert pg.input_value("#email") == "wyattgarren@proton.me"
    assert pg.input_value("#question_39294397002") == "linkedin.com/in/wyattgarren"
    pg.close()


def test_submit_pauses_then_clicks_submit_button(browser, monkeypatch):
    from playwright.sync_api import Locator

    import job_agent.apply.greenhouse_form as form_module

    pg = browser.new_page()
    pg.goto(f"file://{FIXTURE_PATH}")

    monkeypatch.setattr(form_module.time, "sleep", lambda seconds: None)

    button = pg.get_by_role("button", name="Submit application")
    assert button.count() == 1  # sanity check the fixture has the real button

    clicked = {}
    monkeypatch.setattr(Locator, "click", lambda self, *a, **k: clicked.setdefault("clicked", True))

    filler = GreenhouseFormFiller()
    filler.submit(pg, job=type("J", (), {"id": 1})())

    assert clicked.get("clicked") is True
    pg.close()


def test_prefill_fills_known_fields_and_classifies_questions(page):
    from job_agent.llm.base import LLMResponse

    filler = GreenhouseFormFiller()

    class FakeLLM:
        # Any freeform question without a direct profile mapping (e.g. the
        # accessibility-accommodations question) will hit this -- return a
        # neutral, validator-safe empty answer; drafting itself is covered
        # separately in tests/test_tailor.py.
        def complete(self, *a, **k):
            return LLMResponse(text="", parsed={"answer": ""}, raw={}, model="test", cost_info=None)

    result = filler.prefill(page, job=None, master_resume=MASTER, resume_pdf_path=None,
                             cover_letter_pdf_path=None, llm=FakeLLM())

    assert page.input_value("#first_name") == "Wyatt"
    assert page.input_value("#last_name") == "Garren"
    assert page.input_value("#email") == "wyattgarren@proton.me"

    by_id = {q.field_id: q for q in result.screening_questions}
    assert by_id["question_39294397002"].answer == "linkedin.com/in/wyattgarren"
    assert by_id["question_39294397002"].answered_by == "profile"

    dropdown_questions = [q for q in result.screening_questions if q.requires_human]
    assert len(dropdown_questions) > 0
    assert all(q.answer is None for q in dropdown_questions)
