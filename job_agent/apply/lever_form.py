from __future__ import annotations

import json
import logging
import time

from playwright.sync_api import Page

from job_agent.apply.base import FormFiller, PrefillResult, ScreeningQuestion
from job_agent.apply.standard_answers import match_category
from job_agent.llm.base import LLMClient, LLMError
from job_agent.models import Job
from job_agent.tailor.tailor import draft_screening_answer

logger = logging.getLogger(__name__)

SUBMIT_PAUSE_SECONDS = 5

# Lever groups its custom questions into "cards": a hidden
# cards[<card_id>][baseTemplate] input holds an HTML-escaped JSON blob
# describing the card's fields (type/text/required/options), and the
# actual visible inputs for that card are named
# cards[<card_id>][field<index>], index matching the card's "fields"
# array order. Verified against a real posting's /apply page.
_FREE_TEXT_FIELD_TYPES = {"text", "textarea"}


def _card_fields(page: Page) -> list[tuple[str, dict]]:
    """Returns (field_name, field_definition) for every custom question
    across every card on the page."""
    fields: list[tuple[str, dict]] = []
    locator = page.locator('input[name$="[baseTemplate]"]')
    for i in range(locator.count()):
        raw_name = locator.nth(i).get_attribute("name")
        raw_value = locator.nth(i).get_attribute("value")
        if not raw_name or not raw_value:
            continue
        card_id = raw_name.split("[")[1].split("]")[0]
        try:
            template = json.loads(raw_value)
        except ValueError:
            continue
        for index, field_def in enumerate(template.get("fields", [])):
            fields.append((f"cards[{card_id}][field{index}]", field_def))
    return fields


class LeverFormFiller(FormFiller):
    def prefill(
        self,
        page: Page,
        job: Job,
        master_resume: dict,
        resume_pdf_path: str | None,
        cover_letter_pdf_path: str | None,
        llm: LLMClient,
        standard_answers: dict[str, str] | None = None,
    ) -> PrefillResult:
        standard_answers = standard_answers or {}
        self._fill_contact_fields(page, master_resume, resume_pdf_path)

        screening_questions: list[ScreeningQuestion] = []
        for field_name, field_def in _card_fields(page):
            question_text = field_def.get("text", "")

            category = match_category(question_text)
            saved_value = standard_answers.get(category) if category else None
            if saved_value:
                # Lever's non-free-text custom fields render as a radio
                # group (confirmed in tests/fixtures/lever_application_form.html
                # -- `type="radio"`, one input per option, sharing the
                # field name), not a native <select>. Not yet
                # live-verified against a real Lever posting this
                # session (no live Lever job has been exercised) --
                # smoke-test before trusting this unattended.
                option = page.locator(f'input[name="{field_name}"][value="{saved_value}"]')
                if option.count() > 0:
                    option.first.check()
                    screening_questions.append(
                        ScreeningQuestion(
                            field_id=field_name,
                            question_text=question_text,
                            answer=saved_value,
                            answered_by="standard_answer",
                        )
                    )
                    continue

            if field_def.get("type") not in _FREE_TEXT_FIELD_TYPES:
                screening_questions.append(
                    ScreeningQuestion(
                        field_id=field_name, question_text=question_text, requires_human=True
                    )
                )
                continue

            answer = self._draft_answer(llm, master_resume, question_text)
            if answer:
                self._fill_if_present(page, f'[name="{field_name}"]', answer)
            screening_questions.append(
                ScreeningQuestion(
                    field_id=field_name,
                    question_text=question_text,
                    answer=answer,
                    answered_by="llm" if answer else None,
                )
            )

        return PrefillResult(screening_questions=screening_questions)

    def _fill_contact_fields(
        self, page: Page, master_resume: dict, resume_pdf_path: str | None
    ) -> None:
        contact = master_resume.get("contact", {}) or {}

        self._fill_if_present(page, 'input[name="name"]', contact.get("name", ""))
        self._fill_if_present(page, 'input[name="email"]', contact.get("email", ""))
        self._fill_if_present(page, 'input[name="phone"]', contact.get("phone", ""))
        self._fill_if_present(page, 'input[name="location"]', contact.get("location", ""))
        self._fill_if_present(page, 'input[name="urls[LinkedIn]"]', contact.get("linkedin", ""))
        self._fill_if_present(page, 'input[name="urls[Other]"]', contact.get("github", ""))

        if resume_pdf_path and page.locator('input[name="resume"]').count() > 0:
            page.set_input_files('input[name="resume"]', resume_pdf_path)

    def _fill_if_present(self, page: Page, selector: str, value: str | None) -> None:
        if not value:
            return
        locator = page.locator(selector)
        if locator.count() > 0:
            locator.first.fill(value)

    def _draft_answer(self, llm: LLMClient, master_resume: dict, question_text: str) -> str | None:
        try:
            result = draft_screening_answer(llm, master_resume, question_text)
        except LLMError as exc:
            logger.error("Screening-answer drafting failed for %r: %s", question_text, exc)
            return None
        if result.content and result.report and result.report.passed:
            return result.content.get("answer")
        return None

    def refill_from_saved(
        self,
        page: Page,
        job: Job,
        master_resume: dict,
        resume_pdf_path: str | None,
        cover_letter_pdf_path: str | None,
        screening_questions: list[ScreeningQuestion],
    ) -> None:
        self._fill_contact_fields(page, master_resume, resume_pdf_path)

        for question in screening_questions:
            if question.requires_human or not question.answer:
                continue
            self._fill_if_present(page, f'[name="{question.field_id}"]', question.answer)

    def submit(self, page: Page, job: Job) -> None:
        logger.info(
            "About to submit application for job %s in %ds -- interrupt now to abort.",
            job.id,
            SUBMIT_PAUSE_SECONDS,
        )
        time.sleep(SUBMIT_PAUSE_SECONDS)

        button = page.get_by_role("button", name="Submit application")
        if button.count() == 0:
            button = page.locator('button[type="submit"]')
        if button.count() == 0:
            raise RuntimeError("could not find a submit button on the application form")
        button.first.click()
