from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from job_agent.apply.base import ScreeningQuestion
from job_agent.apply.lever_form import LeverFormFiller, _card_fields

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "lever_application_form.html"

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


def test_card_fields_discovers_both_cards(page):
    fields = _card_fields(page)
    field_names = {name for name, _ in fields}
    assert any(name.endswith("[field0]") and "801b912e" in name for name in field_names)
    assert any(name.endswith("[field0]") and "2c9277a4" in name for name in field_names)
    assert len(fields) == 2


def test_card_fields_classifies_types(page):
    fields = dict(_card_fields(page))
    textarea_field = next(n for n in fields if "801b912e" in n)
    multiple_choice_field = next(n for n in fields if "2c9277a4" in n)
    assert fields[textarea_field]["type"] == "textarea"
    assert fields[multiple_choice_field]["type"] == "multiple-choice"


def test_prefill_fills_contact_fields_and_classifies_questions(page):
    from job_agent.llm.base import LLMResponse

    filler = LeverFormFiller()

    class FakeLLM:
        def complete(self, *a, **k):
            return LLMResponse(
                text="", parsed={"answer": "Looking for an entry-level IT role."}, raw={}, model="test", cost_info=None
            )

    result = filler.prefill(
        page, job=None, master_resume=MASTER, resume_pdf_path=None, cover_letter_pdf_path=None, llm=FakeLLM()
    )

    assert page.input_value('input[name="name"]') == "Wyatt Garren"
    assert page.input_value('input[name="email"]') == "wyattgarren@proton.me"
    assert page.input_value('input[name="phone"]') == "555-0100"
    assert page.input_value('input[name="urls[LinkedIn]"]') == "linkedin.com/in/wyattgarren"

    by_text = {q.question_text: q for q in result.screening_questions}
    freeform = by_text["What are you looking for in your next role?"]
    assert freeform.answer == "Looking for an entry-level IT role."
    assert freeform.answered_by == "llm"

    multiple_choice = by_text["Are you authorized to work in the US?"]
    assert multiple_choice.requires_human is True
    assert multiple_choice.answer is None


def test_prefill_fills_matched_radio_question_from_standard_answer_without_llm_call(browser):
    # Regression: Lever's non-free-text custom fields render as a radio
    # group (confirmed in the fixture -- type="radio", one input per
    # option sharing the field name), not a native <select>.
    pg = browser.new_page()
    pg.goto(f"file://{FIXTURE_PATH}")

    from job_agent.llm.base import LLMResponse

    class FakeLLM:
        def __init__(self):
            self.calls = []

        def complete(self, prompt, *a, **k):
            self.calls.append(prompt)
            return LLMResponse(
                text="", parsed={"answer": "Looking for an entry-level IT role."}, raw={},
                model="test", cost_info=None,
            )

    llm = FakeLLM()
    filler = LeverFormFiller()
    result = filler.prefill(
        pg, job=None, master_resume=MASTER, resume_pdf_path=None,
        cover_letter_pdf_path=None, llm=llm,
        standard_answers={"work_authorization": "Yes"},
    )

    by_text = {q.question_text: q for q in result.screening_questions}
    matched = by_text["Are you authorized to work in the US?"]
    assert matched.answer == "Yes"
    assert matched.answered_by == "standard_answer"
    assert matched.requires_human is False
    # The other card's genuinely-freeform question still drafts via the
    # LLM as before -- only the matched question must skip it.
    assert not any("authorized to work" in call.lower() for call in llm.calls)

    fields = dict(_card_fields(pg))
    multiple_choice_field = next(n for n in fields if "2c9277a4" in n)
    assert pg.locator(f'input[name="{multiple_choice_field}"][value="Yes"]').is_checked()

    pg.close()


def test_refill_from_saved_fills_profile_fields_and_saved_answers(browser):
    pg = browser.new_page()
    pg.goto(f"file://{FIXTURE_PATH}")
    filler = LeverFormFiller()

    fields = dict(_card_fields(pg))
    textarea_field = next(n for n in fields if "801b912e" in n)

    questions = [
        ScreeningQuestion(
            field_id=textarea_field,
            question_text="What are you looking for in your next role?",
            answer="Looking for an entry-level IT role.",
            answered_by="llm",
        ),
    ]

    filler.refill_from_saved(
        pg, job=None, master_resume=MASTER, resume_pdf_path=None,
        cover_letter_pdf_path=None, screening_questions=questions,
    )

    assert pg.input_value('input[name="name"]') == "Wyatt Garren"
    assert pg.input_value(f'[name="{textarea_field}"]') == "Looking for an entry-level IT role."
    pg.close()


def test_submit_pauses_then_clicks_submit_button(browser, monkeypatch):
    from playwright.sync_api import Locator

    import job_agent.apply.lever_form as form_module

    pg = browser.new_page()
    pg.goto(f"file://{FIXTURE_PATH}")

    monkeypatch.setattr(form_module.time, "sleep", lambda seconds: None)

    button = pg.get_by_role("button", name="Submit application")
    assert button.count() == 1  # sanity check the fixture has the real button

    clicked = {}
    monkeypatch.setattr(Locator, "click", lambda self, *a, **k: clicked.setdefault("clicked", True))

    filler = LeverFormFiller()
    filler.submit(pg, job=type("J", (), {"id": 1})())

    assert clicked.get("clicked") is True
    pg.close()
