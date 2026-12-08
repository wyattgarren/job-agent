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


def test_prefill_fills_matched_combobox_question_from_standard_answer(page):
    # Regression: the real fixture's eligibility questions are all
    # react-select comboboxes with no live React behind this static
    # snapshot, so fill_combobox can't confirm a real selection here --
    # it must fall back to requires_human=True rather than silently
    # leaving an unconfirmed value. question_39294400002 is the real
    # "...employment agreements and/or post-employment restrictions..."
    # question, which matches the non_compete category.
    from job_agent.llm.base import LLMResponse

    filler = GreenhouseFormFiller()

    class FakeLLM:
        def complete(self, *a, **k):
            return LLMResponse(text="", parsed={"answer": ""}, raw={}, model="test", cost_info=None)

    result = filler.prefill(
        page, job=None, master_resume=MASTER, resume_pdf_path=None,
        cover_letter_pdf_path=None, llm=FakeLLM(),
        standard_answers={"non_compete": "No"},
    )
    by_id = {q.field_id: q for q in result.screening_questions}
    non_compete_q = by_id["question_39294400002"]
    assert non_compete_q.requires_human is True
    assert non_compete_q.answer is None


def test_prefill_matched_free_text_question_fills_from_standard_answer_without_llm_call(browser):
    # Uses the module-scoped `browser` fixture rather than a fresh
    # sync_playwright() instance -- Playwright's sync API doesn't support
    # a second nested `with sync_playwright()` while the module fixture's
    # instance is still open.
    from job_agent.llm.base import LLMResponse

    html = """
    <html><body><form>
      <label id="question_900-label" for="question_900">Have you previously worked at or
        consulted for this company?</label>
      <input id="question_900" type="text">
      <input id="veteran_status" type="text">
    </form></body></html>
    """

    class FakeLLM:
        def __init__(self):
            self.calls = []

        def complete(self, prompt, *a, **k):
            self.calls.append(prompt)
            return LLMResponse(text="", parsed={"answer": "n/a"}, raw={}, model="test", cost_info=None)

    pg = browser.new_page()
    pg.set_content(html)

    filler = GreenhouseFormFiller()
    llm = FakeLLM()
    result = filler.prefill(
        pg, job=None, master_resume=MASTER, resume_pdf_path=None,
        cover_letter_pdf_path=None, llm=llm,
        standard_answers={"prior_employment": "No"},
    )

    by_id = {q.field_id: q for q in result.screening_questions}
    matched = by_id["question_900"]
    assert matched.answer == "No"
    assert matched.answered_by == "standard_answer"
    assert pg.input_value("#question_900") == "No"
    assert len(llm.calls) == 0

    # EEO self-identification field must never be touched, even
    # though a "veteran_status" standard answer isn't even saved
    # here -- question_field_ids() never surfaces this id at all, so
    # there's no path by which standard_answers could reach it.
    assert pg.input_value("#veteran_status") == ""

    pg.close()


def test_prefill_standard_answer_never_fills_eeo_veteran_field(browser):
    from job_agent.llm.base import LLMResponse

    html = """
    <html><body><form>
      <label id="question_901-label" for="question_901">Are you a veteran?</label>
      <input id="question_901" type="text">
      <input id="veteran_status" type="text">
    </form></body></html>
    """

    class FakeLLM:
        def complete(self, *a, **k):
            return LLMResponse(text="", parsed={"answer": ""}, raw={}, model="test", cost_info=None)

    pg = browser.new_page()
    pg.set_content(html)

    filler = GreenhouseFormFiller()
    result = filler.prefill(
        pg, job=None, master_resume=MASTER, resume_pdf_path=None,
        cover_letter_pdf_path=None, llm=FakeLLM(),
        standard_answers={"veteran_status": "No"},
    )

    by_id = {q.field_id: q for q in result.screening_questions}
    assert by_id["question_901"].answer == "No"
    assert by_id["question_901"].answered_by == "standard_answer"
    assert pg.input_value("#question_901") == "No"
    # The bare EEO field is never in the screening-question loop at
    # all, so the saved veteran_status answer can never reach it.
    assert "veteran_status" not in by_id
    assert pg.input_value("#veteran_status") == ""

    pg.close()
