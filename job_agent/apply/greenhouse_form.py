from __future__ import annotations

import logging
import time

from playwright.sync_api import Page

from job_agent.apply.base import FormFiller, PrefillResult, ScreeningQuestion
from job_agent.apply.standard_answers import fill_combobox, match_category
from job_agent.llm.base import LLMClient, LLMError
from job_agent.models import Job
from job_agent.tailor.tailor import draft_screening_answer

logger = logging.getLogger(__name__)

SUBMIT_PAUSE_SECONDS = 5

# Greenhouse's EEO self-identification fields use these plain (non
# "question_"-prefixed) ids. We never touch them: guessing identity data
# is out of scope, and most boards default them to "decline to answer".
_EEO_FIELD_IDS = {"gender", "hispanic_ethnicity", "veteran_status", "disability"}

_KNOWN_FIELD_KEYWORDS: dict[str, str] = {
    "linkedin": "linkedin",
    "github": "github",
    "preferred name": "first_name",
}


def split_name(full_name: str) -> tuple[str, str]:
    parts = (full_name or "").split()
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], " ".join(parts[1:])


def question_field_ids(page: Page) -> list[str]:
    # Only real form controls -- Greenhouse also gives the <label> (and
    # sometimes a help-text <div>) for each question an id with the same
    # "question_<id>" prefix (e.g. "question_123-label",
    # "question_123-description"), and the old bare `[id^="question_"]`
    # selector matched those too, treating each one as its own phantom
    # extra question with no real label, wasting an LLM call per field.
    ids = page.locator(
        'input[id^="question_"], textarea[id^="question_"], select[id^="question_"]'
    ).evaluate_all("els => els.map(e => e.id)")
    return [
        i
        for i in ids
        if i
        and i not in _EEO_FIELD_IDS
        and not i.endswith("-label")
        and not i.endswith("-description")
    ]


def label_text(page: Page, field_id: str) -> str:
    label = page.locator(f'label[for="{field_id}"]')
    if label.count() > 0:
        text = label.first.inner_text().strip()
        if text:
            return text.rstrip("*").strip()
    aria = page.locator(f"#{field_id}").get_attribute("aria-label")
    return (aria or field_id).rstrip("*").strip()


def is_combobox(page: Page, field_id: str) -> bool:
    role = page.locator(f"#{field_id}").get_attribute("role")
    return role == "combobox"


def known_answer(question_text: str, contact: dict) -> str | None:
    lowered = question_text.lower()
    for keyword, contact_key in _KNOWN_FIELD_KEYWORDS.items():
        if keyword not in lowered:
            continue
        if contact_key == "first_name":
            first, _ = split_name(contact.get("name", ""))
            return first or None
        value = contact.get(contact_key)
        if value:
            return value
    return None


class GreenhouseFormFiller(FormFiller):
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
        contact = master_resume.get("contact", {}) or {}
        first_name, last_name = split_name(contact.get("name", ""))

        self._fill_if_present(page, "#first_name", first_name)
        self._fill_if_present(page, "#last_name", last_name)
        self._fill_if_present(page, "#email", contact.get("email", ""))
        self._fill_if_present(page, "#phone", contact.get("phone", ""))

        if resume_pdf_path and page.locator("#resume").count() > 0:
            page.set_input_files("#resume", resume_pdf_path)
        if cover_letter_pdf_path and page.locator("#cover_letter").count() > 0:
            page.set_input_files("#cover_letter", cover_letter_pdf_path)

        screening_questions: list[ScreeningQuestion] = []
        for field_id in question_field_ids(page):
            question_text = label_text(page, field_id)

            # question_field_ids() already excludes every EEO
            # self-identification id -- standard_answers is only ever
            # consulted here, inside that same filtered loop, so it can
            # never reach gender/ethnicity/veteran_status/disability.
            category = match_category(question_text)
            saved_value = standard_answers.get(category) if category else None
            if saved_value:
                if is_combobox(page, field_id):
                    if fill_combobox(page, field_id, saved_value):
                        screening_questions.append(
                            ScreeningQuestion(
                                field_id=field_id,
                                question_text=question_text,
                                answer=saved_value,
                                answered_by="standard_answer",
                            )
                        )
                        continue
                    # couldn't confirm the combobox selection took --
                    # fall through to the existing requires_human path
                    # rather than silently leaving a wrong value typed in.
                else:
                    self._fill_if_present(page, f"#{field_id}", saved_value)
                    screening_questions.append(
                        ScreeningQuestion(
                            field_id=field_id,
                            question_text=question_text,
                            answer=saved_value,
                            answered_by="standard_answer",
                        )
                    )
                    continue

            if is_combobox(page, field_id):
                screening_questions.append(
                    ScreeningQuestion(
                        field_id=field_id,
                        question_text=question_text,
                        requires_human=True,
                    )
                )
                continue

            known = known_answer(question_text, contact)
            if known:
                self._fill_if_present(page, f"#{field_id}", known)
                screening_questions.append(
                    ScreeningQuestion(
                        field_id=field_id,
                        question_text=question_text,
                        answer=known,
                        answered_by="profile",
                    )
                )
                continue

            answer = self._draft_answer(llm, master_resume, question_text)
            if answer:
                self._fill_if_present(page, f"#{field_id}", answer)
            screening_questions.append(
                ScreeningQuestion(
                    field_id=field_id,
                    question_text=question_text,
                    answer=answer,
                    answered_by="llm" if answer else None,
                )
            )

        return PrefillResult(screening_questions=screening_questions)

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
        contact = master_resume.get("contact", {}) or {}
        first_name, last_name = split_name(contact.get("name", ""))

        self._fill_if_present(page, "#first_name", first_name)
        self._fill_if_present(page, "#last_name", last_name)
        self._fill_if_present(page, "#email", contact.get("email", ""))
        self._fill_if_present(page, "#phone", contact.get("phone", ""))

        if resume_pdf_path and page.locator("#resume").count() > 0:
            page.set_input_files("#resume", resume_pdf_path)
        if cover_letter_pdf_path and page.locator("#cover_letter").count() > 0:
            page.set_input_files("#cover_letter", cover_letter_pdf_path)

        for question in screening_questions:
            if question.requires_human or not question.answer:
                continue
            self._fill_if_present(page, f"#{question.field_id}", question.answer)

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
