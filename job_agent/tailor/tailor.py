from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

from job_agent.llm.base import LLMClient, LLMError
from job_agent.models import JobTrack
from job_agent.resume import summary_opening
from job_agent.tailor.validator import (
    ValidationReport,
    validate_tailored_content,
)

logger = logging.getLogger(__name__)

TAILOR_SYSTEM_PROMPT = (
    "You are a resume tailoring assistant. You ONLY reorder, reword, or "
    "emphasize content that already exists in the candidate's master "
    "resume. You NEVER invent skills, certifications, titles, dates, "
    "numbers, or employers. This holds even when the job is a stretch and "
    "the honest fit is imperfect: never claim experience, skills, or "
    "qualifications the candidate doesn't actually have just to close the "
    "gap. You respond only with the requested JSON."
)

TAILOR_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "skills": {"type": "array", "items": {"type": "string"}},
        "experience": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "company": {"type": "string"},
                    "title": {"type": "string"},
                    "bullets": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["company", "title", "bullets"],
            },
        },
        "cover_letter": {"type": "string"},
    },
    "required": ["summary", "skills", "experience", "cover_letter"],
    "additionalProperties": False,
}

@dataclass
class TailorResult:
    content: dict | None
    report: ValidationReport | None
    attempts: int


# Extra guidance for sales-track jobs (see JobTrack). It only changes
# what to put first -- the no-fabrication rules and validator are the same.
SALES_EMPHASIS = (
    "This is a SALES role. Lead with the candidate's real customer-facing, "
    "communication, persuasion and results-with-numbers content, and frame "
    "their IT/technical knowledge as an asset for understanding and "
    "explaining technical products to buyers. If the master resume has no "
    "sales experience, do NOT imply any: never use words like quota, "
    "pipeline, closed deals or revenue unless the master resume itself "
    "says so. The cover letter should be honest about being new to sales "
    "and point to the transferable strengths that are actually there.\n\n"
)


# Same idea for AI-track jobs. Projects are printed from the master resume
# as they are, so this steers the summary, skills, bullets and cover letter.
AI_EMPHASIS = (
    "This is an AI/AUTOMATION role. Put the master resume's programming, "
    "automation, AI-tool and cloud skills first, and lead the summary and "
    "cover letter with its real projects that used AI tools or automated "
    "something, including how the candidate checked the results. When the "
    "master resume says something was built with AI assistance, say so too. "
    "Do NOT imply paid software engineering, data science or machine "
    "learning experience, and do NOT claim any model, framework or tool "
    "that only the job description names.\n\n"
)

TRACK_EMPHASIS = {JobTrack.SALES: SALES_EMPHASIS, JobTrack.AI: AI_EMPHASIS}


# The resume must fit on one page (Wyatt is a new graduate). render_pdf.py
# checks the real page count and trims from the END of each list if it runs
# over, so asking for most-relevant-first keeps the right content.
ONE_PAGE_GUIDANCE = (
    "The resume must fit on ONE page. Keep the summary to 2-3 sentences, "
    "use at most 4 bullets per experience entry and at most 12 skills, and "
    "leave out experience entries that don't help for this job. Put the "
    "most relevant experience entries first and, within each entry, the "
    "most relevant bullets first: if the page still runs over, items at "
    "the end are cut automatically.\n\n"
)


def summary_opening_guidance(master_resume: dict) -> str:
    """Tell the model to keep the candidate's own summary opening word for
    word and only tailor what follows. Without this it rewrites the opening
    into stilted forms like "BBA in MIS (...) seeking ..."."""
    opening = summary_opening(master_resume)
    if not opening:
        return ""
    return (
        "The `summary` MUST begin with exactly this text, copied word for "
        f"word: \"{opening}\". Do not shorten, abbreviate or reorder it. "
        "Tailor only what comes after it (for example, \"seeking ...\" and "
        "the strengths that fit this job).\n\n"
    )


def build_tailor_prompt(
    master_resume: dict, job_title: str, job_company: str, job_description: str, emphasis: str = ""
) -> str:
    return (
        emphasis +
        "Tailor this candidate's resume and write a short cover letter for "
        "the job below. You may reorder, reword, and emphasize existing "
        "content to best fit the job. Do not add any skill, certification, "
        "title, employer, date, or number that is not already present in "
        "the master resume JSON below. Your `experience` entries must use "
        "the exact same company and title values as the master resume's "
        "experience entries (you may choose which of those entries to "
        "include and which of their bullets to use, reworded if you like). "
        "When you refer to the role you're applying for by name (e.g. in the "
        "cover letter), use the exact JOB TITLE string given below -- not a "
        "paraphrase or a different title the job description's own body "
        "text might use for the same role. Likewise, refer to the employer "
        "only by the exact COMPANY string (or its initials); do not name "
        "its divisions, offices, programs, products, or tools from the job "
        "description, because every capitalized name you write must come "
        "from the master resume, the JOB TITLE, or the COMPANY. Do not "
        "copy numbers from the job description either.\n\n"
        + ONE_PAGE_GUIDANCE
        + summary_opening_guidance(master_resume) +
        f"MASTER RESUME (JSON):\n{json.dumps(master_resume)}\n\n"
        f"JOB TITLE: {job_title}\n"
        f"COMPANY: {job_company}\n\n"
        f"JOB DESCRIPTION:\n{job_description}\n"
    )


_FLAG_HINTS = {
    "number": "a number that isn't in the master resume (don't copy numbers from the job description)",
    "capitalized_term": "a name/term that isn't in the master resume, JOB TITLE, or COMPANY",
    "skill": "a skills-list entry that isn't spelled exactly like one of the master resume's skills",
    "experience_identity": "a company/title pair that doesn't exactly match a master resume experience entry",
    "certification_claim": "claims a certification/license the master resume doesn't mark as earned",
    "malformed_json": "an answer wrapped in JSON instead of plain text",
    "sales_claim": "a sales-experience word (quota, pipeline, deals, revenue...) the master resume never uses",
    "summary_opening": "the summary must start with exactly this text, word for word",
}


def _correction_prompt(original_prompt: str, report: ValidationReport, previous: dict | None = None) -> str:
    """Retry prompt: the validator's specific findings, plus the previous
    answer so the model makes a targeted edit instead of regenerating from
    scratch (a fresh draft tends to trade one flagged term for another)."""
    lines = [
        f"- {f.token!r} in {f.field}: {_FLAG_HINTS.get(f.category, f.category)}"
        for f in report.flags
    ]
    prompt = (
        original_prompt
        + "\n\nAn automated no-fabrication check rejected your previous answer "
        "for these items:\n" + "\n".join(lines) + "\n"
    )
    if previous is not None:
        prompt += f"\nYOUR PREVIOUS ANSWER (JSON):\n{json.dumps(previous)}\n"
    prompt += (
        "\nReturn the same JSON with ONLY those items fixed: delete each one, or "
        "replace it with wording that is actually in the master resume (for a "
        "skills entry, use the master resume's exact spelling). Keep everything "
        "else unchanged and don't introduce any new names or numbers."
    )
    return prompt


_REQ_ID_SUFFIX_RE = re.compile(
    r"\s*[\(\[](?:job|req(?:uisition)?|id|posting)?\s*(?:#|no\.?|number)?\s*[:#]?\s*[A-Za-z]{0,4}-?\d{3,}[\)\]]\s*$",
    re.IGNORECASE,
)


def clean_job_title(job_title: str) -> str:
    """Drop a trailing requisition id like "(Job 1552)" or "[R12345]" --
    it's ATS bookkeeping, not part of the role name, and asking the model
    to repeat it verbatim mostly makes it paraphrase the title instead."""
    return _REQ_ID_SUFFIX_RE.sub("", job_title or "").strip() or job_title


def tailor_with_retry(
    llm: LLMClient,
    master_resume: dict,
    job_title: str,
    job_company: str,
    job_description: str,
    emphasis: str = "",
) -> TailorResult:
    display_title = clean_job_title(job_title)
    prompt = build_tailor_prompt(
        master_resume, display_title, job_company, job_description, emphasis
    )
    allowed_terms = [job_title, display_title, job_company]
    content: dict | None = None
    report: ValidationReport | None = None

    for attempt in range(1, 3):
        try:
            response = llm.complete(
                prompt, system=TAILOR_SYSTEM_PROMPT, response_schema=TAILOR_RESPONSE_SCHEMA, timeout_s=180
            )
        except LLMError as exc:
            logger.error("Tailoring attempt %d failed: %s", attempt, exc)
            return TailorResult(content=None, report=None, attempts=attempt)

        content = response.parsed
        if not content:
            logger.error("Tailoring attempt %d returned no structured output", attempt)
            return TailorResult(content=None, report=None, attempts=attempt)

        report = validate_tailored_content(content, master_resume, extra_allowed_terms=allowed_terms)
        if report.passed:
            return TailorResult(content=content, report=report, attempts=attempt)

        logger.warning("Tailoring attempt %d failed validation: %s", attempt, report.flags)
        prompt = _correction_prompt(prompt, report, previous=content)

    return TailorResult(content=content, report=report, attempts=2)

