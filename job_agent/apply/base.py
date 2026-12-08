from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from playwright.sync_api import Page

from job_agent.llm.base import LLMClient
from job_agent.models import Job


@dataclass
class ScreeningQuestion:
    field_id: str
    question_text: str
    answer: str | None = None
    answered_by: str | None = None  # "llm" | None (left for human)
    requires_human: bool = False  # True for combobox/select-style questions


@dataclass
class PrefillResult:
    screening_questions: list[ScreeningQuestion] = field(default_factory=list)


class FormFiller(ABC):
    @abstractmethod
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
        """Fill known contact fields, upload resume/cover letter, and draft
        answers for freeform screening questions. Never touches EEO
        self-identification fields. `standard_answers` (category -> saved
        value) is checked before any LLM drafting or combobox short
        circuit -- a matched question is filled only from that saved
        value and the LLM is never called for it. Anything else that
        can't be confidently matched (skill questions, company-specific
        ones, or an unmatched dropdown/select) is still left for a
        human."""

    @abstractmethod
    def refill_from_saved(
        self,
        page: Page,
        job: Job,
        master_resume: dict,
        resume_pdf_path: str | None,
        cover_letter_pdf_path: str | None,
        screening_questions: list[ScreeningQuestion],
    ) -> None:
        """Re-fill a freshly loaded page using already-reviewed/approved
        answers (no LLM calls here) -- what gets submitted must match
        exactly what the human saw and approved, not a freshly redrafted
        set of answers."""

    @abstractmethod
    def submit(self, page: Page, job: Job) -> None:
        """Click the final submit button. Must only ever be called
        against a visible (headed) browser, after the human has
        approved, and after a visible pause long enough to intervene."""
