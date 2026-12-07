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
    ) -> PrefillResult:
        """Fill known contact fields, upload resume/cover letter, and draft
        answers for freeform screening questions. Never touches EEO
        self-identification fields or dropdown/select-style questions
        (those are always left for a human)."""

    @abstractmethod
    def submit(self, page: Page, job: Job) -> None:
        """Click the final submit button. Implemented in M7; must only
        ever be called against a visible (headed) browser."""
